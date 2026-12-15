/**
 * Serialize queued events into worker turns, adding fresh board context first.
 * Delivery is acknowledged after a completed turn; failed prompts enter retry,
 * unless the agent had already started on them: those turns are resumed instead.
 * A notice the harness sends as a prompt is a turn of its own: its text alone.
 * A session's first turn is its kickoff: events that arrived before it wait for it.
 */
import { isPromptEvent, type EventRow, type EventStore, type UEMLike } from "./state.ts";
import type { BoardClient } from "./board_client.ts";
import { randomUUID } from "node:crypto";
import { join } from "node:path";
import { DeliveryReceipts } from "./delivery_receipts.ts";
import { errorMessage, sleep } from "./runtime.ts";
import { groupMessagePayloads } from "./group_messages.ts";

export interface ACPChannel {
  prompt(uem: unknown[], deliveryId?: string): Promise<{ stopReason: string }>;
  promptText(text: string): Promise<{ stopReason: string }>;
  setPromptPrefix(prefix: string | null): void;
  preparePrompt?(): Promise<void>;
  needsInitialPrompt?(): boolean;
  restartRequest?(): Promise<{ id: string; reason: string } | null>;
  acknowledgeRestart?(): Promise<void>;
  needsResume?(): boolean;
  resumeInterrupted?(): Promise<{ stopReason: string }>;
}

const RESUME_RETRY_MS = 5_000;
// A failing tick (the database, or a rotation the identity service refuses) is tried again after this long,
// doubling up to the cap, rather than every second.
const TICK_RETRY_MS = 1_000;
const TICK_RETRY_MAX_MS = 60_000;

export interface DispatcherLogEntry {
  level: "info" | "warn" | "error";
  msg: string;
  batch?: string;
  err?: unknown;
}

export interface DispatcherOptions {
  agent: string;
  username?: string;
  onWorkerRestart?: (request: { id: string; reason: string }) => Promise<void>;
  groupMessageDirectory: string;
  receipts?: DeliveryReceipts;
  state: EventStore;
  channel: ACPChannel;
  onLog?: (entry: DispatcherLogEntry) => void;
  board: BoardClient;
  /**
   * Set while the worker's session has not had a prompt: the direct message that starts it
   * is delivered first and alone, and everything else waits for it, for at most waitMs.
   */
  kickoff?: { isKickoff: (payload: UEMLike) => boolean; waitMs: number };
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
  // Monotonic time until which events wait for the kickoff; null once the session has started.
  private kickoffDeadline: number | null;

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
    if (this.kickoffDeadline !== null) {
      const dispatched = await this.kickoffTurn();
      if (dispatched !== null) return { dispatched };
    }
    const batch = await this.opts.state.nextPendingBatch(this.opts.agent, 32);
    if (batch.length === 0) {
      // New events carry the recovery notice themselves; without any, resume alone.
      if (this.opts.channel.needsResume?.()) {
        await this.resumeInterrupted();
        return { dispatched: 1 };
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
    const kickoff = this.opts.kickoff!;
    const direct = await this.opts.state.pendingDirectMessages(this.opts.agent);
    const row = direct.find((r) => kickoff.isKickoff(r.payload));
    if (row && row.state !== "pending") {
      // The kickoff is waiting for its retry (the retry sweeper delivers it): it still comes first, whatever
      // the wait.
      return 0;
    }
    if (row) {
      this.log({ level: "info", msg: "tick: dispatching the kickoff as the session's first prompt" });
      return await this.dispatchBatch([row]) ? 1 : 0;
    }
    if (performance.now() < this.kickoffDeadline!) return 0;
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
      if (!await this.queueRestart()) await this.dispatchBatch(batch);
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

  private async resumeInterrupted(): Promise<void> {
    try {
      await this.opts.channel.resumeInterrupted!();
    } catch (e) {
      this.log({ level: "error", msg: "resuming an interrupted turn failed", err: e });
      await sleep(RESUME_RETRY_MS);
    }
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

  async runForever(): Promise<void> {
    let failures = 0;
    while (true) {
      let dispatched = 0;
      try {
        ({ dispatched } = await this.tick());
        failures = 0;
      } catch (e) {
        failures += 1;
        this.log({ level: "error", msg: `tick failed (${failures} in a row)`, err: e });
        await sleep(Math.min(TICK_RETRY_MAX_MS, TICK_RETRY_MS * 2 ** Math.min(failures - 1, 16)));
        continue;
      }
      if (dispatched > 0) continue;
      await this.waitForWakeOrTimeout(1_000);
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
    // A notice sent as a prompt never shares a turn: a retried batch that holds one is taken apart.
    const prompts = batch.filter((r) => isPromptEvent(r.payload));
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
    const batchId = randomUUID();
    const ids = batch.map((r) => r.id);
    const claimed = await this.opts.state.markBatchSending(ids, batchId);
    if (claimed === 0) return true;
    const board = this.opts.board;
    let delivered = false;
    try {
      // A connection lost since is made again, as before.
      await this.opts.channel.preparePrompt?.();
      if (prompts.length === 1) {
        // The harness's own prompt: its text alone and as written, without shared context.
        this.opts.channel.setPromptPrefix(null);
        await this.opts.channel.promptText(String(batch[0]!.payload.summary ?? ""));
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
        const payloads = await groupMessagePayloads(batch, this.opts.groupMessageDirectory,
          this.opts.username ?? this.opts.agent);
        await this.opts.channel.prompt(payloads, batchId);
      }
      delivered = true;
      this.kickoffDeadline = null;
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
      for (const r of batch) {
        try {
          await this.opts.state.markFailed(r.id, msg);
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

