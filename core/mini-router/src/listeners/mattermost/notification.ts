/**
 * Normalize posts, edits, deletions and reactions into worker event messages.
 * Keep DM and channel message bodies untruncated, so long notices arrive whole.
 * Summaries normalize whitespace; the raw payload retains the original text.
 */
import { written } from "../../group_messages.ts";
import { USER_MESSAGE } from "../../state.ts";
import type { UEM } from "../../uem.ts";

export interface MattermostWsBroadcast {
  user_id?: string;
  channel_id?: string;
  team_id?: string;
  omit_users?: Record<string, boolean> | null;
}

export interface MattermostPost {
  id: string;
  create_at: number;
  edit_at: number;
  update_at?: number;
  delete_at?: number;
  user_id: string;
  channel_id: string;
  message: string;
  type?: string;
  root_id?: string;
  props?: Record<string, unknown>;
}

export interface MattermostWsEvent {
  event: string;
  data: Record<string, unknown> & {
    post?: string;
    reaction?: string;
    channel_display_name?: string;
    channel_name?: string;
    channel_type?: string;
    sender_name?: string;
    mentions?: string;
    team_id?: string;
  };
  broadcast: MattermostWsBroadcast;
  seq: number;
}

export interface MattermostReaction {
  user_id: string;
  post_id: string;
  emoji_name: string;
  create_at: number;
  channel_id?: string;
}

export function isSelfAuthored(ev: MattermostWsEvent, agent: string): boolean {
  if (!agent) return false;
  const post = parsePostMaybe(ev.data?.post);
  const raw = ev.data?.sender_name || post?.user_id;
  if (!raw) return false;
  const norm = (s: string) => s.replace(/^@/, "").trim().toLowerCase();
  return norm(raw) === norm(agent);
}

/** How to tell the direct message that starts a worker's session from any other. */
export interface KickoffMatch {
  /** The wake post the identity service recorded for this account; nothing else is its kickoff. */
  postId?: string;
  /** The account that runners post kickoffs as; without it, any direct message is one. */
  sender?: string;
}

export function isKickoff(
  payload: { source?: unknown; kind?: unknown; raw?: unknown; interrupts?: unknown },
  match: KickoffMatch,
): boolean {
  if (payload.source !== "mattermost" || payload.kind !== "dm") return false;
  const data = (payload.raw as { data?: { post?: unknown; sender_name?: unknown } } | null | undefined)?.data;
  if (match.postId) return parsePostMaybe(data?.post)?.id === match.postId;
  if (!match.sender) return true;
  // A message that interrupts is the user's own, who writes from the same account.
  return payload.interrupts !== true && typeof data?.sender_name === "string" && sameAccount(data.sender_name, match.sender);
}

/**
 * A message from the user to the whole team (`agensh tell`): a post in a channel by the account that posts the
 * kickoffs, marked with the line under which kickoffs sent later carry the message. It is the worker's next
 * prompt, as it was written, and is no chat message. Anybody else's post with that mark is one.
 */
export function userMessage(ev: MattermostWsEvent, sender: string | undefined, target_agent: string, observed_at: number): UEM | null {
  if (!sender || ev.event !== "posted" || ev.data?.channel_type === "D") return null;
  const post = parsePostMaybe(ev.data?.post);
  const heading = post?.props?.agensh_tell;
  if (!post || typeof heading !== "string" || !heading.trim()) return null;
  if (sameAccount(ev.data?.sender_name, sender)) {
    return {
      event_id: `user-message:${post.id}`, source: "system", target_agent, kind: USER_MESSAGE, summary: post.message,
      observed_at, interrupts: true, posted_at: post.create_at, raw: { prompt: true, heading: oneLine(heading), post_id: post.id },
    };
  }
  return null;
}

/**
 * A new message to this worker that interrupts its turn, where the run has those (DIRECT_MESSAGES=interrupt): a direct
 * message, or a post in a channel that mentions the worker by its slot, by its `account` or with everyone, of another
 * worker's or the user's. It is kept as it was written, and is not shown during a turn. What the run posts as the
 * administrator (`sender`), whose account is the user's, is marked and interrupts nobody: a skill's posts, and the
 * kickoffs, which are kept as they were written too.
 */
export function peerMessage(uem: UEM, ev: MattermostWsEvent, sender: string | undefined, account: string): UEM {
  const post = parsePostMaybe(ev.data?.post);
  if (!sender || !post || ev.event !== "posted") return uem;
  const administrators = sameAccount(ev.data.sender_name, sender), direct = ev.data.channel_type === "D";
  const summary = `${ev.data.sender_name ?? post.user_id} in ${direct ? "DM" : channelLabel(ev)}: ${written(post)}`;
  if (administrators && post.props?.agensh_run) return direct ? { ...uem, summary } : uem;
  if (!direct && !addresses(post.message, [uem.target_agent, account, ...EVERYONE])) return uem;
  // Under one ID also when it was edited before a catch-up read it.
  return { ...uem, event_id: `mattermost:post:${post.id}:0`, interrupts: true, posted_at: post.create_at, summary };
}

