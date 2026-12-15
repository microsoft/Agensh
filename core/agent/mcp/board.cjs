#!/usr/bin/env node
/**
 * Expose board read/write, history search and detail expansion as stdio MCP tools.
 * Bind requests to this worker's identity; the HTTP service enforces membership.
 */
"use strict";

const { readFileSync } = require("node:fs");
const readline = require("node:readline");
const http = require("node:http");
const https = require("node:https");
const { URL } = require("node:url");

const BOARD_URL = process.env.BOARD_SERVICE_URL || "http://board-service:8660";
const AGENT = process.env.AGENT_NAME || "unknown-agent";
const BOARD_IDS = (process.env.BOARD_IDS || "").split(",").map((s) => s.trim()).filter(Boolean);
if (BOARD_IDS.length !== 1) throw new Error("mcp-board requires exactly one board in BOARD_IDS");
const BOARD_ID = BOARD_IDS[0];
const MAX_BOARD_ENTRIES = 2000;
// A tool as the model calls it: its harness puts MCP_TOOL_PREFIX before the name (board- under Copilot,
// mcp__board__ under Claude Code, Pi and Codex; core/agent/harness_config.py).
const tool = (name) => (process.env.MCP_TOOL_PREFIX || "") + name;

// The account that holds this worker's slot now: the bridge passes it to the harness for each generation; a
// harness that starts its servers without the bridge's environment leaves it to the bridge's turn record.
function workerAccount() {
    if (process.env.WORKER_ACCOUNT) return process.env.WORKER_ACCOUNT;
    try {
        const record = JSON.parse(readFileSync(`${process.env.ACP_SOCKET_DIR || "/var/run/acp"}/current-turn.json`, "utf8"));
        if (record && typeof record.username === "string" && record.username) return record.username;
    } catch { /* no record: the slot's own name */ }
    return AGENT;
}

function log(...args) {
    process.stderr.write("[mcp-board] " + args.map(String).join(" ") + "\n");
}

function httpRequest(method, path, body) {
    return new Promise((resolve, reject) => {
        const u = new URL(path, BOARD_URL);
        const client = u.protocol === "https:" ? https : http;
        const payload = body ? Buffer.from(JSON.stringify(body)) : null;
        const req = client.request(
            {
                method,
                hostname: u.hostname,
                port: u.port,
                path: u.pathname + u.search,
                headers: {
                    "Content-Type": "application/json",
                    ...(payload ? { "Content-Length": String(payload.length) } : {}),
                },
            },
            (res) => {
                const chunks = [];
                res.on("data", (c) => chunks.push(c));
                res.on("end", () => {
                    const text = Buffer.concat(chunks).toString("utf8");
                    let json = null;
                    try {
                        json = text ? JSON.parse(text) : null;
                    } catch (_) {
                    }
                    resolve({ status: res.statusCode || 0, text, json });
                });
            }
        );
        req.on("error", reject);
        if (payload) req.write(payload);
        req.end();
    });
}


