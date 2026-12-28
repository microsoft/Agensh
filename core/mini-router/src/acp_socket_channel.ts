/**
 * Deliver prompts to the worker's harness over its bridge's ACP Unix socket.
 * Each team worker generation opens a fresh conversation after archival. Within a
 * generation, a reconnect (a connection failure or a router restart) reloads it.
 */
import * as acp from "@agentclientprotocol/sdk";
import { createConnection, type Socket } from "node:net";
import { readFile } from "node:fs/promises";
import { dirname, join } from "node:path";
import type { PromptOptions, PromptResult } from "./dispatcher.ts";
import type { UEM } from "./uem.ts";
import { errorMessage, sleep } from "./runtime.ts";

const RECONNECT_BACKOFF_MS: readonly number[] = [1_000, 2_000, 5_000, 10_000, 30_000, 60_000];
/** What our adapters say of the agents at work in a session (core/agent/acp_events.py): a turn the harness began
 *  by itself is the one with the ID `turn`. */
const AGENTS_NOTIFICATION = "_agensh/agents";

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
    // Copilot: a session it does not know, or whose record was cut short as the session began.
    "\\bsession\\s+[0-9a-z-]{8,}\\s+(?:not\\s+found|has\\s+no\\s+saved\\s+events)\\b",
    "\\bsession\\s+file\\s+is\\s+corrupted\\b",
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

/** The worker's generation ended while its router was connecting to it. */
class GenerationEndedError extends Error {
  constructor() { super("the worker's session has ended"); }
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

/** A prompt whose turn was to end before the agent showed anything of it: its events are delivered again, twice
 *  rather than never. `sent` says whether it had gone out. */
export class PromptWithdrawnError extends Error {
  readonly withdrawn = true;

  constructor(readonly sent: boolean) {
    super("the turn was to end before the agent had begun on it");
  }
}

export interface ACPSocketChannelOptions {
  socketPath: string;
  cwd: string;
  /** Where the task is recorded as the kickoff gave it, for a session that has to read it again. */
  taskFile?: string;
  /** The number of the task's issue, in a run that has the task as one. */
  taskIssue?: string;
  /** The native session of each worker generation, so a reconnect continues its conversation. */
  sessionStore?: {
    get(turnId: string): Promise<SessionSnapshot>;
    /** Compare-and-set against the snapshot returned by get; false means another setup won. */
    set(turnId: string, sessionId: string, previous: SessionSnapshot): Promise<boolean | void>;
  };
  signal?: AbortSignal;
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
  private sessionLost = false;
  private promptUpdates = 0;
  private onUpdate: () => void = () => {};
  private ownTurn = false;
  private onOwnTurnEnd: () => void = () => {};
  /** How many times the session was opened or loaded: what a harness only had in memory is gone with each. */
  connections = 0;
  private connecting: Promise<void> | null = null;
  private connectAbort: AbortController | null = null;
  private setupAbort: AbortController | null = null;
  private readonly setupMs: number;
  // How long a cancelled turn may take to end before its connection is closed (the bridge's own limit).
  private readonly graceMs = Number(process.env.ACP_INTERRUPT_GRACE_SECONDS ?? 60) * 1_000;
  private pendingNotice: string | null = null;
  // Said with the next events, not with a message from the user: it is about those events.
  private eventNotice: string | null = null;
  private resumePending = false;
  private promptPrefix: string | null = null;
  private readonly log: (lvl: "info" | "warn" | "error", msg: string, err?: unknown) => void;

  constructor(private readonly opts: ACPSocketChannelOptions) {
    this.setupMs = Number(process.env.ACP_INIT_TIMEOUT_MS ?? 60_000);
    if (!Number.isFinite(this.setupMs) || this.setupMs <= 0) {
      throw new Error("ACP_INIT_TIMEOUT_MS must be positive finite milliseconds");
    }
    if (!Number.isFinite(this.graceMs) || this.graceMs < 0) {
      throw new Error("ACP_INTERRUPT_GRACE_SECONDS must be a nonnegative number of seconds");
    }
    this.log = opts.onLog ?? ((lvl, m, e) => {
      console.error(`[acp-socket] ${lvl} ${m}`, e ?? "");
    });
  }

  async prompt(uem: unknown[], deliveryId?: string, options: PromptOptions = {}): Promise<PromptResult> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    const events = uem as UEM[];
    let text = renderDelivery(events, deliveryId);
    if (options.after) text += "\n\n---\n\n" + options.after;

    const eventNotice = this.eventNotice;
    if (eventNotice) text = eventNotice + "\n\n---\n\n" + text;
    this.eventNotice = null;
    const { notice, restore } = this.takeNotice();
    if (notice) text = notice + "\n\n---\n\n" + text;

    if (this.promptPrefix) {
      // Shared context belongs to this prompt and must not leak into the next turn.
      text = this.promptPrefix + "\n---\n\n" + text;
      this.promptPrefix = null;
    }

