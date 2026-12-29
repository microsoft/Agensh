/**
 * Ingest live Mattermost activity and recover recent posts after reconnects.
 * Both paths use the same event conversion and durable deduplication key.
 */
import type { EventStore } from "../../state.ts";
import { MattermostWS } from "./ws.ts";
import { isSelfAuthored, isSystemPost, markUrgentFromHuman, mattermostEventToUEM, mattermostEventTime, peerMessage, userMessage, withThreadContext, type MattermostWsEvent } from "./notification.ts";
import { readRetryMs, sleep } from "../../runtime.ts";

export interface MattermostListenerOptions {
  agent: string;
  username?: string;
  historySinceMs?: number;
  state: EventStore;
  baseUrl: string;
  token: string;
  /** The product owner's username; their DMs and mentions are urgent. */
  human?: string;
  /** The account that posts the kickoffs and the user's messages to the whole team. */
  kickoffSender?: string;
  /** Whether a peer's direct message, and a post that mentions the worker, interrupt the turn (peerMessage). */
  peersInterrupt?: boolean;
  /** "inline": replies carry how their thread started (withThreadContext). */
  eventContext?: string;
  /** Catch-up window, back from the server's clock, when no durable cursor exists yet. */
  initialLookbackMs?: number;
  /** The longest a catch-up waits before it reads, so that a team's routers do not all read at once. */
  catchupStaggerMs?: number;
  onIngest?: (insertedCount: number) => void;
  /** A message that interrupts was stored: it is not to wait for the turn's end. */
  onMessage?: () => void;
  onError?: (e: unknown) => void;
}

/** Durable cursor source; the value is a Mattermost server timestamp in milliseconds. */
export const MATTERMOST_CURSOR_SOURCE = "mattermost";
export const DEFAULT_INITIAL_LOOKBACK_MS = 10 * 60_000;
/** The catch-up stagger of a large team; the launcher gives a small team a shorter one. */
export const DEFAULT_CATCHUP_STAGGER_MS = 30_000;
/**
 * Each catch-up re-reads this much before the cursor. `since` is exclusive and posts
 * can share a millisecond or commit late; event-ID deduplication absorbs the repeats.
 */
export const CATCHUP_OVERLAP_MS = 60_000;
/** Mattermost returns at most this many posts for `since`, with no way to page further. */
export const MATTERMOST_SINCE_LIMIT = 1000;
/** Page size for the newest-first walk that replaces a capped `since` response. */
export const CATCHUP_PAGE_SIZE = 200;
/** The longest a message that interrupts waits for the catch-up, which may bring an older one. */
const CATCHUP_HOLD_MS = 60_000;
/** Authors resolved to usernames per request. */
const USER_LOOKUP_SIZE = 200;

export class MattermostListener {
  ws: MattermostWS;
  // Highest server timestamp fully ingested; null until loaded from the durable store.
  private cursor: number | null = null;
  private persistedCursor: number | null = null;
  private selfId: string | null = null;
  private readonly usernames = new Map<string, string>();
  private catchupWanted = false;
  private catchupRunning = false;
  // Since when posts may be missing that are older than the ones that arrive live; null when a catch-up has
  // read them all.
  private behindSince: number | null = performance.now();
  private hurry = new AbortController();
  private signal: AbortSignal | undefined;
  // Live events are stored one after another, in the order they came (a reply's thread lookup must not let
  // a later post overtake it).
  private live: Promise<void> = Promise.resolve();
  // The channels of the last catch-up, which name a live edit's, deletion's or reaction's channel.
  private readonly channels = new Map<string, { name: string; display_name: string; type: string }>();

  constructor(private opts: MattermostListenerOptions) {
    this.ws = new MattermostWS({
      baseUrl: opts.baseUrl,
      token: opts.token,
      onEvent: (ev) => { this.live = this.live.then(() => this.ingestLive(ev)); },
      onConnect: () => { void this.scheduleCatchup(); },
      ...(opts.onError ? { onError: opts.onError } : {}),
    });
  }

  async run(opts: { signal: AbortSignal }): Promise<void> {
    this.signal = opts.signal;
    await this.ws.run(opts.signal);
  }

