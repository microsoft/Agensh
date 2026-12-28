/**
 * Serialize queued events into worker turns, adding fresh board context first.
 * Delivery is acknowledged after a completed turn; failed prompts enter retry,
 * unless the agent had already started on them: those turns are resumed instead.
 * A notice the harness sends as a prompt is a turn of its own: its text alone.
 * A session's first turn is its kickoff: events that arrived before it wait for it.
 * A message that interrupts (the user's to the whole team; a peer's direct one and a post that mentions the
 * worker, where the run has it so) ends the turn that is running and goes before everything else, in the order
 * of posting. None is lost: one counts as delivered when the harness has it in the conversation.
 */
import { carriesMessage, isMessage, isPromptEvent, isUserMessage, type EventRow, type EventStore, type UEMLike } from "./state.ts";
import type { BoardClient } from "./board_client.ts";
import { randomUUID } from "node:crypto";
import { join } from "node:path";
import { DeliveryReceipts } from "./delivery_receipts.ts";
import { errorMessage, sleep } from "./runtime.ts";
import { groupMessagePayloads, isGroupMessage, messageSender, messageText } from "./group_messages.ts";
import { channelLabel, type MattermostWsEvent } from "./listeners/mattermost/notification.ts";
import type { UEM } from "./uem.ts";
import { defaultRenderBatch } from "./uem_render.ts";

/** How a prompt is to go: `signal` ends its turn, `onBegun` is called once the agent has it. */
export interface PromptOptions {
  signal?: AbortSignal;
  onBegun?: () => void;
  /** End a turn that the harness began by itself, which the prompt would wait for. */
  cancelFirst?: boolean;
  /** Text a prompt of events ends with (messages that interrupt, after the kickoff). */
  after?: string;
}

/** How a prompt ended. `unseen`: it was cancelled before the agent showed anything of it. The harness keeps it, but it
 *  is not known to be in the conversation before the next prompt has begun. */
export interface PromptResult {
  stopReason: string;
  unseen?: boolean;
}

export interface ACPChannel {
  prompt(uem: unknown[], deliveryId?: string, options?: PromptOptions): Promise<PromptResult>;
  promptText(text: string, options?: PromptOptions): Promise<PromptResult>;
  promptMessages?(text: string, options?: PromptOptions): Promise<PromptResult>;
  /** How many times the session was opened or loaded. */
  connections?: number;
  /** Whether the agent is in a turn that its harness began by itself. */
  inOwnTurn?(): boolean;
  setPromptPrefix(prefix: string | null): void;
  preparePrompt?(): Promise<void>;
  needsInitialPrompt?(): boolean;
  restartRequest?(): Promise<{ id: string; reason: string; moreWork?: boolean } | null>;
  acknowledgeRestart?(): Promise<void>;
  needsResume?(): boolean;
  resumeInterrupted?(options?: PromptOptions): Promise<PromptResult>;
}

// An interrupted turn whose resumption fails is resumed again after this long, doubling up to the cap: a harness
// that fails every prompt (a usage limit, a login that has run out) is not prompted every few seconds for ever.
const RESUME_RETRY_MS = 5_000;
const RESUME_RETRY_MAX_MS = 300_000;
// A failing tick (the database, or a rotation the identity service refuses) is tried again after this long,
// doubling up to the cap, rather than every second.
const TICK_RETRY_MS = 1_000;
const TICK_RETRY_MAX_MS = 60_000;
// The chat announces posts a moment after it has dated them, not always in that order: a message that interrupts
// waits this long for one that was posted before it, a stream of them at most so much.
const SETTLE_MS = 250;
const SETTLE_MAX_MS = 5_000;

function describe(message: UEMLike): string {
  if (isUserMessage(message)) return "message from the user to the whole team";
  if (!isGroupMessage(message)) return `direct message from ${messageSender(message)}`;
  return `post in ${channelLabel(message.raw as MattermostWsEvent)} from ${messageSender(message)} that mentions you${message.reply ? ` ${message.reply}` : ""}`;
}