    try {
      const result = await this.sendText(text, options);
      this.freshContextPending = false;
      return result;
    } catch (err) {
      if (!(err instanceof PromptInterruptedError)) {
        // The board advanced this worker's cursor when it rendered the context of a prompt that never reached
        // the agent: the retry asks for the whole board again, so no note is lost.
        this.freshContextPending = true;
        // Nor did the notices it began with reach the agent: the next prompt carries them.
        this.eventNotice = eventNotice;
        restore();
      }
      throw err;
    }
  }

  /** The notice for the next prompt, which also resumes an interrupted turn; `restore` when it did not arrive. */
  private takeNotice(): { notice: string | null; restore: () => void } {
    const notice = this.pendingNotice, resume = this.resumePending;
    this.pendingNotice = null;
    this.resumePending = false;
    return { notice, restore: () => {
      if (notice) this.pendingNotice ??= notice;
      if (resume) this.resumePending = true;
    } };
  }

  setPromptPrefix(prefix: string | null): void {
    this.promptPrefix = prefix;
  }

  /** A notice the next events begin with (after a router restart). */
  addNotice(text: string): void {
    this.eventNotice = text;
  }

  /** The turn the agent was in when the last router stopped is to be resumed. */
  addInterruptedTurn(): void {
    this.pendingNotice ??= this.reloadedNotice();
    this.resumePending = true;
  }

  private reloadedNotice(): string {
    return `[system] Previous ACP connection failed. Session was reloaded from disk; ` +
      `workspace files at ${this.opts.cwd} are unchanged.`;
  }

  /** Whether the agent is in a turn that its harness began by itself. */
  inOwnTurn(): boolean {
    return this.ownTurn;
  }

  async preparePrompt(): Promise<void> {
    if (!this.connection || !this.sessionId) await this.connectWithBackoff();
  }

  needsInitialPrompt(): boolean {
    return !this.sessionId || this.freshContextPending;
  }

