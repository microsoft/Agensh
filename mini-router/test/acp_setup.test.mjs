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

async function fixture(t, { phase, saved = null, storeGet, storeSet, signal, reconnectBackoffMs } = {}) {
  const methods = [];
  let sessionCount = 0;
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
      async loadSession() {
        methods.push("session/load");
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
      get: storeGet ?? (async () => { methods.push("store/get"); return phase === "get" ? never() : saved; }),
      set: storeSet ?? (async () => { methods.push("store/set"); if (phase === "set") return never(); }),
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
  release(null);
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
    storeGet: async () => ++reads === 1 ? blocked : null,
  });
  t.after(() => release(null));
  assert.equal((await resultWithin(channel.connectOnce(), 350)).kind, "rejected");
  await channel.connectOnce();
  const connection = channel.connection;
  const socket = channel.socket;
  release("obsolete-session");
  await delay(30);
  assert.equal(channel.connection, connection);
  assert.equal(channel.socket, socket);
  assert.equal(channel.sessionId, "new-session-1");
  assert.equal(methods.includes("session/load"), false);
  assert.deepEqual(await channel.promptText("fixture-only"), { stopReason: "end_turn" });
});

test("#31 a late store write cannot replace a newer persisted session", async (t) => {
  let release;
  let stored = null;
  let writes = 0;
  const { channel } = await fixture(t, {
    storeGet: async () => stored,
    storeSet: async (id, previousId) => {
      if (++writes === 1) await new Promise((resolve) => { release = resolve; });
      if (stored !== previousId) return false;
      stored = id;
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
  assert.equal(stored, current);
  assert.equal(channel.sessionId, current);
  assert.equal(channel.connection, connection);
  assert.deepEqual(await channel.promptText("fixture-only"), { stopReason: "end_turn" });
});

test("#31 session persistence SQL conditionally publishes against the prior ID", async () => {
  const store = Object.create(EventStore.prototype);
  let stored = null;
  store.pool = { async query(sql, params) {
    if (sql.startsWith("INSERT IGNORE")) {
      assert.deepEqual(params.slice(0, 3), ["worker", "session", params[2]]);
      if (stored !== null) return [{ affectedRows: 0 }];
      stored = params[2];
      return [{ affectedRows: 1 }];
    }
    assert.match(sql, /WHERE agent = \? AND k = \? AND CAST\(v AS BINARY\) = CAST\(\? AS BINARY\)/);
    assert.deepEqual(params.slice(2, 4), ["worker", "session"]);
    if (stored !== params[4]) return [{ affectedRows: 0 }];
    stored = params[0];
    return [{ affectedRows: 1 }];
  } };
  assert.equal(await store.setSessionId("worker", "session", "new", null), true);
  assert.equal(await store.setSessionId("worker", "session", "obsolete", null), false);
  assert.equal(await store.setSessionId("worker", "session", "newer", "new"), true);
  assert.equal(await store.setSessionId("worker", "session", "obsolete", "new"), false);
  assert.equal(await store.setSessionId("worker", "session", "obsolete", "NEWER"), false);
  assert.equal(stored, "newer");
});

test("#31 a healthy restored session does not create or overwrite a session", async (t) => {
  const { channel, methods } = await fixture(t, { saved: "saved-session" });
  await channel.connectOnce();
  assert.equal(channel.sessionId, "saved-session");
  assert.equal(methods.includes("session/load"), true);
  assert.equal(methods.includes("session/new"), false);
  assert.equal(methods.includes("store/set"), false);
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
