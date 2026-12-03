/**
 * Store per-worker events, source cursors and ACP session IDs in shared MySQL.
 * Events move pending -> sending -> sent, with bounded retries after failures.
 */
import { createPool, type Pool, type RowDataPacket, type ResultSetHeader } from "mysql2/promise";
import { GROUP_CHAT_SQL } from "./group_messages.ts";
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

/** Backoff after the given attempt; any longer remaining wait is a wall-clock artifact. */
export function retryBackoffMs(attempts: number): number {
  const index = Math.min(Math.max(Math.floor(attempts), 1), RETRY_BACKOFF_MS.length) - 1;
  return RETRY_BACKOFF_MS[index]!;
}

export const MARK_BATCH_SENT_SQL = `UPDATE events FORCE INDEX (ix_batch_state)
  SET state='sent', sent_at = ?
  WHERE batch_id = ? AND state = 'sending'`;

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

export class EventStore {
  private pool: Pool;
  // Retry deadlines on this process's monotonic clock, keyed by event ID and valid only
  // for the attempt they were set for. Wall-clock next_retry_at stays persisted for
  // restarts, but only bounds the rebuilt delay.
  private retryDeadlines?: Map<number, RetryDeadline>;
  private retryStamp?: number;

  constructor(uri: string, private readonly onWarn?: (msg: string) => void) {
    this.pool = createPool({ uri, connectionLimit: 4 });
  }

  private deadlines(): Map<number, RetryDeadline> {
    return (this.retryDeadlines ??= new Map());
  }

  private nextRetryStamp(): number {
    return (this.retryStamp = (this.retryStamp ?? 0) + 1);
  }

  async ensureSchema(): Promise<void> {
    const ddl = [
      `CREATE TABLE IF NOT EXISTS events (
         id BIGINT PRIMARY KEY AUTO_INCREMENT,
         dedup_key VARCHAR(255) NOT NULL,
         source VARCHAR(64) NOT NULL,
         agent VARCHAR(128) NOT NULL,
         payload JSON NOT NULL,
         state ENUM('pending','sending','sent','failed','retrying') NOT NULL DEFAULT 'pending',
         attempts INT NOT NULL DEFAULT 0,
         created_at BIGINT NOT NULL,
         sent_at BIGINT NULL,
         last_error TEXT NULL,
         batch_id CHAR(36) NULL,
         next_retry_at BIGINT NULL,
         UNIQUE KEY uk_dedup_agent (dedup_key, agent),
         KEY ix_agent_state_id (agent, state, id),
         KEY ix_state_retry (state, next_retry_at),
         KEY ix_batch_state (batch_id, state)
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`,
      `CREATE TABLE IF NOT EXISTS cursors (
         agent VARCHAR(128) NOT NULL,
         source VARCHAR(64) NOT NULL,
         \`cursor\` VARCHAR(255) NOT NULL,
         PRIMARY KEY (agent, source)
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`,
      `CREATE TABLE IF NOT EXISTS agent_kv (
         agent VARCHAR(128) NOT NULL,
         k VARCHAR(128) NOT NULL,
         v TEXT NOT NULL,
         updated_at BIGINT NOT NULL,
         PRIMARY KEY (agent, k)
       ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4`,
    ];
    for (const stmt of ddl) {
      await this.pool.query(stmt);
    }

    // All routers may start together; serialize the index upgrade with a DB lock.
    const batchIndexSql = `SELECT COLUMN_NAME AS column_name
      FROM information_schema.STATISTICS
      WHERE TABLE_SCHEMA = DATABASE()
        AND TABLE_NAME = 'events'
        AND INDEX_NAME = 'ix_batch_state'
      ORDER BY SEQ_IN_INDEX`;
    const expectedBatchIndex = "batch_id,state";
    const columns = (rows: RowDataPacket[]) =>
      rows.map((row) => String(row.column_name)).join(",");
    const [existingRows] = await this.pool.query<RowDataPacket[]>(batchIndexSql);
    const existingColumns = columns(existingRows);
    if (existingColumns && existingColumns !== expectedBatchIndex) {
      throw new Error(`events.ix_batch_state has unexpected columns: ${existingColumns}`);
    }
    if (!existingColumns) {
      const conn = await this.pool.getConnection();
      let locked = false;
      try {
        const [lockRows] = await conn.query<RowDataPacket[]>(
          "SELECT GET_LOCK('omcgitea.events.ix_batch_state', 120) AS acquired",
        );
        locked = Number(lockRows[0]?.acquired) === 1;
        if (!locked) throw new Error("timed out waiting to upgrade events.ix_batch_state");

        const [recheckRows] = await conn.query<RowDataPacket[]>(batchIndexSql);
        const recheckColumns = columns(recheckRows);
        if (recheckColumns && recheckColumns !== expectedBatchIndex) {
          throw new Error(`events.ix_batch_state has unexpected columns: ${recheckColumns}`);
        }
        if (!recheckColumns) {
          await conn.query("ALTER TABLE events ADD KEY ix_batch_state (batch_id, state)");
        }
      } finally {
        if (locked) {
          await conn.query("SELECT RELEASE_LOCK('omcgitea.events.ix_batch_state')").catch(() => undefined);
        }
        conn.release();
      }
    }
  }

