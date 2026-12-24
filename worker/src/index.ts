/**
 * The doorbell between Telegram and GitHub Actions (ADR 0001). It decides nothing: it
 * passes a tap or a message of the owner on to the workflow, and everything else ends here.
 *
 * Logs hold codes only, never the update, an address or an error text.
 */
import { relayed } from "./event";
import { startWorkflow } from "./github";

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
      !env.GITHUB_APP_CLIENT_ID ||
      !env.GITHUB_APP_INSTALLATION_ID ||
      !env.GITHUB_APP_PRIVATE_KEY ||
      !(Number.isSafeInteger(ownerId) && ownerId > 0)
    ) {
      log("not_configured");
      return new Response(null, { status: 500 });
    }
    if (request.method !== "POST") return nothing();
    const [pathOk, headerOk] = await secretsMatch(request, env);
    if (!pathOk) return nothing();
    if (!headerOk) return ignored("wrong_header"); // Changed here but not at Telegram?
    const body = await readCapped(request);
    if (body === null) return ignored("too_large");
    const update = parsed(body);
    if (update === undefined) return ignored("malformed");
    const found = relayed(update, ownerId);
    if (found === null) return ignored("not_from_owner");
    const problem = await startWorkflow(found.event, env);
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

function ignored(code: string): Response {
  log("ignored", code);
  return nothing();
}

function log(outcome: string, code?: string): void {
  console.log(JSON.stringify({ outcome, code }));
}

/** Whether the path and the header are right. */
async function secretsMatch(request: Request, env: Env): Promise<[boolean, boolean]> {
  const path = new URL(request.url).pathname;
  return Promise.all([
    same(path, `/telegram/${env.WEBHOOK_PATH_SECRET}`),
    same(request.headers.get(SECRET_HEADER) ?? "", env.WEBHOOK_SECRET),
  ]);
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

/** Undefined if it is no JSON. */
function parsed(body: string): unknown {
  try {
    return JSON.parse(body);
  } catch {
    return undefined;
  }
}
