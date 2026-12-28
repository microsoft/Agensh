#!/usr/bin/env node
/**
 * Expose board read/write, history search and detail expansion as stdio MCP tools, and, where the run's
 * pack has it so (BOARD_EDITS), the change and the deletion of a note. Where every worker that retires is
 * replaced (REPLACE_RETIRED=always), the retire tool does not ask what decides nothing.
 * Bind requests to this worker's identity; the HTTP service enforces membership, and
 * takes a request only with the run's token (BOARD_TOKEN).
 */
"use strict";

const { readFileSync } = require("node:fs");
const http = require("node:http");
const https = require("node:https");
const { URL } = require("node:url");

const BOARD_URL = process.env.BOARD_SERVICE_URL;
if (!BOARD_URL) throw new Error("mcp-board requires BOARD_SERVICE_URL");
const AGENT = process.env.AGENT_NAME || "unknown-agent";
const BOARD_IDS = (process.env.BOARD_IDS || "").split(",").map((s) => s.trim()).filter(Boolean);
if (BOARD_IDS.length !== 1) throw new Error("mcp-board requires exactly one board in BOARD_IDS");
const BOARD_ID = BOARD_IDS[0];
const MAX_BOARD_ENTRIES = 2000;
// A tool as the model calls it: its harness puts MCP_TOOL_PREFIX before the name (board- under Copilot,
// mcp__board__ under Claude Code, Codex and Pi; core/agent/harness_config.py).
const tool = (name) => (process.env.MCP_TOOL_PREFIX || "") + name;

// The account that holds this worker's slot now: the bridge passes it to the harness for each generation; a
// harness that starts its servers without the bridge's environment leaves it to the bridge's turn record.
function workerAccount() {
    if (process.env.WORKER_ACCOUNT) return process.env.WORKER_ACCOUNT;
    try {
        const record = JSON.parse(readFileSync(`${process.env.ACP_SOCKET_DIR}/current-turn.json`, "utf8"));
        if (record && typeof record.username === "string" && record.username) return record.username;
    } catch { /* no record: the slot's own name */ }
    return AGENT;
}

function log(...args) {
    process.stderr.write("[mcp-board] " + args.map(String).join(" ") + "\n");
}

// How long the board may take to answer a request: less than a harness waits for a tool, so that the
// worker is told what happened.
const BOARD_TIMEOUT_MS = 60_000;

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
                    ...(process.env.BOARD_TOKEN ? { "X-Board-Token": process.env.BOARD_TOKEN } : {}),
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
                // An answer that is cut off (the board stopped in the middle of it) never ends.
                res.on("close", () => reject(new Error("the board's answer was cut off")));
                res.on("error", reject);
            }
        );
        req.on("error", reject);
        req.setTimeout(BOARD_TIMEOUT_MS, () => req.destroy(new Error(`the board did not answer in ${BOARD_TIMEOUT_MS / 1000}s`)));
        if (payload) req.write(payload);
        req.end();
    });
}