  async ingest(uem: UEMLike, now: number = Date.now()): Promise<number | null> {
    // The unique event/agent key absorbs repeated live events and catch-up results.
    const [r] = await this.pool.query<ResultSetHeader>(
      `INSERT INTO events
         (dedup_key, source, agent, payload, state, attempts, created_at)
       VALUES (?, ?, ?, CAST(? AS JSON), 'pending', 0, ?)
       ON DUPLICATE KEY UPDATE id = id`,
      [uem.event_id, uem.source, uem.target_agent, JSON.stringify(uem), now],
    );
    if (r.affectedRows === 1 && r.insertId > 0) return Number(r.insertId);
    return null;
  }

  async nextPendingBatch(agent: string, limit: number): Promise<EventRow[]> {
    // Drain all pending group messages; non-group events keep the batch cap.
    const cap = Math.max(1, Math.min(1000, Math.floor(limit)));
    const [[rows], [messages]] = await Promise.all([
      this.pool.query<RowDataPacket[]>(
        `SELECT id, payload FROM events WHERE agent = ? AND state = 'pending' AND NOT ${GROUP_CHAT_SQL}
           ORDER BY id ASC LIMIT ${cap}`, [agent]),
      this.pool.query<RowDataPacket[]>(
        `SELECT id, payload FROM events WHERE agent = ? AND state = 'pending' AND ${GROUP_CHAT_SQL}
           ORDER BY id ASC`, [agent]),
    ]);
    return [...rows, ...messages].map(toEventRow).sort((a, b) => a.id - b.id);
  }

  async markBatchSending(ids: number[], batchId: string): Promise<number> {
    if (ids.length === 0) return 0;
    const placeholders = ids.map(() => "?").join(",");
    const [r] = await this.pool.query<ResultSetHeader>(
      `UPDATE events
         SET state='sending',
             attempts = attempts + 1,
             last_error = NULL,
             batch_id = ?
       WHERE id IN (${placeholders}) AND state IN ('pending','retrying')`,
      [batchId, ...ids],
    );
    return r.affectedRows;
  }

  async markBatchSent(batchId: string, now: number = Date.now()): Promise<void> {
    await this.pool.query(
      MARK_BATCH_SENT_SQL,
      [now, batchId],
    );
  }

  async claimShown(agent: string, ids: number[], now: number = Date.now()): Promise<Set<number>> {
    // The board service writes this ledger after the shim emits a notice.
    const out = new Set<number>();
    if (ids.length === 0) return out;
    const placeholders = ids.map(() => "?").join(",");
    try {
      const [rows] = await this.pool.query<RowDataPacket[]>(
        `SELECT event_id FROM shown WHERE agent = ? AND event_id IN (${placeholders})`,
        [agent, ...ids],
      );
      const candidates = rows.map((r) => Number(r.event_id));
      if (candidates.length === 0) return out;
      const ph2 = candidates.map(() => "?").join(",");
      await this.pool.query<ResultSetHeader>(
        `UPDATE events
           SET state='sent', sent_at = ?
         WHERE id IN (${ph2}) AND state = 'pending'`,
        [now, ...candidates],
      );
      for (const id of candidates) out.add(id);
    } catch {
      return new Set<number>();
    }
    return out;
  }

