#!/usr/bin/env node
/**
 * Wrap an infrastructure MCP server and append DMs and fresh board gists to
 * tools/call results. Leases coordinate concurrent wrappers for one worker.
 * Opaque Gitea pull-request errors get a sentence saying what to do.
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
const AGENT = process.env.AGENT_NAME || "";
const POLICY_FILE = process.env.MCP_TOOL_POLICY_FILE;
const SERVER_NAME = process.env.MCP_SERVER_NAME;
const METADATA_FILE = process.env.MCP_TOOL_METADATA_FILE;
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
// Code, Pi and Codex; core/agent/harness_config.py).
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

const child = spawn(argv[0], argv.slice(1), { stdio: ["pipe", "pipe", "inherit"] });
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
        });
        req.on("error", () => resolve(null));
        req.setTimeout(timeoutMs, () => { req.destroy(); resolve(null); });
    });
}

async function fetchPending() {
    if (!BOARD_URL || !AGENT) return { notices: [], leaseToken: null };
    const j = await httpGetJson(`${BOARD_URL}/pending/${encodeURIComponent(AGENT)}`);
    const list = (j && j.notices) || [];
    return {
        notices: Array.isArray(list) ? list.filter((n) => n && n.text) : [],
        leaseToken: j && typeof j.lease_token === "string" ? j.lease_token : null,
    };
}

function reportShown(notices, leaseToken) {
    return new Promise((resolve) => {
        if (!BOARD_URL || !AGENT || !notices.length) return resolve();
        const ids = notices.map((n) => n.id).filter((v) => v != null);
        if (!ids.length) return resolve();
        let u;
        try { u = new URL(`${BOARD_URL}/shown/${encodeURIComponent(AGENT)}`); } catch { return resolve(); }
        const lib = u.protocol === "https:" ? https : http;
        const payload = JSON.stringify({ ids, lease_token: leaseToken });
        const req = lib.request(u, {
            method: "POST",
            headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) },
        }, (res) => { res.on("end", resolve); res.on("close", resolve); res.on("error", resolve); res.resume(); });
        req.on("error", resolve);
        req.setTimeout(1500, () => { req.destroy(); resolve(); });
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

function withNotices(msg, notices) {
    const content = msg && msg.result && msg.result.content;
    if (!Array.isArray(content)) return null;
    // A block of their own: the tool's text stays as the tool wrote it, so a Codex Code Mode script that parses
    // it (JSON.parse of the first text block) still can; a harness shows the model every text block.
    content.push({ type: "text", text: notices.map((n) => n.text).join("\n") });
    return JSON.stringify(msg);
}

let inBuf = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
    inBuf += chunk;
    let i;
    while ((i = inBuf.indexOf("\n")) >= 0) {
        const line = inBuf.slice(0, i);
        inBuf = inBuf.slice(i + 1);
        handleClientLine(line);
    }
});
process.stdin.on("end", () => child.stdin.end());

function handleClientLine(line) {
    if (line.trim()) {
        try {
            const m = JSON.parse(line);
            if (allowedTools && m.method === "tools/call" && !allowedTools.has(m.params?.name)) {
                if (m.id != null) {
                    process.stdout.write(JSON.stringify({ jsonrpc: "2.0", id: m.id,
                        error: { code: -32602, message: `Tool not available: ${m.params?.name ?? ""}` } }) + "\n");
                }
                return;
            }
            if (m && m.id != null && m.method) methodById.set(m.id, m.method);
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

    if (asText(msg)) line = JSON.stringify(msg);
    // Pass protocol responses and errors without MCP content through unchanged.
    if (!Array.isArray(msg.result && msg.result.content)) return void process.stdout.write(line + "\n");

    let pending = { notices: [], leaseToken: null };
    try { pending = await fetchPending(); } catch (e) { log("drain failed:", e.message); }
    const notices = pending.notices;

    if (!notices.length) return void process.stdout.write(line + "\n");

    let out = null;
    try { out = withNotices(msg, notices); } catch (e) { log("append failed:", e.message); }
    if (out == null) return void process.stdout.write(line + "\n");

    process.stdout.write(out + "\n");
    // Acknowledge only after emitting the augmented result; failures can redeliver.
    await reportShown(notices, pending.leaseToken);
}
