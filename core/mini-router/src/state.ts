/**
 * Store per-worker events, source cursors and ACP session IDs in the task's SQLite database, which the
 * board service and every worker's router share (WAL mode; writers wait for one another).
 * Events move pending -> sending -> sent, with bounded retries after failures.
 */
import { DatabaseSync, type SQLInputValue } from "node:sqlite";
import { GROUP_CHAT_SQL, isGroupMessage, messagePlace, messageSender, messageText } from "./group_messages.ts";
import type { DeliveryReceipts } from "./delivery_receipts.ts";
import { errorMessage } from "./runtime.ts";

export interface UEMLike {
  event_id: string;
  source: string;
  target_agent: string;
  [k: string]: unknown;
}

export interface EventRow {
  id: number;
  payload: UEMLike;
  /** The row's state, where a query reads it. */
  state?: string;
}

export interface SessionSnapshot {
  sessionId: string | null;
  updatedAt: string | null;
}

export const RETRY_BACKOFF_MS: readonly number[] = [
  1_000,
  5_000,
  30_000,
  120_000,
];
export const MAX_ATTEMPTS = 5;
/** How long a statement waits for another process's write (the board's, another router's) to finish. */
const BUSY_TIMEOUT_MS = 30_000;

/** Backoff after the given attempt; any longer remaining wait is a wall-clock artifact. */
export function retryBackoffMs(attempts: number): number {
  const index = Math.min(Math.max(Math.floor(attempts), 1), RETRY_BACKOFF_MS.length) - 1;
  return RETRY_BACKOFF_MS[index]!;
}

// A notice the harness sends as the agent's next prompt (raw.prompt): delivered alone, before other events.
// SQLite reads a JSON true as 1.
export const PROMPT_SQL = "COALESCE(json_extract(payload, '$.raw.prompt'), 0) = 1";

export function isPromptEvent(payload: UEMLike): boolean {
  return payload.source === "system" && (payload.raw as { prompt?: unknown } | undefined)?.prompt === true;
}

/**
 * A message that interrupts (`interrupts`): the user's to the whole team, and, where the run has those interrupt too,
 * a peer's direct message and a post that mentions the worker (the listener's userMessage and peerMessage). They are
 * one sequence, by the time they were posted (`posted_at`), and go before everything else. None is given up. What
 * was posted in its channel before a mention and still waits goes with it, as one of them (`earlier`).
 */
const MESSAGE_SQL = "COALESCE(json_extract(payload, '$.interrupts'), 0) = 1";
export const USER_MESSAGE = "user_message";

export function isMessage(payload: UEMLike): boolean {
  return payload.interrupts === true;
}

export function isUserMessage(payload: UEMLike): boolean {
  return payload.source === "system" && payload.kind === USER_MESSAGE;
}

/** Whether a kickoff carries a message from the user already: its request then has the line it stands under. */
export function carriesMessage(kickoff: UEMLike, message: UEMLike): boolean {
  const heading = (message.raw as { heading?: unknown } | undefined)?.heading;
  return typeof heading === "string" && String(kickoff.summary ?? "").includes(heading);
}

export const MARK_BATCH_SENT_SQL = `UPDATE events
  SET state='sent', sent_at = ?
  WHERE batch_id = ? AND state = 'sending'`;

// An event bound to one account of the slot (raw.worker_account) is not for the account that follows it.
const ACCOUNT_SQL = `(? IS NULL OR json_extract(payload, '$.raw.worker_account') IS NULL
  OR json_extract(payload, '$.raw.worker_account') = ?)`;

interface RetryDeadline {
  /** The attempt this deadline was set for; a different attempt invalidates it. */
  attempts: number;
  /** Monotonic time from which the row may be retried. */
  deadline: number;
  /** Monotonic sort key among due rows: earliest original deadline first. */
  order: number;
  /** Write sequence number; a sweep prunes only entries older than its candidate read. */
  stamp: number;
}

type Row = Record<string, unknown>;

