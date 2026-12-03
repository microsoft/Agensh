/**
 * Ingest live Mattermost activity and recover recent posts after reconnects.
 * Both paths use the same event conversion and durable deduplication key.
 */
import type { EventStore } from "../../state.ts";
import { MattermostWS } from "./ws.ts";
import {
  isSelfAuthored,
  isSystemPost,
  markUrgentFromHuman,
  mattermostEventToUEM,
  withThreadContext,
  type MattermostWsEvent,
} from "./notification.ts";

export interface MattermostListenerOptions {
  agent: string;
  state: EventStore;
  baseUrl: string;
  token: string;
  hostHeader?: string;
  /** The product owner's username; their DMs and mentions are urgent. */
  human?: string;
  /** "inline": replies carry how their thread started (withThreadContext). */
  eventContext?: string;
  /** Catch-up window, back from the server's clock, when no durable cursor exists yet. */
  initialLookbackMs?: number;
  onIngest?: (insertedCount: number) => void;
  onError?: (e: unknown) => void;
}

/** Durable cursor source; the value is a Mattermost server timestamp in milliseconds. */
export const MATTERMOST_CURSOR_SOURCE = "mattermost";
export const DEFAULT_INITIAL_LOOKBACK_MS = 10 * 60_000;
/**
 * Each catch-up re-reads this much before the cursor. `since` is exclusive and posts
 * can share a millisecond or commit late; event-ID deduplication absorbs the repeats.
 */
export const CATCHUP_OVERLAP_MS = 60_000;
/** Mattermost returns at most this many posts for `since`, with no way to page further. */
export const MATTERMOST_SINCE_LIMIT = 1000;
/** Page size for the newest-first walk that replaces a capped `since` response. */
export const CATCHUP_PAGE_SIZE = 200;

export class MattermostListener {
  ws: MattermostWS;
  // Highest server timestamp fully ingested; null until loaded from the durable store.
  private cursor: number | null = null;
  private persistedCursor: number | null = null;
  private selfId: string | null | undefined = undefined;
  private channelCache: { id: string; name: string; display_name: string; type: string }[] | null = null;
  private polling = false;

  constructor(private opts: MattermostListenerOptions) {
    this.ws = new MattermostWS({
      baseUrl: opts.baseUrl,
      token: opts.token,
      ...(opts.hostHeader ? { hostHeader: opts.hostHeader } : {}),
      onEvent: (ev) => { void this.ingestEvent(ev); },
      onConnect: () => { void this.scheduleCatchup(); },
      ...(opts.onError ? { onError: opts.onError } : {}),
    });
  }

  async run(opts: { signal: AbortSignal }): Promise<void> {
    await this.ws.run(opts.signal);
  }

  private async scheduleCatchup(): Promise<void> {
    if (this.polling) return;
    this.polling = true;
    try {
      // Stagger REST catch-up when many workers reconnect to the same server.
      await new Promise((r) => setTimeout(r, Math.random() * 30_000));
      await this.pollOnce();
    } catch (e) {
      this.opts.onError?.(e);
    } finally {
      this.polling = false;
    }
  }

