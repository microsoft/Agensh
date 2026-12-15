/**
 * Wire one worker's durable event queue, service listeners and ACP dispatcher.
 * The router delivers activity; the agent prompt defines how agents cooperate.
 */
import { EventStore } from "./state.ts";
import { Dispatcher } from "./dispatcher.ts";
import { DeliveryReceipts } from "./delivery_receipts.ts";
import { join } from "node:path";
import { ACPSocketChannel } from "./acp_socket_channel.ts";
import { GiteaListener } from "./listeners/gitea/listener.ts";
import { GiteaFormAuth } from "./gitea_form_auth.ts";
import { MattermostListener } from "./listeners/mattermost/listener.ts";
import { isKickoff } from "./listeners/mattermost/notification.ts";
import { BoardClient, parseBoardIds } from "./board_client.ts";
import { createServer } from "node:http";
import { sleep } from "./runtime.ts";

interface Env {
  agent: string;
  giteaHost: string;
  mysqlDsn: string;
  secretServiceUrl: string;
  secretAuth: string;
  acpSocketPath: string;
  listenPort: number;
  retrySweepMs: number;
  kickoffWaitMs: number;
  kickoffSender?: string;
  mattermostHost?: string;
  boardServiceUrl?: string;
  boardIds: string[];
}

function readEnv(): Env {
  const agent = required("AGENT_NAME");
  // How long a fresh session's queue waits for its kickoff, which runners send within seconds of
  // starting a worker; 0 delivers events as they come.
  const kickoffWaitMs = Number(process.env.KICKOFF_WAIT_MS || "300000");
  if (!Number.isFinite(kickoffWaitMs) || kickoffWaitMs < 0) {
    throw new Error("KICKOFF_WAIT_MS must be a nonnegative number of milliseconds");
  }
  const listenPort = Number(process.env.MINI_ROUTER_PORT || "8645");
  if (!Number.isInteger(listenPort) || listenPort < 0 || listenPort > 65535) {
    throw new Error("MINI_ROUTER_PORT must be a port number (0: any free one)");
  }
  // An empty or zero interval would make the retry sweeper a tight loop.
  const retrySweepMs = Number(process.env.RETRY_SWEEP_MS || "30000");
  if (!Number.isFinite(retrySweepMs) || retrySweepMs < 100) {
    throw new Error("RETRY_SWEEP_MS must be at least 100 milliseconds");
  }
  return {
    agent,
    giteaHost: required("GITEA_HOST"),
    mysqlDsn: required("MYSQL_DSN"),
    secretServiceUrl: required("SECRET_SERVICE_URL"),
    secretAuth: required("SECRET_SERVICE_INTERNAL_AUTH"),
    acpSocketPath: process.env.ACP_SOCKET_PATH ?? "/var/run/acp/agent.sock",
    listenPort,
    retrySweepMs,
    kickoffWaitMs,
    ...(process.env.KICKOFF_SENDER ? { kickoffSender: process.env.KICKOFF_SENDER } : {}),
    ...(process.env.MATTERMOST_HOST ? { mattermostHost: process.env.MATTERMOST_HOST } : {}),
    ...(process.env.BOARD_SERVICE_URL ? { boardServiceUrl: process.env.BOARD_SERVICE_URL } : {}),
    boardIds: parseBoardIds(process.env.BOARD_IDS),
  };
}

function required(name: string): string {
  const v = process.env[name];
  if (!v) {
    throw new Error(`missing env ${name}`);
  }
  return v;
}

interface WorkerIdentity {
  username: string;
  password: string;
  gitea_token: string;
  mattermost_token: string;
  wake_created_at?: number;
  wake_post_id?: string;
  retired?: boolean;
  unreplaced?: string;
}

async function workerIdentity(env: Env, turnId?: string): Promise<WorkerIdentity> {
  const path = `/identities/${encodeURIComponent(env.agent)}` + (turnId ? "/rotate" : "");
  const response = await fetch(env.secretServiceUrl.replace(/\/$/, "") + path, {
    method: turnId ? "POST" : "GET",
    headers: { "X-Internal-Auth": env.secretAuth, "Content-Type": "application/json" },
    ...(turnId ? { body: JSON.stringify({ turn_id: turnId }) } : {}),
    signal: AbortSignal.timeout(120_000),
  });
  if (!response.ok) {
    // What the identity service said, so that a refusal (4xx) can be told from an outage (5xx) in the log.
    const said = (await response.text().catch(() => "")).replace(/\s+/g, " ").slice(0, 300);
    throw new Error(`worker identity ${path} -> ${response.status}${said ? `: ${said}` : ""}`);
  }
  return await response.json() as WorkerIdentity;
}

