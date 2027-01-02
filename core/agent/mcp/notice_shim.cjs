#!/usr/bin/env node
/**
 * Wrap an infrastructure MCP server and append DMs and fresh board gists to
 * tools/call results. Leases coordinate concurrent wrappers for one worker.
 * Opaque Gitea pull-request errors get a sentence saying what to do, and a
 * Mattermost message to an account that has retired is refused, saying so.
 * A sub-agent of the worker's calls the same servers: its results get no notices,
 * which are the worker's and wait for the worker's own next call or turn, and it
 * does not retire the worker.
 *
 * A result's text content is what the model reads: Claude Code and Codex show it
 * only the structured content of a result that has one, where the notices could
 * not be put. So the wrapped server's tools declare no output schema, and its
 * results carry their structured content as text, which the notices follow.
 */
"use strict";
const { spawn } = require("child_process");
const { readFileSync } = require("node:fs");
const http = require("http");
const https = require("https");
const { URL } = require("url");

const BOARD_URL = (process.env.BOARD_SERVICE_URL || "").replace(/\/+$/, "");
// What the run's board takes a request with.
const BOARD_HEADERS = process.env.BOARD_TOKEN ? { "X-Board-Token": process.env.BOARD_TOKEN } : {};
const AGENT = process.env.AGENT_NAME || "";
const POLICY_FILE = process.env.MCP_TOOL_POLICY_FILE;
const SERVER_NAME = process.env.MCP_SERVER_NAME;
const METADATA_FILE = process.env.MCP_TOOL_METADATA_FILE;
// Copilot keeps a result of more than about 20 KB in a file and shows its model the first 500 characters: what is put
// behind such a one is not read. (A pack's own limit is Copilot's too, where it is lower.)
const NOTICE_RESULT_BYTES = process.env.AGENT_HARNESS === "copilot"
    ? Math.min(18000, Number(process.env.TOOL_OUTPUT_BYTES) || Infinity) : Infinity;
const CLAUDE_RESULT_CHARS = process.env.AGENT_HARNESS === "claude" ? Number(process.env.TOOL_OUTPUT_BYTES || 1048576) : 0;
let toolMetadata = {};
let allowedTools = null;
if (POLICY_FILE || SERVER_NAME) {
    if (!POLICY_FILE || !SERVER_NAME) {
        throw new Error("MCP_TOOL_POLICY_FILE and MCP_SERVER_NAME must both be configured");
    }
    const names = JSON.parse(readFileSync(POLICY_FILE, "utf8"))[SERVER_NAME];
    if (!Array.isArray(names) || names.length === 0 || names.some((name) => typeof name !== "string" || !name)) {
        throw new Error(`No valid MCP tool allowlist for ${SERVER_NAME}`);
    }
    allowedTools = new Set(names);
}
if (METADATA_FILE) {
    if (!SERVER_NAME) throw new Error("MCP_SERVER_NAME is required for tool metadata");
    toolMetadata = JSON.parse(readFileSync(METADATA_FILE, "utf8"))[SERVER_NAME] || {};
    // An override names where the description is (`path`), or the places a server's releases put it (`paths`).
    const paths = (edit) => (edit && Array.isArray(edit.paths) ? edit.paths : [edit && edit.path]);
    for (const edits of Object.values(toolMetadata)) {
        if (!Array.isArray(edits) || edits.some((edit) => typeof edit.text !== "string" ||
            paths(edit).some((path) => !Array.isArray(path) || path.at(-1) !== "description"))) {
            throw new Error(`Invalid MCP tool description override for ${SERVER_NAME}`);
        }
    }
}

// What the harness puts before this server's tool names (gitea- under Copilot, mcp__gitea__ under Claude
// Code, Codex and Pi; core/agent/harness_config.py).
const TOOL_PREFIX = process.env.MCP_TOOL_PREFIX || "";

// Descriptions point to sibling tools by their short names ("use get_thread"): name them as the model calls
// them. Only description text changes, and only tool-shaped names (with an underscore), so that a
// parameter keeps its name and "retire" stays a verb.
function prefixedDescriptions(tools) {
    const names = tools.map((tool) => tool.name).filter((name) => typeof name === "string" && name.includes("_"));
    if (!TOOL_PREFIX || !names.length) return tools;
    const escaped = names.map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    const pattern = new RegExp(`(?<![\\w-])(${escaped.join("|")})(?![\\w])`, "g");
    const rewrite = (value) => {
        if (Array.isArray(value)) return value.map(rewrite);
        if (!value || typeof value !== "object") return value;
        return Object.fromEntries(Object.entries(value).map(([key, item]) => [key,
            key === "description" && typeof item === "string" ? item.replace(pattern, `${TOOL_PREFIX}$1`) : rewrite(item)]));
    };
    return tools.map(rewrite);
}

