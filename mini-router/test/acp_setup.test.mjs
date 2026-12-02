// Real ACP SDK traffic over a test-owned Unix socket or Windows named pipe.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:net";
import { randomUUID } from "node:crypto";
import { Readable, Writable } from "node:stream";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import * as acp from "@agentclientprotocol/sdk";
import { ACPSocketChannel } from "../dist/acp_socket_channel.js";
import { EventStore } from "../dist/state.js";

async function resultWithin(promise, milliseconds) {
  let timer;
  try {
    return await Promise.race([
      promise.then(() => ({ kind: "resolved" }), (error) => ({ kind: "rejected", error })),
      new Promise((resolve) => { timer = setTimeout(() => resolve({ kind: "pending" }), milliseconds); }),
    ]);
  } finally { clearTimeout(timer); }
}

async function fixture(
  t,
  { phase, saved = null, storeGet, storeSet, signal, reconnectBackoffMs, onLoadSession } = {},
) {
  const methods = [];
  let sessionCount = 0;
  let loadCount = 0;
  const sockets = new Set();
  const never = () => new Promise(() => {});
  const socketPath = process.platform === "win32"
    ? `\\\\.\\pipe\\agensh-acp-test-${process.pid}-${randomUUID()}`
    : join(tmpdir(), `agensh-acp-${randomUUID()}.sock`);
  const server = createServer((socket) => {
    sockets.add(socket);
    socket.once("close", () => sockets.delete(socket));
    new acp.AgentSideConnection(() => ({
      async initialize() {
        methods.push("initialize");
        return { protocolVersion: acp.PROTOCOL_VERSION, agentCapabilities: { loadSession: true } };
      },
      async newSession() {
        methods.push("session/new");
        sessionCount += 1;
        return phase === "new" ? never() : { sessionId: `new-session-${sessionCount}` };
      },
      async loadSession(params) {
        methods.push("session/load");
        if (onLoadSession) return onLoadSession(params, ++loadCount);
        if (phase === "load") return never();
        return {};
      },
      async prompt() { return { stopReason: "end_turn" }; },
      async cancel() {},
    }), acp.ndJsonStream(Writable.toWeb(socket), Readable.toWeb(socket)));
  });
  await new Promise((resolve) => server.listen(socketPath, resolve));
  const channel = new ACPSocketChannel({
    socketPath, cwd: "/test", stuckMs: 100, setupTimeoutMs: 100, signal, reconnectBackoffMs,
    sessionStore: {
      get: async () => {
        methods.push("store/get");
        if (storeGet) return storeGet();
        return phase === "get" ? never() : { sessionId: saved, updatedAt: saved === null ? null : "1" };
      },
      set: async (id, previous) => {
        methods.push("store/set");
        if (storeSet) return storeSet(id, previous);
        if (phase === "set") return never();
      },
    },
    onLog() {},
  });
  const previous = process.env.ACP_INIT_TIMEOUT_MS;
  process.env.ACP_INIT_TIMEOUT_MS = "100";
  t.after(async () => {
    await channel.close();
    for (const socket of sockets) socket.destroy();
    await new Promise((resolve) => server.close(resolve));
    if (previous === undefined) delete process.env.ACP_INIT_TIMEOUT_MS;
    else process.env.ACP_INIT_TIMEOUT_MS = previous;
  });
  return { channel, methods, sockets };
}

for (const phase of ["new", "load", "get", "set"]) {
  test(`#31 a blocked ${phase} phase cannot outlive the complete setup deadline`, async (t) => {
    const { channel, methods } = await fixture(t, { phase, saved: phase === "load" ? "saved-session" : null });
    const connection = channel.connectOnce();
    const result = await resultWithin(connection, 350);
    assert.equal(result.kind, "rejected", `setup remained ${result.kind}; phases=${methods.join(",")}`);
    assert.match(String(result.error), /setup|deadline|timed out|within/i);
    assert.equal(channel.sessionId, null);
    assert.equal(channel.connection, null);
    if (phase === "load") assert.equal(methods.includes("session/new"), false, "timeout must not start a fallback session");
  });
}

