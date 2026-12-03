// #36: retry eligibility follows real elapsed time, not wall-clock jumps.
// Runs the real EventStore retry methods against a small SQL stand-in; both clocks are injected.
import { test } from "node:test";
import assert from "node:assert/strict";
import { EventStore, MAX_ATTEMPTS, RETRY_BACKOFF_MS } from "../dist/state.js";

const T = 1_800_000_000_000; // wall clock
const M = 50_000; // monotonic clock
const HOUR = 3_600_000;

function fixture() {
  const rows = [];
  const warnings = [];
  const faults = []; // SQL prefixes that fail once, as a dropped connection would
  // hooks.candidates runs while the locking candidate query "waits"; hooks.afterCandidates
  // runs once its result is fixed, as other work in this process would mid-sweep.
  const hooks = {};
  let repairStatements = 0;

  const store = Object.create(EventStore.prototype);
  Object.defineProperty(store, "onWarn", { value: (msg) => warnings.push(msg) });
  const byId = (id) => rows.find((row) => row.id === Number(id));
  const inList = (params) => params.map(Number);
  async function query(sql, params = []) {
    const compact = sql.replace(/\s+/g, " ").trim();
    const fault = faults.findIndex((prefix) => compact.startsWith(prefix));
    if (fault >= 0) {
      faults.splice(fault, 1);
      throw new Error(`injected failure: ${compact.slice(0, 40)}`);
    }
    if (compact === "SELECT attempts FROM events WHERE id = ?") {
      const row = byId(params[0]);
      return [row ? [{ attempts: row.attempts }] : [], []];
    }
    if (compact.startsWith("UPDATE events SET state='failed', attempts = ?")) {
      const [attempts, error, next, id] = params;
      const row = byId(id);
      if (!row || row.state !== "sending") return [{ affectedRows: 0 }, []];
      Object.assign(row, { state: "failed", attempts, last_error: error, next_retry_at: next });
      return [{ affectedRows: 1 }, []];
    }
    if (compact.startsWith("SELECT id, attempts, next_retry_at,")) {
      assert.match(compact, /FOR UPDATE$/);
      hooks.candidates?.();
      const [agent, max] = params;
      const found = rows.filter((row) => row.agent === agent && ["failed", "retrying"].includes(row.state)
        && row.attempts < max && row.next_retry_at !== null)
        .sort((a, b) => a.id - b.id)
        .map((row) => ({ id: row.id, attempts: row.attempts, next_retry_at: row.next_retry_at,
          is_group: row.group ? 1 : 0 }));
      await hooks.afterCandidates?.(); // runs after the read, before the sweep finishes
      return [found, []];
    }
    if (compact === "UPDATE events SET next_retry_at = ? WHERE id = ? AND next_retry_at = ?") {
      // The earlier one-row-per-statement repair, counted the same way.
      repairStatements += 1;
      const row = byId(params[1]);
      if (row && row.next_retry_at === params[2]) row.next_retry_at = params[0];
      return [{ affectedRows: 1 }, []];
    }
    if (compact.startsWith("UPDATE events SET next_retry_at = ? WHERE id IN")) {
      assert.match(compact, /AND next_retry_at > \?$/);
      const [next, ...ids] = params.slice(0, -1);
      repairStatements += 1;
      let affected = 0;
      for (const id of inList(ids)) {
        const row = byId(id);
        if (row.next_retry_at > params.at(-1)) { row.next_retry_at = next; affected += 1; }
      }
      return [{ affectedRows: affected }, []];
    }
    if (compact.startsWith("UPDATE events SET state='retrying' WHERE id IN")) {
      for (const id of inList(params)) byId(id).state = "retrying";
      return [{ affectedRows: params.length }, []];
    }
    if (compact.startsWith("SELECT id, payload FROM events WHERE id IN")) {
      return [inList(params).sort((a, b) => a - b).map((id) => ({ id, payload: byId(id).payload })), []];
    }
    throw new Error(`unexpected fixture SQL: ${compact}`);
  }
  store.pool = {
    query,
    async getConnection() {
      return { query, async beginTransaction() {}, async commit() {}, async rollback() {}, release() {} };
    },
  };
  const add = (id, fields = {}) => {
    const row = { id, agent: "worker", state: "sending", attempts: 1, next_retry_at: null, group: false,
      payload: { event_id: `gitea:${id}`, source: "gitea", target_agent: "worker" }, ...fields };
    rows.push(row);
    return row;
  };
  // The dispatcher claims a retried row for sending, which counts the next attempt.
  const send = (row) => Object.assign(row, { state: "sending", attempts: row.attempts + 1 });
  // Like the retry sweeper, hand every claimed row straight to the dispatcher.
  const claim = async (wall, mono, limit) => {
    const ids = (await store.claimRetryReady("worker", wall, limit, mono)).map((row) => row.id);
    for (const id of ids) send(rows.find((row) => row.id === id));
    return ids;
  };
  return { store, rows, warnings, faults, hooks, add, send, claim, repairs: () => repairStatements };
}