export class EventStore {
  private db: DatabaseSync;
  // Retry deadlines on this process's monotonic clock, keyed by event ID and valid only
  // for the attempt they were set for. Wall-clock next_retry_at stays persisted for
  // restarts, but only bounds the rebuilt delay.
  private retryDeadlines?: Map<number, RetryDeadline>;
  private retryStamp?: number;

  constructor(
    path: string,
    private readonly workerAccount?: string,
    private readonly onWarn?: (msg: string) => void,
  ) {
    this.db = new DatabaseSync(path);
    this.db.exec(`PRAGMA busy_timeout=${BUSY_TIMEOUT_MS}`);
    this.db.exec("PRAGMA journal_mode=WAL");
    this.db.exec("PRAGMA synchronous=NORMAL");
  }

  private all(sql: string, params: SQLInputValue[] = []): Row[] {
    return this.db.prepare(sql).all(...params) as Row[];
  }

  private run(sql: string, params: SQLInputValue[] = []): { changes: number; lastInsertRowid: number } {
    const result = this.db.prepare(sql).run(...params);
    return { changes: Number(result.changes), lastInsertRowid: Number(result.lastInsertRowid) };
  }

  /** Run `fn` as one write transaction: other writers wait for it rather than interleave. */
  private transaction<T>(fn: () => T): T {
    this.db.exec("BEGIN IMMEDIATE");
    try {
      const value = fn();
      this.db.exec("COMMIT");
      return value;
    } catch (error) {
      try { this.db.exec("ROLLBACK"); } catch { /* the failure above is the one to report */ }
      throw error;
    }
  }

  private deadlines(): Map<number, RetryDeadline> {
    return (this.retryDeadlines ??= new Map());
  }

  private nextRetryStamp(): number {
    return (this.retryStamp = (this.retryStamp ?? 0) + 1);
  }

  async ensureSchema(): Promise<void> {
    // The router's own tables, as core/board-service/schema.sql defines them. The board's, which the router
    // also reads, are created by the board service, which starts before any router.
    this.db.exec(`
      CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        dedup_key TEXT NOT NULL,
        source TEXT NOT NULL,
        agent TEXT NOT NULL,
        payload TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','sending','sent','failed','retrying')),
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        sent_at INTEGER,
        acked_at INTEGER,
        last_error TEXT,
        batch_id TEXT,
        next_retry_at INTEGER,
        UNIQUE (dedup_key, agent)
      );
      CREATE INDEX IF NOT EXISTS ix_agent_state_id ON events (agent, state, id);
      CREATE INDEX IF NOT EXISTS ix_state_retry ON events (state, next_retry_at);
      CREATE INDEX IF NOT EXISTS ix_batch_state ON events (batch_id, state);
      CREATE TABLE IF NOT EXISTS cursors (
        agent TEXT NOT NULL,
        source TEXT NOT NULL,
        cursor TEXT NOT NULL,
        PRIMARY KEY (agent, source)
      );
      CREATE TABLE IF NOT EXISTS agent_kv (
        agent TEXT NOT NULL,
        k TEXT NOT NULL,
        v TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (agent, k)
      );
    `);
  }

  async ingest(uem: UEMLike, now: number = Date.now()): Promise<number | null> {
    // The unique event/agent key absorbs repeated live events and catch-up results.
    const r = this.run(
      `INSERT INTO events
         (dedup_key, source, agent, payload, state, attempts, created_at)
       VALUES (?, ?, ?, ?, 'pending', 0, ?)
       ON CONFLICT(dedup_key, agent) DO NOTHING`,
      [uem.event_id, uem.source, uem.target_agent, JSON.stringify(uem), now],
    );
    return r.changes === 1 && r.lastInsertRowid > 0 ? r.lastInsertRowid : null;
  }