/** The prompt that brings messages that interrupt, each as it was written, and before a post that mentions the worker
 *  what was posted there earlier, as events. */
export function messagesText(messages: UEMLike[], interrupted: boolean): string {
  let said = "", first = interrupted;
  const earlier: UEMLike[] = [];
  const events = () => (earlier.length > 0 ? defaultRenderBatch(earlier.splice(0) as UEM[]) + "\n\n" : "");
  for (const message of messages) {
    if (!isMessage(message) || message.earlier === true) {
      earlier.push(message);
      continue;
    }
    said += events() + `[system] ${first ? "Your turn was interrupted for a" : "A"} ${describe(message)}:\n\n${messageText(message)}\n\n`;
    first = false;
  }
  return said + events() + "Take it into account and continue your work." + (interrupted
    ? " A command or tool call that was running may have been cut off: check what it did before you repeat it." : "");
}

export interface DispatcherLogEntry {
  level: "info" | "warn" | "error";
  msg: string;
  batch?: string;
  err?: unknown;
}

export interface DispatcherOptions {
  agent: string;
  username?: string;
  onWorkerRestart?: (request: { id: string; reason: string; moreWork?: boolean }) => Promise<void>;
  groupMessageDirectory: string;
  receipts?: DeliveryReceipts;
  state: EventStore;
  channel: ACPChannel;
  onLog?: (entry: DispatcherLogEntry) => void;
  board: BoardClient;
  /**
   * Set while the worker's session has not had a prompt: the direct message that starts it
   * is delivered first and alone, and everything else waits for it, for at most waitMs. It is
   * never given up: without it the session has no task.
   */
  kickoff?: { isKickoff: (payload: UEMLike) => boolean; waitMs: number };
  /** The account that posts kickoffs and the user's messages. */
  sender?: string;
  /** How long (in ms) messages that interrupt are to wait for older ones that may be missing. */
  settle?: () => number;
}

const DEFAULT_LOG = (entry: DispatcherLogEntry): void => {
  const tag = entry.batch ? `[${entry.batch.slice(0, 8)}]` : "";
  console.error(`[dispatcher] ${entry.level} ${tag} ${entry.msg}`, entry.err ?? "");
};

export class Dispatcher {
  private wakers: Array<() => void> = [];
  private readonly log: (entry: DispatcherLogEntry) => void;
  private inFlight: Promise<unknown> = Promise.resolve();
  private readonly receipts: DeliveryReceipts;
  // Monotonic time until which events wait for a kickoff that has not arrived; null once that wait is over.
  private kickoffDeadline: number | null;
  // Whether the session has had a prompt: until then its kickoff is kept, however often it fails.
  private started = false;
  private resumeFailures = 0;
  // Monotonic time before which an interrupted turn whose resumption failed is not resumed again. The wait
  // is not spent holding the session (inFlight): the retry sweep and a generation's end go on meanwhile.
  private resumeAfter = 0;
  // The prompt that is being delivered: its rows, what ends its turn, and whether it has gone out.
  private running: { ids: Set<number>; abort: AbortController; sent?: boolean } | null = null;
  // Whether a turn was ended for the messages that are to be delivered next.
  private interrupted = false;
  // Batches the harness keeps although it has shown nothing of them (PromptResult): in flight until the next prompt
  // has begun, and delivered again when the session is loaded anew before that.
  private carried: { batchId: string; connection: number | undefined }[] = [];
  // Monotonic times: when each waiting message was first seen here, and until when they are held.
  private readonly seen = new Map<number, number>();
  private heldUntil = 0;
  private interruptTimer: NodeJS.Timeout | undefined;

  constructor(private opts: DispatcherOptions) {
    this.log = opts.onLog ?? DEFAULT_LOG;
    this.receipts = opts.receipts ?? new DeliveryReceipts(join(opts.groupMessageDirectory, ".delivery-receipts"));
    this.kickoffDeadline = opts.kickoff && opts.kickoff.waitMs > 0 ? performance.now() + opts.kickoff.waitMs : null;
  }

