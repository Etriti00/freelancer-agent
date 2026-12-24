/**
 * The doorbell between Telegram and GitHub Actions (ADR 0001). It decides nothing: it
 * passes a tap or a message of the owner on to the workflow, and everything else ends here.
 *
 * Logs hold codes only, never the update, an address or an error text.
 */
import { relayed, type RelayEvent } from "./event";

const WORKFLOW = "telegram-event.yml";
const DISPATCH_TIMEOUT_MS = 8_000;
/** Telegram may escape each letter outside ASCII to 6 bytes. */
export const MAX_BODY_BYTES = 64 * 1024;
const SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token";

export default {
  async fetch(request, env): Promise<Response> {
    const ownerId = Number(env.OWNER_ID);
    // Without this a missing secret would be one that anybody can guess.
    if (
      !env.WEBHOOK_SECRET ||
      !env.WEBHOOK_PATH_SECRET ||
      !env.GITHUB_TOKEN ||
      !(Number.isSafeInteger(ownerId) && ownerId > 0)
    ) {
      log("not_configured");
      return new Response(null, { status: 500 });
    }
    if (request.method !== "POST" || !(await isTelegram(request, env))) return nothing();
    const body = await readCapped(request);
    const found = body === null ? null : relayed(parsed(body), ownerId);
    if (found === null) {
      log("ignored");
      return nothing();
    }
    const problem = await dispatch(found.event, env);
    if (problem !== null) {
      log("dispatch_failed", problem);
      // No acknowledgement, so that Telegram delivers it again.
      return new Response(null, { status: 500 });
    }
    log("dispatched");
    if (found.callbackQueryId === undefined) return nothing();
    return Response.json({
      method: "answerCallbackQuery",
      callback_query_id: found.callbackQueryId,
      text: "Received",
    });
  },
} satisfies ExportedHandler<Env>;

/** What a stranger gets too, so they learn nothing. */
function nothing(): Response {
  return new Response(null, { status: 200 });
}

function log(outcome: string, code?: string): void {
  console.log(JSON.stringify({ outcome, code }));
}

async function isTelegram(request: Request, env: Env): Promise<boolean> {
  const path = new URL(request.url).pathname;
  const [pathOk, headerOk] = await Promise.all([
    same(path, `/telegram/${env.WEBHOOK_PATH_SECRET}`),
    same(request.headers.get(SECRET_HEADER) ?? "", env.WEBHOOK_SECRET),
  ]);
  return pathOk && headerOk;
}

/** Compares in constant time; the hashes also hide the length. */
async function same(given: string, expected: string): Promise<boolean> {
  const encoder = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(given)),
    crypto.subtle.digest("SHA-256", encoder.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(a, b);
}

/** The body as text, or null if it is larger than allowed. The header is not trusted. */
async function readCapped(request: Request): Promise<string | null> {
  if (request.body === null) return "";
  const decoder = new TextDecoder();
  let text = "";
  let size = 0;
  for await (const chunk of request.body as ReadableStream<Uint8Array>) {
    size += chunk.byteLength;
    if (size > MAX_BODY_BYTES) return null;
    text += decoder.decode(chunk, { stream: true });
  }
  return text + decoder.decode();
}

function parsed(body: string): unknown {
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

/** Starts the workflow; null if GitHub confirmed it, else a short code. */
async function dispatch(event: RelayEvent, env: Env): Promise<string | null> {
  const url = `https://api.github.com/repos/${env.GITHUB_REPOSITORY}/actions/workflows/${WORKFLOW}/dispatches`;
  try {
    const response = await fetch(url, {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        "Content-Type": "application/json",
        "User-Agent": "telegram-relay",
        "X-GitHub-Api-Version": "2026-03-10",
      },
      body: JSON.stringify({ ref: "main", inputs: { event: JSON.stringify(event) } }),
      redirect: "manual",
      signal: AbortSignal.timeout(DISPATCH_TIMEOUT_MS),
    });
    await response.body?.cancel();
    return response.ok ? null : `http_${response.status.toString()}`;
  } catch (error) {
    return error instanceof DOMException && error.name === "TimeoutError"
      ? "timeout"
      : "connection";
  }
}
