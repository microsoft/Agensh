// Exercise the real dispatcher and event-store methods with a small SQL stand-in.
// Receipts are actual files; no MySQL server, ACP agent or model is launched.
import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { randomUUID } from "node:crypto";
import { Dispatcher } from "../dist/dispatcher.js";
import { EventStore } from "../dist/state.js";

const receiptModule = await import("../dist/delivery_receipts.js").catch((error) => {
  if (error.code === "ERR_MODULE_NOT_FOUND") return null;
  throw error;
});

function fixtureStore({ failSent = 0, agent = "worker" } = {}) {
  const rows = [{
    id: 1, agent, state: "pending", attempts: 0, batch_id: null, next_retry_at: null,
    payload: { event_id: "gitea:one", source: "gitea", target_agent: agent, kind: "pull", summary: "test" },
  }];
  const store = Object.create(EventStore.prototype);
  let failures = failSent;
  store.pool = { async query(sql, params) {
    const compact = sql.replace(/\s+/g, " ").trim();
    if (/^SELECT id, batch_id FROM events/.test(compact)) {
      assert.match(compact, /agent = \? AND state = 'sending'/);
      return [rows.filter((row) => row.agent === params[0] && row.state === "sending")
        .map(({ id, batch_id }) => ({ id, batch_id })), []];
    }
    if (compact.includes("SET state='sending'")) {
      let affectedRows = 0;
      for (const row of rows) {
        if (params.slice(1).includes(row.id) && ["pending", "retrying"].includes(row.state)) {
          Object.assign(row, { state: "sending", batch_id: params[0], attempts: row.attempts + 1 });
          affectedRows += 1;
        }
      }
      return [{ affectedRows }, []];
    }
    if (compact.includes("SET state='sent'")) {
      if (failures > 0) { failures -= 1; throw new Error("injected acknowledgement failure"); }
      const batch = params.at(-1);
      const agent = params.length === 3 ? params[1] : null;
      let affectedRows = 0;
      for (const row of rows) if (row.state === "sending" && row.batch_id === batch && (!agent || row.agent === agent)) {
        row.state = "sent";
        affectedRows += 1;
      }
      return [{ affectedRows }, []];
    }
    if (compact.includes("SET state='pending'")) {
      let affectedRows = 0;
      for (const row of rows) if (row.agent === params[0] && row.state === "sending") {
        row.state = "pending";
        affectedRows += 1;
      }
      return [{ affectedRows }, []];
    }
    if (compact.includes("SET state='failed'") && compact.includes("next_retry_at = NULL")) {
      const [error, agent, ...ids] = params;
      assert.match(compact, /agent = \?/);
      let affectedRows = 0;
      for (const row of rows) if (row.agent === agent && row.state === "sending" && ids.includes(row.id)) {
        Object.assign(row, { state: "failed", next_retry_at: null, last_error: error });
        affectedRows += 1;
      }
      return [{ affectedRows }, []];
    }
    throw new Error(`unexpected fixture SQL: ${compact}`);
  } };
  return { store, rows, recoverDatabase: () => { failures = 0; } };
}

