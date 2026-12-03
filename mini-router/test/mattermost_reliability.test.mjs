// Real local HTTP/WebSocket fixtures; storage failures use an in-memory stand-in.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createServer as createTCPServer } from "node:net";
import { setTimeout as delay } from "node:timers/promises";
import { WebSocketServer } from "ws";
import { CATCHUP_OVERLAP_MS, MattermostListener } from "../dist/listeners/mattermost/listener.js";
import { MattermostWS } from "../dist/listeners/mattermost/ws.js";

async function listen(t, server) {
  const sockets = new Set();
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.once("close", () => sockets.delete(socket));
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    for (const socket of sockets) socket.destroy();
    await new Promise((resolve) => server.close(resolve));
  });
  return `http://127.0.0.1:${server.address().port}`;
}

async function resultWithin(promise, milliseconds) {
  let timer;
  try {
    return await Promise.race([
      promise.then(() => ({ kind: "closed" }), (error) => ({ kind: "error", error })),
      new Promise((resolve) => { timer = setTimeout(() => resolve({ kind: "pending" }), milliseconds); }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

// options.cursors: durable cursor map shared across listeners (a restart);
// options.serverNow: the server clock reported in the HTTP Date header.
async function catchupFixture(t, posts, failAt, options = {}) {
  const requests = [];
  const stored = options.stored ?? new Set();
  const cursors = options.cursors ?? new Map();
  const errors = [];
  let ingests = 0;
  const baseUrl = await listen(t, createServer((request, response) => {
    if (options.down?.()) { response.writeHead(503).end(); return; }
    if (options.serverNow) response.setHeader("Date", new Date(options.serverNow()).toUTCString());
    const url = new URL(request.url, "http://fixture");
    let result;
    if (url.pathname === "/api/v4/users/me") result = { id: "self" };
    else if (url.pathname === "/api/v4/system/ping") result = { status: "OK" };
    else if (url.pathname === "/api/v4/users/me/teams") result = [{ id: "team" }];
    else if (url.pathname.endsWith("/channels")) result = [{ id: "c1", type: "O", name: "test" }];
    else if (url.pathname === "/api/v4/channels/c1/posts") {
      const since = Number(url.searchParams.get("since"));
      requests.push(since);
      // Like Mattermost, `since` is exclusive and matches the latest change.
      result = { posts: Object.fromEntries(posts.filter((post) => (post.update_at ?? post.create_at) > since)
        .map((post) => [post.id, post])) };
    } else { response.writeHead(404).end(); return; }
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify(result));
  }));
  const listener = new MattermostListener({
    agent: "worker", baseUrl, token: "dummy",
    ...(options.initialLookbackMs !== undefined ? { initialLookbackMs: options.initialLookbackMs } : {}),
    state: { async ingest(event) {
      ingests += 1;
      if (ingests === failAt) throw new Error("injected durable ingest failure");
      if (stored.has(event.event_id)) return null;
      stored.add(event.event_id);
      return stored.size;
    },
    async getCursor(agent, source) { return cursors.get(`${agent}/${source}`) ?? null; },
    async setCursor(agent, source, cursor) { cursors.set(`${agent}/${source}`, cursor); } },
    onError: (error) => errors.push(error),
  });
  return { listener, requests, stored, errors, cursors };
}

function post(id, time) {
  return { id, create_at: time, edit_at: 0, user_id: "peer", channel_id: "c1", message: id };
}

test("#29 a failed durable ingest is retried by the next catch-up", async (t) => {
  const timestamp = Date.now() - 1000;
  const { listener, requests, stored, errors } = await catchupFixture(t, [post("p1", timestamp)], 1);
  await listener.pollOnce();
  await listener.pollOnce();
  assert.equal(errors.length, 1);
  assert.equal(stored.size, 1, "the failed post was skipped instead of retried");
  assert.equal(requests.length, 2);
  assert.ok(requests[1] < timestamp, `second since=${requests[1]} skipped timestamp=${timestamp}`);
});

test("#29 a later failure does not commit an earlier high timestamp", async (t) => {
  const timestamp = Date.now() - 1000;
  const { listener, requests, stored } = await catchupFixture(t,
    [post("newer", timestamp + 100), post("older", timestamp)], 2);
  await listener.pollOnce();
  await listener.pollOnce();
  assert.equal(stored.size, 2);
  assert.ok(requests[1] < timestamp);
  await listener.pollOnce();
  assert.equal(stored.size, 2, "durable deduplication must absorb the repeated page");
  assert.equal(requests[2], timestamp + 100 - CATCHUP_OVERLAP_MS);
});

test("#29 a failed first poll pins its initial lookback boundary", async (t) => {
  const originalNow = Date.now;
  let now = originalNow();
  Date.now = () => now;
  t.after(() => { Date.now = originalNow; });
  const timestamp = now - 10 * 60_000 + 1;
  const { listener, requests, stored } = await catchupFixture(t, [post("boundary", timestamp)], 1);
  await listener.pollOnce();
  now += 10_000;
  await listener.pollOnce();
  assert.equal(stored.size, 1);
  assert.equal(requests[0], requests[1]);
});

test("#29 intentionally ignored self-posts still permit catch-up progress", async (t) => {
  const timestamp = Date.now() - 1000;
  const { listener, requests, stored, errors } = await catchupFixture(t,
    [{ ...post("self-post", timestamp), user_id: "self" }], 1);
  await listener.pollOnce();
  await listener.pollOnce();
  assert.equal(stored.size, 0);
  assert.equal(errors.length, 0);
  assert.equal(requests[1], timestamp - CATCHUP_OVERLAP_MS);
});

const MINUTE = 60_000;
const durable = (cursors) => Number(cursors.get("worker/mattermost"));

test("#35 a restarted router resumes from the durable cursor", async (t) => {
  const timestamp = Date.now() - 5 * MINUTE;
  const posts = [post("before", timestamp)];
  const cursors = new Map();
  const stored = new Set();
  const first = await catchupFixture(t, posts, 0, { cursors, stored });
  await first.listener.pollOnce();
  assert.equal(durable(cursors), timestamp);
  posts.push(post("during-restart", timestamp + MINUTE));
  const second = await catchupFixture(t, posts, 0, { cursors, stored });
  await second.listener.pollOnce();
  assert.equal(second.requests[0], timestamp - CATCHUP_OVERLAP_MS, "a fresh process reloads the cursor");
  assert.deepEqual([...stored].length, 2);
  assert.equal(durable(cursors), timestamp + MINUTE);
});

test("#35 an outage longer than ten minutes recovers every post after the cursor", async (t) => {
  const now = Date.now();
  const cursors = new Map([["worker/mattermost", String(now - 30 * MINUTE)]]);
  const { listener, stored } = await catchupFixture(t,
    [post("old", now - 25 * MINUTE), post("eleven", now - 11 * MINUTE), post("recent", now - MINUTE)], 0, { cursors });
  await listener.pollOnce();
  assert.equal(stored.size, 3, "posts older than the fixed lookback were dropped");
});

test("#35 a router clock ahead of the server does not hide recent posts", async (t) => {
  const realNow = Date.now;
  const serverTime = realNow();
  Date.now = () => serverTime + 60 * MINUTE;
  t.after(() => { Date.now = realNow; });
  const { listener, stored, cursors } = await catchupFixture(t, [post("recent", serverTime - MINUTE)], 0,
    { serverNow: () => serverTime });
  await listener.pollOnce();
  assert.equal(stored.size, 1, "the first window followed the router's skewed clock");
  assert.ok(durable(cursors) <= serverTime, "the durable cursor must come from server time");
});

test("#35 re-reading the overlap creates no duplicate durable events", async (t) => {
  const timestamp = Date.now() - MINUTE;
  const { listener, requests, stored } = await catchupFixture(t,
    [post("a", timestamp - 1000), post("b", timestamp)], 0);
  await listener.pollOnce();
  await listener.pollOnce();
  assert.ok(requests[1] < timestamp, "the second poll re-reads the overlap");
  assert.equal(stored.size, 2);
});

test("#35 posts sharing the cursor's millisecond are all ingested", async (t) => {
  const timestamp = Date.now() - MINUTE;
  const posts = [post("first", timestamp)];
  const { listener, stored, cursors } = await catchupFixture(t, posts, 0);
  await listener.pollOnce();
  assert.equal(durable(cursors), timestamp);
  posts.push(post("same-millisecond", timestamp)); // committed after the first read
  await listener.pollOnce();
  assert.equal(stored.size, 2, "an exclusive since at the cursor skipped a peer post");
});

test("#35 a failed ingest does not publish the new durable cursor", async (t) => {
  const timestamp = Date.now() - MINUTE;
  const cursors = new Map([["worker/mattermost", String(timestamp - 5 * MINUTE)]]);
  const { listener, errors } = await catchupFixture(t,
    [post("ok", timestamp - 1000), post("fails", timestamp)], 2, { cursors });
  await listener.pollOnce();
  assert.equal(errors.length, 1);
  assert.equal(durable(cursors), timestamp - 5 * MINUTE);
});

test("#35 edits advance the cursor by their update time", async (t) => {
  const timestamp = Date.now() - 5 * MINUTE;
  const { listener, cursors } = await catchupFixture(t,
    [{ ...post("edited", timestamp), edit_at: timestamp + MINUTE, update_at: timestamp + MINUTE }], 0);
  await listener.pollOnce();
  assert.equal(durable(cursors), timestamp + MINUTE);
});

test("#30 a peer that never upgrades the WebSocket hits a handshake deadline", async (t) => {
  const baseUrl = await listen(t, createTCPServer(() => {}));
  const controller = new AbortController();
  const client = new MattermostWS({
    baseUrl, token: "dummy", onEvent() {}, handshakeTimeoutMs: 40,
  });
  const connection = client.connectOnce(controller.signal);
  t.after(() => controller.abort());
  const result = await resultWithin(connection, 350);
  assert.equal(result.kind, "error", "accepted TCP connection left WebSocket setup pending");
  assert.match(String(result.error), /handshake|opening|timed out/i);
});

test("#30 a silent established peer without pongs is disconnected", async (t) => {
  const server = createServer();
  const wss = new WebSocketServer({ server, autoPong: false });
  const baseUrl = await listen(t, server);
  t.after(() => { for (const socket of wss.clients) socket.terminate(); wss.close(); });
  const controller = new AbortController();
  let connected;
  const ready = new Promise((resolve) => { connected = resolve; });
  const client = new MattermostWS({
    baseUrl, token: "dummy", onEvent() {}, onConnect: connected,
    handshakeTimeoutMs: 100, heartbeatIntervalMs: 15, livenessTimeoutMs: 60,
  });
  const connection = client.connectOnce(controller.signal);
  t.after(() => controller.abort());
  await ready;
  const result = await resultWithin(connection, 350);
  assert.equal(result.kind, "error", "ping frames alone did not detect the silent peer");
  assert.match(String(result.error), /liveness|pong|silent|unresponsive/i);
});

test("#30 pongs keep a healthy connection alive and abort closes it promptly", async (t) => {
  const server = createServer();
  const wss = new WebSocketServer({ server });
  const baseUrl = await listen(t, server);
  t.after(() => { for (const socket of wss.clients) socket.terminate(); wss.close(); });
  const controller = new AbortController();
  let connected;
  const ready = new Promise((resolve) => { connected = resolve; });
  const client = new MattermostWS({
    baseUrl, token: "dummy", onEvent() {}, onConnect: connected,
    heartbeatIntervalMs: 15, livenessTimeoutMs: 60,
  });
  const connection = client.connectOnce(controller.signal);
  await ready;
  await delay(120);
  assert.equal((await resultWithin(connection, 20)).kind, "pending");
  controller.abort();
  assert.equal((await resultWithin(connection, 200)).kind, "closed");
});

test("#35 a first poll during a server outage does not pin the cursor to the local clock", async (t) => {
  const realNow = Date.now;
  const serverTime = realNow();
  Date.now = () => serverTime + 60 * MINUTE; // router an hour ahead
  t.after(() => { Date.now = realNow; });
  let down = true;
  const { listener, stored, cursors } = await catchupFixture(t, [post("recent", serverTime - MINUTE)], 0,
    { serverNow: () => serverTime, down: () => down });
  await assert.rejects(listener.pollOnce());
  down = false;
  await listener.pollOnce();
  assert.equal(stored.size, 1, "the outage pinned the window to the skewed local clock");
  assert.ok(durable(cursors) <= serverTime, "a cursor ahead of the server was persisted");
});

test("#35 a fractional lookback still stores a cursor that resumes after restart", async (t) => {
  const cursors = new Map();
  const first = await catchupFixture(t, [], 0, { cursors, initialLookbackMs: 600_000.5 });
  await first.listener.pollOnce();
  const saved = cursors.get("worker/mattermost");
  assert.match(saved, /^\d+$/);
  const second = await catchupFixture(t, [], 0, { cursors });
  await second.listener.pollOnce();
  assert.equal(second.requests[0], Number(saved) - CATCHUP_OVERLAP_MS, "restart did not resume the cursor");
});