test("#31 late session-store completion cannot resurrect a timed-out connection", async (t) => {
  let release;
  const blocked = new Promise((resolve) => { release = resolve; });
  const { channel, methods } = await fixture(t, { storeGet: () => blocked });
  const result = await resultWithin(channel.connectOnce(), 350);
  release({ sessionId: null, updatedAt: null });
  await delay(30);
  assert.equal(result.kind, "rejected");
  assert.equal(channel.sessionId, null);
  assert.equal(channel.connection, null);
  assert.equal(methods.includes("session/new"), false);
});

test("#31 an old store read cannot overwrite a subsequent healthy connection", async (t) => {
  let release;
  let reads = 0;
  const blocked = new Promise((resolve) => { release = resolve; });
  const { channel, methods } = await fixture(t, {
    storeGet: async () => ++reads === 1 ? blocked : { sessionId: null, updatedAt: null },
  });
  t.after(() => release({ sessionId: null, updatedAt: null }));
  assert.equal((await resultWithin(channel.connectOnce(), 350)).kind, "rejected");
  await channel.connectOnce();
  const connection = channel.connection;
  const socket = channel.socket;
  release({ sessionId: "obsolete-session", updatedAt: "1" });
  await delay(30);
  assert.equal(channel.connection, connection);
  assert.equal(channel.socket, socket);
  assert.equal(channel.sessionId, "new-session-1");
  assert.equal(methods.includes("session/load"), false);
  assert.deepEqual(await channel.promptText("fixture-only"), { stopReason: "end_turn" });
});

test("#31 a late store write cannot replace a newer persisted session", async (t) => {
  let release;
  let stored = { sessionId: null, updatedAt: null };
  let writes = 0;
  const { channel } = await fixture(t, {
    storeGet: async () => stored,
    storeSet: async (id, previous) => {
      if (++writes === 1) await new Promise((resolve) => { release = resolve; });
      if (stored.sessionId !== previous.sessionId || stored.updatedAt !== previous.updatedAt) return false;
      const currentVersion = BigInt(stored.updatedAt ?? "0");
      stored = { sessionId: id, updatedAt: String(currentVersion + 1n) };
      return true;
    },
  });
  t.after(() => release?.());
  assert.equal((await resultWithin(channel.connectOnce(), 350)).kind, "rejected");
  await channel.connectOnce();
  const connection = channel.connection;
  const current = channel.sessionId;
  release();
  await delay(30);
  assert.equal(stored.sessionId, current);
  assert.equal(channel.sessionId, current);
  assert.equal(channel.connection, connection);
  assert.deepEqual(await channel.promptText("fixture-only"), { stopReason: "end_turn" });
});

test("#34 a successful restore fences a delayed stale store write", async (t) => {
  let release;
  let writes = 0;
  let stored = { sessionId: "saved-session", updatedAt: "1" };
  const { channel } = await fixture(t, {
    saved: "saved-session",
    onLoadSession: async (_params, count) => {
      if (count === 1) throw new Error("fixture transient restore failure");
      return {};
    },
    storeGet: async () => stored,
    storeSet: async (id, previous) => {
      if (++writes === 1) await new Promise((resolve) => { release = resolve; });
      if (stored.sessionId !== previous.sessionId || stored.updatedAt !== previous.updatedAt) return false;
      stored = { sessionId: id, updatedAt: String(BigInt(stored.updatedAt ?? "0") + 1n) };
      return true;
    },
  });
  t.after(() => release?.());
  assert.equal((await resultWithin(channel.connectOnce(), 350)).kind, "rejected");
  await channel.connectOnce();
  assert.equal(channel.sessionId, "saved-session");
  release();
  await delay(30);
  assert.equal(stored.sessionId, "saved-session");
  await channel.close();
  await channel.connectOnce();
  assert.equal(channel.sessionId, "saved-session");
});