  async promptText(text: string, options: PromptOptions = {}): Promise<PromptResult> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    return this.sendText(text, options);
  }

  /** Messages that interrupt: their turn goes on with one that was to be resumed. */
  async promptMessages(text: string, options: PromptOptions = {}): Promise<PromptResult> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    const { notice, restore } = this.takeNotice();
    try {
      return await this.sendText(notice ? text + "\n\n---\n\n" + notice : text, options);
    } catch (err) {
      if (!(err instanceof PromptInterruptedError)) {
        // The board's context of a prompt before it may be gone with the connection as well.
        this.freshContextPending = true;
        restore();
      }
      throw err;
    }
  }

  /** An interrupted turn is waiting to be resumed, rather than replayed. */
  needsResume(): boolean {
    return this.resumePending;
  }

  /** Continue an interrupted turn with only the recovery notice. */
  async resumeInterrupted(options: PromptOptions = {}): Promise<PromptResult> {
    if (!this.connection || !this.sessionId) {
      await this.connectWithBackoff();
    }
    const { notice, restore } = this.takeNotice();
    try {
      return await this.sendText((notice ?? "") + "\n\n---\n\nContinue where you left off.", options);
    } catch (err) {
      restore();
      throw err;
    }
  }

  /** One prompt and its turn. */
  private async sendText(text: string, { signal, onBegun, cancelFirst }: PromptOptions): Promise<PromptResult> {
    if (signal?.aborted) throw new PromptWithdrawnError(false);
    const connection = this.connection!, sessionId = this.sessionId!;
    // Our adapters keep what the agent has in the background, since a prompt follows at once.
    const cancel = () => {
      connection.cancel({ sessionId, _meta: { agensh: { promptFollows: true } } })
        .catch((err) => this.log("warn", "session/cancel failed", err));
    };
    let grace: NodeJS.Timeout | undefined;
    const endTurn = () => {
      cancel();
      clearTimeout(grace);
      grace = setTimeout(() => {
        this.log("warn", `the cancelled turn did not end within ${this.graceMs}ms; closing connection`);
        this.disconnect();
      }, this.graceMs);
    };
    this.onUpdate = () => {
      this.onUpdate = () => {};
      onBegun?.();
    };
    // The prompt itself may take its time: a slow model shows nothing for minutes.
    this.onOwnTurnEnd = () => { if (!signal?.aborted) clearTimeout(grace); };
    try {
      this.promptUpdates = 0;
      if (cancelFirst) this.ownTurn ? endTurn() : cancel();
      signal?.addEventListener("abort", endTurn, { once: true });
      // A turn lasts as long as the agent works. Ending one that has gone silent is a harness skill's
      // job (the silence watchdog, skills/library/silence_watchdog.py), done through the bridge.
      const res = await connection.prompt({
        sessionId,
        prompt: [{ type: "text", text }],
      });
      if (signal?.aborted && res.stopReason === "cancelled") {
        // Our adapters say whether the harness keeps a prompt that was cancelled so early.
        const kept = (res._meta?.agensh as { kept?: unknown } | undefined)?.kept;
        if (kept === false || (kept !== true && this.promptUpdates === 0)) throw new PromptWithdrawnError(true);
        if (this.promptUpdates === 0) return { stopReason: res.stopReason, unseen: true };
      }
      return { stopReason: res.stopReason };
    } catch (err) {
      if (err instanceof PromptWithdrawnError) throw err;
      this.log("warn", `prompt failed; closing connection`, err);
      this.disconnect();
      // Claude Code says only with the first prompt that the session it was to load is not there: the next
      // connection opens a new one, instead of loading the same one again and again.
      if (isMissingSessionError(err)) this.sessionLost = true;
      if (this.promptUpdates > 0) {
        // The turn was to end: the prompt it ended for goes on from it.
        if (signal?.aborted) return { stopReason: "cancelled" };
        // The agent was already working on this prompt when the connection failed.
        this.addInterruptedTurn();
        throw new PromptInterruptedError(err);
      }
      throw err;
    } finally {
      clearTimeout(grace);
      signal?.removeEventListener("abort", endTurn);
      this.onUpdate = this.onOwnTurnEnd = () => {};
    }
  }

  async close(): Promise<void> {
    this.connectAbort?.abort();
    this.setupAbort?.abort();
    this.disconnect();
    this.pendingNotice = null;
    this.eventNotice = null;
    this.promptPrefix = null;
  }

  private disconnect(): void {
    if (this.socket) {
      try { this.socket.destroy(); } catch {   }
    }
    this.socket = null;
    this.connection = null;
    this.sessionId = null;
    this.ownTurn = false;
  }

  /**
   * The current generation's end (retirement, shutdown), if the bridge recorded one. `moreWork` is the
   * retiring worker's answer to whether anything is left to do: false closes its slot.
   */
  async restartRequest(): Promise<{ id: string; reason: string; moreWork?: boolean } | null> {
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
        // The bridge has opened no generation yet: asked again at the next look.
        return null;
      }
    }
    const turnId = this.turnId;
    if (!turnId) return null;
    try {
      const ended = JSON.parse(await readFile(join(directory, turnId + ".end.json"), "utf8"));
      if (ended.turn_id !== turnId) return null;
      return { id: turnId, reason: ended.reason, ...(typeof ended.more_work === "boolean" ? { moreWork: ended.more_work } : {}) };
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
      for (let i = 0; i < RECONNECT_BACKOFF_MS.length; i++) {
        controller.signal.throwIfAborted();
        try {
          await this.connectOnce(controller.signal);
          return;
        } catch (e) {
          lastErr = e;
          controller.signal.throwIfAborted();
          if (i + 1 < RECONNECT_BACKOFF_MS.length) {
            const wait = RECONNECT_BACKOFF_MS[i]!;
            this.log("warn", `connect attempt ${i + 1} failed; sleeping ${wait}ms`, e);
            await this.waitToReconnect(wait, controller.signal);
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

  /**
   * The wait before the next attempt. It is given up, and with it the connection, when the generation turns
   * out to have ended: its end is on record only a while after its connection is closed.
   */
  private async waitToReconnect(ms: number, signal: AbortSignal): Promise<void> {
    for (let left = ms; ; left -= 1_000) {
      if (this.turnId && await this.restartRequest().catch(() => null)) {
        throw new GenerationEndedError();
      }
      if (left <= 0) return;
      await sleep(Math.min(left, 1_000), signal);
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
      this.ownTurn = false;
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
        // What a turn of the harness's own shows is none of the prompt's that waits behind it.
        if (this.ownTurn) return;
        this.promptUpdates++;
        this.onUpdate();
      }, (ownTurn) => {
        this.ownTurn = ownTurn;
        if (!ownTurn) this.onOwnTurnEnd();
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
      if (saved && !this.sessionLost && init.agentCapabilities?.loadSession) {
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
          const task = this.opts.taskIssue ? `Gitea issue #${this.opts.taskIssue}`
            : this.opts.taskFile ? `the kickoff's, recorded in ${this.opts.taskFile}` : "your kickoff message";
          this.pendingNotice =
            `[system] Previous ACP connection failed, and the conversation could not be reloaded: ` +
            `this is a new session. Workspace files at ${this.opts.cwd} are unchanged. Re-read the ` +
            `task (${task}) and your claims on the shared board before you continue.`;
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
      this.connections += 1;
      this.turnId = turn.turn_id;
      this.sessionLost = false;
      this.startupProbe = false;
      this.log("info", `connected, sessionId=${finalId.slice(0, 8)}`);
    } catch (e) {
      sock.destroy();
      throw e;
    }
  }
}

function clientImpl(onSessionUpdate: () => void, onOwnTurn: (going: boolean) => void): acp.Client {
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
    async extNotification(method: string, params: Record<string, unknown>) {
      if (method !== AGENTS_NOTIFICATION || !Array.isArray(params.agents)) return;
      onOwnTurn(params.agents.some((agent) => (agent as { id?: unknown } | null)?.id === "turn"));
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