async function fixture(t, options) {
  const directory = await mkdtemp(join(tmpdir(), "agensh-delivery-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const { store, rows, recoverDatabase } = fixtureStore(options);
  const receiptDirectory = join(directory, ".delivery-receipts");
  const receipts = receiptModule ? new receiptModule.DeliveryReceipts(receiptDirectory) : {};
  const prompts = [];
  const logs = [];
  const makeDispatcher = (overrides = {}) => new Dispatcher({
    agent: "worker", groupMessageDirectory: directory, state: store, receipts,
    board: { enabled: false }, onLog: (entry) => logs.push(entry),
    channel: {
      async prompt(payloads, deliveryId) { prompts.push({ payloads, deliveryId }); return { stopReason: "end_turn" }; },
      async promptText() { return { stopReason: "end_turn" }; }, setPromptPrefix() {},
    },
    ...overrides,
  });
  const recover = () => store.recoverSending
    ? store.recoverSending("worker", receipts)
    : store.recoverSendingToPending("worker");
  return { store, rows, prompts, logs, receipts, directory, receiptDirectory, makeDispatcher, recoverDatabase, recover };
}

test("#32 completed turns are not prompted again after two acknowledgement failures and restart", async (t) => {
  for (let trial = 1; trial <= 2; trial += 1) {
    await t.test(`trial ${trial}`, async (t) => {
      const f = await fixture(t, { failSent: 2 });
      await f.makeDispatcher().dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
      assert.equal(f.rows[0].state, "sending");
      assert.equal(f.prompts.length, 1);
      f.recoverDatabase();
      await f.recover(); // Startup recovery; a new dispatcher has no in-memory history.
      await f.makeDispatcher().dispatchSpecific(f.rows.filter((row) => row.state === "pending"));
      assert.equal(f.prompts.length, 1, "an already-completed event was delivered again");
      assert.equal(f.rows[0].state, "sent");
    });
  }
});

test("#32 an interrupted turn without completion evidence is retained, not blindly replayed", async (t) => {
  const f = await fixture(t);
  Object.assign(f.rows[0], { state: "sending", attempts: 1, batch_id: randomUUID() });
  await f.recover();
  assert.equal(f.rows[0].state, "failed");
  assert.equal(f.rows[0].next_retry_at, null);
  assert.match(f.rows[0].last_error, /uncertain|unknown|reconcil/i);
  assert.equal(f.prompts.length, 0);
});

test("#32 prompts carry their persisted batch delivery ID", async (t) => {
  const f = await fixture(t);
  await f.makeDispatcher().dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
  assert.equal(f.prompts[0].deliveryId, f.rows[0].batch_id);
  assert.match(f.prompts[0].deliveryId, /^[0-9a-f-]{36}$/);
});

test("#32 confirmed acknowledgements remove completion receipts", { skip: !receiptModule }, async (t) => {
  const f = await fixture(t);
  await f.makeDispatcher().dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
  assert.equal(f.rows[0].state, "sent");
  assert.deepEqual(await readdir(f.receiptDirectory), []);
  await f.recover();
  assert.equal(f.prompts.length, 1);
});

test("#32 malformed completion evidence cannot authorize replay or silent acknowledgement",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t);
    const batch = randomUUID();
    Object.assign(f.rows[0], { state: "sending", attempts: 1, batch_id: batch });
    await f.receipts.record(batch, [1], Date.now());
    await writeFile(join(f.receiptDirectory, batch + ".json"), "{broken");
    await f.recover();
    assert.equal(f.rows[0].state, "failed");
    assert.equal(f.rows[0].next_retry_at, null);
    assert.equal(f.prompts.length, 0);
  });

test("#32 a crash before prompting retains the claimed rows without inventing completion", async (t) => {
  const f = await fixture(t);
  let entered;
  const reached = new Promise((resolve) => { entered = resolve; });
  // Freeze the old router at a pre-prompt boundary; it is never resumed.
  void f.makeDispatcher({
    board: { enabled: true, renderForPrompt: () => { entered(); return new Promise(() => {}); } },
  }).dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
  await reached;
  assert.equal(f.rows[0].state, "sending");
  assert.equal(f.prompts.length, 0);
  await f.recover();
  assert.equal(f.rows[0].state, "failed");
  assert.equal(f.rows[0].next_retry_at, null);
});

test("#32 a crash after the prompt but before its receipt is explicitly uncertain",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t);
    let entered;
    const reached = new Promise((resolve) => { entered = resolve; });
    void f.makeDispatcher({
      receipts: { record: () => { entered(); return new Promise(() => {}); } },
    }).dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
    await reached;
    assert.equal(f.prompts.length, 1);
    assert.equal(f.rows[0].state, "sending");
    await f.recover();
    assert.equal(f.rows[0].state, "failed");
    assert.equal(f.rows[0].next_retry_at, null);
    await f.makeDispatcher().dispatchSpecific(f.rows.filter((row) => row.state === "pending"));
    assert.equal(f.prompts.length, 1);
  });

test("#32 a crash after acknowledgement leaves a harmless stale receipt, not a replay",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t);
    let entered;
    const reached = new Promise((resolve) => { entered = resolve; });
    void f.makeDispatcher({
      receipts: {
        record: (...args) => f.receipts.record(...args),
        forget: () => { entered(); return new Promise(() => {}); },
      },
    }).dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
    await reached;
    assert.equal(f.rows[0].state, "sent");
    assert.equal((await readdir(f.receiptDirectory)).length, 1);
    await f.recover();
    await f.makeDispatcher().dispatchSpecific(f.rows.filter((row) => row.state === "pending"));
    assert.equal(f.prompts.length, 1);
  });

