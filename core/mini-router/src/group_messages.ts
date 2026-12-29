/**
 * Keep the latest 32 group messages in a batch inline; save larger batches as JSONL.
 * The saved file contains every group message in that batch, with full post text.
 */
import { createHash, randomUUID } from "node:crypto";
import { mkdir, open, rename, unlink } from "node:fs/promises";
import { join } from "node:path";
import type { EventRow, UEMLike } from "./state.ts";

// Keep SQL selection aligned with isGroupMessage(), including edits and deletions.
export const GROUP_CHAT_SQL = `COALESCE(source = 'mattermost' AND (
  json_extract(payload, '$.kind') IN ('post', 'group')
  OR (json_extract(payload, '$.kind') IN ('post_edited', 'post_deleted')
      AND json_extract(payload, '$.raw.data.channel_type') IN ('O', 'P', 'G'))
), 0)`;

export function isGroupMessage(payload: UEMLike): boolean {
  if (payload.source !== "mattermost") return false;
  if (payload.kind === "post" || payload.kind === "group") return true;
  const raw = payload.raw as { data?: { channel_type?: string } } | undefined;
  return (payload.kind === "post_edited" || payload.kind === "post_deleted")
    && ["O", "P", "G"].includes(raw?.data?.channel_type ?? "");
}

/** Whether a post counts among the 32: a message that interrupts is always shown, but what came before it in its
 *  channel is as any post (EventStore.messages). */
function isBacklog(payload: UEMLike): boolean {
  return isGroupMessage(payload) && (payload.interrupts !== true || payload.earlier === true);
}

/** The account that wrote a chat message, with the @. */
export function messageSender(payload: UEMLike): string {
  return String((payload.raw as { data?: { sender_name?: string } } | undefined)?.data?.sender_name ?? "?");
}

/** A chat message as it was written, with what is attached to it. */
export function messageText(payload: UEMLike): string {
  const post = chatPost(payload);
  return typeof post.message === "string" ? written(post) : String(payload.summary ?? "");
}

/** A post's text; then its attachments, and its files, each with the command that gets it (a worker has no tool for that). */
export function written(post: object): string {
  const { message, metadata, props } = post as {
    message?: string; metadata?: { files?: { id: string; name?: string; size?: number }[] };
    props?: { attachments?: { title?: string; text?: string; fallback?: string; fields?: { title?: string; value?: unknown }[] }[] };
  };
  const attachments = Array.isArray(props?.attachments) ? props.attachments : [], files = metadata?.files ?? [];
  return [message, ...attachments.map((one) => [one?.title, one?.text ?? one?.fallback,
    ...(one?.fields ?? []).map((field) => `${field.title ?? ""}: ${String(field.value ?? "")}`)].filter(Boolean).join("\n")),
  ...files.map((file) => `[attached file ${file.name} (${file.size} bytes): curl -H "Authorization: Bearer $MATTERMOST_TOKEN" `
    + `${(process.env.MATTERMOST_HOST ?? "").replace(/\/+$/, "")}/api/v4/files/${file.id}]`)].filter(Boolean).join("\n\n");
}

/** The channel a chat message is in, and when it was written, or edited or deleted when it says that. */
export function messagePlace(payload: UEMLike): { channel: string; at: number } {
  const post = chatPost(payload);
  const times = [post.create_at, ...(payload.kind === "post" || payload.kind === "group" ? [] : [post.edit_at, post.delete_at])];
  return { channel: String(post.channel_id ?? ""), at: Math.max(...times.map((time) => Number(time) || 0)) };
}

function chatPost(payload: UEMLike): Record<string, unknown> {
  const raw = payload.raw as { data?: { post?: string } } | undefined;
  try {
    return (JSON.parse(raw?.data?.post ?? "") as Record<string, unknown> | null) ?? {};
  } catch {
    return {};
  }
}

export async function groupMessagePayloads(batch: EventRow[], directory: string, username: string): Promise<UEMLike[]> {
  const limit = 32;
  const messages = batch.filter((row) => isBacklog(row.payload));
  if (messages.length <= limit) return batch.map((row) => row.payload);
  const earlier = messages.slice(0, -limit);
  const latest = new Set(messages.slice(-limit).map((row) => row.id));
  const digest = createHash("sha256").update(messages.map((row) => row.id).join(",")).digest("hex").slice(0, 16);
  const path = join(directory, `group-messages-${digest}.jsonl`);
  await mkdir(directory, { recursive: true, mode: 0o755 });
  const temporary = path + "." + randomUUID() + ".tmp";
  try {
    const file = await open(temporary, "wx", 0o644);
    try {
      await file.writeFile(messages.map((row) => JSON.stringify({
        id: row.id, ...row.payload, message: messageText(row.payload),
      })).join("\n") + "\n");
      await file.sync();
    } finally {
      await file.close();
    }
    await rename(temporary, path);
    // Seal the file and its directory entry before advertising the path to the worker.
    const parent = await open(directory, "r");
    try { await parent.sync(); } finally { await parent.close(); }
  } catch (error) {
    await unlink(temporary).catch(() => undefined);
    throw error;
  }
  const handle = "@" + username.replace(/^@/, "");
  // Match the complete handle so worker1 does not count mentions of worker10.
  const escaped = handle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const mention = new RegExp(`(?<![a-zA-Z0-9_.@-])${escaped}(?![a-zA-Z0-9_-]|\\.[a-zA-Z0-9_.-])`, "gi");
  const count = earlier.reduce((n, row) => n + (messageText(row.payload).match(mention)?.length ?? 0), 0);
  const last = messages[messages.length - 1]!.payload;
  const notice: UEMLike = {
    event_id: `group-message-history:${digest}`, source: "system", target_agent: last.target_agent,
    kind: "group_message_history", observed_at: last.observed_at,
    summary: `Showing the latest ${limit} group-chat messages. ${earlier.length} earlier messages are saved in ${path} `
      + `(the file contains all ${messages.length} queued group-chat messages, including full message text). `
      + `You are mentioned ${count} times in the earlier messages. Search the file for "${handle}" to find your mentions.`,
    raw: { path, total: messages.length, earlier: earlier.length, mentions: count, username },
  };
  return [notice, ...batch.filter((row) => !isBacklog(row.payload) || latest.has(row.id)).map((row) => row.payload)];
}