  /** What is to be delivered next but for the messages that interrupt (messages, below). */
  async nextPendingBatch(agent: string, limit: number): Promise<EventRow[]> {
    const cap = Math.max(1, Math.min(1000, Math.floor(limit)));
    const where = `agent = ? AND state = 'pending' AND ${ACCOUNT_SQL} AND NOT ${MESSAGE_SQL}`;
    const params: SQLInputValue[] = [agent, this.workerAccount ?? null, this.workerAccount ?? null];
    const prompts = this.all(
      `SELECT id, payload FROM events WHERE ${where} AND source = 'system' AND ${PROMPT_SQL} ORDER BY id ASC LIMIT 1`,
      params,
    );
    if (prompts.length > 0) return prompts.map(toEventRow);
    const rows = this.all(
      `SELECT id, payload FROM events WHERE ${where} AND NOT ${GROUP_CHAT_SQL}
         ORDER BY id ASC LIMIT ${cap}`,
      params,
    );
    const messages = this.all(
      `SELECT id, payload FROM events WHERE ${where} AND ${GROUP_CHAT_SQL} ORDER BY id ASC`, params,
    );
    return [...rows, ...messages].map(toEventRow).sort((a, b) => a.id - b.id);
  }

  /**
   * Direct messages still to be delivered, oldest first, with their state: where a session's kickoff is
   * looked for. A kickoff whose delivery failed is among them while it has retries left.
   */
  async pendingDirectMessages(agent: string): Promise<EventRow[]> {
    const rows = this.all(
      `SELECT id, payload, state FROM events
         WHERE agent = ? AND source = 'mattermost'
           AND (state = 'pending' OR (state IN ('failed','retrying') AND attempts < ? AND next_retry_at IS NOT NULL))
           AND json_extract(payload, '$.kind') = 'dm'
         ORDER BY id ASC LIMIT 1000`,
      [agent, MAX_ATTEMPTS],
    );
    return rows.map((row) => ({ ...toEventRow(row), state: String(row.state) }));
  }

  /**
   * The messages that interrupt which the worker has not had yet, in the order they were posted in. One of the
   * user's that the kickoff this account was sent by `sender` carries is not among them: the worker has it.
   */
  async messages(agent: string, sender: string): Promise<EventRow[]> {
    const rows = this.waitingMessages(agent);
    if (!rows.some((row) => isUserMessage(row.payload))) return rows;
    const kickoffs = this.all(
      `SELECT id, payload FROM events
         WHERE agent = ? AND source = 'mattermost' AND state IN ('sending','sent')
           AND created_at >= COALESCE((SELECT updated_at FROM agent_kv WHERE agent = ? AND k = 'queue_account'), 0)
           AND json_extract(payload, '$.kind') = 'dm'
           AND LOWER(LTRIM(json_extract(payload, '$.raw.data.sender_name'), '@')) = LOWER(?)`,
      [agent, agent, sender],
    ).map(toEventRow);
    return rows.filter((row) => {
      if (!kickoffs.some((kickoff) => carriesMessage(kickoff.payload, row.payload))) return true;
      this.run("UPDATE events SET state='sent', sent_at=? WHERE id=? AND state='pending'", [Date.now(), row.id]);
      return false;
    });
  }

  /** The messages that wait, with what was posted in their channel before the mentions among them and still waits. */
  private waitingMessages(agent: string): EventRow[] {
    const read = () => this.all(
      `SELECT id, payload FROM events WHERE agent = ? AND state = 'pending' AND ${MESSAGE_SQL}
         ORDER BY json_extract(payload, '$.posted_at') ASC, id ASC`,
      [agent],
    ).map(toEventRow);
    const messages = read();
    const mentioned = new Map<string, number>();
    for (const { payload } of messages) {
      const { channel, at } = messagePlace(payload);
      if (isGroupMessage(payload)) mentioned.set(channel, Math.max(mentioned.get(channel) ?? 0, at));
    }
    if (mentioned.size === 0) return messages;
    const waiting = this.all(
      `SELECT id, payload FROM events
         WHERE agent = ? AND (state = 'pending' OR (state IN ('failed','retrying') AND next_retry_at IS NOT NULL))
           AND ${GROUP_CHAT_SQL} AND NOT ${MESSAGE_SQL}`, [agent],
    ).map(toEventRow).map((row) => ({ id: row.id, ...messagePlace(row.payload) }));
    const earlier = waiting.filter(({ channel, at }) => at < (mentioned.get(channel) ?? 0));
    for (const { id, at } of earlier) {
      this.run(`UPDATE events SET state='pending', next_retry_at=NULL,
        payload=json_set(payload, '$.interrupts', json('true'), '$.earlier', json('true'), '$.posted_at', ?) WHERE id=?`, [at, id]);
    }
    return earlier.length > 0 ? read() : messages;
  }