  tick(): Promise<{ dispatched: number }> {
    return this.serialize(() => this.tickLocked());
  }

  private async tickLocked(): Promise<{ dispatched: number }> {
    if (await this.queueRestart()) return { dispatched: 0 };
    if (this.opts.kickoff && !this.started) {
      const dispatched = await this.kickoffTurn();
      if (dispatched !== null) return { dispatched };
    }
    const messages = await this.messages();
    // Nothing goes before them, also while they wait for an older one or to be tried again.
    if (messages.length > 0 && (this.hold(messages) || performance.now() < this.resumeAfter)) return { dispatched: 0 };
    if (messages.some((r) => isUserMessage(r.payload)) || (messages.length > 0 && this.turnEnded())) {
      this.log({ level: "info", msg: `tick: dispatching ${messages.length} message(s) that interrupt` });
      return { dispatched: await this.dispatchBatch(messages) ? messages.length : 0 };
    }
    let batch = await this.opts.state.nextPendingBatch(this.opts.agent, 32);
    // To a worker that is in no turn a peer's direct message comes as every event does, before the others.
    if (messages.length > 0) batch = batch.some((r) => isPromptEvent(r.payload)) ? messages : [...messages, ...batch];
    if (batch.length === 0) {
      // New events carry the recovery notice themselves; without any, resume alone.
      if (this.opts.channel.needsResume?.()) {
        if (performance.now() < this.resumeAfter) return { dispatched: 0 };
        return { dispatched: await this.resumeInterrupted() ? 1 : 0 };
      }
      return { dispatched: 0 };
    }

    // Retire DMs already appended to an MCP result by the mid-turn notice shim. Without knowing which,
    // the batch would show them again: it waits for the next tick instead.
    const shown = await this.opts.state.claimShown(this.opts.agent, batch.map((r) => r.id), Date.now());
    const pending = shown.size ? batch.filter((r) => !shown.has(r.id)) : batch;
    if (shown.size) {
      this.log({
        level: "info",
        msg: `tick: ${shown.size} row(s) already delivered mid-turn by the shim; retired`,
      });
    }
    if (pending.length === 0) return { dispatched: 0 };

    this.log({ level: "info", msg: `tick: dispatching batch of ${pending.length}` });
    return { dispatched: await this.dispatchBatch(pending) ? pending.length : 0 };
  }

  /**
   * Before its kickoff a worker has no task, so a peer's post that reaches the queue first
   * must not become its first prompt. Returns null once ordinary dispatch may go on.
   */
  private async kickoffTurn(): Promise<number | null> {
    if (this.carried.length > 0) return null;       // it was cancelled, and the harness keeps it
    const kickoff = this.opts.kickoff!;
    const direct = await this.opts.state.pendingDirectMessages(this.opts.agent);
    const row = direct.find((r) => kickoff.isKickoff(r.payload));
    if (row && row.state !== "pending") {
      // The kickoff is waiting for its retry, which the retry sweeper delivers: it still comes first.
      return 0;
    }
    if (row) {
      if (this.hold(await this.messages())) return 0;                // they go with it
      this.log({ level: "info", msg: "tick: dispatching the kickoff as the session's first prompt" });
      return await this.dispatchBatch([row]) ? 1 : 0;
    }
    if (this.kickoffDeadline === null) return null;
    if (performance.now() < this.kickoffDeadline) return 0;
    this.kickoffDeadline = null;
    this.log({
      level: "warn",
      msg: `no kickoff arrived within ${Math.round(kickoff.waitMs / 1000)}s; delivering queued events without it`,
    });
    return null;
  }

