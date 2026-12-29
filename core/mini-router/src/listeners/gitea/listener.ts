/**
 * Use the wakeups of Gitea's event feed to fetch its notifications into the durable worker queue, and
 * fetch them every minute whatever the feed does: some Giteas let the router open none (a sign-in it
 * cannot make).
 * Save the source cursor only after ingesting the fetched notifications.
 */
import {
  advanceCursor,
  fetchNotificationsPage,
  NOTIFICATION_PAGE_SIZE,
  type GiteaNotificationRaw,
} from "./fetcher.ts";
import { giteaNotificationToUEM } from "./notification.ts";
import { detailPath, toDetail, withDetail, type GiteaDetail } from "./context.ts";
import { GiteaSSE } from "./sse.ts";
import type { EventStore } from "../../state.ts";
import type { UEM } from "../../uem.ts";
import type { GiteaFormAuth } from "../../gitea_form_auth.ts";
import { readRetryMs, sleep } from "../../runtime.ts";

export interface GiteaListenerOptions {
  agent: string;
  state: EventStore;
  baseUrl: string;
  token: string;
  auth: GiteaFormAuth;
  /** The product owner's username; their issue and PR comments are urgent. */
  human?: string;
  /** "inline": add the latest comment's author and opening text to each event. */
  eventContext?: string;
  onIngest?: (insertedCount: number) => void;
}

const MAX_PAGES = 20;
const POLL_MS = 60_000;
// How far apart a thread's change and the comment that made it may be timed by Gitea.
const CAUSE_WINDOW_MS = 10_000;

export function causedBy(changedAt: string | undefined, writtenAt: string | null): boolean {
  const changed = Date.parse(changedAt ?? "");
  const written = Date.parse(writtenAt ?? "");
  return Number.isFinite(changed) && Number.isFinite(written) && Math.abs(changed - written) <= CAUSE_WINDOW_MS;
}

export class GiteaListener {
  private wakers: Array<() => void> = [];
  private wakePending = false;
  sse: GiteaSSE | null = null;

  constructor(private opts: GiteaListenerOptions) {}

  async pollOnce(): Promise<void> {
    const { agent, state } = this.opts;
    const since = await state.getCursor(agent, "gitea");
    // Keep one lower bound across pages; advancing it mid-fetch could skip results.
    const items: GiteaNotificationRaw[] = [];
    let maxUpdatedAt: string | null = null;
    for (let n = 1; n <= MAX_PAGES; n++) {
      const page = await fetchNotificationsPage({
        baseUrl: this.opts.baseUrl,
        token: this.opts.token,
        since,
        page: n,
      });
      items.push(...page.items);
      if (page.maxUpdatedAt && (!maxUpdatedAt || page.maxUpdatedAt > maxUpdatedAt)) {
        maxUpdatedAt = page.maxUpdatedAt;
      }
      if (page.items.length < NOTIFICATION_PAGE_SIZE) break;
    }
    const observed = Date.now();
    const uems: UEM[] = [];
    for (const n of items) {
      const base = giteaNotificationToUEM(n, agent, observed);
      // One read serves both inline context and the product-owner check.
      const detail = this.opts.eventContext === "inline" || this.opts.human ? await this.detail(n) : null;
      const uem = this.opts.eventContext === "inline" ? { ...base, summary: withDetail(base.summary, detail) } : base;
      const human = this.opts.human?.toLowerCase();
      // From the owner only when the owner's comment is what this notification is about: written when the
      // thread last changed, not before a peer's push or merge that changed it since.
      const fromHuman = !!human && !!detail && detail.commentId !== null && detail.author.toLowerCase() === human
        && causedBy(n.updated_at, detail.at);
      uems.push(fromHuman ? { ...uem, urgent: true, summary: `URGENT from the product owner: ${uem.summary}` } : uem);
    }
    const next = advanceCursor(since, { items, maxUpdatedAt });
    let inserted = 0;
    for (const u of uems) {
      const id = await state.ingest(u, observed);
      if (id !== null) inserted++;
    }
    if (next) await state.setCursor(agent, "gitea", next);
    if (inserted > 0) this.opts.onIngest?.(inserted);
  }

  /** The latest comment (or the issue/PR body) behind a notification, if it can be read. */
  private async detail(n: GiteaNotificationRaw): Promise<GiteaDetail | null> {
    const target = detailPath(n);
    if (!target) return null;
    try {
      const headers: Record<string, string> = { Accept: "application/json", Authorization: `token ${this.opts.token}` };
      const res = await fetch(`${this.opts.baseUrl.replace(/\/$/, "")}${target.path}`,
        { headers, signal: AbortSignal.timeout(10_000) });
      if (!res.ok) return null;
      return toDetail((await res.json()) as Parameters<typeof toDetail>[0], target.path, target.isComment);
    } catch {
      return null;
    }
  }

  async runPolling(opts: {
    signal: AbortSignal;
    onError?: (e: unknown) => void;
  }): Promise<void> {
    const sse = new GiteaSSE({
      baseUrl: this.opts.baseUrl,
      auth: this.opts.auth,
      onTrigger: () => this.trigger(),
      ...(opts.onError ? { onError: opts.onError } : {}),
    });
    this.sse = sse;
    const sseTask = sse.run(opts.signal).catch((e) => {
      opts.onError?.(e);
    });
    try {
      // One fetch at start, then one per wake, and one a minute without a wake. A failed fetch is
      // repeated without waiting for another wake: the frame that announced its notifications will
      // not be sent again.
      let failures = 0;
      for (let first = true; !opts.signal.aborted; first = false) {
        if (!first && failures === 0) await this.waitForWake(opts.signal, POLL_MS);
        if (opts.signal.aborted) break;
        try {
          await this.pollOnce();
          failures = 0;
        } catch (e) {
          opts.onError?.(e);
          failures += 1;
          await sleep(readRetryMs(failures), opts.signal);
        }
      }
    } finally {
      await sseTask;
    }
  }

  trigger(): void {
    const ws = this.wakers;
    this.wakers = [];
    // Remember notifications that arrive while a fetch is already in progress.
    if (ws.length === 0) this.wakePending = true;
    for (const w of ws) w();
  }

  private waitForWake(signal: AbortSignal, timeoutMs: number): Promise<void> {
    if (this.wakePending) {
      this.wakePending = false;
      return Promise.resolve();
    }
    return new Promise<void>((resolve) => {
      let done = false;
      const finish = () => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        signal.removeEventListener("abort", finish);
        const index = this.wakers.indexOf(finish);
        if (index >= 0) this.wakers.splice(index, 1);
        resolve();
      };
      const timer = setTimeout(finish, timeoutMs);
      this.wakers.push(finish);
      signal.addEventListener("abort", finish, { once: true });
    });
  }
}
