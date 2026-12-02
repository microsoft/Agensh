/**
 * Deliver prompts to the selected harness over the agent container's ACP Unix socket.
 * Persist session IDs in MySQL so reconnects can restore conversational state.
 */
import * as acp from "@agentclientprotocol/sdk";
import { createConnection, type Socket } from "node:net";
import type { UEM } from "./uem.ts";
import { errorMessage, sleep } from "./runtime.ts";

const RECONNECT_BACKOFF_MS: readonly number[] = [1_000, 2_000, 5_000, 10_000, 30_000, 60_000];

export interface ACPSocketChannelOptions {
  socketPath: string;
  cwd: string;
  sessionStore: {
    get(): Promise<SessionSnapshot>;
    /** Compare-and-set against the snapshot returned by get; false means another setup won. */
    set(sessionId: string, previous: SessionSnapshot): Promise<boolean | void>;
  };
  stuckMs?: number;
  /** Complete dial/initialize/session/store deadline; ACP_INIT_TIMEOUT_MS by default. */
  setupTimeoutMs?: number;
  signal?: AbortSignal;
  reconnectBackoffMs?: readonly number[];
  onLog?: (level: "info" | "warn" | "error", msg: string, err?: unknown) => void;
}

export interface SessionSnapshot {
  sessionId: string | null;
  updatedAt: string | null;
}

export class ACPSocketChannel {
  private socket: Socket | null = null;
  private connection: acp.ClientSideConnection | null = null;
  private sessionId: string | null = null;
  private lastUpdateAt = 0;
  private connecting: Promise<void> | null = null;
  private connectAbort: AbortController | null = null;
  private setupAbort: AbortController | null = null;
  private readonly setupMs: number;
  private pendingNotice: string | null = null;
  private promptPrefix: string | null = null;
  private readonly log: (lvl: "info" | "warn" | "error", msg: string, err?: unknown) => void;

  constructor(private readonly opts: ACPSocketChannelOptions) {
    this.setupMs = Number(opts.setupTimeoutMs ?? process.env.ACP_INIT_TIMEOUT_MS ?? 60_000);
    if (!Number.isFinite(this.setupMs) || this.setupMs <= 0) {
      throw new Error("ACP_INIT_TIMEOUT_MS must be positive finite milliseconds");
    }
    this.log = opts.onLog ?? ((lvl, m, e) => {
      console.error(`[acp-socket] ${lvl} ${m}`, e ?? "");
    });
  }

  async prompt(uem: unknown[], deliveryId?: string): Promise<{ stopReason: string }> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    const events = uem as UEM[];
    let text = defaultRenderBatch(events);
    if (deliveryId) text = `[delivery]\ndelivery_id=${deliveryId}\n\n` + text;

    if (this.pendingNotice) {
      text = this.pendingNotice + "\n\n---\n\n" + text;
      this.pendingNotice = null;
    }

    if (this.promptPrefix) {
      // Shared context belongs to this prompt and must not leak into the next turn.
      text = this.promptPrefix + "\n---\n\n" + text;
      this.promptPrefix = null;
    }