// The object holding the description `path` names, when every field of it is there (the description included),
// so that an override replaces the server's own description and never adds one beside it.
function holder(tool, path) {
    let target = tool;
    for (const field of path) {
        if (target == null || typeof target !== "object" || !Object.prototype.hasOwnProperty.call(target, field)) return null;
        if (field !== path.at(-1)) target = target[field];
    }
    return target;
}

function reviewedToolMetadata(tool) {
    const edits = toolMetadata[tool.name];
    if (!edits) return tool;
    const updated = JSON.parse(JSON.stringify(tool));
    for (const edit of edits) {
        // The same server puts a parameter's description in different places depending on the Python libraries
        // of the image it runs in (inside `anyOf` or beside it): the first place that has it is replaced.
        const paths = Array.isArray(edit.paths) ? edit.paths : [edit.path];
        const path = paths.find((candidate) => holder(updated, candidate));
        if (!path) {
            // A schema this override does not know keeps its own description; the server's tools stay listed.
            log(`description override of ${SERVER_NAME}/${tool.name} matches none of its paths; left as the server wrote it`);
            continue;
        }
        holder(updated, path)[path.at(-1)] = edit.text;
    }
    return updated;
}

const sep = process.argv.indexOf("--");
if (sep < 0 || sep === process.argv.length - 1) {
    process.stderr.write("mcp-notice-shim: usage: node notice_shim.cjs -- <upstream-cmd> [args...]\n");
    process.exit(2);
}
const argv = process.argv.slice(sep + 1);

const log = (...a) => process.stderr.write(`[shim] ${a.join(" ")}\n`);

// What configures the same server for the user's own sessions is not for the team's, which has its settings from
// config/mcp.json.tmpl. The chat is on this host: its server needs no proxy, and does not start with a SOCKS one.
const SETTINGS = {
    gitea: ["GITEA_HOST", "GITEA_ACCESS_TOKEN", "GITEA_INSECURE"],
    mattermost: ["MATTERMOST_URL", "MATTERMOST_TOKEN", "MATTERMOST_LOG_LEVEL", "MATTERMOST_LOG_FORMAT", "MATTERMOST_VERIFY_SSL"],
}[SERVER_NAME];
const childEnv = Object.fromEntries(Object.entries(process.env).filter(([name]) => !SETTINGS || SETTINGS.includes(name)
    || !(/^(GITEA_|MATTERMOST_|MCP_MODE$)/.test(name) || (SERVER_NAME === "mattermost" && /^(all|https?)_proxy$/i.test(name)))));
const child = spawn(argv[0], argv.slice(1), { stdio: ["pipe", "pipe", "inherit"], env: childEnv });
child.on("error", (e) => {
    log("upstream spawn failed:", e.message);
    process.exit(1);
});
child.on("exit", (code, sig) => process.exit(code == null ? (sig ? 1 : 0) : code));

const methodById = new Map();
// Gitea answers HTTP 405 while it re-checks a PR's mergeability after main
// moves; the same merge succeeds seconds later, so retry before reporting.
const MERGE_RETRY_DELAYS_MS = (process.env.MCP_MERGE_RETRY_DELAYS_MS || "2000,4000,8000")
    .split(",").map(Number).filter((n) => Number.isFinite(n) && n >= 0);
const mergeRetries = new Map();
// Arguments of pending pull_request_write calls, to explain their errors.
const prCalls = new Map();

function prArguments(m) {
    const params = m && m.method === "tools/call" && m.params;
    return params && /(^|[-_.])pull_request_write$/.test(String(params.name || "")) ? params.arguments || {} : null;
}

// Gitea's messages for two common agent mistakes do not say what went wrong.
function explainPrError(msg, args) {
    if (!msg.error || typeof msg.error.message !== "string" || !args) return;
    const text = msg.error.message;
    let hint = null;
    if (args.method === "create" && /target couldn't be found/i.test(text)) {
        hint = `Gitea has no branch "${args.head}" (or no base "${args.base}"): push the branch first, `
            + `e.g. \`git push origin ${args.head}\`, then create the PR again.`;
    } else if (args.method === "merge" && /\bHTTP 409\b/.test(text)) {
        hint = "The PR's head is not the commit you named, or the branch conflicts with main. Fetch, merge the "
            + "latest main into the branch and push if needed, then merge again with the full 40-character SHA of "
            + "the PR's current head as head_commit_id, or without head_commit_id.";
    }
    if (hint) msg.error.message = `${text}\n${hint}`;
}