  async pollOnce(): Promise<void> {
    const base = this.opts.baseUrl.replace(/\/$/, "");
    const headers: Record<string, string> = { Authorization: `Bearer ${this.opts.token}` };
    if (this.opts.hostHeader) headers.Host = this.opts.hostHeader;
    let serverNow: number | null = null;
    const getJson = async (path: string): Promise<unknown> => {
      const ac = new AbortController();
      const t = setTimeout(() => ac.abort(), 15_000);
      try {
        const r = await fetch(`${base}${path}`, { headers, signal: ac.signal });
        if (!r.ok) throw new Error(`mattermost ${path} -> ${r.status}`);
        const date = Date.parse(r.headers.get("date") ?? "");
        if (Number.isFinite(date)) serverNow = date;
        return await r.json();
      } finally {
        clearTimeout(t);
      }
    };

    // REST posts expose user IDs, so resolve our own ID before filtering echoes.
    if (this.selfId === undefined) {
      try {
        this.selfId = str(await getJson("/api/v4/users/me"), "id") ?? null;
      } catch {
        this.selfId = null;
      }
    }

    if (this.cursor === null) {
      // A storage error must fail this poll, not silently fall back to a short window.
      const stored = parseCursor(await this.opts.state.getCursor(this.opts.agent, MATTERMOST_CURSOR_SOURCE));
      if (stored !== null) {
        this.cursor = this.persistedCursor = stored;
      } else {
        // First start: an explicit window on the server's clock, not the router's. A failed
        // request fails this poll and leaves the cursor unset; only a server that answers
        // without a usable Date falls back to the local clock.
        if (serverNow === null) await getJson("/api/v4/system/ping");
        const configured = this.opts.initialLookbackMs;
        const lookback = configured !== undefined && Number.isFinite(configured) && configured >= 0
          ? configured : DEFAULT_INITIAL_LOOKBACK_MS;
        // Whole milliseconds, so the stored cursor always parses back on restart.
        this.cursor = Math.max(0, Math.floor((serverNow ?? Date.now()) - lookback));
      }
    }
    // Pin the lower bound for this poll: retrying a failed page must not move it.
    const cursor = this.cursor;
    const since = Math.max(0, cursor - CATCHUP_OVERLAP_MS);
    let nextCursor = cursor;

    if (this.channelCache === null) {
      const acc: { id: string; name: string; display_name: string; type: string }[] = [];
      for (const team of asArray(await getJson("/api/v4/users/me/teams"))) {
        const teamId = str(team, "id");
        if (!teamId) continue;
        for (const ch of asArray(await getJson(`/api/v4/users/me/teams/${teamId}/channels`))) {
          const id = str(ch, "id");
          if (!id) continue;
          acc.push({
            id,
            name: str(ch, "name") ?? "",
            display_name: str(ch, "display_name") ?? "",
            type: str(ch, "type") ?? "",
          });
        }
      }
      this.channelCache = acc;
    }
    for (const ch of this.channelCache) {
      const chId = ch.id;
      // Ingest one post and advance the candidate cursor; false stops the poll uncommitted.
      const handle = async (p: Record<string, unknown>): Promise<boolean> => {
        // `since` matches edits and deletions too, so advance by the latest change.
        const changedAt = Math.max(...["create_at", "update_at", "edit_at", "delete_at"]
          .map((key) => Number(p[key] ?? 0)).filter(Number.isFinite));
        // Paging returns whole pages; posts unchanged since the window began are history.
        if (changedAt <= since) return true;
        if (!(this.selfId && p.user_id === this.selfId)) {
          const ev: MattermostWsEvent = {
            event: "posted",
            data: {
              post: JSON.stringify(p),
              channel_display_name: ch.display_name,
              channel_name: ch.name,
              channel_type: ch.type,
              sender_name: String(p.user_id ?? "?"),
            },
            broadcast: { channel_id: chId },
            seq: 0,
          } as MattermostWsEvent;
          if (!await this.ingestEvent(ev)) return false;
        }
        if (changedAt > nextCursor) nextCursor = changedAt;
        return true;
      };
      const recent = postsOf(await getJson(`/api/v4/channels/${chId}/posts?since=${Math.floor(since)}`));
      for (const p of recent) if (!await handle(p)) return;
      if (recent.length < MATTERMOST_SINCE_LIMIT) continue;
      // A capped response may omit posts and cannot be paged, so walk the channel
      // newest first until a page reaches back past the window. This walk sees new
      // posts by creation time; edits to older posts in the same burst can be missed.
      for (let pageNo = 0; ; pageNo += 1) {
        const page = postsOf(await getJson(
          `/api/v4/channels/${chId}/posts?page=${pageNo}&per_page=${CATCHUP_PAGE_SIZE}`));
        for (const p of page) if (!await handle(p)) return;
        const oldest = Math.min(...page.map((p) => Number(p.create_at ?? 0)));
        if (page.length < CATCHUP_PAGE_SIZE || oldest <= since) break;
      }
    }
    // Commit only after every channel/page completed durable ingestion.
    this.cursor = Math.max(cursor, nextCursor);
    if (this.cursor !== this.persistedCursor) {
      // The posts are already durable; a failed cursor write only widens the next re-read.
      await this.opts.state.setCursor(this.opts.agent, MATTERMOST_CURSOR_SOURCE, String(this.cursor));
      this.persistedCursor = this.cursor;
    }
  }