const EVERYONE = ["all", "channel", "here"];

/**
 * Whether a post mentions one of `names` with an @, as the chat finds mentions: not in code, in a link, or where a
 * longer name begins. In a quoted block, where the chat finds them too, somebody repeats what was said: none is there.
 */
export function addresses(text: string, names: string[]): boolean {
  let fence = "", code = true, list = false;        // `code`: whether an indented line would be code here
  const prose = text.split("\n").map((line) => {
    if (!fence && /^ {0,3}>/.test(line)) return "";   // a code block that a quotation begins ends with it
    const mark = /^[\s>*+-]*(`{3,}|~{3,})\s*([^`]*)$/.exec(line);
    if (fence) {
      if (mark && !mark[2] && mark[1]!.startsWith(fence)) fence = "";
      return "";
    }
    if (mark) fence = mark[1]!;
    if (fence) return "";
    if (!line.trim()) code = true;
    else if (/^( {4}|\t)/.test(line)) {
      if (code && !list) return "";
    } else {
      code = false;
      list = /^\s*([*+-]|\d+[.)])\s/.test(line) || (list && /^\s/.test(line));
    }
    return line;
  }).join("\n")
    .replace(/(?<![\\`])(`+)(?!`)(?:(?!\n\s*\n)[^])*?(?<!`)\1(?!`)/g, " ")
    .replace(/!?\[[^\]\n]*\]\([^)\n]*\)|\b(?:https?|ftp):\/\/[^\s<`]+|(?<![^\s(*_~])www\.[^\s<`]+/gi, " ");
  const name = names.map((one) => one.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|");
  return new RegExp(`(?<![\\p{L}\\p{N}@:._-])[:._-]*@(?:${name})[:._-]*(?![\\p{L}\\p{N}@:._-])`, "iu").test(prose);
}

function sameAccount(a: string | undefined, b: string): boolean {
  const norm = (s: string) => s.replace(/^@/, "").trim().toLowerCase();
  return typeof a === "string" && norm(a) === norm(b);
}

export function isSystemPost(ev: MattermostWsEvent): boolean {
  const raw = ev.data?.post;
  if (typeof raw !== "string") return false;
  try {
    const t = (JSON.parse(raw) as MattermostPost)?.type;
    return typeof t === "string" && t.startsWith("system_");
  } catch {
    return false;
  }
}

/** What a channel is called in a prompt. */
export function channelLabel(ev: MattermostWsEvent): string {
  return "#" + (ev.data?.channel_display_name || ev.data?.channel_name || parsePostMaybe(ev.data?.post)?.channel_id
    || ev.broadcast?.channel_id || "?");
}

export function mattermostEventToUEM(
  ev: MattermostWsEvent,
  target_agent: string,
  observed_at: number,
): UEM {
  if (ev.event === "reaction_added" || ev.event === "reaction_removed") {
    return reactionToUEM(ev, target_agent, observed_at);
  }
  const kind = mapKind(ev);
  const post = parsePostMaybe(ev.data?.post);
  const sender = ev.data?.sender_name || post?.user_id || "?";
  const summary = renderSummary({
    kind,
    sender,
    channel_type: ev.data?.channel_type,
    channelLabel: channelLabel(ev),
    text: post ? written(post) : undefined,
    malformed: ev.data?.post !== undefined && post === null,
  });
  const post_id = post?.id ?? `seq-${ev.seq}`;
  const edit_at = post?.edit_at ?? 0;
  const event_id = ev.event === "post_deleted"
    ? `mattermost:post_deleted:${post_id}`
    : `mattermost:post:${post_id}:${edit_at}`;
  return {
    event_id,
    source: "mattermost",
    target_agent,
    kind,
    summary,
    observed_at,
    raw: ev,
  };
}


/**
 * Mark the product owner's DMs and posts that @mention the worker as urgent, so
 * the board service delivers them mid-turn like DMs.
 */
export function markUrgentFromHuman(
  uem: UEM,
  ev: MattermostWsEvent,
  human: string | undefined,
  account?: string,
): UEM {
  if (!human || ev.event !== "posted") return uem;
  const norm = (s: string) => s.replace(/^@/, "").trim().toLowerCase();
  const sender = ev.data?.sender_name ?? "";
  if (norm(sender) !== norm(human)) return uem;
  const text = parsePostMaybe(ev.data?.post)?.message ?? "";
  // The worker is mentioned by the account that holds its slot now (a replacement's is not the slot's name),
  // or with everyone (@all, @channel, @here).
  const addressed = uem.kind === "dm" || mentions(text, uem.target_agent)
    || (account !== undefined && mentions(text, account)) || ["all", "channel", "here"].some((name) => mentions(text, name));
  if (!addressed) return uem;
  return { ...uem, urgent: true, summary: `URGENT from the product owner: ${uem.summary}` };
}

export function mentions(text: string, agent: string): boolean {
  const escaped = agent.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return new RegExp(`(^|[^\\w@-])@${escaped}(?![\\w-])`, "i").test(text);
}

/**
 * Inline context for Mattermost events (EVENT_CONTEXT=inline, and a post that interrupts): a reply says which
 * thread it belongs to and how that thread started; a long channel post names its
 * post id so the worker can read the rest.
 */
export function withThreadContext(
  uem: UEM,
  ev: MattermostWsEvent,
  root: { author: string; message: string } | null,
): UEM {
  if (ev.event !== "posted") return uem;
  const post = parsePostMaybe(ev.data?.post);
  if (!post) return uem;
  const parts: string[] = [uem.summary];
  if (post.root_id) {
    const start = root ? `${root.author}: "${oneLine(root.message, 120)}"` : "an earlier post";
    parts.push(`(reply in the thread of post ${post.root_id}, started by ${start})`);
  }
  return parts.length > 1 ? { ...uem, summary: parts.join(" "), ...(uem.interrupts ? { reply: parts[1] } : {}) } : uem;
}

// DM classification also determines eligibility for mid-turn notice delivery.
function mapKind(ev: MattermostWsEvent): string {
  if (ev.event === "post_edited") return "post_edited";
  if (ev.event === "post_deleted") return "post_deleted";
  if (ev.event === "posted") {
    switch (ev.data?.channel_type) {
      case "D": return "dm";
      case "G": return "group";
      case "O":
      case "P":
      default:  return "post";
    }
  }
  return ev.event;
}

function parsePostMaybe(raw: unknown): MattermostPost | null {
  if (typeof raw !== "string") return null;
  try {
    const o = JSON.parse(raw) as MattermostPost;
    if (typeof o.id !== "string") return null;
    return o;
  } catch {
    return null;
  }
}

function parseReactionMaybe(raw: unknown): MattermostReaction | null {
  if (typeof raw !== "string") return null;
  try {
    const o = JSON.parse(raw) as MattermostReaction;
    if (typeof o.post_id !== "string" || typeof o.user_id !== "string") return null;
    return o;
  } catch {
    return null;
  }
}

export function mattermostEventTime(ev: MattermostWsEvent): number {
  const post = parsePostMaybe(ev.data?.post);
  if (post) return Math.max(post.create_at || 0, post.edit_at || 0, post.update_at || 0, post.delete_at || 0);
  return parseReactionMaybe(ev.data?.reaction)?.create_at ?? 0;
}

function reactionToUEM(
  ev: MattermostWsEvent,
  target_agent: string,
  observed_at: number,
): UEM {
  const r = parseReactionMaybe(ev.data?.reaction);
  const kind = ev.event === "reaction_added" ? "reaction_added" : "reaction_removed";
  const verb = ev.event === "reaction_added" ? "reacted" : "unreacted";
  const emoji = r?.emoji_name ? `:${r.emoji_name}:` : "(unknown)";
  const post_id = r?.post_id ?? `seq-${ev.seq}`;
  const summary = r
    ? `${r.user_id} ${verb} ${emoji} on post ${post_id}`
    : `${verb} ${emoji} (malformed reaction payload)`;
  return {
    event_id: `mattermost:${kind}:${post_id}:${r?.user_id ?? "?"}:${r?.emoji_name ?? "?"}:${r?.create_at ?? `seq-${ev.seq}`}`,
    source: "mattermost",
    target_agent,
    kind,
    summary,
    observed_at,
    raw: ev,
  };
}

interface SummaryArgs {
  kind: string;
  sender: string;
  channel_type?: string;
  channelLabel: string;
  text?: string;
  malformed?: boolean;
}

function renderSummary(a: SummaryArgs): string {
  const isDM = a.channel_type === "D" || a.kind === "dm";
  const where = isDM ? "DM" : a.channelLabel;
  const body = a.malformed
    ? "(malformed post payload)"
    : oneLine(a.text ?? "(no text)");
  return `${a.sender} in ${where}: ${body}`;
}

function oneLine(s: string, max?: number): string {
  const flat = s.replace(/\s+/g, " ").trim();
  // Cut by characters, not UTF-16 units: half a character is not text the event store accepts.
  const characters = max === undefined ? [] : Array.from(flat);
  if (max === undefined || characters.length <= max) return flat;
  return characters.slice(0, max - 1).join("") + "…";
}
