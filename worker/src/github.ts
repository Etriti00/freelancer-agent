/**
 * Starts the workflow as a GitHub App. Its installation may do nothing but start and
 * manage workflow runs of this one repository, and each token is made for one event.
 */
import type { RelayEvent } from "./event";

const API = "https://api.github.com";
const WORKFLOW = "telegram-event.yml";
/** For the token and the dispatch together; Telegram waits for the answer. */
const TIMEOUT_MS = 8_000;
/** GitHub recommends the first because clocks differ, and allows 10 minutes at most. */
const ISSUED_BEFORE_S = 60;
const EXPIRES_AFTER_S = 120;
const HEADERS = {
  Accept: "application/vnd.github+json",
  "Content-Type": "application/json",
  "User-Agent": "telegram-relay",
  "X-GitHub-Api-Version": "2026-03-10",
};

/** Null if GitHub confirmed the start, else a short code. */
export async function startWorkflow(event: RelayEvent, env: Env): Promise<string | null> {
  let key: CryptoKey;
  try {
    key = await privateKey(env.GITHUB_APP_PRIVATE_KEY);
  } catch {
    return "private_key"; // The error could quote it.
  }
  const signal = AbortSignal.timeout(TIMEOUT_MS);
  const [owner = "", repository = ""] = env.GITHUB_REPOSITORY.split("/");
  try {
    const granted = await post(
      `/app/installations/${env.GITHUB_APP_INSTALLATION_ID}/access_tokens`,
      await appToken(env.GITHUB_APP_CLIENT_ID, key),
      { repositories: [repository], permissions: { actions: "write" } },
      signal,
    );
    if (!granted.ok) {
      await granted.body?.cancel();
      return `token_http_${granted.status.toString()}`;
    }
    const { token } = await granted.json<{ token?: unknown }>();
    if (typeof token !== "string") return "token_missing";
    const started = await post(
      `/repos/${owner}/${repository}/actions/workflows/${WORKFLOW}/dispatches`,
      token,
      { ref: "main", inputs: { event: JSON.stringify(event) } },
      signal,
    );
    await started.body?.cancel();
    return started.ok ? null : `http_${started.status.toString()}`;
  } catch (error) {
    return error instanceof DOMException && error.name === "TimeoutError"
      ? "timeout"
      : "connection";
  }
}

function post(path: string, token: string, body: object, signal: AbortSignal): Promise<Response> {
  return fetch(API + path, {
    method: "POST",
    headers: { ...HEADERS, Authorization: `Bearer ${token}` },
    body: JSON.stringify(body),
    redirect: "manual", // Never take the token to another address.
    signal,
  });
}

async function privateKey(pem: string): Promise<CryptoKey> {
  const base64 = pem.replace(/-----(BEGIN|END) PRIVATE KEY-----|\s/g, "");
  return crypto.subtle.importKey(
    "pkcs8",
    Uint8Array.from(atob(base64), (char) => char.charCodeAt(0)),
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["sign"],
  );
}

/** The proof that this is the app, which is good for nothing but asking for a token. */
async function appToken(clientId: string, key: CryptoKey): Promise<string> {
  const now = Math.floor(Date.now() / 1000);
  const claims = { iat: now - ISSUED_BEFORE_S, exp: now + EXPIRES_AFTER_S, iss: clientId };
  const encoder = new TextEncoder();
  const signed = [{ alg: "RS256", typ: "JWT" }, claims]
    .map((part) => base64Url(encoder.encode(JSON.stringify(part))))
    .join(".");
  const signature = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, encoder.encode(signed));
  return `${signed}.${base64Url(new Uint8Array(signature))}`;
}

function base64Url(bytes: Uint8Array): string {
  return btoa(String.fromCharCode(...bytes))
    .replaceAll("+", "-")
    .replaceAll("/", "_")
    .replaceAll("=", "");
}