test("#32 a real receipt-filesystem failure plus DB failure cannot authorize replay",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t, { failSent: 2 });
    const blocker = join(f.directory, "not-a-directory");
    await writeFile(blocker, "owned fixture");
    const broken = new receiptModule.DeliveryReceipts(blocker);
    await f.makeDispatcher({ receipts: broken })
      .dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
    assert.equal(f.prompts.length, 1);
    assert.equal(f.rows[0].state, "sending");
    f.recoverDatabase();
    await f.recover();
    assert.equal(f.rows[0].state, "failed");
    assert.equal(f.rows[0].next_retry_at, null);
    assert.equal(await readFile(blocker, "utf8"), "owned fixture");
  });

test("#32 recovery acknowledgement is scoped to the requested worker",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t);
    const batch = randomUUID();
    Object.assign(f.rows[0], { state: "sending", attempts: 1, batch_id: batch });
    f.rows.push({ ...f.rows[0], id: 2, agent: "other-worker" });
    await f.receipts.record(batch, [1], Date.now());
    await f.recover();
    assert.equal(f.rows[0].state, "sent");
    assert.equal(f.rows[1].state, "sending");
  });

test("#32 uncertain recovery also leaves other workers untouched", async (t) => {
  const f = await fixture(t);
  const batch = randomUUID();
  Object.assign(f.rows[0], { state: "sending", attempts: 1, batch_id: batch });
  f.rows.push({ ...f.rows[0], id: 2, agent: "other-worker" });
  await f.recover();
  assert.equal(f.rows[0].state, "failed");
  assert.equal(f.rows[1].state, "sending");
});

test("#32 a receipt for different event IDs is not accepted",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t);
    const batch = randomUUID();
    Object.assign(f.rows[0], { state: "sending", attempts: 1, batch_id: batch });
    await f.receipts.record(batch, [999], Date.now());
    await f.recover();
    assert.equal(f.rows[0].state, "failed");
    assert.match(f.rows[0].last_error, /does not match/);
  });

// The pre-receipt router (main before #32) recovered with exactly this statement.
const LEGACY_RECOVER_SENDING_SQL = `UPDATE events
         SET state='pending',
             last_error = COALESCE(last_error, 'recovered from sending on boot')
       WHERE agent = ? AND state = 'sending'`;

test("#32 rollback after one new recovery pass gives the legacy router nothing to replay",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t, { failSent: 2 });
    await f.makeDispatcher().dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
    const uncertain = { ...f.rows[0], id: 2, state: "sending", batch_id: randomUUID() };
    f.rows.push(uncertain);
    assert.equal(f.rows[0].state, "sending", "completed turn should still await acknowledgement");
    f.recoverDatabase();
    await f.recover(); // The documented drain step, run by the new router before rollback.
    assert.equal(f.rows.filter((row) => row.state === "sending").length, 0);
    // Roll back: the legacy router's boot recovery and retry eligibility.
    await f.store.pool.query(LEGACY_RECOVER_SENDING_SQL, ["worker"]);
    assert.deepEqual(f.rows.map((row) => row.state), ["sent", "failed"]);
    const legacyRetryEligible = (row) => ["failed", "retrying"].includes(row.state)
      && row.next_retry_at !== null && row.next_retry_at !== undefined;
    assert.equal(f.rows.some(legacyRetryEligible), false);
    assert.equal(f.prompts.length, 1);
  });

test("#32 rolling back before the new recovery pass reopens replay (documented hazard)",
  { skip: !receiptModule }, async (t) => {
    const f = await fixture(t, { failSent: 2 });
    await f.makeDispatcher().dispatchSpecific(f.rows.map(({ id, payload }) => ({ id, payload })));
    assert.equal(f.rows[0].state, "sending");
    f.recoverDatabase();
    await f.store.pool.query(LEGACY_RECOVER_SENDING_SQL, ["worker"]);
    assert.equal(f.rows[0].state, "pending", "legacy recovery ignores the completion receipt");
  });