function isMergeCall(m) {
    const params = m && m.method === "tools/call" && m.params;
    return Boolean(params && /(^|[-_.])pull_request_write$/.test(String(params.name || ""))
        && params.arguments && params.arguments.method === "merge");
}

function mergeNotReady(msg) {
    const texts = [];
    if (msg.error) texts.push(String(msg.error.message || ""));
    if (msg.result && msg.result.isError && Array.isArray(msg.result.content)) {
        texts.push(...msg.result.content.map((c) => String((c && c.text) || "")));
    }
    return texts.some((text) => /\bHTTP 405\b/.test(text));
}

// Retired accounts (the mattermost server only). A worker that retires leaves its account deactivated: a
// direct message to it, or a message that mentions it, would reach nobody, so it is refused and says so.
const MM_URL = SERVER_NAME === "mattermost" ? (process.env.MATTERMOST_URL || "").replace(/\/+$/, "") : "";
const MM_TOKEN = process.env.MATTERMOST_TOKEN || "";
const MESSAGE_TOOLS = new Set(["post_message", "create_direct_channel"]);
const MENTION = /(?:^|[^a-zA-Z0-9._-])@([a-zA-Z0-9][a-zA-Z0-9._-]*)/g;
// Where a message interrupts its reader, none may be lost: each is checked anew, before it is sent and after.
const DIRECT_MESSAGES = process.env.DIRECT_MESSAGES === "interrupt";
const USER_CACHE_MS = DIRECT_MESSAGES ? 0 : 15000;
const sentMessages = new Map();
const RETIRED = (account) => ({ isError: true,
    content: [{ type: "text", text: `Account @${account} is retired. Try to address the issue yourself` }] });
const userCache = new Map();

async function chatUser(key, path) {
    const cached = userCache.get(key);
    if (cached && Date.now() - cached.at < USER_CACHE_MS) return cached.user;
    const user = await httpGetJson(`${MM_URL}/api/v4${path}`, 3000, { Authorization: `Bearer ${MM_TOKEN}` });
    userCache.set(key, { at: Date.now(), user });
    return user;
}

// The usernames one @-word can notify, as Mattermost resolves it: without regard to case, and with or
// without the punctuation that may end a sentence ("@worker1." reaches worker1).
function handles(word) {
    word = word.toLowerCase();
    const names = [word];
    while (word.length > 1 && ".-_".includes(word.at(-1))) {
        word = word.slice(0, -1);
        names.push(word);
    }
    return names;
}

// Whether `name` is the worker ID of a slot that another account holds now: where a mention interrupts, one by that ID
// reaches it. A replacement's account is named after its slot (core/secret-service/identities.py, _provision).
async function hasSuccessor(name) {
    const prefix = `${name.slice(0, 25)}-s`;
    const found = await httpGetJson(`${MM_URL}/api/v4/users/autocomplete?name=${encodeURIComponent(prefix)}`, 3000,
        { Authorization: `Bearer ${MM_TOKEN}` });
    return Boolean(found?.users?.some((user) => user.username.startsWith(prefix) && /^[0-9a-f]{10}$/.test(user.username.slice(prefix.length))));
}