  /** The agent has begun on a batch: the messages in it have reached it, whatever becomes of the turn. */
  async markBegun(batchId: string, now: number = Date.now()): Promise<void> {
    this.run(`UPDATE events SET sent_at=? WHERE batch_id=? AND state='sending' AND ${MESSAGE_SQL}`, [now, batchId]);
  }

  /** What of a batch never reached the agent waits again as before; with an `error`, only the messages in it. */
  async returnToQueue(batchId: string, error?: string): Promise<void> {
    this.run(
      `UPDATE events SET state='pending', attempts=attempts-1, sent_at=NULL, batch_id=NULL, last_error=?
         WHERE batch_id=? AND state='sending' ${error === undefined ? "" : `AND ${MESSAGE_SQL}`}`,
      [error ?? null, batchId],
    );
  }

  /**
   * The messages that nobody will read any more, since the slot is closed: the peers who sent them are told, each by
   * a notice in the queue of its own slot. Returns how many there were, and the posts among them that are no peer's
   * but the user's.
   */
  async returnUnread(agent: string, account: string, now: number = Date.now()): Promise<{ count: number; posts: string[] }> {
    return this.transaction(() => {
      const rows = this.all(
        `SELECT id, payload FROM events WHERE agent = ? AND source = 'mattermost' AND ${MESSAGE_SQL}
           AND state IN ('pending','sending') AND sent_at IS NULL ORDER BY id ASC`, [agent],
      ).map(toEventRow);
      const slots = this.all("SELECT agent FROM agent_kv WHERE k = 'queue_account'").map((row) => String(row.agent));
      const unread = rows.filter(({ payload }) => payload.earlier !== true), posts: string[] = [];
      for (const { payload } of unread) {
        // A replacement's account is named after its slot (core/secret-service/identities.py, _provision).
        const sender = messageSender(payload).replace(/^@/, "");
        const slot = slots.find((name) => name === sender || name.slice(0, 25) === sender.replace(/-s[0-9a-f]{10}$/, ""));
        const what = isGroupMessage(payload) ? "post that mentions it" : "direct message";
        if (!slot) posts.push(String(payload.event_id).split(":")[2]!);
        else {
          const event = {
            event_id: `not-read:${payload.event_id}`, source: "system", target_agent: slot, kind: "message_not_read", observed_at: now,
            summary: `@${account} has retired without having read your ${what}, and nobody takes its place: "${messageText(payload)}"`,
            raw: { event_id: payload.event_id },
          };
          this.run(
            `INSERT INTO events (dedup_key, source, agent, payload, created_at) VALUES (?, 'system', ?, ?, ?)
               ON CONFLICT(dedup_key, agent) DO NOTHING`, [event.event_id, slot, JSON.stringify(event), now]);
        }
      }
      for (const { id } of rows) this.run("UPDATE events SET state='sent', last_error='not read: its worker has retired' WHERE id=?", [id]);
      return { count: unread.length, posts };
    });
  }

  /**
   * Whether the current account's session has had a prompt (one was delivered since its queue was reset),
   * and how long ago that reset was. Read it after recoverSending, which turns the rows of a turn that was
   * in flight into sent ones (it completed) or ones delivered again (it may not have run: a kickoff among
   * them then still comes first).
   */
  async sessionStarted(agent: string): Promise<{ started: boolean; ageMs: number }> {
    const reset = this.all(
      "SELECT updated_at FROM agent_kv WHERE agent = ? AND k = 'queue_account'", [agent],
    );
    if (reset.length === 0) return { started: false, ageMs: 0 };
    const resetAt = Number(reset[0]!.updated_at);
    // Rows the reset cleared carry no sent_at, and an earlier account's were sent before it. A message that
    // interrupts is no sign of it: it may have come with a kickoff whose own delivery was cut off.
    const rows = this.all(
      `SELECT id FROM events
         WHERE agent = ? AND state = 'sent' AND sent_at > ? AND NOT ${MESSAGE_SQL}
         LIMIT 1`,
      [agent, resetAt],
    );
    return { started: rows.length > 0, ageMs: Math.max(0, Date.now() - resetAt) };
  }