  async markFailed(
    id: number,
    err: string,
    now: number = Date.now(),
    monotonicNow: number = performance.now(),
  ): Promise<void> {
    const [rows] = await this.pool.query<RowDataPacket[]>(
      `SELECT attempts FROM events WHERE id = ?`,
      [id],
    );
    if (rows.length === 0) return;
    // Attempts are incremented when claimed for sending, before the ACP call.
    const newAttempts = Number(rows[0]!.attempts);
    const next =
      newAttempts >= MAX_ATTEMPTS
        ? null
        : now + retryBackoffMs(newAttempts);
    const [result] = await this.pool.query<ResultSetHeader>(
      `UPDATE events
         SET state='failed',
             attempts = ?,
             last_error = ?,
             next_retry_at = ?
       WHERE id = ? AND state = 'sending'`,
      [newAttempts, err, next, id],
    );
    // Real elapsed time, not the wall clock, decides when this process retries.
    if (next === null || result.affectedRows !== 1) this.deadlines().delete(id);
    else {
      const deadline = monotonicNow + retryBackoffMs(newAttempts);
      this.deadlines().set(id, { attempts: newAttempts, deadline, order: deadline, stamp: this.nextRetryStamp() });
    }
  }

  async claimRetryReady(
    agent: string,
    now?: number,
    limit: number = 16,
    monotonicNow?: number,
  ): Promise<EventRow[]> {
    const cap = Math.max(1, Math.min(1000, Math.floor(limit)));
    const conn = await this.pool.getConnection();
    try {
      // Lock every retry candidate until its claim and payload read are complete.
      await conn.beginTransaction();
      // A deadline written after this point (a failure recorded while the sweep runs)
      // may belong to a row the candidate read missed, so pruning must keep it.
      const sweepStamp = this.nextRetryStamp();
      const [candidates] = await conn.query<RowDataPacket[]>(
        `SELECT id, attempts, next_retry_at, ${GROUP_CHAT_SQL} AS is_group FROM events
           WHERE agent = ? AND state IN ('failed','retrying')
             AND attempts < ? AND next_retry_at IS NOT NULL
           ORDER BY id ASC
           FOR UPDATE`,
        [agent, MAX_ATTEMPTS],
      );
      // Read the clocks only once the locks are held: a failure another router records
      // while this sweep waits must not have its backoff counted from before the wait.
      now ??= Date.now();
      monotonicNow ??= performance.now();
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
      // At most one round trip per backoff step while the candidate locks are held,
      // however many rows a backward clock jump skewed. A deadline only moves earlier.
      let repaired = 0;
      for (const [backoff, ids] of repairs) {
        await conn.query(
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
      if (picks.length === 0) {
        await conn.commit();
        return [];
      }
      const ids = picks.map((r) => r.id);
      const placeholders = ids.map(() => "?").join(",");
      await conn.query(
        `UPDATE events SET state='retrying'
           WHERE id IN (${placeholders})`,
        ids,
      );
      const [rows] = await conn.query<RowDataPacket[]>(
        `SELECT id, payload FROM events WHERE id IN (${placeholders}) ORDER BY id ASC`,
        ids,
      );
      await conn.commit();
      return rows.map(toEventRow);
    } catch (e) {
      await conn.rollback();
      throw e;
    } finally {
      conn.release();
    }
  }

  async recoverSending(agent: string, receipts: DeliveryReceipts): Promise<{
    completed: number; uncertain: number; cleanupFailed: number;
  }> {
    const [rows] = await this.pool.query<RowDataPacket[]>(
      "SELECT id, batch_id FROM events WHERE agent = ? AND state = 'sending' ORDER BY id", [agent],
    );
    const groups = new Map<string | null, number[]>();
    for (const row of rows) {
      const batch = typeof row.batch_id === "string" ? row.batch_id : null;
      const ids = groups.get(batch) ?? [];
      ids.push(Number(row.id));
      groups.set(batch, ids);
    }
    const result = { completed: 0, uncertain: 0, cleanupFailed: 0 };
    for (const [batch, ids] of groups) {
      let completedAt: number | null = null;
      let reason = "no completion receipt";
      if (batch) {
        try { completedAt = await receipts.read(batch, ids); }
        catch (error) { reason = `completion receipt unreadable: ${errorMessage(error)}`; }
      }
      if (completedAt !== null && batch) {
        const [updated] = await this.pool.query<ResultSetHeader>(
          `UPDATE events FORCE INDEX (ix_batch_state) SET state='sent', sent_at = ?
           WHERE agent = ? AND batch_id = ? AND state = 'sending'`,
          [completedAt, agent, batch],
        );
        result.completed += updated.affectedRows;
        try { await receipts.forget(batch); } catch { result.cleanupFailed += 1; }
      } else {
        // A crash cannot tell us whether the external turn executed. Keep the
        // durable rows visible for reconciliation instead of replaying side effects.
        const placeholders = ids.map(() => "?").join(",");
        const [updated] = await this.pool.query<ResultSetHeader>(
          `UPDATE events SET state='failed', next_retry_at = NULL, last_error = ?
           WHERE agent = ? AND id IN (${placeholders}) AND state = 'sending'`,
          [`delivery outcome uncertain after restart; manual reconciliation required (${reason})`, agent, ...ids],
        );
        result.uncertain += updated.affectedRows;
      }
    }
    return result;
  }

  async getCursor(agent: string, source: string): Promise<string | null> {
    const [rows] = await this.pool.query<RowDataPacket[]>(
      "SELECT `cursor` FROM cursors WHERE agent = ? AND source = ?",
      [agent, source],
    );
    if (rows.length === 0) return null;
    return String(rows[0]!.cursor);
  }

  async setCursor(agent: string, source: string, cursor: string): Promise<void> {
    await this.pool.query(
      "INSERT INTO cursors (agent, source, `cursor`) VALUES (?, ?, ?) " +
        "ON DUPLICATE KEY UPDATE `cursor` = VALUES(`cursor`)",
      [agent, source, cursor],
    );
  }

  async getKv(agent: string, key: string): Promise<string | null> {
    const [rows] = await this.pool.query<RowDataPacket[]>(
      "SELECT v FROM agent_kv WHERE agent = ? AND k = ?",
      [agent, key],
    );
    if (rows.length === 0) return null;
    return String(rows[0]!.v);
  }

  async getSessionSnapshot(agent: string, key: string): Promise<SessionSnapshot> {
    const [rows] = await this.pool.query<RowDataPacket[]>(
      "SELECT v, CAST(updated_at AS CHAR) AS updated_at FROM agent_kv WHERE agent = ? AND k = ?",
      [agent, key],
    );
    if (rows.length === 0) return { sessionId: null, updatedAt: null };
    const rawUpdatedAt = rows[0]!.updated_at;
    if (typeof rawUpdatedAt !== "string" && typeof rawUpdatedAt !== "number" && typeof rawUpdatedAt !== "bigint") {
      throw new Error("session snapshot token has invalid type");
    }
    if (typeof rawUpdatedAt === "number" && !Number.isSafeInteger(rawUpdatedAt)) {
      throw new Error("session snapshot token number is not a safe integer");
    }
    const updatedAt = String(rawUpdatedAt);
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
    const [result] = previous.sessionId === null
      ? await this.pool.query<ResultSetHeader>(
          "INSERT IGNORE INTO agent_kv (agent, k, v, updated_at) VALUES (?, ?, ?, ?)",
          [agent, key, sessionId, now],
        )
      : await this.pool.query<ResultSetHeader>(
          "UPDATE agent_kv SET v = ?, updated_at = GREATEST(updated_at + 1, ?) " +
            "WHERE agent = ? AND k = ? AND CAST(v AS BINARY) = CAST(? AS BINARY) AND updated_at = CAST(? AS SIGNED)",
          [
            sessionId,
            now,
            agent,
            key,
            previous.sessionId,
            previous.updatedAt,
          ],
        );
    return result.affectedRows > 0;
  }

  async setKv(agent: string, key: string, value: string, now: number = Date.now()): Promise<void> {
    await this.pool.query(
      "INSERT INTO agent_kv (agent, k, v, updated_at) VALUES (?, ?, ?, ?) " +
        "ON DUPLICATE KEY UPDATE v = VALUES(v), updated_at = VALUES(updated_at)",
      [agent, key, value, now],
    );
  }

}


function toEventRow(r: RowDataPacket): EventRow {
  const payload =
    typeof r.payload === "string"
      ? (JSON.parse(r.payload) as UEMLike)
      : (r.payload as UEMLike);
  return {
    id: Number(r.id),
    payload,
  };
}
