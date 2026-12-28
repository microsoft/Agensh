/** Fetch shared context for turn starts. */

// A board that takes a connection and does not answer (its database stalled) must not hold a
// prompt for the minutes fetch would wait: the prompt then says that the board was not reached.
const BOARD_READ_TIMEOUT_MS = 30_000;

export interface BoardClientOpts {
  baseUrl?: string;
  /** What the run's board takes a request with (BOARD_TOKEN). */
  token?: string;
  agent: string;
  boardIds: string[];
  log?: (level: "info" | "warn" | "error", msg: string, err?: unknown) => void;
}

export class BoardClient {
  private readonly baseUrl?: string;
  private readonly headers: Record<string, string>;
  private readonly agent: string;
  private readonly boardIds: string[];
  private readonly log: (level: "info" | "warn" | "error", msg: string, err?: unknown) => void;

  constructor(opts: BoardClientOpts) {
    this.baseUrl = opts.baseUrl?.replace(/\/+$/, "") || undefined;
    this.headers = opts.token ? { "X-Board-Token": opts.token } : {};
    this.agent = opts.agent;
    this.boardIds = opts.boardIds.filter(Boolean);
    this.log = opts.log ?? (() => {});
  }

  get enabled(): boolean {
    return Boolean(this.baseUrl) && this.boardIds.length > 0;
  }

  async renderForPrompt(fresh = false): Promise<string> {
    if (!this.enabled) return "";
    const { boards: perBoard, unreachable } = await this.readBoards(fresh);
    const blocks: string[] = [];
    let anyContent = false;
    let anyDown = false;
    for (const boardId of this.boardIds) {
      const down = unreachable.has(boardId);
      const rendered = (perBoard.get(boardId) ?? "").trim();
      // A board with nothing new but its pinned run phase (the deadline reminders) has no notes to read;
      // the phase is still shown.
      const phase = /^==== RUN PHASE ====\n[\s\S]*?\n==== END RUN PHASE ====\s*/.exec(rendered)?.[0] ?? "";
      const notes = rendered.slice(phase.length).trim();
      const empty = !notes || notes === "(no shared lessons yet)";
      if (down) anyDown = true;
      else if (!empty) anyContent = true;
      const header =
        this.boardIds.length > 1 ? `==== SHARED CONTEXT: ${boardId} ====` : "==== SHARED CONTEXT ====";
      const body = down
        ? "(the shared board could not be reached this turn — its contents are UNKNOWN, not empty)"
        : empty
          ? (phase ? phase.trimEnd() + "\n\n" : "") + "(no unread shared notes)"
          : rendered;
      blocks.push(`${header}\n${body}`);
    }
    const guidance = anyDown
      ? "\n\nThe shared board could not be reached this turn, so the view above is " +
        "INCOMPLETE — treat it as unknown, not empty. Do NOT assume you are first: " +
        "peers may already have recorded facts, dead ends and fixes you cannot see " +
        "here. Publish what you find as usual; retry failed writes once the board recovers."
      : anyContent
        ? "\n\nThe entries above are notes published by your team. " +
          "Read them BEFORE acting: do not re-derive a FACT someone already " +
          "established, do not repeat a path recorded as FAIL, and check " +
          "UPDATE_SUMMARY entries before starting your own work."
        : "\n\nNo unread shared notes. Whatever you discover this turn is " +
          "what your peers will see, so publish concrete findings rather than plans.";
    return blocks.join("\n\n") + guidance + "\n==== END SHARED CONTEXT ====\n";
  }

  private async readBoards(fresh: boolean): Promise<{ boards: Map<string, string>; unreachable: Set<string> }> {
    // Snapshot returns unread gists across boards; full reads are a fallback.
    const out = new Map<string, string>();
    const missing = () => new Set(this.boardIds.filter((b) => !out.has(b)));
    const qs =
      `?viewer=${encodeURIComponent(this.agent)}` +
      `&boards=${encodeURIComponent(this.boardIds.join(","))}` + (fresh ? "&fresh=true" : "");
    try {
      const res = await fetch(`${this.baseUrl}/snapshot${qs}`,
        { method: "GET", headers: this.headers, signal: AbortSignal.timeout(BOARD_READ_TIMEOUT_MS) });
      if (res.ok) {
        const body = (await res.json()) as {
          boards?: Record<string, { rendered?: string }>;
        };
        for (const [bid, v] of Object.entries(body.boards ?? {})) {
          out.set(bid, v?.rendered ?? "");
        }
        if (out.size > 0) return { boards: out, unreachable: missing() };
      } else {
        this.log("warn", `board snapshot -> ${res.status}; falling back to per-board reads`);
      }
    } catch (err) {
      this.log("warn", `board snapshot failed; falling back to per-board reads`, err);
    }

    for (const boardId of this.boardIds) {
      try {
        const url =
          `${this.baseUrl}/board/${encodeURIComponent(boardId)}/read` +
          `?viewer=${encodeURIComponent(this.agent)}`;
        const res = await fetch(url,
          { method: "GET", headers: this.headers, signal: AbortSignal.timeout(BOARD_READ_TIMEOUT_MS) });
        if (res.ok) {
          const body = (await res.json()) as { rendered?: string };
          out.set(boardId, body.rendered ?? "");
        } else {
          this.log("warn", `board read ${boardId} -> ${res.status}`);
        }
      } catch (err) {
        this.log("warn", `board read ${boardId} failed`, err);
      }
    }
    return { boards: out, unreachable: missing() };
  }
}

export function parseBoardIds(raw: string | undefined): string[] {
  return (raw ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}