test("#36 a forward jump followed by correction does not strand a 5s retry", async () => {
  const f = fixture();
  const row = f.add(1);
  await f.store.markFailed(1, "boom", T, M); // first retry after 1s
  assert.deepEqual(await f.claim(T + HOUR, M + 1_100), [1], "retry while the clock is an hour ahead");
  await f.store.markFailed(1, "boom", T + HOUR, M + 1_200); // second retry after 5s
  assert.equal(row.next_retry_at, T + HOUR + 5_000);
  // Clock corrected: the old code would wait until T + 1h + 5s.
  assert.deepEqual(await f.claim(T + 2_000, M + 5_000), []);
  assert.deepEqual(await f.claim(T + 6_300, M + 6_300), [1]);
  assert.ok(row.next_retry_at <= T + 2_000 + 5_000, "persisted deadline rebased within one backoff");
  assert.match(f.warnings.join("\n"), /retry clock: 1 persisted retry deadline/);
});

test("#36 a frozen wall clock does not stop retries after the real backoff", async () => {
  const f = fixture();
  f.add(1);
  await f.store.markFailed(1, "boom", T, M);
  assert.deepEqual(await f.claim(T, M + 999), []);
  assert.deepEqual(await f.claim(T, M + 1_250), [1]);
});

test("#36 wall-clock jumps in either direction neither retry early nor starve", async () => {
  for (const jump of [HOUR, -HOUR]) {
    const f = fixture();
    const row = f.add(1, { attempts: 2 });
    await f.store.markFailed(1, "boom", T, M); // 5s backoff
    assert.deepEqual(await f.claim(T + jump, M + 1_000), [], `premature retry after jump ${jump}`);
    assert.deepEqual(await f.claim(T + jump, M + 4_999), []);
    assert.deepEqual(await f.claim(T + jump, M + 5_000), [1], `starved after jump ${jump}`);
    assert.equal(row.state, "sending");
  }
});

test("#36 restart waits one full backoff and repairs skewed deadlines", async () => {
  const f = fixture();
  // Persisted by an earlier process: skewed an hour ahead, 2s away, and overdue.
  f.add(1, { state: "failed", attempts: 2, next_retry_at: T + HOUR });
  f.add(2, { state: "failed", attempts: 2, next_retry_at: T + 2_000 });
  f.add(3, { state: "failed", attempts: 1, next_retry_at: T - 10_000 });
  assert.deepEqual(await f.claim(T, M), [], "the wall clock alone cannot prove a backoff elapsed");
  assert.equal(f.rows[0].next_retry_at, T + 5_000, "the skewed deadline is repaired");
  assert.deepEqual(await f.claim(T, M + 999), []);
  assert.deepEqual(await f.claim(T, M + 1_000), [3]);
  assert.deepEqual(await f.claim(T, M + 4_999), []);
  assert.deepEqual(await f.claim(T, M + 5_000), [1, 2]);
});

test("#36 a forward jump before this router sees the failure does not retry early", async () => {
  const f = fixture();
  // Another router failed the row at T; this one first sees it after a one-hour jump.
  f.add(1, { state: "failed", attempts: 2, next_retry_at: T + 5_000 });
  assert.deepEqual(await f.claim(T + HOUR, M), [], "retried before any real backoff elapsed");
  assert.deepEqual(await f.claim(T + HOUR, M + 4_999), []);
  assert.deepEqual(await f.claim(T + HOUR, M + 5_000), [1]);
});

test("#36 claims keep deterministic order, the batch cap and the attempt limit", async () => {
  const f = fixture();
  for (const id of [4, 2, 3, 1]) f.add(id, { state: "failed", attempts: 1, next_retry_at: T - 1 });
  f.add(5, { state: "failed", attempts: MAX_ATTEMPTS, next_retry_at: T - 1 });
  f.add(6, { state: "failed", attempts: 1, next_retry_at: T - 1, group: true });
  f.add(7, { state: "failed", attempts: 1, next_retry_at: T - 1, group: true });
  assert.deepEqual(await f.claim(T, M), [], "rebuilt deadlines wait one backoff");
  assert.deepEqual(await f.claim(T, M + 1_000, 2), [1, 2, 6, 7], "cap applies to non-group rows only");
  assert.deepEqual(await f.claim(T, M + 1_001, 2), [3, 4]);
  assert.equal(f.rows.find((row) => row.id === 5).state, "failed", "exhausted rows never retry");
});

test("#36 ordinary operation keeps the 1s/5s/30s/120s schedule", async () => {
  const f = fixture();
  const row = f.add(1);
  let mono = M;
  for (const [index, backoff] of RETRY_BACKOFF_MS.entries()) {
    await f.store.markFailed(1, "boom", T + mono, mono);
    assert.equal(row.attempts, index + 1);
    assert.equal(row.next_retry_at, T + mono + backoff);
    assert.deepEqual(await f.claim(T + mono + backoff - 1, mono + backoff - 1), []);
    mono += backoff;
    assert.deepEqual(await f.claim(T + mono, mono), [1]);
  }
  await f.store.markFailed(1, "boom", T + mono, mono);
  assert.equal(row.attempts, MAX_ATTEMPTS);
  assert.equal(row.next_retry_at, null);
  assert.deepEqual(await f.claim(T + mono + HOUR, mono + HOUR), []);
});

