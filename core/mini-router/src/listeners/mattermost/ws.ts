/** Maintain a token-authenticated Mattermost WebSocket and reconnect with jitter. */
import WebSocket from "ws";
import type { MattermostWsEvent } from "./notification.ts";
import { sleep, STABLE_CONNECTION_MS } from "../../runtime.ts";

export interface MattermostWSOptions {
  baseUrl: string;
  token: string;
  onEvent: (ev: MattermostWsEvent) => void;
  onConnect?: () => void;
  onError?: (e: unknown) => void;
  handshakeTimeoutMs?: number;
  heartbeatIntervalMs?: number;
  livenessTimeoutMs?: number;
}

export class MattermostWS {
  constructor(private opts: MattermostWSOptions) {}

  async run(signal: AbortSignal): Promise<void> {
    const initial = 500;
    const cap = 30_000;
    let backoff = initial;
    while (!signal.aborted) {
      const began = performance.now();
      try {
        await this.connectOnce(signal);
      } catch (e) {
        this.opts.onError?.(e);
      }
      if (signal.aborted) break;
      if (performance.now() - began >= STABLE_CONNECTION_MS) backoff = initial;
      const jitter = backoff * (0.75 + Math.random() * 0.5);
      await sleep(Math.min(jitter, cap), signal);
      backoff = Math.min(backoff * 2, cap);
    }
  }

  private async connectOnce(signal: AbortSignal): Promise<void> {
    if (signal.aborted) return;
    const wsUrl = httpToWs(this.opts.baseUrl) + "/api/v4/websocket";
    const headers: Record<string, string> = {};
    const handshakeMs = this.opts.handshakeTimeoutMs ?? Number(process.env.MATTERMOST_WS_HANDSHAKE_MS ?? 15_000);
    const heartbeatMs = this.opts.heartbeatIntervalMs ?? 30_000;
    const livenessMs = this.opts.livenessTimeoutMs ?? Number(process.env.MATTERMOST_WS_LIVENESS_MS ?? 60_000);
    if (![handshakeMs, heartbeatMs, livenessMs].every((value) => Number.isFinite(value) && value > 0)) {
      throw new Error("Mattermost WebSocket timeouts must be positive finite milliseconds");
    }
    const sock = new WebSocket(wsUrl, { headers, handshakeTimeout: handshakeMs });

    let onAbort = () => {
      try { sock.terminate(); } catch {   }
    };
    signal.addEventListener("abort", onAbort, { once: true });

    let pinger: NodeJS.Timeout | null = null;

    const closed = new Promise<void>((resolve, reject) => {
      sock.once("error", (err: Error) => signal.aborted ? resolve() : reject(err));
      sock.once("close", () => resolve());
      let lastReceived = Date.now();
      sock.on("pong", () => { lastReceived = Date.now(); });
      sock.on("open", () => {
        lastReceived = Date.now();
        // Mattermost authenticates inside the socket protocol after the upgrade.
        sock.send(JSON.stringify({
          seq: 1,
          action: "authentication_challenge",
          data: { token: this.opts.token },
        }));
        pinger = setInterval(() => {
          if (Date.now() - lastReceived >= livenessMs) {
            reject(new Error(`Mattermost WebSocket liveness timeout: no pong or traffic for ${livenessMs}ms`));
            sock.terminate();
            return;
          }
          try { sock.ping(); } catch {   }
        }, Math.min(heartbeatMs, Math.max(1, Math.floor(livenessMs / 2))));
        try { this.opts.onConnect?.(); } catch (err) { this.opts.onError?.(err); }
      });
      sock.on("message", (data) => {
        lastReceived = Date.now();
        let parsed: unknown;
        try {
          parsed = JSON.parse(data.toString());
        } catch (err) {
          this.opts.onError?.(err);
          return;
        }
        if (typeof parsed === "object" && parsed && "event" in parsed) {
          try {
            this.opts.onEvent(parsed as MattermostWsEvent);
          } catch (err) {
            this.opts.onError?.(err);
          }
        }
      });
    });

    try {
      await closed;
    } finally {
      if (pinger) clearInterval(pinger);
      signal.removeEventListener("abort", onAbort);
      sock.terminate();
    }
  }
}

function httpToWs(url: string): string {
  if (url.startsWith("http://")) return "ws://" + url.slice("http://".length);
  if (url.startsWith("https://")) return "wss://" + url.slice("https://".length);
  return url;
}