  /**
   * How long (in ms) the messages that interrupt are to wait for one that was posted before them and is not
   * stored yet: until the catch-up after a connection is through, which then does not wait for its turn.
   */
  settle(): number {
    if (this.behindSince === null) return 0;
    this.hurry.abort();
    return Math.min(250, Math.max(0, this.behindSince + CATCHUP_HOLD_MS - performance.now()));
  }

  /** A live event: completed from what the catch-ups learned, and stored; one that cannot be stored is
   * recovered by a catch-up. */
  private async ingestLive(ev: MattermostWsEvent): Promise<void> {
    try {
      // An edit or a reaction of the worker's own names its author by ID only, and must not come back to it;
      // the first catch-up, which learns the ID, may not have run yet.
      if (this.selfId === null) await this.learnSelf();
      this.learn(ev);
      if (ev.event === "posted") await this.resolveUsernames([authorOf(ev) ?? ""]);
      if (!await this.ingestEvent(this.completed(ev))) void this.scheduleCatchup();
    } catch (e) {
      this.opts.onError?.(e);
      void this.scheduleCatchup();
    }
  }

  /** This account's ID, asked once; a server that does not answer leaves it to the next catch-up. */
  private async learnSelf(): Promise<void> {
    try {
      const r = await fetch(`${this.opts.baseUrl.replace(/\/$/, "")}/api/v4/users/me`,
        { headers: { Authorization: `Bearer ${this.opts.token}` }, signal: AbortSignal.timeout(10_000) });
      if (!r.ok) return;
      const id = ((await r.json()) as { id?: unknown }).id;
      if (typeof id === "string" && id) this.selfId ??= id;
    } catch { /* asked again with the next event, or learned by the catch-up */ }
  }

  /** A live post names its channel: kept for the edits and reactions that do not. */
  private learn(ev: MattermostWsEvent): void {
    if (ev.event !== "posted") return;
    const data = ev.data ?? {};
    const channelId = channelOf(ev);
    if (channelId && typeof data.channel_type === "string" && !this.channels.has(channelId)) {
      this.channels.set(channelId, { name: String(data.channel_name ?? ""),
        display_name: String(data.channel_display_name ?? ""), type: data.channel_type });
    }
  }

  /** Live edits, deletions and reactions carry no sender name or channel type: added where known. The sender of a
   *  live post is named by its ID as well: the server can say "System" for the first post in a new channel, and
   *  a kickoff would then not be taken for one. */
  private completed(ev: MattermostWsEvent): MattermostWsEvent {
    const data = { ...(ev.data ?? {}) } as MattermostWsEvent["data"];
    const actor = authorOf(ev);
    const username = actor && this.usernames.get(actor);
    if (username) data.sender_name = `@${username}`;
    const channelId = channelOf(ev);
    const channel = channelId ? this.channels.get(channelId) : undefined;
    if (channel && !data.channel_type) {
      data.channel_type = channel.type;
      data.channel_name ??= channel.name;
      data.channel_display_name ??= channel.display_name;
    }
    return { ...ev, data };
  }

  /**
   * Catch up after every (re)connection, repeating a failed catch-up: nothing sent later
   * brings back the posts it would have recovered, a worker's wake message among them.
   */
  private async scheduleCatchup(): Promise<void> {
    this.catchupWanted = true;
    this.behindSince ??= performance.now();
    if (this.catchupRunning) return;
    this.catchupRunning = true;
    this.hurry = new AbortController();
    try {
      // Stagger REST catch-up when many workers reconnect to the same server.
      await sleep(Math.random() * (this.opts.catchupStaggerMs ?? DEFAULT_CATCHUP_STAGGER_MS),
        AbortSignal.any([this.hurry.signal, ...(this.signal ? [this.signal] : [])]));
      let failures = 0;
      while (this.catchupWanted && !this.signal?.aborted) {
        // A connection made during this poll asks for one more: the poll may already
        // have read the channels that the newer outage left a gap in.
        this.catchupWanted = false;
        let complete = false;
        try {
          complete = await this.pollOnce();
        } catch (e) {
          this.opts.onError?.(e);
        }
        if (complete) {
          failures = 0;
          continue;
        }
        this.catchupWanted = true;
        failures += 1;
        await sleep(readRetryMs(failures), this.signal);
      }
      if (!this.catchupWanted) this.behindSince = null;
    } finally {
      this.catchupRunning = false;
    }
  }