  /** Clear both delivery paths once per generation, retaining their audit rows. */
  async resetWorkerQueues(agent: string, username: string, sinceMs: number, boardIds: string[]): Promise<number> {
    const cleared = this.transaction(() => {
      this.run(
        "INSERT OR IGNORE INTO agent_kv (agent, k, v, updated_at) VALUES (?, 'queue_account', '', ?)",
        [agent, Date.now()],
      );
      const account = this.all("SELECT v FROM agent_kv WHERE agent=? AND k='queue_account'", [agent]);
      if (account[0]?.v === username) return null;
      // A message that the account before did not get is for this one.
      this.run(
        `UPDATE events SET state=CASE WHEN sent_at IS NULL THEN 'pending' ELSE 'sent' END, batch_id=NULL
         WHERE agent=? AND state='sending' AND ${MESSAGE_SQL}`,
        [agent],
      );
      // So is what goes with a mention: it is kept as one of them.
      this.waitingMessages(agent);
      const result = this.run(
        `UPDATE events SET state='sent', sent_at=NULL, acked_at=?,
           last_error='cleared on worker session refresh', batch_id=NULL, next_retry_at=NULL
         WHERE agent=? AND state IN ('pending','sending','failed','retrying') AND NOT ${MESSAGE_SQL}`,
        [Date.now(), agent],
      );
      this.run("DELETE FROM shown WHERE agent=?", [agent]);
      this.run("DELETE FROM pending_leases WHERE agent=?", [agent]);
      // What a fresh worker should be told again is a harness skill's to decide (on session.begin).
      // Earlier board notes will be included in the fresh full snapshot, not
      // replayed as an old mid-turn backlog. Other workers' cursors stay intact.
      for (const boardId of boardIds) {
        this.run(
          `INSERT INTO board_cursor (agent, board_id, gist_id)
           SELECT ?, ?, COALESCE(MAX(id), 0) FROM board_gists WHERE board_id=?
           ON CONFLICT(agent, board_id) DO UPDATE SET gist_id=MAX(gist_id, excluded.gist_id)`,
          [agent, boardId, boardId],
        );
      }
      if (sinceMs > 0) {
        this.run(
          `INSERT INTO cursors (agent, source, cursor) VALUES (?, 'gitea', ?)
           ON CONFLICT(agent, source) DO UPDATE SET cursor=excluded.cursor`,
          [agent, new Date(sinceMs - 1).toISOString()],
        );
      }
      this.run(
        "UPDATE agent_kv SET v=?, updated_at=? WHERE agent=? AND k='queue_account'",
        [username, Date.now(), agent],
      );
      return result.changes;
    });
    // The queue is the same account's: nothing was cleared.
    if (cleared === null) return 0;
    this.retryDeadlines?.clear();
    return cleared;
  }

  async markBatchSending(ids: number[], batchId: string): Promise<number> {
    if (ids.length === 0) return 0;
    const placeholders = ids.map(() => "?").join(",");
    const r = this.run(
      `UPDATE events
         SET state='sending',
             attempts = attempts + 1,
             last_error = NULL,
             batch_id = ?
       WHERE id IN (${placeholders}) AND state IN ('pending','retrying')`,
      [batchId, ...ids],
    );
    return r.changes;
  }

  async markBatchSent(batchId: string, now: number = Date.now()): Promise<void> {
    this.run(MARK_BATCH_SENT_SQL, [now, batchId]);
  }