test("#31 session persistence SQL conditionally publishes against the prior snapshot", async () => {
  const store = Object.create(EventStore.prototype);
  let stored = { sessionId: null, updatedAt: null };
  store.pool = { async query(sql, params) {
    if (sql.startsWith("INSERT IGNORE")) {
      assert.deepEqual(params.slice(0, 3), ["worker", "session", params[2]]);
      if (stored.sessionId !== null) return [{ affectedRows: 0 }];
      stored = { sessionId: params[2], updatedAt: String(params[3]) };
      return [{ affectedRows: 1 }];
    }
    assert.match(sql, /updated_at = GREATEST\(updated_at \+ 1, \?\)/);
    assert.match(sql, /WHERE agent = \? AND k = \? AND CAST\(v AS BINARY\) = CAST\(\? AS BINARY\) AND updated_at = CAST\(\? AS SIGNED\)/);
    assert.deepEqual(params.slice(2, 4), ["worker", "session"]);
    if (stored.sessionId !== params[4] || stored.updatedAt !== String(params[5])) return [{ affectedRows: 0 }];
    const nextVersion = BigInt(stored.updatedAt ?? "0") + 1n;
    const proposed = BigInt(params[1]);
    stored = { sessionId: params[0], updatedAt: String(nextVersion > proposed ? nextVersion : proposed) };
    return [{ affectedRows: 1 }];
  } };
  assert.equal(await store.setSessionId("worker", "session", "new", { sessionId: null, updatedAt: null }), true);
  assert.equal(await store.setSessionId("worker", "session", "obsolete", { sessionId: null, updatedAt: null }), false);
  const firstVersion = stored.updatedAt;
  assert.equal(await store.setSessionId("worker", "session", "newer", { sessionId: "new", updatedAt: firstVersion }), true);
  assert.equal(await store.setSessionId("worker", "session", "obsolete", { sessionId: "new", updatedAt: firstVersion }), false);
  assert.equal(await store.setSessionId("worker", "session", "obsolete", { sessionId: "NEWER", updatedAt: stored.updatedAt }), false);
  assert.equal(stored.sessionId, "newer");
});

test("#34 getSessionSnapshot returns nulls for missing rows", async () => {
  const store = Object.create(EventStore.prototype);
  store.pool = { async query() { return [[]]; } };
  assert.deepEqual(await store.getSessionSnapshot("worker", "session"), { sessionId: null, updatedAt: null });
});

test("#34 getSessionSnapshot preserves exact token strings above JS safe integer range", async () => {
  const store = Object.create(EventStore.prototype);
  const large = "9007199254740993";
  store.pool = { async query() { return [[{ v: "saved-session", updated_at: large }]]; } };
  assert.deepEqual(
    await store.getSessionSnapshot("worker", "session"),
    { sessionId: "saved-session", updatedAt: large },
  );
});

test("#34 getSessionSnapshot rejects invalid or unsafe tokens", async () => {
  const store = Object.create(EventStore.prototype);
  store.pool = { async query() { return [[{ v: "saved-session", updated_at: "invalid-token" }]]; } };
  await assert.rejects(() => store.getSessionSnapshot("worker", "session"), /not an integer/i);
  store.pool = { async query() { return [[{ v: "saved-session", updated_at: Number.MAX_SAFE_INTEGER + 2 }]]; } };
  await assert.rejects(() => store.getSessionSnapshot("worker", "session"), /not a safe integer/i);
  store.pool = { async query() { return [[{ v: "saved-session", updated_at: null }]]; } };
  await assert.rejects(() => store.getSessionSnapshot("worker", "session"), /invalid type/i);
});