  async dispatchSpecific(batch: EventRow[]): Promise<void> {
    if (batch.length === 0) return;
    await this.serialize(async () => {
      // Rows not attempted (the worker could not be reached) stay `retrying`, which the next sweep claims again.
      if (await this.queueRestart()) return;
      let rows = batch;
      const kickoff = this.opts.kickoff;
      if (kickoff && !this.started) {
        // As in a tick, the session's kickoff comes first and alone, and what else is tried again waits for it.
        const first = rows.find((r) => kickoff.isKickoff(r.payload));
        if (first) await this.dispatchBatch([first]);
        rows = rows.filter((r) => !kickoff.isKickoff(r.payload));
        if (rows.length === 0) return;
        if (!this.started) {
          const awaited = (await this.opts.state.pendingDirectMessages(this.opts.agent))
            .some((r) => kickoff.isKickoff(r.payload));
          if (awaited || (this.kickoffDeadline !== null && performance.now() < this.kickoffDeadline)) return;
        }
      }
      if ((await this.messages()).length > 0) return;
      await this.dispatchBatch(rows);
    });
  }

  private async queueRestart(): Promise<boolean> {
    const request = await this.opts.channel.restartRequest?.();
    if (!request) return false;
    await this.opts.onWorkerRestart?.(request);
    await this.opts.channel.acknowledgeRestart?.();
    this.log({ level: "warn", msg: `worker session ended: ${request.reason}; fresh wake queued` });
    return true;
  }

  /** The messages that interrupt and wait, in the order of posting. */
  private async messages(): Promise<EventRow[]> {
    const rows = this.opts.sender ? await this.opts.state.messages(this.opts.agent, this.opts.sender) : [];
    if (rows.length === 0) this.seen.clear();
    for (const { id } of rows) if (!this.seen.has(id)) this.seen.set(id, performance.now());
    return rows;
  }

  /** Whether messages are to wait a moment, since one that was posted before them may still be on its way. */
  private hold(messages: EventRow[]): boolean {
    if (messages.length === 0) return false;
    const now = performance.now(), seen = messages.map((row) => this.seen.get(row.id) ?? now);
    this.heldUntil = Math.max(Math.min(Math.max(...seen) + SETTLE_MS, Math.min(...seen) + SETTLE_MAX_MS),
      now + (this.opts.settle?.() ?? 0));
    return now < this.heldUntil;
  }

  /** Whether the next messages come to an agent whose turn is ended for them. */
  private turnEnded(): boolean {
    return this.interrupted || (this.opts.channel.inOwnTurn?.() ?? false);
  }

  /** A message that interrupts has come: what waits before a retry waits no longer. */
  async interrupt(): Promise<void> {
    this.resumeAfter = 0;
    this.wake();
    await this.endTurn();
  }

  /** End the turn that is running for the messages that wait, unless it began with them. */
  private async endTurn(): Promise<void> {
    const running = this.running;
    if (!running || running.abort.signal.aborted || this.interruptTimer) return;
    const waiting = (await this.messages()).filter((row) => !running.ids.has(row.id));
    if (waiting.length === 0) return;
    if (running.sent && this.hold(waiting)) {
      this.interruptTimer = setTimeout(() => {
        this.interruptTimer = undefined;
        this.endTurn().catch((err) => this.log({ level: "error", msg: "the running turn was not ended for a message", err }));
      }, this.heldUntil - performance.now());
      return;
    }
    this.log({ level: "info", msg: `${waiting.length} message(s) that interrupt; ending the turn that is running` });
    running.abort.abort(new Error("interrupted for a message"));
  }

  /** What the harness kept is in the conversation (the prompt after it has begun), or, with `lost`, is not any more. */
  private async settleCarried(lost = false): Promise<void> {
    for (const { batchId } of this.carried.splice(0)) {
      if (lost) await this.opts.state.returnToQueue(batchId);
      else await this.opts.state.markBatchSent(batchId);
    }
  }

