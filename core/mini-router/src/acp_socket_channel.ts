/**
 * Deliver prompts to the selected harness over the agent container's ACP Unix socket.
 * Each team worker generation opens a fresh conversation after archival. Within a
 * generation, a reconnect (a connection failure or a router restart) reloads it.
 */
import * as acp from "@agentclientprotocol/sdk";
import { createConnection, type Socket } from "node:net";
import { readFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import type { UEM } from "./uem.ts";
import { errorMessage, sleep } from "./runtime.ts";

const RECONNECT_BACKOFF_MS: readonly number[] = [1_000, 2_000, 5_000, 10_000, 30_000, 60_000];

const MISSING_SESSION_RE = new RegExp(
  [
    "\\b(?:unknown|invalid|missing|deleted|expired)\\s+(?:acp\\s+)?(?:session|thread)\\b",
    "\\b(?:session|thread)(?:\\s+id|\\s+file|\\s+state)?\\s+(?:not\\s+found|is\\s+missing|does\\s+not\\s+exist|no\\s+longer\\s+exists|unavailable|was\\s+deleted)\\b",
    "\\bno\\s+(?:such|matching|saved)\\s+(?:session|thread)\\b",
    "\\b(?:claude\\s+code|pi|codex|copilot)\\s+session\\s+is\\s+missing\\b",
    "\\bsession_not_found\\b",
    "\\bthread_not_found\\b",
    "\\brollout\\b.*\\bnot\\s+found\\b",
    "\\bno\\s+rollout\\s+found\\b",
    "\\bdid\\s+not\\s+restore\\s+the\\s+requested\\s+(?:session|thread)\\b",
  ].join("|"),
  "i",
);

export function isMissingSessionError(err: unknown): boolean {
  const parts: string[] = [];
  const visited = new Set<unknown>();
  const collect = (value: unknown) => {
    if (value == null || visited.has(value)) return;
    if (typeof value === "string") {
      parts.push(value);
      return;
    }
    if (typeof value !== "object") return;
    visited.add(value);
    const record = value as Record<string, unknown>;
    if (typeof record.message === "string") parts.push(record.message);
    if (record.data !== undefined) {
      if (typeof record.data === "string") parts.push(record.data);
      else {
        try { parts.push(JSON.stringify(record.data)); } catch { /* ignore */ }
      }
    }
    if (record.error !== undefined) collect(record.error);
    if (record.cause !== undefined) collect(record.cause);
  };
  collect(err);
  if (parts.length === 0) parts.push(errorMessage(err));
  const text = parts.join(" ");
  return MISSING_SESSION_RE.test(text);
}

/**
 * A prompt that failed after the agent had started on it. Its events must not be
 * replayed (a second kickoff, a repeated request); the channel resumes the turn instead.
 */
export class PromptInterruptedError extends Error {
  readonly deliveredToAgent = true;

  constructor(cause: unknown) {
    super(`prompt interrupted after delivery: ${errorMessage(cause)}`, { cause });
  }
}

export interface ACPSocketChannelOptions {
  socketPath: string;
  cwd: string;
  /** The native session of each worker generation, so a reconnect continues its conversation. */
  sessionStore?: {
    get(turnId: string): Promise<SessionSnapshot>;
    /** Compare-and-set against the snapshot returned by get; false means another setup won. */
    set(turnId: string, sessionId: string, previous: SessionSnapshot): Promise<boolean | void>;
  };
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
  private turnId: string | null = null;
  private freshContextPending = false;
  private startupProbe = true;
  private promptUpdates = 0;
  private connecting: Promise<void> | null = null;
  private connectAbort: AbortController | null = null;
  private setupAbort: AbortController | null = null;
  private readonly setupMs: number;
  private pendingNotice: string | null = null;
  private resumePending = false;
  private promptPrefix: string | null = null;
  private readonly log: (lvl: "info" | "warn" | "error", msg: string, err?: unknown) => void;

  constructor(private readonly opts: ACPSocketChannelOptions) {
    this.setupMs = Number(process.env.ACP_INIT_TIMEOUT_MS ?? 60_000);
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
    let text = renderDelivery(events, deliveryId);

    if (this.pendingNotice) {
      text = this.pendingNotice + "\n\n---\n\n" + text;
      this.pendingNotice = null;
      this.resumePending = false;
    }

    if (this.promptPrefix) {
      // Shared context belongs to this prompt and must not leak into the next turn.
      text = this.promptPrefix + "\n---\n\n" + text;
      this.promptPrefix = null;
    }

    try {
      const result = await this.sendText(text);
      this.freshContextPending = false;
      return result;
    } catch (err) {
      // The board advanced this worker's cursor when it rendered the context of a prompt that never reached
      // the agent: the retry asks for the whole board again, so no note is lost.
      if (!(err instanceof PromptInterruptedError)) this.freshContextPending = true;
      throw err;
    }
  }

  setPromptPrefix(prefix: string | null): void {
    this.promptPrefix = prefix;
  }

  /** A notice the next prompt begins with (after a router restart, say). */
  addNotice(text: string): void {
    this.pendingNotice = this.pendingNotice ? `${this.pendingNotice}\n\n${text}` : text;
  }

  async preparePrompt(): Promise<void> {
    if (!this.connection || !this.sessionId) await this.connectWithBackoff();
  }

  needsInitialPrompt(): boolean {
    return !this.sessionId || this.freshContextPending;
  }

  async promptText(text: string): Promise<{ stopReason: string }> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    return this.sendText(text);
  }

  /** An interrupted turn is waiting to be resumed, rather than replayed. */
  needsResume(): boolean {
    return this.resumePending;
  }

  /** Continue an interrupted turn with only the recovery notice. */
  async resumeInterrupted(): Promise<{ stopReason: string }> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    const notice = this.pendingNotice ?? "";
    this.pendingNotice = null;
    this.resumePending = false;
    try {
      return await this.sendText(notice + "\n\n---\n\nContinue where you left off.");
    } catch (err) {
      if (!this.resumePending) {
        this.pendingNotice = notice;
        this.resumePending = true;
      }
      throw err;
    }
  }

  private async sendText(text: string): Promise<{ stopReason: string }> {
    try {
      this.promptUpdates = 0;
      // A turn lasts as long as the agent works. Ending one that has gone silent is a harness skill's
      // job (the silence watchdog, skills/library/silence_watchdog.py), done through the bridge.
      const res = await this.connection!.prompt({
        sessionId: this.sessionId!,
        prompt: [{ type: "text", text }],
      });
      return { stopReason: res.stopReason };
    } catch (err) {
      this.log("warn", `prompt failed; closing connection`, err);
      this.disconnect();
      if (this.promptUpdates > 0) {
        // The agent was already working on this prompt when the connection failed.
        this.pendingNotice ??=
          `[system] Previous ACP connection failed. Session was reloaded from disk; ` +
          `workspace files at ${this.opts.cwd} are unchanged.`;
        this.resumePending = true;
        throw new PromptInterruptedError(err);
      }
      throw err;
    }
  }

  async close(): Promise<void> {
    this.connectAbort?.abort();
    this.setupAbort?.abort();
    this.disconnect();
    this.pendingNotice = null;
    this.promptPrefix = null;
  }

  private disconnect(): void {
    if (this.socket) {
      try { this.socket.destroy(); } catch {   }
    }
    this.socket = null;
    this.connection = null;
    this.sessionId = null;
  }

  /** The current generation's end (retirement, shutdown), if the bridge recorded one. */
  async restartRequest(): Promise<{ id: string; reason: string } | null> {
    const directory = dirname(this.opts.socketPath);
    if (!this.turnId) {
      if (!this.startupProbe) return null;
      // A router restart is not a lifecycle end: it continues the open generation.
      try {
        const current = JSON.parse(await readFile(join(directory, "current-turn.json"), "utf8"));
        this.startupProbe = false;
        this.turnId = current.turn_id;
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
        this.startupProbe = false;
        return null;
      }
    }
    const turnId = this.turnId;
    if (!turnId) return null;
    try {
      const ended = JSON.parse(await readFile(join(directory, turnId + ".end.json"), "utf8"));
      if (ended.turn_id !== turnId) return null;
      return { id: turnId, reason: ended.reason };
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw error;
    }
  }

  async acknowledgeRestart(): Promise<void> {
    await this.close();
    this.turnId = null;
    // An interrupted turn of the ended generation is not the successor's to continue.
    this.resumePending = false;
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
          // Sizes only: the agent's output is the trajectory's, not the router's log's.
          if (process.env.ACP_LOG_CHUNKS === "1") this.log("info", `RX ${chunk.length}B`);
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
        this.promptUpdates++;
      }),
      stream,
    );
    this.connection = conn;
    this.log("info", `connectOnce: ACP connection wired, sending initialize`);

    try {
      const init = await conn.initialize({
        protocolVersion: acp.PROTOCOL_VERSION,
        clientCapabilities: {
          fs: { readTextFile: false, writeTextFile: false },
        },
      });
      signal.throwIfAborted();
      this.log("info", `connectOnce: initialize OK, opening session`);

      // The bridge records the generation before it answers initialize.
      const turn = JSON.parse(await readFile(join(dirname(this.opts.socketPath), "current-turn.json"), "utf8"));
      signal.throwIfAborted();
      const store = this.opts.sessionStore;
      const restore = store ? await store.get(turn.turn_id) : { sessionId: null, updatedAt: null };
      signal.throwIfAborted();
      const saved = restore.sessionId;
      let finalId: string | null = null;
      if (saved && init.agentCapabilities?.loadSession) {
        try {
          await conn.loadSession({ sessionId: saved, cwd: this.opts.cwd, mcpServers: [] });
          signal.throwIfAborted();
          finalId = saved;
          this.log("info", `connectOnce: reloaded session ${saved.slice(0, 8)} of ${turn.turn_id}`);
        } catch (e) {
          signal.throwIfAborted();
          if (!isMissingSessionError(e)) {
            this.log("warn", `connectOnce: transient loadSession failure for ${saved.slice(0, 8)}; preserving session id and retrying`, e);
            throw e;
          }
          this.log("warn", `connectOnce: saved session ${saved.slice(0, 8)} is missing; opening a new one`, e);
        }
      }
      if (!finalId) {
        const ns = await conn.newSession({ cwd: this.opts.cwd, mcpServers: [] });
        signal.throwIfAborted();
        finalId = ns.sessionId;
        if (!finalId) throw new Error("acp newSession returned no sessionId");
        if (saved || this.resumePending) {
          // The generation continues, but its conversation could not be reloaded.
          this.pendingNotice =
            `[system] Previous ACP connection failed, and the conversation could not be reloaded: ` +
            `this is a new session. Workspace files at ${this.opts.cwd} are unchanged. Re-read the ` +
            `task (Gitea issue #1) and your claims on the shared board before you continue.`;
        }
        this.freshContextPending = true;
      }
      if (store) {
        // Fences stale delayed writes from timed-out setups, including successful
        // restore-only setups that keep the same session ID.
        const stored = await store.set(turn.turn_id, finalId, restore);
        signal.throwIfAborted();
        if (stored === false) throw new Error("ACP session changed during setup; reconnect to the stored session");
      }
      this.sessionId = finalId;
      this.turnId = turn.turn_id;
      this.startupProbe = false;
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

import { renderDelivery } from "./uem_render.ts";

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