test("#34 session snapshot updates stay monotonic under a frozen wall clock", async () => {
  const store = Object.create(EventStore.prototype);
  let stored = { sessionId: "saved-session", updatedAt: "42" };
  store.pool = { async query(sql, params) {
    assert.match(sql, /updated_at = GREATEST\(updated_at \+ 1, \?\)/);
    assert.match(sql, /updated_at = CAST\(\? AS SIGNED\)/);
    if (stored.sessionId !== params[4] || stored.updatedAt !== String(params[5])) return [{ affectedRows: 0 }];
    const nextVersion = BigInt(stored.updatedAt) + 1n;
    const proposed = BigInt(params[1]);
    stored = { sessionId: params[0], updatedAt: String(nextVersion > proposed ? nextVersion : proposed) };
    return [{ affectedRows: 1 }];
  } };
  const originalNow = Date.now;
  Date.now = () => 42;
  try {
    assert.equal(await store.setSessionId(
      "worker",
      "session",
      "saved-session",
      { sessionId: "saved-session", updatedAt: "42" },
    ), true);
    assert.equal(stored.updatedAt, "43");
    assert.equal(await store.setSessionId(
      "worker",
      "session",
      "saved-session",
      { sessionId: "saved-session", updatedAt: "43" },
    ), true);
    assert.equal(stored.updatedAt, "44");
  } finally {
    Date.now = originalNow;
  }
});

test("#34 session snapshot comparisons preserve exact BIGINT tokens", async () => {
  const store = Object.create(EventStore.prototype);
  const initialToken = "9007199254740993";
  const advancedToken = "9007199254740994";
  let stored = { sessionId: "saved-session", updatedAt: initialToken };
  store.pool = { async query(sql, params) {
    assert.match(sql, /updated_at = CAST\(\? AS SIGNED\)/);
    if (stored.sessionId !== params[4] || stored.updatedAt !== String(params[5])) return [{ affectedRows: 0 }];
    stored = { sessionId: params[0], updatedAt: advancedToken };
    return [{ affectedRows: 1 }];
  } };
  assert.equal(await store.setSessionId(
    "worker",
    "session",
    "saved-session",
    { sessionId: "saved-session", updatedAt: initialToken },
  ), true);
  assert.equal(await store.setSessionId(
    "worker",
    "session",
    "saved-session",
    { sessionId: "saved-session", updatedAt: initialToken },
  ), false);
});

test("#34 session persistence requires a snapshot token when a prior session exists", async () => {
  const store = Object.create(EventStore.prototype);
  store.pool = { async query() { throw new Error("should not execute SQL without a snapshot token"); } };
  await assert.rejects(
    () => store.setSessionId("worker", "session", "next", { sessionId: "saved-session", updatedAt: null }),
    /snapshot token is required/i,
  );
});

test("#31 a healthy restored session re-publishes a fenced session snapshot", async (t) => {
  const { channel, methods } = await fixture(t, { saved: "saved-session" });
  await channel.connectOnce();
  assert.equal(channel.sessionId, "saved-session");
  assert.equal(methods.includes("session/load"), true);
  assert.equal(methods.includes("session/new"), false);
  assert.equal(methods.includes("store/set"), true);
});

test("#31 exhausted reconnect attempts do not sleep after the last failure", async (t) => {
  const { channel } = await fixture(t, { reconnectBackoffMs: [5, 60_000] });
  assert.ok(Object.hasOwn(channel, "connectAbort"), "bounded reconnect cancellation is absent");
  let attempts = 0;
  channel.connectOnce = async () => { attempts += 1; throw new Error("injected dial failure"); };
  const result = await resultWithin(channel.connectWithBackoff(), 250);
  assert.equal(result.kind, "rejected", "last failed attempt entered an unnecessary backoff");
  assert.equal(attempts, 2);
});

test("#31 abort interrupts reconnect backoff promptly", async (t) => {
  const controller = new AbortController();
  const { channel } = await fixture(t, { signal: controller.signal, reconnectBackoffMs: [5000, 5000] });
  assert.ok(Object.hasOwn(channel, "connectAbort"), "bounded reconnect cancellation is absent");
  channel.connectOnce = async () => { throw new Error("injected dial failure"); };
  const connection = channel.connectWithBackoff();
  await delay(20);
  controller.abort();
  assert.equal((await resultWithin(connection, 200)).kind, "rejected");
});