const TOOLS = [
    {
        name: "board_read",
        description:
            `Read the shared context board. Returns the full recent board ` +
            `(FACT / OBSERVED / FAIL / PATCH_SUMMARY / CLAIM / SUGGESTION / ONBOARD / RETIRE), newest ${MAX_BOARD_ENTRIES} if the ` +
            `board is larger than that. ` +
            `For anything older than the board still holds, use ${tool("board_grep")}. ` +
            (BOARD_IDS.length ? `You have access to boards: ${BOARD_IDS.join(", ")}.` : ""),
        inputSchema: {
            type: "object",
            properties: {
            },
            required: [],
        },
        handler: async () => {
            const r = await httpRequest(
                "GET",
                `/board/${encodeURIComponent(BOARD_ID)}/read?viewer=${encodeURIComponent(AGENT)}`
            );
            if (r.status >= 400) throw new Error(`${tool("board_read")} ${r.status}: ${r.text}`);
            return r.json.rendered || "(no notes)";
        },
    },
    {
        name: "board_write",
        description:
            `Write a typed gist to the shared context board. Types: FACT, OBSERVED, FAIL, PATCH_SUMMARY, CLAIM, ` +
            `SUGGESTION. FACT/OBSERVED/FAIL/CLAIM: max 100 chars. PATCH_SUMMARY: max 300 chars, in the format ` +
            `"files=A/B/C | idea=D | evidence=E"; the evidence is required and cannot be tbd/pending/unverified/etc. ` +
            `SUGGESTION: max 300 chars, for an area owned by others, use format ` +
            `"change=... | evidence=..." with concrete supporting evidence. ` +
            `Server runs a deterministic verifier; returns "admitted" or "rejected" with reason. ` +
            `Pass "detail" to store the FULL text behind the gist: peers see only your short gist, ` +
            `and can expand yours on demand with ${tool("board_unfold")} using the label returned here. ` +
            `Use it for anything too long for the cap — command output, a full error, a file listing.`,
        inputSchema: {
            type: "object",
            properties: {
                type: {
                    type: "string",
                    enum: ["FACT", "OBSERVED", "FAIL", "PATCH_SUMMARY", "CLAIM", "SUGGESTION"],
                },
                content: { type: "string", description: "The short gist (see caps above)" },
                detail: {
                    type: "string",
                    description:
                        "Optional full text behind the gist. Not shown to peers by default; " +
                        `retrievable via ${tool("board_unfold")}. Up to 1 MiB.`,
                },
                delegation_id: {
                    type: "string",
                    description:
                        "The unit of work this note belongs to — a short label for the sub-task you are " +
                        "on, e.g. \"python-parser\". Reuse the SAME id for every note about that " +
                        "sub-task: a refined PATCH_SUMMARY then REPLACES your earlier one instead " +
                        "of peers reading a stale candidate, and a FAIL strikes your own patch " +
                        "summary. A fresh id per note silently disables both, and a note without one " +
                        "is linked to none: each PATCH_SUMMARY stands, and a FAIL strikes none.",
                },
            },
            required: ["type", "content"],
        },
        handler: async ({ type, content, detail, delegation_id }) => {
            const r = await httpRequest("POST", `/board/${encodeURIComponent(BOARD_ID)}/note`, {
                thread_id: AGENT,
                turn_id: process.env.ACP_TURN_ID || null,
                type,
                content,
                detail: detail || null,
                delegation_id: delegation_id || null,
            });
            if (r.status >= 500) throw new Error(`${tool("board_write")} ${r.status}: ${r.text}`);
            return JSON.stringify(r.json || { status: "error", detail: r.text });
        },
    },
    {
        name: "board_grep",
        description:
            `Search the board's ENTIRE run history for gists whose text contains your keywords, ` +
            `including everything older than the recent window ${tool("board_read")} returns. ` +
            `words is a boolean expression: '|' is OR, '&' is AND, and '()' groups, so ` +
            `"(parser|lexer)&crash" means either parser or lexer AND crash; matching is ` +
            `case-insensitive and a malformed expression is rejected rather than guessed at. ` +
            `The parser parses the sequence with '|', '&' and '()' rather than space, so ` +
            `"null pointer&xref mode" searches for those two phrases rather than four ` +
            `separate words. ` +
            `Returns the newest matches and always reports the true total, so "showing 500 of 3182" ` +
            `means narrow your terms rather than assuming you have seen everything.`,
        inputSchema: {
            type: "object",
            properties: {
                words: {
                    type: "string",
                    description:
                        "Optional boolean expression. '|' OR, '&' AND, '()' grouping; " +
                        "'&' binds tighter than '|'. A backslash makes the next character part of " +
                        "the term (\\& \\| \\( \\)). " +
                        "e.g. \"segfault|hts_open\", \"parser&segfault\", " +
                        "\"(parser|lexer)&crash\", \"null pointer&xref mode\". " +
                        "Omit to filter by type alone.",
                },
                limit: {
                    type: "integer",
                    description: "Max matches to return, newest first. Default and maximum 500.",
                },
                types: {
                    type: "string",
                    description:
                        "Optional filter on note type, '|' separated (a note has exactly one " +
                        "type, so these OR together). One or more of FACT, OBSERVED, FAIL, " +
                        "PATCH_SUMMARY, CLAIM, SUGGESTION, ONBOARD, RETIRE. Omit to search all types. " +
                        "e.g. \"FAIL|PATCH_SUMMARY\" to see only what was ruled out or fixed.",
                },
            },
            required: [],
        },
        handler: async ({ words, limit, types }) => {
            const w = Array.isArray(words) ? words.join("|") : String(words || "");
            const ty = Array.isArray(types) ? types.join("|") : String(types || "");
            if (!w.trim() && !ty.trim())
                throw new Error(`${tool("board_grep")}: provide words and/or types`);
            let q = `viewer=${encodeURIComponent(AGENT)}`;
            if (w.trim()) q += `&words=${encodeURIComponent(w)}`;
            if (limit) q += `&limit=${encodeURIComponent(limit)}`;
            if (ty.trim()) q += `&types=${encodeURIComponent(ty)}`;
            const r = await httpRequest("GET", `/board/${encodeURIComponent(BOARD_ID)}/grep?${q}`);
            if (r.status >= 400) throw new Error(`${tool("board_grep")} ${r.status}: ${r.text}`);
            const j = r.json || {};
            const entries = j.entries || [];
            if (!entries.length) {
                return `no match for [${(j.words || "")}] in the full board history (0 of 0).`;
            }
            let out = j.rendered || entries
                .map((e) => `[${e.label} ${e.thread_id}/${e.type}] ${e.content}`)
                .join("\n");
            if (j.truncated) {
                out +=
                    `\n\nshowing ${j.returned} of ${j.total} matches (oldest-first within each ` +
                    `group; the newest ${j.returned} were kept) — narrow the terms` +
                    (j.returned < 500 ? " or raise limit." : ".");
            } else {
                out += `\n\n${j.total} match${j.total === 1 ? "" : "es"} (complete).`;
            }
            return out;
        },
    },
    {
        name: "board_unfold",
        description:
            `The board holds short gists; anything marked "Unfoldable" in a board render has full text behind it. ` +
            `Expand board gists into their full stored detail.`,
        inputSchema: {
            type: "object",
            properties: {
                labels: {
                    type: "array",
                    items: { type: "string" },
                    description: "Labels to expand, e.g. [\"G12\",\"G34\"]. Max 100.",
                },
            },
            required: ["labels"],
        },
        handler: async ({ labels }) => {
            const ls = (Array.isArray(labels) ? labels : [labels]).filter(Boolean);
            if (!ls.length) throw new Error(`${tool("board_unfold")}: labels required`);
            const q = `labels=${encodeURIComponent(ls.join(","))}`;
            const r = await httpRequest(
                "GET",
                `/board/${encodeURIComponent(BOARD_ID)}/unfold?viewer=${encodeURIComponent(AGENT)}&${q}`
            );
            if (r.status >= 400) throw new Error(`${tool("board_unfold")} ${r.status}: ${r.text}`);
            const j = r.json || {};
            let out = j.rendered || "(nothing unfolded)";
            if (j.unknown && j.unknown.length) out += `\n\n[unknown labels ignored: ${j.unknown.join(", ")}]`;
            if (j.dropped_over_cap && j.dropped_over_cap.length)
                out += `\n[dropped, over the label cap: ${j.dropped_over_cap.join(", ")}]`;
            return out;
        },
    },
];

