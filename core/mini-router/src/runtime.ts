/** Shared error formatting and abort-aware delays for router background loops. */
import { setTimeout as delay } from "node:timers/promises";

/** How long a listener's connection lasts for the wait before the next one to start over: a server that accepts a
 * connection and ends it at once is asked again later each time, as one that refuses it is. */
export const STABLE_CONNECTION_MS = 30_000;

export function errorMessage(error: unknown): string {
  if (error instanceof Error) return error.message;
  try {
    return JSON.stringify(error);
  } catch {
    return String(error);
  }
}

const READ_RETRY_MS: readonly number[] = [1_000, 2_000, 5_000, 15_000, 30_000];

/** The pause before repeating a failed read, jittered so that workers do not all retry at once. */
export function readRetryMs(failures: number): number {
  const base = READ_RETRY_MS[Math.min(Math.max(Math.floor(failures), 1), READ_RETRY_MS.length) - 1]!;
  return base * (0.75 + Math.random() * 0.5);
}

export function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  if (!signal) return delay(ms);
  if (signal.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      resolve();
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}