  /**
   * Retire the rows the mid-turn notice shim already showed (the board service writes this ledger after the
   * shim emits a notice). A failure is the caller's to see: delivering the batch without knowing would
   * show those notices twice.
   */
  async claimShown(agent: string, ids: number[], now: number = Date.now()): Promise<Set<number>> {
    const out = new Set<number>();
    if (ids.length === 0) return out;
    const placeholders = ids.map(() => "?").join(",");
    const rows = this.all(
      `SELECT event_id FROM shown WHERE agent = ? AND event_id IN (${placeholders})`,
      [agent, ...ids],
    );
    const candidates = rows.map((r) => Number(r.event_id));
    if (candidates.length === 0) return out;
    const ph2 = candidates.map(() => "?").join(",");
    this.run(
      `UPDATE events
         SET state='sent', sent_at = ?
       WHERE id IN (${ph2}) AND state = 'pending'`,
      [now, ...candidates],
    );
    for (const id of candidates) out.add(id);
    return out;
  }

  /**
   * A delivery failed. The event is tried again after a pause that grows with its attempts, and given up
   * after MAX_ATTEMPTS; with `keep` it is never given up, and tried again at the longest pause (a session's
   * kickoff: without it the worker has no task).
   */
  async markFailed(id: number, err: string, keep = false): Promise<void> {
    const now = Date.now();
    const monotonicNow = performance.now();
    const rows = this.all(`SELECT attempts FROM events WHERE id = ?`, [id]);
    if (rows.length === 0) return;
    // Attempts are incremented when claimed for sending, before the ACP call.
    const newAttempts = keep ? Math.min(Number(rows[0]!.attempts), MAX_ATTEMPTS - 1) : Number(rows[0]!.attempts);
    const next =
      newAttempts >= MAX_ATTEMPTS
        ? null
        : now + retryBackoffMs(newAttempts);
    const result = this.run(
      `UPDATE events
         SET state='failed',
             attempts = ?,
             last_error = ?,
             next_retry_at = ?
       WHERE id = ? AND state = 'sending'`,
      [newAttempts, err, next, id],
    );
    // Real elapsed time, not the wall clock, decides when this process retries.
    if (next === null || result.changes !== 1) this.deadlines().delete(id);
    else {
      const deadline = monotonicNow + retryBackoffMs(newAttempts);
      this.deadlines().set(id, { attempts: newAttempts, deadline, order: deadline, stamp: this.nextRetryStamp() });
    }
  }