    return this.sendText(text);
  }

  setPromptPrefix(prefix: string | null): void {
    this.promptPrefix = prefix;
  }

  async promptText(text: string): Promise<{ stopReason: string }> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    return this.sendText(text);
  }

  private async sendText(text: string): Promise<{ stopReason: string }> {
    try {
      this.lastUpdateAt = Date.now();
      const stuckMs = this.opts.stuckMs;
      const promptP = this.connection!.prompt({
        sessionId: this.sessionId!,
        prompt: [{ type: "text", text }],
      });
      let res: { stopReason: string };
      if (stuckMs && stuckMs > 0) {
        const watchdog = this.watchSilence(stuckMs);
        try {
          res = (await Promise.race([promptP, watchdog.promise])) as { stopReason: string };
        } finally {
          watchdog.cancel();
        }
      } else {
        res = await promptP;
      }
      return { stopReason: res.stopReason };
    } catch (err) {
      this.log("warn", `prompt failed; closing connection`, err);
      await this.close();
      throw err;
    }
  }

  private watchSilence(stuckMs: number): {
    promise: Promise<never>;
    cancel: () => void;
  } {
    // The optional watchdog measures time since a session update, not turn length.
    const tick = Math.max(50, Math.min(Math.floor(stuckMs / 4), 5000));
    let timer: NodeJS.Timeout | null = null;
    const promise = new Promise<never>((_, reject) => {
      const check = () => {
        const now = Date.now();
        const silentFor = now - this.lastUpdateAt;
        if (silentFor >= stuckMs) {
          this.log(
            "warn",
            `acp silence ${silentFor}ms >= stuckMs ${stuckMs}; force-closing connection`,
          );
          this.pendingNotice =
            `[system] previous turn timed out (no ACP message for ${Math.floor(silentFor / 1000)}s). ` +
            `Connection was reset. For long-running tools (tests, large bash scripts), ` +
            `run them in the background with & or nohup so you stay responsive to events.`;
          this.close().catch(() => undefined);
          reject(new Error(`acp prompt stuck: no RX for ${silentFor}ms`));
          return;
        }
        timer = setTimeout(check, tick);
      };
      timer = setTimeout(check, tick);
    });
    return {
      promise,
      cancel: () => {
        if (timer) {
          clearTimeout(timer);
          timer = null;
        }
      },
    };
  }

  async close(): Promise<void> {
    this.connectAbort?.abort();
    this.setupAbort?.abort();
    this.disconnect();
  }

  private disconnect(): void {
    if (this.socket) {
      try { this.socket.destroy(); } catch {   }
    }
    this.socket = null;
    this.connection = null;
    this.sessionId = null;
  }

  private async connectWithBackoff(): Promise<void> {
    // Share concurrent callers' handshake instead of opening competing sessions.
    if (this.connecting) return this.connecting;
    const controller = new AbortController();
    this.connectAbort = controller;
    const onAbort = () => controller.abort(this.opts.signal?.reason);
    if (this.opts.signal?.aborted) onAbort();
    else this.opts.signal?.addEventListener("abort", onAbort, { once: true });
    this.connecting = (async () => {
      let lastErr: unknown = null;
      const backoff = this.opts.reconnectBackoffMs ?? RECONNECT_BACKOFF_MS;
      if (!backoff.length || backoff.some((ms) => !Number.isFinite(ms) || ms < 0)) {
        throw new Error("ACP reconnect backoff must contain nonnegative finite delays");
      }
      for (let i = 0; i < backoff.length; i++) {
        controller.signal.throwIfAborted();
        try {
          await this.connectOnce(controller.signal);
          return;
        } catch (e) {
          lastErr = e;
          controller.signal.throwIfAborted();
          if (i + 1 < backoff.length) {
            const wait = backoff[i]!;
            this.log("warn", `connect attempt ${i + 1} failed; sleeping ${wait}ms`, e);
            await sleep(wait, controller.signal);
          }
        }
      }
      throw new Error(`acp connect exhausted: ${errorMessage(lastErr)}`);
    })();
    try {
      await this.connecting;
    } finally {
      this.connecting = null;
      this.opts.signal?.removeEventListener("abort", onAbort);
      if (this.connectAbort === controller) this.connectAbort = null;
    }
  }

  private async connectOnce(signal?: AbortSignal): Promise<void> {
    const controller = new AbortController();
    this.setupAbort = controller;
    const onAbort = () => controller.abort(signal?.reason);
    if (signal?.aborted) onAbort();
    else signal?.addEventListener("abort", onAbort, { once: true });
    const timer = setTimeout(() => controller.abort(
      new Error(`ACP setup did not finish within ${this.setupMs}ms`),
    ), this.setupMs);
    try {
      controller.signal.throwIfAborted();
      await withAbort(this.openSession(controller.signal), controller.signal);
    } catch (error) {
      this.disconnect();
      throw error;
    } finally {
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      if (this.setupAbort === controller) this.setupAbort = null;
    }
  }

  private async openSession(signal: AbortSignal): Promise<void> {
    signal.throwIfAborted();
    this.log("info", `connectOnce: dialing ${this.opts.socketPath}`);
    const sock = createConnection({ path: this.opts.socketPath });
    this.socket = sock;
    await new Promise<void>((resolve, reject) => {
      const cleanup = () => {
        sock.removeListener("error", onErr);
        sock.removeListener("connect", onOk);
        sock.removeListener("close", onClose);
      };
      const onErr = (e: Error) => { cleanup(); reject(e); };
      const onOk = () => { cleanup(); resolve(); };
      const onClose = () => { cleanup(); reject(new Error("socket closed during ACP setup")); };
      sock.once("error", onErr);
      sock.once("connect", onOk);
      sock.once("close", onClose);
    });
    signal.throwIfAborted();
    this.log("info", `connectOnce: socket established`);

    sock.on("close", () => {
      this.log("warn", `socket closed (peer EOF)`);
      if (this.socket !== sock) return;
      this.socket = null;
      this.connection = null;
      this.sessionId = null;
    });
    sock.on("error", (e) => {
      this.log("warn", `socket error`, e);
    });

    const readable = new ReadableStream<Uint8Array>({
      start: (controller) => {
        sock.on("data", (chunk: Buffer) => {
          this.log("info", `RX ${chunk.length}B: ${chunk.toString("utf8").slice(0, 200)}`);
          try {
            controller.enqueue(new Uint8Array(chunk.buffer, chunk.byteOffset, chunk.byteLength));
          } catch { sock.destroy(); }
        });
        sock.on("end", () => {
          try { controller.close(); } catch {   }
        });
        sock.on("close", () => {
          try { controller.close(); } catch {   }
        });
        sock.on("error", (e) => {
          try { controller.error(e); } catch {   }
        });
      },
      cancel() {
        sock.destroy();
      },
    });
    const writable = new WritableStream<Uint8Array>({
      write(chunk) {
        return new Promise<void>((resolve, reject) => {
          if (sock.destroyed || sock.writableEnded) { reject(new Error("socket already ended")); return; }
          const ok = sock.write(chunk, (err) => {
            if (err) reject(err);
            else if (ok) resolve();
          });
          if (!ok) sock.once("drain", () => resolve());
        });
      },
      close() {
        return new Promise<void>((resolve) => {
          sock.end(() => resolve());
        });
      },
      abort() {
        sock.destroy();
      },
    });
    const stream = acp.ndJsonStream(writable, readable);

    const conn = new acp.ClientSideConnection(
      () => clientImpl(() => {
        this.lastUpdateAt = Date.now();
      }),
      stream,
    );
    this.connection = conn;
    this.log("info", `connectOnce: ACP connection wired, sending initialize`);

    try {
      await conn.initialize({
        protocolVersion: acp.PROTOCOL_VERSION,
        clientCapabilities: {
          fs: { readTextFile: false, writeTextFile: false },
        },
      });
      signal.throwIfAborted();
      this.log("info", `connectOnce: initialize OK, opening session`);

      const restore = await this.opts.sessionStore.get();
      signal.throwIfAborted();
      const restoreId = restore.sessionId;
      // A missing or unloadable native session starts fresh and replaces the ID.
      let sessionId: string | null = null;
      if (restoreId) {
        try {
          await conn.loadSession({
            cwd: this.opts.cwd,
            sessionId: restoreId,
            mcpServers: [],
          });
          signal.throwIfAborted();
          sessionId = restoreId;
        } catch {
          signal.throwIfAborted();
          sessionId = null;
        }
      }
      if (!sessionId) {
        const ns = await conn.newSession({
          cwd: this.opts.cwd,
          mcpServers: [],
        });
        signal.throwIfAborted();
        const newId = ns.sessionId;
        if (!newId) throw new Error("acp newSession returned no sessionId");
        sessionId = newId;
      }
      if (!sessionId) throw new Error("acp setup produced no sessionId");
      // Fences stale delayed writes from timed-out setups, including successful
      // restore-only setups that keep the same session ID.
      const stored = await this.opts.sessionStore.set(sessionId, restore);
      signal.throwIfAborted();
      if (stored === false) throw new Error("ACP session changed during setup; reconnect to the stored session");
      const finalId = sessionId!;
      this.sessionId = finalId;
      this.log("info", `connected, sessionId=${finalId.slice(0, 8)}`);
    } catch (e) {
      sock.destroy();
      throw e;
    }
  }
}

function clientImpl(onSessionUpdate: () => void): acp.Client {
  // Workers run autonomously; prefer ACP's one-time permission grant when offered.
  return {
    async requestPermission(params: acp.RequestPermissionRequest) {
      return {
        outcome: {
          outcome: "selected" as const,
          optionId:
            params.options.find((o: acp.PermissionOption) => o.kind === "allow_once")?.optionId ??
            params.options[0]?.optionId ??
            "",
        },
      };
    },
    async sessionUpdate(_params: unknown) {
      onSessionUpdate();
    },
  };
}

import { defaultRenderBatch } from "./uem_render.ts";

function withAbort<T>(p: Promise<T>, signal: AbortSignal): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason ?? new Error("ACP setup aborted"));
    if (signal.aborted) onAbort();
    else signal.addEventListener("abort", onAbort, { once: true });
    p.then(
      (v) => { signal.removeEventListener("abort", onAbort); resolve(v); },
      (e) => { signal.removeEventListener("abort", onAbort); reject(e); },
    );
  });
}