  /** Whether the turn was resumed; when not, it is resumed again once `resumeAfter` has passed. */
  private async resumeInterrupted(): Promise<boolean> {
    const abort = new AbortController();
    this.running = { ids: new Set(), abort };
    try {
      if ((await this.messages()).length > 0) return true;
      const { stopReason } = await this.opts.channel.resumeInterrupted!({ signal: abort.signal });
      if (abort.signal.aborted && stopReason === "cancelled") this.interrupted = true;
      this.resumeFailures = 0;
      this.resumeAfter = 0;
      return true;
    } catch (e) {
      // Ended for a message, whose turn goes on with this one.
      if (abort.signal.aborted) {
        if ((e as { sent?: boolean } | null)?.sent !== false) this.interrupted = true;
        return true;
      }
      const wait = this.waitLonger();
      this.log({
        level: "error",
        msg: `resuming an interrupted turn failed (${this.resumeFailures} in a row); again in ${Math.round(wait / 1000)}s`,
        err: e,
      });
      return false;
    } finally {
      this.running = null;
    }
  }

  /** How long until a turn is resumed, or messages that interrupt are tried, again: a new event does not wait for it. */
  private waitLonger(): number {
    this.resumeFailures += 1;
    const wait = Math.min(RESUME_RETRY_MAX_MS, RESUME_RETRY_MS * 2 ** Math.min(this.resumeFailures - 1, 16));
    this.resumeAfter = performance.now() + wait;
    return wait;
  }

  private serialize<T>(fn: () => Promise<T>): Promise<T> {
    // Normal dispatch and the retry sweeper must never prompt the session at once.
    const run = this.inFlight.then(fn, fn);
    this.inFlight = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  wake(): void {
    const ws = this.wakers;
    this.wakers = [];
    for (const w of ws) w();
  }

  /**
   * `recovered` claims the events that were in flight when the last router stopped. They go before anything
   * newer, which would otherwise take the notice that is about them.
   */
  async runForever(recovered?: () => Promise<EventRow[]>): Promise<void> {
    let inFlight: EventRow[] = [];
    try {
      inFlight = await recovered?.() ?? [];
    } catch (e) {
      this.log({ level: "error", msg: "the events in flight at the restart were not delivered again at once", err: e });
    }
    let failures = 0;
    while (true) {
      let dispatched = 0;
      try {
        if (inFlight.length > 0 && ((this.opts.kickoff && !this.started) || (await this.messages()).length === 0)) {
          await this.dispatchSpecific(inFlight.splice(0));
        }
        ({ dispatched } = await this.tick());
        failures = 0;
      } catch (e) {
        failures += 1;
        this.log({ level: "error", msg: `tick failed (${failures} in a row)`, err: e });
        await sleep(Math.min(TICK_RETRY_MAX_MS, TICK_RETRY_MS * 2 ** Math.min(failures - 1, 16)));
        continue;
      }
      if (dispatched > 0) continue;
      const until = Math.max(this.resumeAfter, this.heldUntil) - performance.now();
      await this.waitForWakeOrTimeout(until > 0 ? Math.min(1_000, until) : 1_000);
    }
  }

  private waitForWakeOrTimeout(ms: number): Promise<void> {
    return new Promise<void>((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        const idx = this.wakers.indexOf(finish);
        if (idx >= 0) this.wakers.splice(idx, 1);
        resolve();
      };
      this.wakers.push(finish);
      void sleep(ms).then(finish).catch(finish);
    });
  }

  /** Deliver a batch; false when it was not attempted (the worker could not be reached: nothing was claimed). */
  private async dispatchBatch(batch: EventRow[]): Promise<boolean> {
    try {
      return await this.deliver(batch);
    } finally {
      this.running = null;
    }
  }