  /** One catch-up read. False when a post could not be stored: the cursor then stays put. */
  async pollOnce(): Promise<boolean> {
    const base = this.opts.baseUrl.replace(/\/$/, "");
    const headers: Record<string, string> = { Authorization: `Bearer ${this.opts.token}` };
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
    this.selfId ??= str(await getJson("/api/v4/users/me"), "id") ?? null;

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
    const since = Math.max(0, cursor - CATCHUP_OVERLAP_MS, (this.opts.historySinceMs ?? 0) - 1);
    let nextCursor = cursor;

    // The channels are read on every catch-up: a direct-message channel opened since the
    // last one (a kickoff's, a peer's) is otherwise never recovered. This lists a
    // pre-connection task DM even for accounts with no team.
    const rawChannels = await getJson("/api/v4/users/me/channels");
    const channels = (Array.isArray(rawChannels) ? (rawChannels as Record<string, unknown>[]) : [])
      .filter((ch) => str(ch, "id"))
      .map((ch) => ({ id: str(ch, "id")!, name: str(ch, "name") ?? "",
        display_name: str(ch, "display_name") ?? "", type: str(ch, "type") ?? "" }));
    for (const { id, ...channel } of channels) this.channels.set(id, channel);
    // Every post of the window, from all channels, before any is queued: the queue's order
    // is the order of ingestion, and it must be the order the posts were written in.
    const found = new Map<string, { post: Record<string, unknown>; channel: typeof channels[number]; changedAt: number }>();
    for (const ch of channels) {
      const collect = (p: Record<string, unknown>): void => {
        // `since` matches edits and deletions too, so advance by the latest change.
        const changedAt = Math.max(...["create_at", "update_at", "edit_at", "delete_at"]
          .map((key) => Number(p[key] ?? 0)).filter(Number.isFinite));
        if (changedAt > nextCursor) nextCursor = changedAt;
        // Paging returns whole pages; posts unchanged since the window began are history. A deleted post is
        // no message, and an older post whose only change is its thread's (a reply, a reaction) is none either.
        const written = Number(p.create_at ?? 0) > since || Number(p.edit_at ?? 0) > since;
        if (changedAt > since && written && !(Number(p.delete_at ?? 0) > 0)) {
          found.set(`${String(p.id)}:${changedAt}`, { post: p, channel: ch, changedAt });
        }
      };
      const recent = postsOf(await getJson(`/api/v4/channels/${ch.id}/posts?since=${Math.floor(since)}`));
      recent.forEach(collect);
      if (recent.length < MATTERMOST_SINCE_LIMIT) continue;
      // A capped response may omit posts and cannot be paged, so walk the channel
      // newest first until a page reaches back past the window. This walk sees new
      // posts by creation time; edits to older posts in the same burst can be missed.
      for (let pageNo = 0; ; pageNo += 1) {
        const page = postsOf(await getJson(
          `/api/v4/channels/${ch.id}/posts?page=${pageNo}&per_page=${CATCHUP_PAGE_SIZE}`));
        page.forEach(collect);
        const oldest = Math.min(...page.map((p) => Number(p.create_at ?? 0)));
        if (page.length < CATCHUP_PAGE_SIZE || oldest <= since) break;
      }
    }
    const posts = [...found.values()]
      .filter(({ post }) => !(this.selfId && post.user_id === this.selfId))
      .sort((a, b) => Number(a.post.create_at ?? 0) - Number(b.post.create_at ?? 0) || a.changedAt - b.changedAt
        || String(a.post.id).localeCompare(String(b.post.id)));
    await this.resolveUsernames(posts.map(({ post }) => String(post.user_id ?? "")));
    for (const { post, channel } of posts) {
      const author = String(post.user_id ?? "?");
      const username = this.usernames.get(author);
      const ev: MattermostWsEvent = {
        // A post written before the window and edited in it is an edit, as the live event says.
        event: Number(post.create_at ?? 0) > since ? "posted" : "post_edited",
        data: {
          post: JSON.stringify(post),
          channel_display_name: channel.display_name,
          channel_name: channel.name,
          channel_type: channel.type,
          // Live events name the sender "@username"; the queue must not tell the two paths apart.
          sender_name: username ? `@${username}` : author,
        },
        broadcast: { channel_id: channel.id },
        seq: 0,
      } as MattermostWsEvent;
      // A post that cannot be stored stops the poll before the cursor moves past it.
      if (!await this.ingestEvent(ev)) return false;
    }
    // Commit only after every channel/page completed durable ingestion.
    this.cursor = Math.max(cursor, nextCursor);
    if (this.cursor !== this.persistedCursor) {
      // The posts are already durable; a failed cursor write only widens the next re-read.
      await this.opts.state.setCursor(this.opts.agent, MATTERMOST_CURSOR_SOURCE, String(this.cursor));
      this.persistedCursor = this.cursor;
    }
    return true;
  }