const TOOLS = [
    {
        name: "board_read",
        description:
            `Read the shared context board. Returns the full recent board ` +
            `(FACT / OBSERVED / FAIL / UPDATE_SUMMARY / CLAIM / SUGGESTION / ONBOARD / RETIRE), newest ${MAX_BOARD_ENTRIES} if the ` +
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
            `Write a typed gist to the shared context board. Types: FACT, OBSERVED, FAIL, UPDATE_SUMMARY, CLAIM, ` +
            `SUGGESTION. FACT/OBSERVED/FAIL/CLAIM: max 100 chars. UPDATE_SUMMARY: max 300 chars, in the format ` +
            `"files=A/B/C | idea=D | evidence=E"; the evidence is required and cannot be tbd/pending/unverified/etc. ` +
            `SUGGESTION: max 300 chars, for an area owned by others, use format ` +
            `"change=... | evidence=..." with concrete supporting evidence. ` +
            `The server checks the entry's form (nothing it says is verified) and returns "admitted" or ` +
            `"rejected" with reason. ` +
            (process.env.BOARD_CLAIM_TTL_SECONDS ? "" : `Your CLAIM is shown until you write another or retire: name all that you are on in it. `) +
            `Pass "detail" to store the FULL text behind the gist: peers see only your short gist, ` +
            `and can expand yours on demand with ${tool("board_unfold")} using the label returned here. ` +
            `Use it for anything too long for the cap — command output, a full error, a file listing.`,
        inputSchema: {
            type: "object",
            properties: {
                type: {
                    type: "string",
                    enum: ["FACT", "OBSERVED", "FAIL", "UPDATE_SUMMARY", "CLAIM", "SUGGESTION"],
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
                        "sub-task: a refined UPDATE_SUMMARY then REPLACES your earlier one instead " +
                        "of peers reading a stale one, and a FAIL strikes your own update " +
                        "summary. A fresh id per note silently disables both, and a note without one " +
                        "is linked to none: each UPDATE_SUMMARY stands, and a FAIL strikes none.",
                },
            },
            required: ["type", "content"],
        },
        handler: async ({ type, content, detail, delegation_id }) => {
            // (The system writes these: RETIRE ends the worker's session.)
            if (["RETIRE", "ONBOARD"].includes(String(type).toUpperCase())) {
                throw new Error(`${tool("board_write")}: ${type} is the system's; ${tool("retire")} retires you`);
            }
            const r = await httpRequest("POST", `/board/${encodeURIComponent(BOARD_ID)}/note`, {
                thread_id: AGENT,
                turn_id: process.env.ACP_TURN_ID || null,
                type,
                content,
                detail: detail || null,
                delegation_id: delegation_id || null,
            });
            // A note the board refuses for its form is an answer (status "rejected", with the reason); one it
            // does not take at all (no token, no member of the board) is an error, and is not written.
            if (r.status >= 400) throw new Error(`${tool("board_write")} ${r.status}: ${r.text}`);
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
                        "UPDATE_SUMMARY, CLAIM, SUGGESTION, ONBOARD, RETIRE. Omit to search all types. " +
                        "e.g. \"FAIL|UPDATE_SUMMARY\" to see only what was ruled out or finished.",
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

if (process.env.BOARD_EDITS === "true") {
    const answer = async (name, path, body) => {
        const r = await httpRequest("POST", `/board/${encodeURIComponent(BOARD_ID)}/${path}`, { thread_id: AGENT, ...body });
        if (r.status >= 400) throw new Error(`${tool(name)} ${r.status}: ${r.text}`);
        return JSON.stringify(r.json || { status: "error", detail: r.text });
    };
    TOOLS.push({
        name: "board_edit",
        description:
            `Change a gist on the shared context board that has turned out wrong or out of date, whoever wrote it. ` +
            `What you do not pass stays as it is; the new text is checked as a new entry's is. Peers are shown the ` +
            `change, and the gist has a new label from then on, which is returned. A CLAIM is changed by its author ` +
            `only, unless its author has retired; ONBOARD, RETIRE and the system's own entries are not changed. ` +
            `If somebody has changed or deleted the gist meanwhile, the answer is "rejected" and says what it is now.`,
        inputSchema: {
            type: "object",
            properties: {
                label: { type: "string", description: "The gist's label, which the board shows before it, e.g. \"G34\"" },
                content: { type: "string", description: `The new short gist (the caps of ${tool("board_write")})` },
                detail: { type: "string", description: "The new full text behind the gist; an empty one removes it" },
                type: {
                    type: "string",
                    enum: ["FACT", "OBSERVED", "FAIL", "UPDATE_SUMMARY", "CLAIM", "SUGGESTION"],
                    description: "The new type",
                },
            },
            required: ["label"],
        },
        handler: ({ label, content, detail, type }) => answer("board_edit", "edit", {
            label: String(label ?? ""), content: content ?? null, detail: detail ?? null, type: type ?? null,
        }),
    }, {
        name: "board_delete",
        description:
            `Delete gists from the shared context board that are wrong or no longer of use, whoever wrote them. ` +
            `Peers who have read one are told. What ${tool("board_edit")} does not change, this does not delete.`,
        inputSchema: {
            type: "object",
            properties: {
                labels: {
                    type: "array",
                    items: { type: "string" },
                    description: "Labels to delete, e.g. [\"G12\",\"G34\"]. Max 100.",
                },
                reason: { type: "string", description: "Why, for your peers. Max 100 chars." },
            },
            required: ["labels"],
        },
        handler: ({ labels, reason }) => answer("board_delete", "delete", {
            labels: (Array.isArray(labels) ? labels : [labels]).filter(Boolean).map(String), reason: reason ?? null,
        }),
    });
}

// Whether a retiring worker can name work that is still to be done and that no peer has claimed: what it passes
// decides whether a new agent takes its place. Models pass it in words or as a boolean.
function moreWork(value) {
    if (value === true || value === false) return value;
    const answer = String(value ?? "").trim().toLowerCase();
    if (["yes", "y", "true"].includes(answer)) return true;
    if (["no", "n", "false"].includes(answer)) return false;
    return null;
}

// Record the RETIRE that ends this worker's session, with its answer when it was asked for one.
async function retire(content, detail, more) {
    const r = await httpRequest("POST", `/board/${encodeURIComponent(BOARD_ID)}/note`, {
        thread_id: AGENT,
        turn_id: process.env.ACP_TURN_ID || null,
        type: "RETIRE",
        content,
        detail,
        more_work: more,
    });
    if (r.status >= 400) throw new Error(`${tool("retire")} ${r.status}: ${r.text}`);
    const result = JSON.stringify(r.json || { status: "error", detail: r.text });
    if (!r.json || r.json.status !== "admitted") throw new Error(`${tool("retire")} rejected: ${result}`);
    return result;
}

TOOLS.push(process.env.REPLACE_RETIRED === "always" ? {
    name: "retire",
    description:
        "Known unfinished behavior in your claimed area remains your responsibility. " +
        "Publishing a limitation does not complete that work. Address shared dependencies " +
        "that block other commands before moving on; retire only after completing your " +
        "claimed work or explicitly handing it over. First commit code " +
        "and publish durable findings and update summaries. Then record a RETIRE event " +
        "on the shared board.",
    inputSchema: {
        type: "object",
        properties: { reason: { type: "string", description: "Optional explanation for retiring." } },
    },
    handler: ({ reason }) => retire(`Account @${workerAccount()} is retiring.`, reason || "All my work is complete."),
} : {
    name: "retire",
    description:
        "End your session. Known unfinished work in your claimed area remains your responsibility. " +
        "Publishing a limitation does not complete that work. Address shared dependencies " +
        "that block your peers before moving on; retire only after completing your " +
        "claimed work or explicitly handing it over. First merge your work " +
        "and publish durable findings and update summaries. Pass `more_work`: \"yes\" if you can name " +
        "work that is still to be done and that no peer has claimed, \"no\" if you cannot. " +
        "Records a RETIRE event on the shared board.",
    inputSchema: {
        type: "object",
        properties: {
            more_work: {
                type: "string",
                enum: ["yes", "no"],
                description:
                    "Whether you can name work that is still to be done and that no peer has claimed: \"yes\" or \"no\".",
            },
        },
        required: ["more_work"],
    },
    handler: async ({ more_work }) => {
        const more = moreWork(more_work);
        if (more === null) {
            throw new Error(`${tool("retire")}: pass more_work as "yes" or "no": whether you can name ` +
                "work that is still to be done and that no peer has claimed");
        }
        return await retire(`Account @${workerAccount()} is retiring. Unclaimed work left: ${more ? "yes" : "no"}.`, null, more);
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

// The calls that are being answered: the input's end waits for them, so that a call sent just before it is
// answered and not dropped.
const answering = new Set();
const receive = (line) => {
    line = line.trim();
    if (!line) return;
    const answered = (async () => {
        try {
            await handle(JSON.parse(line));
        } catch (e) {
            log("parse error:", e.message);
        }
    })();
    answering.add(answered);
    answered.finally(() => answering.delete(answered));
};
// Messages end at a line feed and at nothing else: node:readline ends a line at U+2028 as well, which a note may hold.
let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
    const lines = (input + chunk).split("\n");
    input = lines.pop();
    lines.forEach(receive);
});
process.stdin.on("end", async () => {
    receive(input);
    await Promise.allSettled([...answering]);
    process.exit(0);
});