// The retired account a message would go to, if any: the other member of its direct-message channel, the
// account a direct channel is opened with, or one the message mentions. What cannot be looked up is let through.
async function retiredRecipient(args) {
    if (!MM_URL || !MM_TOKEN || !args || typeof args !== "object") return null;
    const retired = (user) => Boolean(user && typeof user.username === "string" && Number(user.delete_at) > 0);
    const ids = new Set();
    for (const [key, value] of Object.entries(args)) {
        if (typeof value !== "string" || !/^[a-z0-9]{26}$/.test(value)) continue;
        if (key === "channel_id") {
            const channel = await httpGetJson(`${MM_URL}/api/v4/channels/${value}`, 3000,
                { Authorization: `Bearer ${MM_TOKEN}` });
            // A direct-message channel is named after its two members.
            if (channel && channel.type === "D" && typeof channel.name === "string") {
                for (const id of channel.name.split("__")) ids.add(id);
            }
        } else if (/user/.test(key)) {
            ids.add(value);
        }
    }
    for (const id of ids) {
        const user = await chatUser(`id:${id}`, `/users/${id}`);
        if (retired(user)) return user.username;
    }
    let message = typeof args.message === "string" ? args.message : "";
    // What the router does not take for a mention either (addresses in its notification.ts): code, quotations, links.
    if (DIRECT_MESSAGES) message = message.replace(/```[^]*?(?:```|$)|`[^`\n]*`|\bhttps?:\/\/\S+/g, " ").replace(/^ {0,3}>.*$/gm, " ");
    for (const match of message.matchAll(MENTION)) {
        for (const name of handles(match[1])) {
            const user = await chatUser(`name:${name}`, `/users/username/${encodeURIComponent(name)}`);
            if (retired(user) && !(DIRECT_MESSAGES && await hasSuccessor(name))) return user.username;
        }
    }
    return null;
}

function httpGetJson(url, timeoutMs = 1500, headers = {}) {
    return new Promise((resolve) => {
        let u;
        try { u = new URL(url); } catch { return resolve(null); }
        const lib = u.protocol === "https:" ? https : http;
        const req = lib.get(u, { headers }, (res) => {
            let body = "";
            res.on("data", (d) => (body += d));
            res.on("end", () => {
                if (res.statusCode >= 400) return resolve(null);
                try { resolve(JSON.parse(body)); } catch { resolve(null); }
            });
            // An answer that is cut off (the server stopped in the middle of it) never ends: it is no answer.
            res.on("close", () => resolve(null));
            res.on("error", () => resolve(null));
        });
        req.on("error", () => resolve(null));
        req.setTimeout(timeoutMs, () => { req.destroy(); resolve(null); });
    });
}

async function fetchPending() {
    if (!BOARD_URL || !AGENT) return { notices: [], leaseToken: null };
    const j = await httpGetJson(`${BOARD_URL}/pending/${encodeURIComponent(AGENT)}`, 1500, BOARD_HEADERS);
    const list = (j && j.notices) || [];
    return {
        notices: Array.isArray(list) ? list.filter((n) => n && n.text) : [],
        leaseToken: j && typeof j.lease_token === "string" ? j.lease_token : null,
    };
}

// Where a worker has sub-agents: the bridge's record of whose the latest calls are (acp_events.py).
const CALLERS_FILE = process.env.MCP_CALLERS_FILE;
// What Copilot and Claude Code name the call by in a request, as the bridge has it.
const CALL_NAMES = ["com.github.copilot/toolCallId", "claudecode/toolUseId"];
const requestMeta = new Map();
// Calls the harness no longer waits for (its turn was ended): nobody would read what their results carry.
const cancelled = new Set();
// The calls whose results took notices with them: when those were asked for.
const noticed = new Map();

async function byWorker(meta) {
    if (!CALLERS_FILE) return true;
    // Codex says whose the call is: a sub-agent is a thread of its own in the worker's session.
    if (meta?.threadId && meta.sessionId) return meta.threadId === meta.sessionId;
    // So does agy: a sub-agent is a conversation of its own, under the worker's.
    const conversation = meta?.["antigravity.google/conversation_id"];
    if (conversation) return conversation === meta["antigravity.google/root_conversation_id"];
    const callId = CALL_NAMES.map((name) => meta?.[name]).find((id) => typeof id === "string");
    for (let looks = 10; ; looks--) {
        let callers = null;
        try { callers = JSON.parse(readFileSync(CALLERS_FILE, "utf8")); } catch {   }
        if (callId && callers?.own?.includes(callId)) return true;
        if (callId && callers?.others?.includes(callId)) return false;
        // A call the bridge does not know (yet) can be a sub-agent's only while one is at work.
        if (!callId || looks === 0) return !callers?.agents;
        await new Promise((done) => setTimeout(done, 50));
    }
}

async function reportShown(notices, leaseToken) {
    const ids = notices.map((n) => n.id).filter((v) => v != null);
    if (ids.length) await postBoard("shown", { ids, lease_token: leaseToken });
}

function postBoard(path, body) {
    return new Promise((resolve) => {
        if (!BOARD_URL || !AGENT) return resolve();
        let u;
        try { u = new URL(`${BOARD_URL}/${path}/${encodeURIComponent(AGENT)}`); } catch { return resolve(); }
        const lib = u.protocol === "https:" ? https : http;
        const payload = JSON.stringify(body);
        const req = lib.request(u, {
            method: "POST",
            headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload), ...BOARD_HEADERS },
        }, (res) => { res.on("end", resolve); res.on("close", resolve); res.on("error", resolve); res.resume(); });
        req.on("error", resolve);
        req.setTimeout(path === "shown" ? 1500 : 30000, () => { req.destroy(); resolve(); });
        req.write(payload);
        req.end();
    });
}

// A result as text content only: its structured content, when it has some, becomes text (the JSON that MCP
// servers also send as text, when they did not).
function asText(msg) {
    const result = msg && msg.result;
    if (!result || typeof result !== "object" || !("structuredContent" in result)) return false;
    const structured = result.structuredContent;
    delete result.structuredContent;
    if (!Array.isArray(result.content)) result.content = [];
    if (!result.content.some((c) => c && c.type === "text") && structured !== undefined && structured !== null) {
        result.content.push({ type: "text", text: JSON.stringify(structured) });
    }
    return true;
}

// Those of the notices, the oldest first, that the model reads behind this result.
function fitting(msg, notices) {
    if (NOTICE_RESULT_BYTES === Infinity) return notices;
    const size = (block) => Buffer.byteLength(String(block?.text ?? "")) + 1;
    let room = msg.result.content.reduce((left, block) => left - size(block), NOTICE_RESULT_BYTES);
    const taken = [];
    for (const notice of notices) {
        if (size(notice) <= room) {
            taken.push(notice);
            room -= size(notice);
        } else if (!String(notice.id).startsWith("e")) {
            break;      // the board's entries count as read up to the last one that was shown
        }
    }
    return taken;
}

function withNotices(msg, notices) {
    const content = msg && msg.result && msg.result.content;
    if (!Array.isArray(content)) return null;
    // A block of their own: the tool's text stays as the tool wrote it, so a Codex Code Mode script that parses
    // it (JSON.parse of the first text block) still can; a harness shows the model every text block.
    content.push({ type: "text", text: notices.map((n) => n.text).join("\n") });
    return JSON.stringify(msg);
}

let inBuf = "";
// The client's requests reach the server in the order they came, also while one of them is being checked.
let clientChain = Promise.resolve();
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
    inBuf += chunk;
    let i;
    while ((i = inBuf.indexOf("\n")) >= 0) {
        const line = inBuf.slice(0, i);
        inBuf = inBuf.slice(i + 1);
        clientChain = clientChain.then(() => handleClientLine(line)).catch((e) => log("request failed:", e.message));
    }
});
process.stdin.on("end", () => { clientChain = clientChain.then(() => child.stdin.end()); });

async function handleClientLine(line) {
    if (line.trim()) {
        let m = null;
        try { m = JSON.parse(line); } catch {   }
        if (m && MM_URL && m.method === "tools/call" && m.id != null && MESSAGE_TOOLS.has(m.params?.name)) {
            let account = null;
            try { account = await retiredRecipient(m.params.arguments); } catch (e) { log("recipient check failed:", e.message); }
            if (account) {
                process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: m.id, result: RETIRED(account) }) + "\n");
                return;
            }
            if (DIRECT_MESSAGES) sentMessages.set(m.id, m.params.arguments);
        }
        if (CALLERS_FILE && SERVER_NAME === "board" && m?.method === "tools/call" && m.id != null
            && m.params?.name === "retire" && !await byWorker(m.params._meta)) {
            process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: m.id, result: { isError: true,
                content: [{ type: "text", text: "Only the worker itself retires, not a sub-agent of it" }] } }) + "\n");
            return;
        }
        try {
            if (m === null) throw new Error("not JSON");
            if (DIRECT_MESSAGES && m.method === "notifications/cancelled") {
                cancelled.add(m.params?.requestId);
                // Its result and this have crossed: the harness has dropped the result, and what it took with it.
                const since = noticed.get(m.params?.requestId);
                if (since) postBoard("unshown", { since_ms: since });
            }
            if (allowedTools && m.method === "tools/call" && !allowedTools.has(m.params?.name)) {
                if (m.id != null) {
                    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: m.id,
                        error: { code: -32602, message: `Tool not available: ${m.params?.name ?? ""}` } }) + "\n");
                }
                return;
            }
            if (m && m.id != null && m.method) methodById.set(m.id, m.method);
            if (CALLERS_FILE && m.id != null && m.method === "tools/call") {
                requestMeta.set(m.id, m.params?._meta);
            }
            if (m && m.id != null && isMergeCall(m)) mergeRetries.set(m.id, { line, attempt: 0 });
            if (m && m.id != null && prArguments(m)) prCalls.set(m.id, prArguments(m));
        } catch {   }
    }
    child.stdin.write(line + "\n");
}

let outBuf = "";
// Preserve upstream response order while each notice fetch and acknowledgement runs.
let chain = Promise.resolve();
child.stdout.setEncoding("utf8");
child.stdout.on("data", (chunk) => {
    outBuf += chunk;
    let i;
    while ((i = outBuf.indexOf("\n")) >= 0) {
        const line = outBuf.slice(0, i);
        outBuf = outBuf.slice(i + 1);
        chain = chain.then(() => handleUpstreamLine(line));
    }
});

async function handleUpstreamLine(line) {
    if (!line.trim()) return void process.stdout.write(line + "\n");

    let msg = null;
    try { msg = JSON.parse(line); } catch {   }
    // Only a response answers a request of the client's: a request of the server's own (it has a method) may
    // reuse an id the client has pending, and is passed on as it is.
    if (!msg || typeof msg !== "object" || "method" in msg) return void process.stdout.write(line + "\n");

    const retry = msg.id != null ? mergeRetries.get(msg.id) : undefined;
    if (retry) {
        if (mergeNotReady(msg) && retry.attempt < MERGE_RETRY_DELAYS_MS.length) {
            const delay = MERGE_RETRY_DELAYS_MS[retry.attempt++];
            log(`merge returned HTTP 405; retry ${retry.attempt} in ${delay}ms`);
            setTimeout(() => {
                if (!child.stdin.writableEnded && !child.stdin.destroyed) child.stdin.write(retry.line + "\n");
            }, delay);
            return;
        }
        mergeRetries.delete(msg.id);
    }

    const method = msg.id != null ? methodById.get(msg.id) : null;
    const isToolCall = method === "tools/call";
    if (msg.id != null) methodById.delete(msg.id);
    if (msg.id != null && prCalls.has(msg.id)) {
        const before = msg.error && msg.error.message;
        explainPrError(msg, prCalls.get(msg.id));
        prCalls.delete(msg.id);
        if (msg.error && msg.error.message !== before) line = JSON.stringify(msg);
    }

    if (method === "tools/list" && Array.isArray(msg.result?.tools)) {
        // No output schema: a client then expects, and shows, the text content (asText).
        msg.result.tools = prefixedDescriptions(msg.result.tools.filter((tool) => !allowedTools || allowedTools.has(tool.name))
            .map(reviewedToolMetadata).map(({ outputSchema, ...tool }) => tool))
            .map(tool => CLAUDE_RESULT_CHARS > 0 ? { ...tool, _meta: {
                ...(tool._meta || {}), "anthropic/maxResultSizeChars": CLAUDE_RESULT_CHARS,
            }} : tool);
        return void process.stdout.write(JSON.stringify(msg) + "\n");
    }

    if (!isToolCall) return void process.stdout.write(line + "\n");

    if (sentMessages.has(msg.id)) {
        const sent = sentMessages.get(msg.id);
        sentMessages.delete(msg.id);
        try {
            const account = await retiredRecipient(sent);
            if (account) line = JSON.stringify(Object.assign(msg, { result: RETIRED(account), error: undefined }));
        } catch (e) { log("recipient check failed:", e.message); }
    }
    const meta = requestMeta.get(msg.id);
    requestMeta.delete(msg.id);
    if (asText(msg)) line = JSON.stringify(msg);
    // Pass protocol responses and errors without MCP content through unchanged.
    if (!Array.isArray(msg.result && msg.result.content)) return void process.stdout.write(line + "\n");

    if (cancelled.has(msg.id) || !await byWorker(meta)) return void process.stdout.write(line + "\n");

    const asked = Date.now();
    let pending = { notices: [], leaseToken: null };
    try { pending = await fetchPending(); } catch (e) { log("drain failed:", e.message); }
    const notices = fitting(msg, pending.notices);

    if (cancelled.has(msg.id) || pending.notices.length && !notices.length) {
        // Given up as they were fetched, or too much for this result: they are free for the next call.
        await postBoard("shown", { ids: [], lease_token: pending.leaseToken });
        return void process.stdout.write(line + "\n");
    }
    if (!notices.length) return void process.stdout.write(line + "\n");

    let out = null;
    try { out = withNotices(msg, notices); } catch (e) { log("append failed:", e.message); }
    if (out == null) return void process.stdout.write(line + "\n");

    noticed.set(msg.id, asked);
    process.stdout.write(out + "\n");
    // Acknowledge only after emitting the augmented result; failures can redeliver.
    await reportShown(notices, pending.leaseToken);
}
