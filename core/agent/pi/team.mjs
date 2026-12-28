/**
 * The team's MCP servers (Gitea, Mattermost, the board) in a worker's Pi: an extension that pi/acp.py loads for
 * the worker's session alone, so that nothing is written into the user's own configuration. pi/config.py wrote
 * the servers into the worker's configuration directory. And pictures: Pi leaves them out for a model that the user's
 * configuration does not say takes them, so the model is asked once, with a small one (AGENT_ASK_PICTURES).
 */
import { readFileSync } from "node:fs";

// A red square, 64 pixels wide.
const PICTURE = "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAS0lEQVR42u3PQQkAAAgAsetfWiP4FgYrsKZeS0BAQEBAQEBAQEBA"
    + "QEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEDgsqnc8OJg6Ln3AAAAAElFTkSuQmCC";

async function askPictures(model, registry) {
    if (!process.env.AGENT_ASK_PICTURES || !model || (model.input ?? []).includes("image")) return;
    const input = model.input;
    model.input = ["text", "image"];        // the session's own model, in this process alone
    let answer;
    try {
        answer = await registry.complete(model, { messages: [{ role: "user", timestamp: Date.now(), content: [
            { type: "text", text: "Reply with the word READY." }, { type: "image", data: PICTURE, mimeType: "image/png" }] }] },
            { signal: AbortSignal.timeout(120_000) });
    } catch (error) { answer = { stopReason: "error", errorMessage: String(error) }; }
    if (answer.stopReason === "error" || answer.stopReason === "aborted") {
        model.input = input;
        console.error(`[pi-team] ${model.id} is used without pictures: ${String(answer.errorMessage).slice(0, 200)}`);
    }
}

export default function (pi) {
    const { servers, outputBytes } = JSON.parse(readFileSync(`${process.env.AGENT_CONFIG_DIR}/pi-servers.json`, "utf8"));
    for (const [name, server] of Object.entries(servers)) pi.registerMcpServer(name, server);
    const missing = () => {
        const tools = pi.getAllTools().map((tool) => tool.name);
        return Object.keys(servers).filter((name) => !tools.some((tool) => tool.startsWith(`mcp__${name}__`)));
    };

    // Pi waits ten seconds for its servers and then begins without them. A worker can do nothing without the
    // team's, and those of a whole team that starts at once may take longer.
    let asked;
    pi.on("before_agent_start", async (_event, ctx) => {
        await (asked ??= askPictures(ctx.model, ctx.modelRegistry));
        const until = Date.now() + 1000 * Math.max(...Object.values(servers).map((server) => server.timeout));
        while (missing().length && Date.now() < until) await new Promise((resolve) => setTimeout(resolve, 100));
        if (missing().length) {
            console.error(`[pi-team] the team's MCP servers did not connect (${missing().join(", ")}); `
                + "exiting so that the session is started again");
            process.exit(1);
        }
    });

    // Pi cuts the middle out of a result of more than 20 KB. The board's tools return up to a whole board, and
    // peers' notices come appended to results: the model gets them whole, up to the run's own limit.
    pi.on("tool_result", (event) => {
        const whole = event.structuredContent?.content;
        if (!event.details?.fullOutputPath || !(event.details.server in servers) || !Array.isArray(whole)
            || whole.some((block) => block.type !== "text")
            || whole.reduce((sum, block) => sum + Buffer.byteLength(block.text), 0) > outputBytes) return;
        return { content: whole, structuredContent: event.structuredContent };
    });
}