  private async deliver(batch: EventRow[]): Promise<boolean> {
    // A notice sent as a prompt never shares a turn: a retried batch that holds one is taken apart.
    const prompts = batch.filter((r) => isPromptEvent(r.payload) && !isMessage(r.payload));
    if (prompts.length > 0 && batch.length > 1) {
      const others = batch.filter((r) => !isPromptEvent(r.payload));
      let attempted = true;
      if (others.length > 0) attempted = await this.dispatchBatch(others) && attempted;
      for (const row of prompts) attempted = await this.dispatchBatch([row]) && attempted;
      return attempted;
    }
    // The worker is reached (and, for a new session, ONBOARD published before it reads its board) before the
    // rows are claimed: an unreachable worker does not use up their attempts.
    try {
      await this.opts.channel.preparePrompt?.();
    } catch (err) {
      this.log({ level: "warn", msg: `worker not reachable; ${batch.length} event(s) stay queued: ${errorMessage(err)}` });
      return false;
    }
    // A prompt that failed closes its connection: what the harness kept before it may be gone as well.
    if (this.carried.some(({ connection }) => connection !== this.opts.channel.connections)) {
      await this.settleCarried(true);
      return true;
    }
    const kickoff = !this.started && this.opts.kickoff ? batch.find((r) => this.opts.kickoff!.isKickoff(r.payload)) : undefined;
    // The messages that go with a kickoff wait, as those that go alone do, for one that was posted before them.
    while (kickoff && this.hold(await this.messages())) {
      await sleep(Math.max(1, this.heldUntil - performance.now()));
    }
    const batchId = randomUUID();
    const abort = new AbortController();
    this.running = { ids: new Set(batch.map((r) => r.id)), abort };
    // From here on endTurn() ends this turn. A message that came before goes first, or, when this is the
    // session's kickoff, with it.
    const waiting = (await this.messages()).filter((r) => !this.running!.ids.has(r.id));
    if (waiting.length > 0) {
      if (!kickoff) return true;
      batch = [...batch, ...waiting];
      for (const row of waiting) this.running.ids.add(row.id);
    }
    const messages = batch.filter((r) => isMessage(r.payload));
    const ids = batch.map((r) => r.id);
    const claimed = await this.opts.state.markBatchSending(ids, batchId);
    if (claimed === 0) return true;
    const board = this.opts.board;
    const options: PromptOptions = {
      signal: abort.signal, cancelFirst: messages.length > 0 && !kickoff, onBegun: () => { void this.markBegun(batchId); },
    };
    let delivered = false;
    let result: PromptResult;
    try {
      // A connection lost since is made again, as before.
      await this.opts.channel.preparePrompt?.();
      if (prompts.length === 1) {
        // The harness's own prompt: its text alone and as written, without shared context.
        this.opts.channel.setPromptPrefix(null);
        this.running.sent = true;
        result = await this.opts.channel.promptText(String(batch[0]!.payload.summary ?? ""), options);
      } else if (messages.length === batch.length && (this.turnEnded() || messages.some((r) => isUserMessage(r.payload)))) {
        this.opts.channel.setPromptPrefix(null);
        this.interrupted = this.turnEnded();
        this.running.sent = true;
        result = await this.opts.channel.promptMessages!(messagesText(await this.payloads(messages), this.interrupted), options);
      } else {
        if (board.enabled) {
          try {
            const prefix = await board.renderForPrompt(this.opts.channel.needsInitialPrompt?.() ?? false);
            this.opts.channel.setPromptPrefix(prefix || null);
          } catch (e) {
            this.log({ level: "warn", msg: "board render failed; dispatching without shared context", err: e });
            this.opts.channel.setPromptPrefix(null);
          }
        }
        const payloads = await this.payloads(kickoff ? [kickoff] : batch);
        const later = kickoff ? messages.filter((r) => !carriesMessage(kickoff.payload, r.payload)) : [];
        if (later.length > 0) options.after = messagesText(await this.payloads(later), false);
        this.running.sent = true;
        result = await this.opts.channel.prompt(payloads, batchId, options);
      }
      if (result.unseen) {
        this.carried.push({ batchId, connection: this.opts.channel.connections });
        this.interrupted = true;
        return true;
      }
      delivered = true;
      this.interrupted = abort.signal.aborted && result.stopReason === "cancelled";
      await this.settleCarried();
      this.kickoffDeadline = null;
      this.started = true;
      this.resumeFailures = 0;
      this.resumeAfter = 0;
      const completedAt = Date.now();
      await this.recordReceipt(batchId, ids, completedAt);
      await this.opts.state.markBatchSent(batchId, completedAt);
      await this.forgetReceipt(batchId);
      await this.queueRestart();
    } catch (err) {
      const msg = errorMessage(err);
      if (delivered) {
        // A bookkeeping failure after success must not put the turn back in retry.
        try {
          await this.opts.state.markBatchSent(batchId, Date.now());
          await this.forgetReceipt(batchId);
        } catch (e2) {
          this.log({ level: "error", msg: `markBatchSent failed after delivery`, batch: batchId, err: e2 });
        }
        this.log({
          level: "error",
          msg: `post-delivery step failed (${batch.length} events): ${msg}`,
          batch: batchId,
          err,
        });
        return true;
      }
      if ((err as { deliveredToAgent?: boolean } | null)?.deliveredToAgent) {
        this.kickoffDeadline = null;
        this.started = true;
        this.interrupted = false;
        await this.settleCarried();
        // Replaying would hand the agent work it already acted on (a stale kickoff);
        // the next tick resumes the turn instead.
        try {
          const completedAt = Date.now();
          await this.recordReceipt(batchId, ids, completedAt);
          await this.opts.state.markBatchSent(batchId, completedAt);
          await this.forgetReceipt(batchId);
        } catch (e2) {
          this.log({ level: "error", msg: `markBatchSent failed after interruption`, batch: batchId, err: e2 });
        }
        this.log({
          level: "warn",
          msg: `prompt interrupted after delivery (${batch.length} events); resuming, not replaying: ${msg}`,
          batch: batchId,
        });
        return true;
      }
      if (abort.signal.aborted && (err as { sent?: boolean } | null)?.sent !== false) this.interrupted = true;
      if ((err as { withdrawn?: boolean } | null)?.withdrawn) {
        // Ended for a message before the agent had begun on it: it comes again, a message among it in its order.
        await this.opts.state.returnToQueue(batchId);
        return true;
      }
      if (messages.length > 0) {
        await this.opts.state.returnToQueue(batchId, msg);
        if (!kickoff) this.waitLonger();
      }
      for (const r of batch) {
        if (isMessage(r.payload)) continue;
        try {
          // The kickoff of a session that has had no prompt is tried for as long as it takes.
          const keep = !this.started && !!this.opts.kickoff?.isKickoff(r.payload);
          await this.opts.state.markFailed(r.id, msg, keep);
        } catch (e2) {
          this.log({
            level: "error",
            msg: `markFailed failed for id=${r.id}`,
            err: e2,
          });
        }
      }
      this.log({
        level: "error",
        msg: `acp prompt failed (${batch.length} events): ${msg}`,
        batch: batchId,
        err,
      });
    }
    return true;
  }

  private payloads(batch: EventRow[]): Promise<UEMLike[]> {
    return groupMessagePayloads(batch, this.opts.groupMessageDirectory, this.opts.username ?? this.opts.agent);
  }

  private async markBegun(batchId: string): Promise<void> {
    this.started = true;
    this.kickoffDeadline = null;
    try {
      await this.opts.state.markBegun(batchId);
      await this.settleCarried();
    } catch (err) {
      this.log({ level: "error", msg: "the prompt has reached the agent, but was not marked so", batch: batchId, err });
    }
  }

  private async recordReceipt(batchId: string, ids: number[], completedAt: number): Promise<void> {
    try {
      await this.receipts.record(batchId, ids, completedAt);
    } catch (err) {
      this.log({ level: "error", msg: "completion receipt write failed; continuing acknowledgement", batch: batchId, err });
    }
  }

  private async forgetReceipt(batchId: string): Promise<void> {
    try {
      await this.receipts.forget(batchId);
    } catch (err) {
      this.log({ level: "warn", msg: "acknowledged turn retained a stale completion receipt", batch: batchId, err });
    }
  }
}