  /** Learn the usernames of authors not seen before. */
  private async resolveUsernames(ids: string[]): Promise<void> {
    const unknown = [...new Set(ids)].filter((id) => id && !this.usernames.has(id));
    for (let start = 0; start < unknown.length; start += USER_LOOKUP_SIZE) {
      const r = await fetch(`${this.opts.baseUrl.replace(/\/$/, "")}/api/v4/users/ids`, {
        method: "POST",
        headers: { Authorization: `Bearer ${this.opts.token}`, "Content-Type": "application/json" },
        body: JSON.stringify(unknown.slice(start, start + USER_LOOKUP_SIZE)),
        signal: AbortSignal.timeout(15_000),
      });
      // A server that refuses the lookup leaves these authors labelled by ID;
      // one that fails it fails this poll, which is then repeated.
      if (r.status >= 500) throw new Error(`mattermost /api/v4/users/ids -> ${r.status}`);
      if (!r.ok) return;
      const users = await r.json();
      for (const user of Array.isArray(users) ? (users as Record<string, unknown>[]) : []) {
        const id = str(user, "id");
        const username = str(user, "username");
        if (id && username) this.usernames.set(id, username);
      }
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
    if (isSelfAuthored(ev, this.opts.username ?? this.opts.agent)) return true;
    // A live edit, deletion or reaction names its author by ID only.
    if (this.selfId && authorOf(ev) === this.selfId) return true;
    if (isSystemPost(ev)) return true;
    const eventTime = mattermostEventTime(ev);
    if (eventTime && eventTime < (this.opts.historySinceMs ?? 0)) return true;
    const observed = Date.now();
    const fromUser = userMessage(ev, this.opts.kickoffSender, this.opts.agent, observed);
    const plain = fromUser ?? markUrgentFromHuman(mattermostEventToUEM(ev, this.opts.agent, observed), ev, this.opts.human,
      this.opts.username);
    let uem = plain;
    if (this.opts.peersInterrupt && !fromUser) uem = peerMessage(uem, ev, this.opts.kickoffSender, this.opts.username ?? this.opts.agent);
    if (!fromUser && (this.opts.eventContext === "inline" || (uem.interrupts && uem.kind !== "dm"))) {
      uem = withThreadContext(uem, ev, await this.threadRoot(ev));
    }
    try {
      let id = await this.opts.state.ingest(uem, observed);
      if (id === null && plain.event_id !== uem.event_id) {
        // It was here before, and the catch-up reads it as it was edited since: that waits as any edit does.
        uem = plain;
        id = await this.opts.state.ingest(uem, observed);
      }
      if (id !== null) this.opts.onIngest?.(1);
      if (id !== null && uem.interrupts) this.opts.onMessage?.();
      return true;
    } catch (e) {
      this.opts.onError?.(e);
      return false;
    }
  }
}

/** The user ID of an event's author: its post's or its reaction's. */
function authorOf(ev: MattermostWsEvent): string | undefined {
  for (const key of ["post", "reaction"] as const) {
    const raw = ev.data?.[key];
    if (typeof raw !== "string") continue;
    try {
      const value = JSON.parse(raw) as { user_id?: unknown };
      if (typeof value.user_id === "string") return value.user_id;
    } catch { /* not JSON: no author */ }
  }
  return undefined;
}

function channelOf(ev: MattermostWsEvent): string | undefined {
  const raw = ev.data?.post;
  if (typeof raw === "string") {
    try {
      const value = JSON.parse(raw) as { channel_id?: unknown };
      if (typeof value.channel_id === "string") return value.channel_id;
    } catch { /* not JSON */ }
  }
  return ev.broadcast?.channel_id;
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