test("#36 a deadline cached for an earlier attempt is not reused", async () => {
  const f = fixture();
  const row = f.add(1);
  await f.store.markFailed(1, "boom", T, M); // this router caches attempt 1, due at M + 1s
  // Another router retries the row and records the next failure before our next sweep.
  Object.assign(row, { state: "failed", attempts: 2, next_retry_at: T + 1_100 + 5_000 });
  assert.deepEqual(await f.claim(T + 1_100, M + 1_100), [], "reused the expired attempt-1 deadline");
  assert.deepEqual(await f.claim(T + 6_100, M + 6_100), [1]);
});

test("#36 after a restart the most overdue row still wins the batch cap", async () => {
  const f = fixture();
  f.add(1, { state: "failed", attempts: 1, next_retry_at: T - 1_000 });
  f.add(2, { state: "failed", attempts: 1, next_retry_at: T - 10_000 });
  assert.deepEqual(await f.claim(T, M), []);
  assert.deepEqual(await f.claim(T, M + 1_000, 1), [2]);
  assert.deepEqual(await f.claim(T, M + 1_001, 1), [1]);
});

test("#36 a rolled-back claim keeps the elapsed deadline", async () => {
  const f = fixture();
  f.add(1);
  await f.store.markFailed(1, "boom", T, M);
  f.faults.push("SELECT id, payload FROM events WHERE id IN");
  await assert.rejects(f.claim(T, M + 1_500), /injected failure/);
  f.rows[0].state = "failed"; // the transaction rolled back the retrying claim
  // Frozen wall clock: only the kept monotonic deadline can make the row due now.
  assert.deepEqual(await f.claim(T, M + 1_600), [1], "a rollback restarted the backoff");
});

test("#36 a claimed row whose dispatch fails before sending is reclaimed at once", async () => {
  const f = fixture();
  f.add(1);
  await f.store.markFailed(1, "boom", T, M);
  // Claimed and committed, but the dispatcher never marks it sending: it stays retrying.
  const claimed = await f.store.claimRetryReady("worker", T, 16, M + 1_500);
  assert.deepEqual(claimed.map((row) => row.id), [1]);
  assert.equal(f.rows[0].state, "retrying");
  // Frozen wall clock: only the kept monotonic deadline can make the row due now.
  assert.deepEqual(await f.claim(T, M + 1_600), [1], "a claim restarted the backoff");
});

test("#36 default clocks are read after the candidate locks are held", async (t) => {
  const f = fixture();
  let wall = T;
  let mono = M;
  t.mock.method(Date, "now", () => wall);
  t.mock.method(performance, "now", () => mono);
  const row = f.add(1, { attempts: 4 });
  // The sweep blocks on the row lock while another router records the fourth failure.
  f.hooks.candidates = () => {
    f.hooks.candidates = undefined;
    wall += 40_000;
    mono += 40_000;
    Object.assign(row, { state: "failed", next_retry_at: wall + 120_000 });
  };
  assert.deepEqual((await f.store.claimRetryReady("worker")).map((r) => r.id), []);
  assert.deepEqual(await f.claim(T + 130_000, M + 130_000), [], "backoff counted from before the lock wait");
  assert.deepEqual(await f.claim(T + 159_999, M + 159_999), []);
  assert.deepEqual(await f.claim(T + 160_000, M + 160_000), [1]);
});

test("#36 a failure recorded during a sweep keeps its deadline", async () => {
  const f = fixture();
  f.add(1);
  // The sweep's candidate read misses row 1, still sending, which then fails mid-sweep.
  f.hooks.afterCandidates = async () => {
    f.hooks.afterCandidates = undefined;
    await f.store.markFailed(1, "boom", T, M);
  };
  assert.deepEqual(await f.claim(T, M), []);
  assert.deepEqual(await f.claim(T, M + 999), []);
  assert.deepEqual(await f.claim(T, M + 1_000), [1], "the sweep pruned the new deadline");
});

test("#36 a backward clock jump repairs deadlines in one statement per backoff", async () => {
  const f = fixture();
  // The wall clock moved back an hour after 50 failures across all four backoff steps.
  for (let id = 1; id <= 50; id += 1) {
    f.add(id, { state: "failed", attempts: 1 + (id % 4), next_retry_at: T + HOUR + id });
  }
  assert.deepEqual(await f.claim(T, M), []);
  assert.ok(f.repairs() <= RETRY_BACKOFF_MS.length, `${f.repairs()} repair round trips under the locks`);
  for (const row of f.rows) assert.equal(row.next_retry_at, T + RETRY_BACKOFF_MS[row.attempts - 1]);
  assert.match(f.warnings.join(" "), /retry clock: 50 persisted retry deadline/);
  const before = f.repairs();
  await f.claim(T, M + 1);
  assert.equal(f.repairs(), before, "repaired deadlines need no second repair");
});
