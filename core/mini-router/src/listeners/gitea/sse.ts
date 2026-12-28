/**
 * Maintain Gitea's cookie-authenticated event feed with heartbeat recovery: an SSE stream, and from
 * Gitea 28 on, which has none, a WebSocket with the same events.
 * notification-count frames wake REST ingestion; they are not event payloads.
 */
import http from "node:http";
import https from "node:https";
import WebSocket from "ws";
import type { GiteaFormAuth } from "../../gitea_form_auth.ts";
import { sleep, STABLE_CONNECTION_MS } from "../../runtime.ts";

export interface GiteaSSEOptions {
  baseUrl: string;
  auth: GiteaFormAuth;
  onTrigger: () => void;
  onError?: (e: unknown) => void;
}

const TRIGGER_EVENT = "notification-count";
const CLOSE_EVENT = "close";
const UNAUTHORIZED_DATA = "unauthorized";
// The code Gitea closes a WebSocket with whose session is not signed in.
const UNAUTHENTICATED_CODE = 3000;
const CONNECT_TIMEOUT_MS = 30_000;
// Gitea says something on either feed every 30 seconds at least.
const HEARTBEAT_TIMEOUT_MS = 45_000;

export class GiteaSSE {
  connected = false;
  lastFrameAt = 0;

  constructor(private readonly opts: GiteaSSEOptions) {}

  async run(signal: AbortSignal): Promise<void> {
    const initial = 500;
    const cap = 30_000;
    let backoff = initial;

    while (!signal.aborted) {
      const began = performance.now();
      try {
        await this.connectOnce(signal);
      } catch (e) {
        if (!signal.aborted) this.opts.onError?.(e);
      }
      if (signal.aborted) break;
      if (performance.now() - began >= STABLE_CONNECTION_MS) backoff = initial;
      const jitter = backoff * (0.75 + Math.random() * 0.5);
      await sleep(Math.min(jitter, cap), signal);
      backoff = Math.min(backoff * 2, cap);
    }
  }

  private async connectOnce(signal: AbortSignal): Promise<void> {
    const url = `${this.opts.baseUrl.replace(/\/$/, "")}/user/events`;

    const creds = await this.opts.auth.ensureCredentials();
    const headers: Record<string, string> = {
      ...creds.headers,
      Accept: "text/event-stream",
      "Cache-Control": "no-cache",
    };
    // The stream's first answer is waited for no longer than this (a stream that then goes silent is the
    // watchdog's, below); the timer is gone once the answer is there, so the stream itself has no limit.
    const opening = new AbortController();
    const unanswered = setTimeout(() => opening.abort(new Error("gitea SSE connect timed out")), CONNECT_TIMEOUT_MS);
    let res: Response;
    try {
      res = await fetch(url, { headers, signal: AbortSignal.any([signal, opening.signal]) });
    } finally {
      clearTimeout(unanswered);
    }
    if (res.status === 404) {
      await res.body?.cancel();
      return this.followSocket(creds.headers, signal);
    }
    if (!res.ok || !res.body) {
      const body = await res.text().catch(() => "");
      if (res.status === 401 || res.status === 403) {
        this.opts.auth.invalidate();
      }
      throw new Error(
        `gitea SSE connect failed: ${res.status} ${body.slice(0, 200)}`,
      );
    }

    this.opened();

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";

    const watchdog = this.watch("SSE", () => {
      reader.cancel().catch(() => {
      });
    });

    let unauthorized = false;
    try {
      while (!signal.aborted) {
        const { value, done } = await reader.read();
        if (done) return;
        this.lastFrameAt = Date.now();
        buf += decoder.decode(value, { stream: true });
        let idx: number;
        while ((idx = findFrameEnd(buf)) !== -1) {
          const frame = buf.slice(0, idx);
          buf = buf.slice(idx + (buf.startsWith("\r\n\r\n", idx) ? 4 : 2));
          const fr = parseFrame(frame);
          if (fr.event === CLOSE_EVENT && fr.data === UNAUTHORIZED_DATA) {
            unauthorized = true;
            this.opts.auth.invalidate();
            return;
          }
          if (fr.event === TRIGGER_EVENT) this.trigger();
        }
      }
    } finally {
      clearInterval(watchdog);
      try {
        reader.releaseLock();
      } catch {
      }
      this.connected = false;
      if (unauthorized) {
        throw new Error("gitea SSE unauthorized — session invalidated");
      }
    }
  }

