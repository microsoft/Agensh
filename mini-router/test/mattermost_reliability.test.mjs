// Real local HTTP/WebSocket fixtures; storage failures use an in-memory stand-in.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { createServer as createTCPServer } from "node:net";
import { setTimeout as delay } from "node:timers/promises";
import { WebSocketServer } from "ws";
import { MattermostListener } from "../dist/listeners/mattermost/listener.js";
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

async function catchupFixture(t, posts, failAt) {
  const requests = [];
  const stored = new Set();
  const errors = [];
  let ingests = 0;
  const baseUrl = await listen(t, createServer((request, response) => {
    const url = new URL(request.url, "http://fixture");
    let result;
    if (url.pathname === "/api/v4/users/me") result = { id: "self" };
    else if (url.pathname === "/api/v4/users/me/teams") result = [{ id: "team" }];
    else if (url.pathname.endsWith("/channels")) result = [{ id: "c1", type: "O", name: "test" }];
    else if (url.pathname === "/api/v4/channels/c1/posts") {
      const since = Number(url.searchParams.get("since"));
      requests.push(since);
      result = { posts: Object.fromEntries(posts.filter((post) => post.create_at > since).map((post) => [post.id, post])) };
    } else { response.writeHead(404).end(); return; }
    response.setHeader("Content-Type", "application/json");
    response.end(JSON.stringify(result));
  }));
  const listener = new MattermostListener({
    agent: "worker", baseUrl, token: "dummy",
    state: { async ingest(event) {
      ingests += 1;
      if (ingests === failAt) throw new Error("injected durable ingest failure");
      if (stored.has(event.event_id)) return null;
      stored.add(event.event_id);
      return stored.size;
    } },
    onError: (error) => errors.push(error),
  });
  return { listener, requests, stored, errors };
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
  assert.equal(requests[2], timestamp + 100);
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
  assert.equal(requests[1], timestamp);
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
