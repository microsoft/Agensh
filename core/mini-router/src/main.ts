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
import { isKickoff, mattermostEventToUEM, peerMessage, userMessage, withThreadContext } from "./listeners/mattermost/notification.ts";
import { BoardClient, parseBoardIds } from "./board_client.ts";
import { createServer } from "node:http";
import { errorMessage, sleep } from "./runtime.ts";

interface Env {
  agent: string;
  giteaHost: string;
  dbPath: string;
  secretServiceUrl: string;
  secretAuth: string;
  acpSocketPath: string;
  workspace: string;
  groupMessageDirectory: string;
  listenHost: string;
  /** The health endpoint's port; null when there is none (MINI_ROUTER_PORT=off). */
  listenPort: number | null;
  retrySweepMs: number;
  kickoffWaitMs: number;
  /** The longest a Mattermost catch-up waits before it reads; null for the listener's own. */
  catchupStaggerMs: number | null;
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
  const port = process.env.MINI_ROUTER_PORT || "0";
  const listenPort = port === "off" ? null : Number(port);
  if (listenPort !== null && (!Number.isInteger(listenPort) || listenPort < 0 || listenPort > 65535)) {
    throw new Error("MINI_ROUTER_PORT must be a port number (0: any free one) or off");
  }
  // An empty or zero interval would make the retry sweeper a tight loop.
  const retrySweepMs = Number(process.env.RETRY_SWEEP_MS || "30000");
  if (!Number.isFinite(retrySweepMs) || retrySweepMs < 100) {
    throw new Error("RETRY_SWEEP_MS must be at least 100 milliseconds");
  }
  const stagger = process.env.MATTERMOST_CATCHUP_STAGGER_MS;
  const catchupStaggerMs = stagger === undefined || stagger === "" ? null : Number(stagger);
  if (catchupStaggerMs !== null && (!Number.isFinite(catchupStaggerMs) || catchupStaggerMs < 0)) {
    throw new Error("MATTERMOST_CATCHUP_STAGGER_MS must be a nonnegative number of milliseconds");
  }
  return {
    agent,
    giteaHost: required("GITEA_HOST"),
    dbPath: required("AGENSH_DB_PATH"),
    secretServiceUrl: required("SECRET_SERVICE_URL"),
    secretAuth: required("SECRET_SERVICE_INTERNAL_AUTH"),
    acpSocketPath: required("ACP_SOCKET_PATH"),
    workspace: required("AGENT_WORKSPACE"),
    groupMessageDirectory: required("GROUP_MESSAGE_DIR"),
    listenHost: process.env.MINI_ROUTER_HOST || "127.0.0.1",
    listenPort,
    retrySweepMs,
    kickoffWaitMs,
    catchupStaggerMs,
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
  /** What was last written to the slot's account before this one (`to`), or in its channels (identities.py). */
  late_messages?: LateMessage[];
}

interface LateMessage {
  post: Record<string, unknown>;
  sender: string;
  to: string;
  channel: { channel_type: string; channel_name: string; channel_display_name: string };
  /** The post that a reply's thread began with. */
  root: { author: string; message: string } | null;
}

/** Take in what interrupts of what was written to the slot's last account in the moment it was retired, when its
 *  router may not have heard of it any more; what that router had is not taken in twice. */
async function ingestLate(store: EventStore, env: Env, identity: WorkerIdentity): Promise<void> {
  for (const { post, sender, to, channel, root } of identity.late_messages ?? []) {
    const ev = { event: "posted", data: { ...channel, post: JSON.stringify(post), sender_name: `@${sender}` }, broadcast: {}, seq: 0 };
    if (userMessage(ev, env.kickoffSender, env.agent, 0)) continue;       // the kickoff has it
    const uem = peerMessage(mattermostEventToUEM(ev, env.agent, Date.now()), ev, env.kickoffSender, to);
    if (uem.interrupts) await store.ingest(uem.kind === "dm" ? uem : withThreadContext(uem, ev, root));
  }
}

/** The slot is closed: who wrote its worker a message that nobody will read is told, the user in the chat. */
async function settleClosed(store: EventStore, env: Env, identity: WorkerIdentity): Promise<number> {
  await ingestLate(store, env, identity);
  const { count, posts } = await store.returnUnread(env.agent, identity.username);
  if (posts.length > 0) {
    await callIdentities(env, "/unread", { posts })
      .catch((e) => console.error(`the user was not told of ${posts.length} post(s) that nobody read:`, errorMessage(e)));
  }
  return count;
}

/**
 * The slot's current account; with `turnId`, the account after the generation `turnId` ended (rotation).
 * `replace: false` says the retiring worker named nothing left to do: the slot is then closed.
 */
async function workerIdentity(env: Env, turnId?: string, replace?: boolean): Promise<WorkerIdentity> {
  return await (turnId ? callIdentities(env, "/rotate", { turn_id: turnId, ...(replace === false ? { replace: false } : {}) })
    : callIdentities(env)) as WorkerIdentity;
}

/** Ask the identity service about the slot, or, with a `body`, to do something with it. */
async function callIdentities(env: Env, action = "", body?: Record<string, unknown>): Promise<unknown> {
  const path = `/identities/${encodeURIComponent(env.agent)}` + action;
  const response = await fetch(env.secretServiceUrl.replace(/\/$/, "") + path, {
    method: body ? "POST" : "GET",
    headers: { "X-Internal-Auth": env.secretAuth, "Content-Type": "application/json" },
    ...(body ? { body: JSON.stringify(body) } : {}),
    signal: AbortSignal.timeout(120_000),
  });
  if (!response.ok) {
    // What the identity service said, so that a refusal (4xx) can be told from an outage (5xx) in the log.
    const said = (await response.text().catch(() => "")).replace(/\s+/g, " ").slice(0, 300);
    throw new Error(`worker identity ${path} -> ${response.status}${said ? `: ${said}` : ""}`);
  }
  return await response.json();
}

async function main(): Promise<void> {
  const env = readEnv();
  const log = (lvl: string, msg: string, extra?: unknown) => {
    const t = new Date().toISOString();
    console.error(`[mini-router ${env.agent}] ${t} ${lvl} ${msg}`, extra ?? "");
  };
  log("info", `boot agent=${env.agent}`);

  // Handled from the first moment, so that a router that is still starting up stops at once.
  let shutdown = (): void => process.exit(0);
  process.on("SIGTERM", () => {
    log("info", "SIGTERM received; shutting down");
    shutdown();
  });

  const identity = await workerIdentity(env);
  const store = new EventStore(env.dbPath, identity.username, (msg) => log("warn", msg));
  await store.ensureSchema();
  if (identity.retired) {
    // A closed slot stays closed for the rest of the run.
    const unread = await settleClosed(store, env, identity);
    log("info", `slot closed (${identity.unreplaced ?? "retired"}); ${unread ? `${unread} message(s) not read; ` : ""}nothing to route`);
    process.exit(0);
  }
  const token = identity.gitea_token;
  await ingestLate(store, env, identity);
  // The queue is cleared once per account, so a router restart keeps the events it holds.
  await store.resetWorkerQueues(env.agent, identity.username, identity.wake_created_at ?? 0, env.boardIds);
  const groupMessageDirectory = env.groupMessageDirectory;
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
    cwd: env.workspace,
    ...(process.env.TASK_BRIEF_FILE ? { taskFile: process.env.TASK_BRIEF_FILE } : {}),
    ...(process.env.TASK_ISSUE ? { taskIssue: process.env.TASK_ISSUE } : {}),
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
  if (recovered.open) channel.addInterruptedTurn();

  const board = new BoardClient({
    ...(env.boardServiceUrl ? { baseUrl: env.boardServiceUrl } : {}),
    ...(process.env.BOARD_TOKEN ? { token: process.env.BOARD_TOKEN } : {}),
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
  const awaitsKickoff = !session.started && !!env.mattermostHost;
  const kickoffWaitMs = awaitsKickoff ? Math.max(0, env.kickoffWaitMs - session.ageMs) : 0;
  if (kickoffWaitMs > 0) log("info", `holding events for the kickoff, for up to ${Math.round(kickoffWaitMs / 1000)}s`);
  let mmListener: MattermostListener | null = null;
  const dispatcher = new Dispatcher({
    agent: env.agent,
    username: identity.username,
    ...(env.kickoffSender ? { sender: env.kickoffSender } : {}),
    settle: () => mmListener?.settle() ?? 0,
    // Also when the wait is over: a kickoff that keeps failing is still the session's, and is not given up.
    ...(awaitsKickoff ? {
      kickoff: {
        isKickoff: (payload) => isKickoff(payload, {
          ...(identity.wake_post_id ? { postId: identity.wake_post_id } : {}),
          ...(env.kickoffSender ? { sender: env.kickoffSender } : {}),
        }),
        waitMs: kickoffWaitMs,
      },
    } : {}),
    onWorkerRestart: async (request: { id: string; reason: string; moreWork?: boolean }) => {
      const replacement = await workerIdentity(env, request.id, request.moreWork);
      if (replacement.retired) {
        const unread = await settleClosed(store, env, replacement);
        if (unread) log("info", `slot closed; the senders of ${unread} message(s) nobody read are told`);
      }
      if (replacement.retired || replacement.username !== identity.username) {
        // The launcher starts the router again with the slot's fresh credentials, unless the slot is
        // closed. Initial and replacement workers receive the same ordinary task DM.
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
  tasks.push(dispatcher.runForever(recovered.uncertain ? () => store.claimRetryReady(env.agent) : undefined)
    .catch((e) => log("error", "dispatcher exited", e)));
  tasks.push(
    listener.runPolling({
      signal: ctrl.signal,
      onError: (e) => { if (!ctrl.signal.aborted) log("error", "listener err", e); },
    }).catch((e) => log("error", "listener exited", e)),
  );
  tasks.push(retrySweeperLoop(env.agent, store, dispatcher, env.retrySweepMs, ctrl.signal, log).catch((e) => log("error", "retry sweeper exited", e)));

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
        ...(env.catchupStaggerMs !== null ? { catchupStaggerMs: env.catchupStaggerMs } : {}),
        onIngest: (n) => {
          log("info", `mattermost ingested ${n} events; waking dispatcher`);
          dispatcher.wake();
        },
        ...(env.kickoffSender ? { kickoffSender: env.kickoffSender } : {}),
        peersInterrupt: process.env.DIRECT_MESSAGES === "interrupt",
        onMessage: () => {
          dispatcher.interrupt().catch((e) => log("error", "the running turn was not ended for a message", e));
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
        // Health reflects the connection to Gitea's event feed, not model or turn progress.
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
  if (env.listenPort !== null) {
    await new Promise<void>((resolve) => server.listen(env.listenPort!, env.listenHost, () => resolve()));
    const address = server.address();
    log("info", `http listening on ${env.listenHost}:${typeof address === "object" && address ? address.port : env.listenPort}`);
  }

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
