/**
 * Obtain and cache browser-session cookies for Gitea's event feed.
 * The notifications REST API uses a separate token; it cannot authenticate the feed.
 */
interface GiteaCredentials {
  headers: Record<string, string>;
  expiresAt: number;
}

export interface GiteaFormAuthOptions {
  baseUrl: string;
  username: string;
  password: string;
}

class AuthLockedError extends Error {
  constructor(
    remainingMs: number,
    lastError: string,
  ) {
    super(
      `auth locked for ${Math.ceil(remainingMs / 1000)}s (last error: ${lastError})`,
    );
    this.name = "AuthLockedError";
  }
}

// Gitea's session cookie (its default name), and the cookie that carried its CSRF token up to Gitea 1.25;
// 1.26 has none (it checks where a request comes from instead), and the form is then sent without the token.
const LOGIN_TIMEOUT_MS = 30_000;
const SESSION_COOKIE = "i_like_gitea";
const CSRF_COOKIE = "_csrf";
const DEFAULT_TTL_MS = 6 * 60 * 60 * 1000;
const DEFAULT_MAX_FAILURES = 5;
const DEFAULT_LOCK_MS = 60 * 1000;

export class GiteaFormAuth {
  private cached: GiteaCredentials | null = null;
  private inflight: Promise<GiteaCredentials> | null = null;
  private _consecutiveFailures = 0;
  private lockedUntil = 0;
  private lastError = "";

  constructor(private readonly opts: GiteaFormAuthOptions) {}

  get locked(): boolean {
    return this.lockedUntil > Date.now();
  }

  async ensureCredentials(): Promise<GiteaCredentials> {
    if (this.cached && this.cached.expiresAt > Date.now()) return this.cached;
    if (this.locked) {
      throw new AuthLockedError(
        this.lockedUntil - Date.now(),
        this.lastError,
      );
    }
    if (this.inflight) return this.inflight;
    // Coalesce reconnect attempts and back off after repeated login failures.
    this.inflight = this.login()
      .then((c) => {
        this._consecutiveFailures = 0;
        this.lockedUntil = 0;
        return c;
      })
      .catch((e) => {
        this._consecutiveFailures++;
        this.lastError = e instanceof Error ? e.message : String(e);
        if (this._consecutiveFailures >= DEFAULT_MAX_FAILURES) {
          this.lockedUntil = Date.now() + DEFAULT_LOCK_MS;
        }
        throw e;
      })
      .finally(() => {
        this.inflight = null;
      });
    return this.inflight;
  }

  invalidate(): void {
    this.cached = null;
  }

  private async login(): Promise<GiteaCredentials> {
    const base = this.opts.baseUrl.replace(/\/$/, "");
    const baseHeaders: Record<string, string> = {};
    const r1 = await fetch(`${base}/user/login`, {
      method: "GET",
      headers: { ...baseHeaders, Accept: "text/html" },
      signal: AbortSignal.timeout(LOGIN_TIMEOUT_MS),
    });
    if (!r1.ok) {
      const body = await r1.text().catch(() => "");
      throw new Error(
        `gitea login GET failed: ${r1.status} ${body.slice(0, 200)}`,
      );
    }
    const c1 = parseSetCookies(r1.headers);
    const sess1 = c1[SESSION_COOKIE];
    const csrf = c1[CSRF_COOKIE];
    if (!sess1) {
      throw new Error(`gitea login GET set no session cookie (${SESSION_COOKIE})`);
    }

    const form = new URLSearchParams();
    // Submit the CSRF token with the form where Gitea gave one, and retain the post-login session cookie.
    form.set("user_name", this.opts.username);
    form.set("password", this.opts.password);
    if (csrf) form.set("_csrf", csrf);
    const r2 = await fetch(`${base}/user/login`, {
      method: "POST",
      redirect: "manual",
      headers: {
        ...baseHeaders,
        "Content-Type": "application/x-www-form-urlencoded",
        Cookie: csrf ? `${SESSION_COOKIE}=${sess1}; ${CSRF_COOKIE}=${csrf}` : `${SESSION_COOKIE}=${sess1}`,
      },
      body: form.toString(),
      signal: AbortSignal.timeout(LOGIN_TIMEOUT_MS),
    });
    if (r2.status !== 303) {
      const body = await r2.text().catch(() => "");
      throw new Error(
        `gitea login POST expected 303, got ${r2.status} ${body.slice(0, 200)}`,
      );
    }
    const c2 = parseSetCookies(r2.headers);
    const sess2 = c2[SESSION_COOKIE];
    if (!sess2) {
      throw new Error("gitea login POST missing i_like_gitea cookie");
    }

    const creds: GiteaCredentials = {
      headers: { Cookie: `${SESSION_COOKIE}=${sess2}` },
      expiresAt: Date.now() + DEFAULT_TTL_MS,
    };
    this.cached = creds;
    return creds;
  }
}

function parseSetCookies(headers: Headers): Record<string, string> {
  const values: Record<string, string> = {};
  for (const line of headers.getSetCookie()) {
    const [pair] = line.split(";");
    if (!pair) continue;
    const eq = pair.indexOf("=");
    if (eq <= 0) continue;
    const name = pair.slice(0, eq).trim();
    const value = pair.slice(eq + 1).trim();
    values[name] = value;
  }
  return values;
}