  /** The post that started a reply's thread, with its author's username. */
  private async threadRoot(ev: MattermostWsEvent): Promise<{ author: string; message: string } | null> {
    let rootId: string | undefined;
    try {
      rootId = (JSON.parse(String(ev.data?.post ?? "{}")) as { root_id?: string }).root_id;
    } catch {
      return null;
    }
    if (!rootId) return null;
    const base = this.opts.baseUrl.replace(/\/$/, "");
    const headers: Record<string, string> = { Authorization: `Bearer ${this.opts.token}` };
    if (this.opts.hostHeader) headers.Host = this.opts.hostHeader;
    const get = async (path: string) => {
      const r = await fetch(`${base}${path}`, { headers, signal: AbortSignal.timeout(10_000) });
      return r.ok ? ((await r.json()) as Record<string, unknown>) : null;
    };
    try {
      const root = await get(`/api/v4/posts/${rootId}`);
      if (!root) return null;
      const user = typeof root.user_id === "string" ? await get(`/api/v4/users/${root.user_id}`) : null;
      return { author: String(user?.username ?? root.user_id ?? "?"), message: String(root.message ?? "") };
    } catch {
      return null;
    }
  }

  private async ingestEvent(ev: MattermostWsEvent): Promise<boolean> {
    if (!isInterestingEvent(ev.event)) return true;
    if (isSelfAuthored(ev, this.opts.agent)) return true;
    if (isSystemPost(ev)) return true;
    const observed = Date.now();
    let uem = markUrgentFromHuman(mattermostEventToUEM(ev, this.opts.agent, observed), ev, this.opts.human);
    if (this.opts.eventContext === "inline") {
      uem = withThreadContext(uem, ev, await this.threadRoot(ev));
    }
    try {
      const id = await this.opts.state.ingest(uem, observed);
      if (id !== null) this.opts.onIngest?.(1);
      return true;
    } catch (e) {
      this.opts.onError?.(e);
      return false;
    }
  }
}

function parseCursor(value: string | null): number | null {
  if (value === null || !/^\d+$/.test(value)) return null;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) ? parsed : null;
}

/** A post list response's posts, newest first when the server sent an `order`. */
function postsOf(v: unknown): Record<string, unknown>[] {
  const list = v as { order?: unknown; posts?: Record<string, Record<string, unknown>> } | null;
  const posts = list?.posts ?? {};
  if (!Array.isArray(list?.order)) return Object.values(posts);
  return list.order.map((id) => posts[String(id)]).filter((p): p is Record<string, unknown> => Boolean(p));
}

function asArray(v: unknown): Record<string, unknown>[] {
  return Array.isArray(v) ? (v as Record<string, unknown>[]) : [];
}

function str(o: unknown, k: string): string | undefined {
  const v = (o as Record<string, unknown> | null)?.[k];
  return typeof v === "string" ? v : undefined;
}

function isInterestingEvent(name: string): boolean {
  return (
    name === "posted" ||
    name === "post_edited" ||
    name === "post_deleted" ||
    name === "reaction_added" ||
    name === "reaction_removed"
  );
}