  /** The same events over Gitea's WebSocket, until it is closed. */
  private async followSocket(headers: Record<string, string>, signal: AbortSignal): Promise<void> {
    if (signal.aborted) return;
    const url = `${this.opts.baseUrl.replace(/\/$/, "").replace(/^http/, "ws")}/-/ws`;
    // `ws` uses no agent unless it is given one, and without it not the environment's proxy (--use-env-proxy).
    const socket = new WebSocket(url, {
      headers,
      handshakeTimeout: CONNECT_TIMEOUT_MS,
      agent: url.startsWith("wss:") ? https.globalAgent : http.globalAgent,
    });
    const stop = () => socket.terminate();
    signal.addEventListener("abort", stop, { once: true });
    let watchdog: NodeJS.Timeout | undefined;
    try {
      const code = await new Promise<number>((resolve, reject) => {
        socket.on("error", reject);
        socket.on("close", resolve);
        socket.on("open", () => {
          this.opened();
          watchdog = this.watch("WebSocket", stop);
        });
        socket.on("ping", () => { this.lastFrameAt = Date.now(); });
        socket.on("message", (data) => {
          this.lastFrameAt = Date.now();
          if (eventType(data.toString()) === TRIGGER_EVENT) this.trigger();
        });
      });
      if (code === UNAUTHENTICATED_CODE) {
        this.opts.auth.invalidate();
        throw new Error("gitea WebSocket unauthorized — session invalidated");
      }
    } finally {
      clearInterval(watchdog);
      signal.removeEventListener("abort", stop);
      socket.terminate();
      this.connected = false;
    }
  }

  private opened(): void {
    this.connected = true;
    this.lastFrameAt = Date.now();
    // Frames sent while no feed was open are gone; fetch what they would have announced.
    this.trigger();
  }

  /** A feed that has gone silent is ended with `end`, so that the outer loop can authenticate and reconnect. */
  private watch(feed: string, end: () => void): NodeJS.Timeout {
    return setInterval(() => {
      if (Date.now() - this.lastFrameAt > HEARTBEAT_TIMEOUT_MS) {
        this.opts.onError?.(
          new Error(
            `gitea ${feed} heartbeat timeout (${HEARTBEAT_TIMEOUT_MS}ms without frame)`,
          ),
        );
        end();
      }
    }, Math.floor(HEARTBEAT_TIMEOUT_MS / 4));
  }

  private trigger(): void {
    try {
      this.opts.onTrigger();
    } catch (e) {
      this.opts.onError?.(e);
    }
  }
}

function eventType(message: string): string | null {
  try {
    return (JSON.parse(message) as { eventType?: string } | null)?.eventType ?? null;
  } catch {
    return null;
  }
}

interface ParsedFrame {
  event: string;
  data: string;
}

function parseFrame(frame: string): ParsedFrame {
  let event = "message";
  const dataLines: string[] = [];
  for (const line of frame.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue;
    if (line.startsWith("event:")) {
      event = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  return { event, data: dataLines.join("\n") };
}

function findFrameEnd(buf: string): number {
  // Accept both newline conventions without splitting a partially received frame.
  const a = buf.indexOf("\n\n");
  const b = buf.indexOf("\r\n\r\n");
  if (a === -1) return b;
  if (b === -1) return a;
  return Math.min(a, b);
}