  async claimRetryReady(agent: string, limit: number = 16): Promise<EventRow[]> {
    const cap = Math.max(1, Math.min(1000, Math.floor(limit)));
    // One write transaction holds every retry candidate until its claim and payload read are complete.
    return this.transaction(() => {
      // A deadline written after this point (a failure recorded while the sweep runs)
      // may belong to a row the candidate read missed, so pruning must keep it.
      const sweepStamp = this.nextRetryStamp();
      const candidates = this.all(
        `SELECT id, attempts, next_retry_at, ${GROUP_CHAT_SQL} AS is_group FROM events
           WHERE agent = ? AND state IN ('failed','retrying')
             AND attempts < ? AND next_retry_at IS NOT NULL
             AND ${ACCOUNT_SQL}
           ORDER BY id ASC`,
        [agent, MAX_ATTEMPTS, this.workerAccount ?? null, this.workerAccount ?? null],
      );
      // Read the clocks only once the write lock is held: a failure another router records
      // while this sweep waits must not have its backoff counted from before the wait.
      const now = Date.now();
      const monotonicNow = performance.now();
      const deadlines = this.deadlines();
      const seen = new Set<number>();
      const due: { id: number; order: number; group: boolean }[] = [];
      // Skewed deadlines grouped by backoff, repaired with one statement per group.
      const repairs = new Map<number, number[]>();
      for (const row of candidates) {
        const id = Number(row.id);
        const attempts = Number(row.attempts);
        const backoff = retryBackoffMs(attempts);
        const remaining = Number(row.next_retry_at) - now;
        seen.add(id);
        let cached = deadlines.get(id);
        if (cached?.attempts !== attempts) {
          // Unknown for this attempt (restart, or another router failed it since). The
          // wall clock cannot say how much real time has passed, so wait one full backoff
          // rather than risk an early retry. The persisted deadline, capped at the
          // backoff and kept signed, still orders rows so the most overdue goes first.
          cached = { attempts, deadline: monotonicNow + backoff, order: monotonicNow + Math.min(remaining, backoff),
            stamp: this.nextRetryStamp() };
          deadlines.set(id, cached);
        }
        // Written while the wall clock ran ahead, or read after it moved back.
        if (remaining > backoff) {
          let group = repairs.get(backoff);
          if (!group) repairs.set(backoff, (group = []));
          group.push(id);
        }
        if (cached.deadline <= monotonicNow) due.push({ id, order: cached.order, group: Boolean(Number(row.is_group)) });
      }
      // Rows that left retry (sending, sent, exhausted or reconciled) no longer need a
      // deadline. A claimed row keeps its expired one until its next attempt starts, so a
      // dispatch that fails before markBatchSending can be reclaimed without a new wait.
      for (const [id, entry] of deadlines) if (!seen.has(id) && entry.stamp < sweepStamp) deadlines.delete(id);
      // At most one statement per backoff step while the write lock is held,
      // however many rows a backward clock jump skewed. A deadline only moves earlier.
      let repaired = 0;
      for (const [backoff, ids] of repairs) {
        this.run(
          `UPDATE events SET next_retry_at = ? WHERE id IN (${ids.map(() => "?").join(",")}) AND next_retry_at > ?`,
          [now + backoff, ...ids, now + backoff],
        );
        repaired += ids.length;
      }
      if (repaired > 0) {
        this.onWarn?.(`retry clock: ${repaired} persisted retry deadline(s) exceeded their backoff ` +
          `and were rebased to the current wall clock (agent=${agent})`);
      }
      const order = (a: typeof due[number], b: typeof due[number]) => a.order - b.order || a.id - b.id;
      const picks = [
        ...due.filter((d) => !d.group).sort(order).slice(0, cap),
        ...due.filter((d) => d.group).sort((a, b) => a.id - b.id),
      ];
      if (picks.length === 0) return [];
      const ids = picks.map((r) => r.id);
      const placeholders = ids.map(() => "?").join(",");
      this.run(
        `UPDATE events SET state='retrying'
           WHERE id IN (${placeholders})`,
        ids,
      );
      const rows = this.all(
        `SELECT id, payload FROM events WHERE id IN (${placeholders}) ORDER BY id ASC`,
        ids,
      );
      return rows.map(toEventRow);
    });
  }

  /** Settle what was in flight when the last router stopped. `open`: messages the agent had begun on; they are not
   *  delivered again, and the turn that began with them is to be resumed. */
  async recoverSending(agent: string, receipts: DeliveryReceipts): Promise<{
    completed: number; uncertain: number; cleanupFailed: number; open: number;
  }> {
    const rows = this.all(
      "SELECT id, batch_id FROM events WHERE agent = ? AND state = 'sending' ORDER BY id", [agent],
    );
    const groups = new Map<string | null, number[]>();
    for (const row of rows) {
      const batch = typeof row.batch_id === "string" ? row.batch_id : null;
      const ids = groups.get(batch) ?? [];
      ids.push(Number(row.id));
      groups.set(batch, ids);
    }
    const result = { completed: 0, uncertain: 0, cleanupFailed: 0, open: 0 };
    for (const [batch, ids] of groups) {
      let completedAt: number | null = null;
      let reason = "no completion receipt";
      if (batch) {
        try { completedAt = await receipts.read(batch, ids); }
        catch (error) { reason = `completion receipt unreadable: ${errorMessage(error)}`; }
      }
      if (completedAt !== null && batch) {
        const updated = this.run(
          `UPDATE events SET state='sent', sent_at = ?
           WHERE agent = ? AND batch_id = ? AND state = 'sending'`,
          [completedAt, agent, batch],
        );
        result.completed += updated.changes;
        try { await receipts.forget(batch); } catch { result.cleanupFailed += 1; }
      } else {
        result.open += this.run(
          `UPDATE events SET state='sent' WHERE agent = ? AND batch_id IS ? AND state = 'sending'
             AND sent_at IS NOT NULL AND ${MESSAGE_SQL}`, [agent, batch]).changes;
        this.run(
          `UPDATE events SET state='pending', batch_id=NULL WHERE agent = ? AND batch_id IS ? AND state = 'sending'
             AND ${MESSAGE_SQL}`, [agent, batch]);
        // A crash cannot tell whether the turn ran. The rows are delivered again at once, and the caller
        // tells the agent that they may already have been handled (main.ts), rather than lost. An attempt
        // that was cut off is not the row's last: a row without attempts left is never looked at again.
        const placeholders = ids.map(() => "?").join(",");
        const updated = this.run(
          `UPDATE events SET state='failed', attempts = MIN(attempts, ?), next_retry_at = ?, last_error = ?
           WHERE agent = ? AND id IN (${placeholders}) AND state = 'sending'`,
          [MAX_ATTEMPTS - 1, Date.now(),
            `delivery outcome uncertain after restart; delivered again with a notice (${reason})`, agent, ...ids],
        );
        result.uncertain += updated.changes;
        // Due now, by this process's own clock too: without a deadline on record the sweep would wait a whole
        // backoff first.
        const now = performance.now();
        for (const row of this.all(
          `SELECT id, attempts FROM events WHERE agent = ? AND id IN (${placeholders}) AND state = 'failed'`,
          [agent, ...ids],
        )) {
          this.deadlines().set(Number(row.id),
            { attempts: Number(row.attempts), deadline: now, order: now, stamp: this.nextRetryStamp() });
        }
      }
    }
    return result;
  }