async function main(): Promise<void> {
  const env = readEnv();
  const log = (lvl: string, msg: string, extra?: unknown) => {
    const t = new Date().toISOString();
    console.error(`[mini-router ${env.agent}] ${t} ${lvl} ${msg}`, extra ?? "");
  };
  log("info", `boot agent=${env.agent}`);

  // The router is its container's first process, which is sent no signal it does not handle:
  // without this, stopping a router that is starting up or inactive takes the whole grace period.
  let shutdown = (): void => process.exit(0);
  process.on("SIGTERM", () => {
    log("info", "SIGTERM received; shutting down");
    shutdown();
  });

  const identity = await workerIdentity(env);
  if (identity.retired) {
    const closed = identity.unreplaced === "quick_retirement";
    log("info", closed
      ? "replacement retired soon after its kickoff and is not replaced; inactive until the slot is reopened"
      : identity.unreplaced === "terminated"
        ? "worker terminated by a skill and not replaced; remaining inactive"
        : "worker retired after refresh cutoff; remaining inactive");
    createServer((_req, res) => res.end(JSON.stringify({ agent: env.agent, active: false })))
      .listen(env.listenPort, "0.0.0.0");
    if (closed) {
      for (;;) {
        await new Promise((resolve) => setTimeout(resolve, 15_000));
        try {
          if (!(await workerIdentity(env)).retired) {
            log("info", "slot reopened; restarting with its new account");
            process.exit(0);
          }
        } catch (error) {
          log("warn", "could not read the slot's identity", error);
        }
      }
    }
    await new Promise<void>(() => {});
  }
  const token = identity.gitea_token;
  const store = new EventStore(env.mysqlDsn, identity.username, (msg) => log("warn", msg));
  await store.ensureSchema();
  // The queue is cleared once per account, so a router restart keeps the events it holds.
  await store.resetWorkerQueues(env.agent, identity.username, identity.wake_created_at ?? 0, env.boardIds);
  const groupMessageDirectory = "/opt/data/home/group-messages";
  const receipts = new DeliveryReceipts(join(groupMessageDirectory, ".delivery-receipts"));
  const recovered = await store.recoverSending(env.agent, receipts);
  const session = await store.sessionStarted(env.agent);
  if (recovered.completed) log("info", `reconciled ${recovered.completed} completed delivery rows without replay`);
  if (recovered.uncertain) log("warn",
    `${recovered.uncertain} delivery rows were in flight when the router stopped; delivered again with a notice`);
  if (recovered.cleanupFailed) log("warn", `${recovered.cleanupFailed} stale completion receipts could not be removed`);

  const ctrl = new AbortController();
  const channel = new ACPSocketChannel({
    socketPath: env.acpSocketPath,
    cwd: process.env.AGENT_WORKSPACE || "/work",
    onLog: (lvl, msg, err) => log(`acp.${lvl}`, msg, err),
    sessionStore: {
      get: (turnId) => store.getSessionSnapshot(env.agent, `acp_session:${turnId}`),
      set: (turnId, sessionId, previous) => store.setSessionId(
        env.agent, `acp_session:${turnId}`, sessionId, previous),
    },
    signal: ctrl.signal,
  });
  if (recovered.uncertain) {
    channel.addNotice("[system] The router restarted while it was delivering some events to you; they are " +
      "delivered again, and your previous turn may already have handled them: check the repository, the board " +
      "and the chat before you act on an event a second time.");
  }

  const board = new BoardClient({
    ...(env.boardServiceUrl ? { baseUrl: env.boardServiceUrl } : {}),
    agent: env.agent,
    boardIds: env.boardIds,
    log: (lvl, msg, err) => log(lvl, `[board] ${msg}`, err),
  });
  if (board.enabled) {
    log(
      "info",
      `shared context ON: url=${env.boardServiceUrl} boards=${env.boardIds.join(",")}`,
    );
  }

  // A session that has had no prompt starts with its kickoff: the runner's direct message, or
  // the wake post the identity service recorded for a replacement account. The wait is counted
  // from the account's first start, so router restarts do not extend it.
  const kickoffWaitMs = session.started || !env.mattermostHost ? 0 : Math.max(0, env.kickoffWaitMs - session.ageMs);
  if (kickoffWaitMs > 0) log("info", `holding events for the kickoff, for up to ${Math.round(kickoffWaitMs / 1000)}s`);
  const dispatcher = new Dispatcher({
    agent: env.agent,
    username: identity.username,
    ...(kickoffWaitMs > 0 ? {
      kickoff: {
        isKickoff: (payload) => isKickoff(payload, {
          ...(identity.wake_post_id ? { postId: identity.wake_post_id } : {}),
          ...(env.kickoffSender ? { sender: env.kickoffSender } : {}),
        }),
        waitMs: kickoffWaitMs,
      },
    } : {}),
    onWorkerRestart: async (request: { id: string; reason: string }) => {
      const replacement = await workerIdentity(env, request.id);
      if (replacement.retired || replacement.username !== identity.username) {
        // Compose restarts the sidecar with fresh credentials. Initial and
        // replacement workers receive the same ordinary task DM.
        process.exit(0);
      }
    },
    groupMessageDirectory,
    receipts,
    state: store,
    channel,
    board,
    onLog: (e) => log(e.level, e.msg, e.err),
  });

  const password = identity.password;
  const auth = new GiteaFormAuth({
    baseUrl: env.giteaHost,
    username: identity.username,
    password,
  });
  const listener = new GiteaListener({
    agent: env.agent,
    state: store,
    baseUrl: env.giteaHost,
    token,
    auth,
    ...(process.env.HUMAN_USERNAME ? { human: process.env.HUMAN_USERNAME } : {}),
    ...(process.env.EVENT_CONTEXT ? { eventContext: process.env.EVENT_CONTEXT } : {}),
    onIngest: (n) => {
      log("info", `ingested ${n} events; waking dispatcher`);
      dispatcher.wake();
    },
  });

  const tasks: Promise<void>[] = [];
  tasks.push(dispatcher.runForever().catch((e) => log("error", "dispatcher exited", e)));
  tasks.push(
    listener.runPolling({
      signal: ctrl.signal,
      onError: (e) => { if (!ctrl.signal.aborted) log("error", "listener err", e); },
    }).catch((e) => log("error", "listener exited", e)),
  );
  tasks.push(retrySweeperLoop(env.agent, store, dispatcher, env.retrySweepMs, ctrl.signal, log).catch((e) => log("error", "retry sweeper exited", e)));

  let mmListener: MattermostListener | null = null;
  if (env.mattermostHost) {
    try {
      const mmToken = identity.mattermost_token;
      log("info", `mattermost token fetched len=${mmToken.length}`);
      mmListener = new MattermostListener({
        agent: env.agent,
        username: identity.username,
        ...(identity.wake_created_at ? { historySinceMs: identity.wake_created_at } : {}),
        state: store,
        baseUrl: env.mattermostHost,
        token: mmToken,
        ...(process.env.HUMAN_USERNAME ? { human: process.env.HUMAN_USERNAME } : {}),
        ...(process.env.EVENT_CONTEXT ? { eventContext: process.env.EVENT_CONTEXT } : {}),
        ...(process.env.MATTERMOST_CATCHUP_LOOKBACK_MS
          ? { initialLookbackMs: Number(process.env.MATTERMOST_CATCHUP_LOOKBACK_MS) } : {}),
        onIngest: (n) => {
          log("info", `mattermost ingested ${n} events; waking dispatcher`);
          dispatcher.wake();
        },
        onError: (e) => { if (!ctrl.signal.aborted) log("warn", "mattermost listener err", e); },
      });
      tasks.push(
        mmListener.run({ signal: ctrl.signal })
          .catch((e) => log("error", "mattermost listener exited", e)),
      );
    } catch (e) {
      log("warn", `mattermost listener disabled: ${(e as Error).message}`);
    }
  }

  const server = createServer(async (req, res) => {
    try {
      if (req.url === "/healthz") {
        // Health reflects the Gitea SSE connection, not model or turn progress.
        const sse = listener.sse;
        const ok = !!sse?.connected;
        res.statusCode = ok ? 200 : 503;
        res.end(JSON.stringify({ agent: env.agent, sse_connected: ok }));
        return;
      }
      res.statusCode = 404;
      res.end("not found");
    } catch (e) {
      res.statusCode = 500;
      res.end(String((e as Error).message));
    }
  });
  await new Promise<void>((resolve) => server.listen(env.listenPort, "0.0.0.0", () => resolve()));
  log("info", `http listening on :${env.listenPort}`);

  process.on("uncaughtException", (e) => {
    log("error", "uncaughtException", e);
    process.exit(1);
  });
  process.on("unhandledRejection", (e) => {
    log("error", "unhandledRejection", e);
    process.exit(1);
  });
  shutdown = () => {
    ctrl.abort();
    server.close();
    setTimeout(() => process.exit(0), 5000).unref();
  };

  await Promise.race(tasks);
  // The listeners end when shutdown is requested; the next start's recovery settles a turn
  // that was still in flight.
  if (ctrl.signal.aborted) process.exit(0);
  log("error", "a primary loop exited; this is fatal");
  process.exit(1);
}

async function retrySweeperLoop(
  agent: string,
  store: EventStore,
  dispatcher: Dispatcher,
  intervalMs: number,
  signal: AbortSignal,
  log: (lvl: string, msg: string, extra?: unknown) => void,
): Promise<void> {
  while (!signal.aborted) {
    try {
      const claimed = await store.claimRetryReady(agent);
      if (claimed.length > 0) {
        log("info", `retry sweep: ${claimed.length} events`);
        await dispatcher.dispatchSpecific(claimed);
      }
    } catch (e) {
      log("error", "retry sweep failed", e);
    }
    await sleep(intervalMs, signal);
  }
}

main().catch((e) => {
  console.error("[mini-router] fatal", e);
  process.exit(1);
});