TOOLS.push({
    name: "retire",
    description:
        "Known unfinished behavior in your claimed area remains your responsibility. " +
        "Publishing a limitation does not complete that work. Address shared dependencies " +
        "that block other commands before moving on; retire only after completing your " +
        "claimed work or explicitly handing it over. First commit code " +
        "and publish durable findings and patch summaries. Then record a RETIRE event " +
        "on the shared board.",
    inputSchema: {
        type: "object",
        properties: { reason: { type: "string", description: "Optional explanation for retiring." } },
    },
    handler: async ({ reason }) => {
        const result = await TOOLS_BY_NAME.board_write.handler({
            type: "RETIRE",
            content: `Account @${workerAccount()} is retiring.`,
            detail: reason || "All my work is complete.",
        });
        if (JSON.parse(result).status !== "admitted") throw new Error(`${tool("retire")} rejected: ${result}`);
        return result;
    },
});

const TOOLS_BY_NAME = Object.fromEntries(TOOLS.map((t) => [t.name, t]));

function send(msg) {
    // stdout is reserved for newline-delimited JSON-RPC; diagnostics use stderr.
    process.stdout.write(JSON.stringify(msg) + "\n");
}


async function handle(msg) {
    const { id, method, params } = msg;
    if (method === "initialize") {
        send({
            jsonrpc: "2.0",
            id,
            result: {
                protocolVersion: "2024-11-05",
                capabilities: { tools: {} },
                serverInfo: { name: "mcp-board", version: "0.1.0" },
            },
        });
        return;
    }
    if (method === "notifications/initialized") return;
    if (method === "tools/list") {
        send({
            jsonrpc: "2.0",
            id,
            result: {
                tools: TOOLS.map((t) => ({
                    name: t.name,
                    description: t.description,
                    inputSchema: t.inputSchema,
                })),
            },
        });
        return;
    }
    if (method === "tools/call") {
        const { name, arguments: args } = params || {};
        const tool = TOOLS_BY_NAME[name];
        if (!tool) {
            send({ jsonrpc: "2.0", id, error: { code: -32601, message: `unknown tool ${name}` } });
            return;
        }
        try {
            const out = await tool.handler(args || {});
            send({
                jsonrpc: "2.0",
                id,
                result: { content: [{ type: "text", text: String(out) }] },
            });
        } catch (e) {
            send({
                jsonrpc: "2.0",
                id,
                result: {
                    isError: true,
                    content: [{ type: "text", text: `error: ${e.message || e}` }],
                },
            });
        }
        return;
    }
    if (method === "shutdown") {
        send({ jsonrpc: "2.0", id, result: null });
        setImmediate(() => process.exit(0));
        return;
    }
    if (id !== undefined && id !== null) {
        send({ jsonrpc: "2.0", id, error: { code: -32601, message: `method not found: ${method}` } });
    }
}

log(`starting; agent=${AGENT} board_url=${BOARD_URL} boards=${BOARD_IDS.join(",") || "(any)"}`);

const rl = readline.createInterface({ input: process.stdin });
rl.on("line", async (line) => {
    line = line.trim();
    if (!line) return;
    try {
        const msg = JSON.parse(line);
        await handle(msg);
    } catch (e) {
        log("parse error:", e.message);
    }
});
rl.on("close", () => process.exit(0));