  async getCursor(agent: string, source: string): Promise<string | null> {
    const rows = this.all(
      "SELECT cursor FROM cursors WHERE agent = ? AND source = ?",
      [agent, source],
    );
    if (rows.length === 0) return null;
    return String(rows[0]!.cursor);
  }

  async setCursor(agent: string, source: string, cursor: string): Promise<void> {
    this.run(
      "INSERT INTO cursors (agent, source, cursor) VALUES (?, ?, ?) " +
        "ON CONFLICT(agent, source) DO UPDATE SET cursor = excluded.cursor",
      [agent, source, cursor],
    );
  }

  async getSessionSnapshot(agent: string, key: string): Promise<SessionSnapshot> {
    const rows = this.all(
      "SELECT v, CAST(updated_at AS TEXT) AS updated_at FROM agent_kv WHERE agent = ? AND k = ?",
      [agent, key],
    );
    if (rows.length === 0) return { sessionId: null, updatedAt: null };
    const updatedAt = String(rows[0]!.updated_at);
    if (!/^-?\d+$/.test(updatedAt)) throw new Error("session snapshot token is not an integer");
    return {
      sessionId: String(rows[0]!.v),
      updatedAt,
    };
  }

  async setSessionId(agent: string, key: string, sessionId: string, previous: SessionSnapshot): Promise<boolean> {
    // A timed-out setup may finish its DB operation late. Conditional publication
    // prevents that older operation from replacing a newer connection's session.
    if (previous.sessionId !== null && previous.updatedAt === null) {
      throw new Error("session snapshot token is required when a prior session exists");
    }
    const now = Date.now();
    const result = previous.sessionId === null
      ? this.run(
          "INSERT OR IGNORE INTO agent_kv (agent, k, v, updated_at) VALUES (?, ?, ?, ?)",
          [agent, key, sessionId, now],
        )
      : this.run(
          "UPDATE agent_kv SET v = ?, updated_at = MAX(updated_at + 1, ?) " +
            "WHERE agent = ? AND k = ? AND v = ? AND updated_at = CAST(? AS INTEGER)",
          [
            sessionId,
            now,
            agent,
            key,
            previous.sessionId,
            previous.updatedAt,
          ],
        );
    return result.changes > 0;
  }

  async close(): Promise<void> {
    this.db.close();
  }

}


function toEventRow(r: Row): EventRow {
  const payload =
    typeof r.payload === "string"
      ? (JSON.parse(r.payload) as UEMLike)
      : (r.payload as UEMLike);
  return {
    id: Number(r.id),
    payload,
  };
}
