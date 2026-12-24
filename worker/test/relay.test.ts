import { env, exports } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { MAX_TEXT } from "../src/event";
import relay, { MAX_BODY_BYTES } from "../src/index";
import contract from "../../tests/fixtures/relay_events.json";

const OWNER = 1001;
const URL_OK = "https://relay.example/telegram/path-secret";
const HEADER = "X-Telegram-Bot-Api-Secret-Token";
const DISPATCH =
  "https://api.github.com/repos/Etriti00/freelancer-agent/actions/workflows/telegram-event.yml/dispatches";
const CHAT = { id: OWNER, type: "private" };
const FROM = { id: OWNER, is_bot: false, first_name: "Owner" };

const TOKENS = "https://api.github.com/app/installations/77/access_tokens";

/** What GitHub was asked, and what it answers: for a token, and to start the workflow. */
const tokens = vi.fn<typeof fetch>();
const github = vi.fn<typeof fetch>();
let logged: MockInstance<typeof console.log>;

beforeEach(() => {
  github.mockImplementation(() => Promise.resolve(Response.json({ workflow_run_id: 1 })));
  tokens.mockImplementation(() =>
    Promise.resolve(Response.json({ token: "installation-token" }, { status: 201 })),
  );
  vi.stubGlobal("fetch", (url: string, init?: RequestInit) =>
    url === TOKENS ? tokens(url, init) : github(url, init),
  );
  logged = vi.spyOn(console, "log").mockImplementation(() => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

function tap(over: object = {}): object {
  return {
    update_id: 5,
    callback_query: {
      id: "cb-1",
      from: FROM,
      chat_instance: "1",
      data: "t:the-token",
      message: { message_id: 7, date: 0, chat: CHAT },
      ...over,
    },
  };
}

function message(over: object = {}): object {
  return { update_id: 6, message: { message_id: 8, date: 1, chat: CHAT, from: FROM, ...over } };
}

interface Sending {
  url?: string;
  secret?: string | null;
  method?: string;
  body?: BodyInit;
}

function send(update: unknown, options: Sending = {}): Promise<Response> {
  const { url = URL_OK, secret = "header-secret", method = "POST" } = options;
  const headers = new Headers({ "Content-Type": "application/json" });
  if (secret !== null) headers.set(HEADER, secret);
  const body = method === "GET" ? null : (options.body ?? JSON.stringify(update));
  return exports.default.fetch(new Request(url, { method, headers, body }));
}

function bytes(base64: string): Uint8Array<ArrayBuffer> {
  const plain = atob(base64.replaceAll("-", "+").replaceAll("_", "/"));
  return Uint8Array.from(plain, (char) => char.charCodeAt(0));
}

/** The one event GitHub got. */
function dispatched(): unknown {
  expect(github).toHaveBeenCalledOnce();
  const [url, init] = github.mock.lastCall ?? [];
  expect(url).toBe(DISPATCH);
  const { ref, inputs } = JSON.parse(init?.body as string) as {
    ref: string;
    inputs: { event: string };
  };
  expect(ref).toBe("main");
  expect(Object.keys(inputs)).toEqual(["event"]);
  return JSON.parse(inputs.event);
}

async function expectSilence(response: Response): Promise<void> {
  expect(response.status).toBe(200);
  expect(await response.text()).toBe("");
  expect(tokens).not.toHaveBeenCalled();
  expect(github).not.toHaveBeenCalled();
}

describe("the owner", () => {
  it("is described by the owner id and text limit the decide job knows", () => {
    expect([contract.owner_id, contract.max_text]).toEqual([OWNER, MAX_TEXT]);
  });

  // The tests of telegram/event.py read the same events.
  it.each(contract.cases)("has $name passed on as the decide job reads it", async (sample) => {
    await send(sample.update);
    expect(dispatched()).toEqual(sample.event);
  });

  it("has a token with half an emoji passed on as valid text", async () => {
    await send(tap({ data: "t:\ud83d" }));
    expect(dispatched()).toHaveProperty("token", "\ufffd");
  });

  it("has a tap passed on and acknowledged", async () => {
    const response = await send(tap());
    expect(dispatched()).toEqual({
      kind: "callback",
      update_id: 5,
      from_id: OWNER,
      chat_id: OWNER,
      message_id: 7,
      token: "the-token",
    });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({
      method: "answerCallbackQuery",
      callback_query_id: "cb-1",
      text: "Received",
    });
  });

  it.each(["test:1", "", undefined])("has a tap without a token passed on: %s", async (data) => {
    await send(tap({ data }));
    expect(dispatched()).not.toHaveProperty("token");
  });

  it("has an answer to a prompt passed on, without an acknowledgement", async () => {
    const response = await send(message({ text: "120", reply_to_message: { message_id: 3 } }));
    expect(dispatched()).toEqual({
      kind: "message",
      update_id: 6,
      from_id: OWNER,
      chat_id: OWNER,
      message_id: 8,
      reply_to_message_id: 3,
      text: "120",
    });
    expect(await response.text()).toBe("");
  });

  it("has a broken id of the answered message left out", async () => {
    await send(message({ text: "120", reply_to_message: { message_id: "3" } }));
    expect(dispatched()).not.toHaveProperty("reply_to_message_id");
  });

  it("has a message without text passed on as such", async () => {
    await send(message({ photo: [] }));
    expect(dispatched()).not.toHaveProperty("text");
  });

  it("can send any text, cut after the last whole character allowed", async () => {
    const text = `it's "quoted" \${{ x }}\n${"😀".repeat(4000)}`;
    await send(message({ text }));
    const kept = (dispatched() as { text: string }).text;
    expect(kept).toBe(Array.from(text).slice(0, MAX_TEXT).join(""));
    expect(kept.isWellFormed()).toBe(true);
  });
});

describe("GitHub", () => {
  it("gives a token that can only start workflows of this repository", async () => {
    await send(tap());
    expect(tokens).toHaveBeenCalledOnce();
    const [asked, started] = [tokens.mock.lastCall?.[1], github.mock.lastCall?.[1]];
    expect(JSON.parse(asked?.body as string)).toEqual({
      repositories: ["freelancer-agent"],
      permissions: { actions: "write" },
    });
    for (const init of [asked, started]) {
      expect(init?.headers).toEqual({
        Accept: "application/vnd.github+json",
        Authorization:
          init === started ? "Bearer installation-token" : (expect.any(String) as unknown),
        "Content-Type": "application/json",
        "User-Agent": "telegram-relay",
        "X-GitHub-Api-Version": "2026-03-10",
      });
      expect([init?.method, init?.redirect]).toEqual(["POST", "manual"]);
    }
  });

  it("is shown a proof signed with the key of the app, good for two minutes", async () => {
    const before = Math.floor(Date.now() / 1000);
    await send(tap());
    const sent = new Headers(tokens.mock.lastCall?.[1]?.headers).get("Authorization") ?? "";
    const [header = "", claims = "", signature = ""] = sent.replace("Bearer ", "").split(".");
    expect(JSON.parse(atob(header))).toEqual({ alg: "RS256", typ: "JWT" });
    const { iat, exp, iss } = JSON.parse(atob(claims)) as Record<string, number | string>;
    expect(iss).toBe("Iv1.test");
    expect(Number(exp) - Number(iat)).toBe(180);
    expect(Math.abs(Number(iat) + 60 - before)).toBeLessThanOrEqual(2);
    const algorithm = { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" };
    const { TEST_PUBLIC_KEY } = env as Env & { TEST_PUBLIC_KEY: string };
    const key = await crypto.subtle.importKey("spki", bytes(TEST_PUBLIC_KEY), algorithm, false, [
      "verify",
    ]);
    const signed = new TextEncoder().encode(`${header}.${claims}`);
    expect(signature).toMatch(/^[\w-]+$/);
    expect(await crypto.subtle.verify(algorithm, key, bytes(signature), signed)).toBe(true);
  });

  it("has the key of the app wrapped as the documentation asks", async () => {
    // The local runtime happens to read the bare key too, so signing alone proves nothing.
    const imported = vi.spyOn(crypto.subtle, "importKey");
    await send(tap());
    const { TEST_WRAPPED_KEY } = env as Env & { TEST_WRAPPED_KEY: string };
    expect(imported.mock.calls.map(([format, key]) => [format, key])).toEqual([
      ["pkcs8", bytes(TEST_WRAPPED_KEY)],
    ]);
  });

  it.each<[string, () => Response]>([
    ["token_http_401", () => new Response("no", { status: 401 })],
    ["token_http_302", () => new Response(null, { status: 302, headers: { Location: "/" } })],
    ["token_malformed", () => Response.json({ token: 5 }, { status: 201 })],
    ["token_malformed", () => new Response("<html>", { status: 201 })],
    ["token_malformed", () => new Response("null", { status: 201 })],
  ])("starting nothing without a token: %s", async (code, answer) => {
    tokens.mockImplementation(() => Promise.resolve(answer()));
    expect((await send(tap())).status).toBe(500);
    expect(github).not.toHaveBeenCalled();
    expect(logged).toHaveBeenLastCalledWith(JSON.stringify({ outcome: "dispatch_failed", code }));
  });

  // The last one would be fine in itself, but one format is enough: the one GitHub hands out.
  it.each([
    "no key",
    "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----",
    `-----BEGIN PRIVATE KEY-----\n${(env as Env & { TEST_WRAPPED_KEY: string }).TEST_WRAPPED_KEY}\n-----END PRIVATE KEY-----`,
  ])("is not asked with a key that cannot be read", async (key) => {
    const request = new Request<unknown, IncomingRequestCfProperties>(URL_OK, {
      method: "POST",
      headers: { [HEADER]: "header-secret" },
      body: JSON.stringify(tap()),
    });
    const response = await relay.fetch(request, { ...env, GITHUB_APP_PRIVATE_KEY: key });
    expect(response.status).toBe(500);
    expect(tokens).not.toHaveBeenCalled();
    expect(logged).toHaveBeenLastCalledWith(
      JSON.stringify({ outcome: "dispatch_failed", code: "private_key" }),
    );
  });

  it("has answers that nobody reads closed", async () => {
    const closed = vi.fn();
    const unread = (status: number) => (): Promise<Response> =>
      Promise.resolve(new Response(new ReadableStream({ cancel: closed }), { status }));
    github.mockImplementation(unread(200));
    await send(tap());
    expect(closed).toHaveBeenCalledTimes(1);
    tokens.mockImplementation(unread(401));
    await send(tap());
    expect(closed).toHaveBeenCalledTimes(2);
  });

  it("may confirm with 204 too", async () => {
    github.mockImplementation(() => Promise.resolve(new Response(null, { status: 204 })));
    expect((await send(tap())).status).toBe(200);
  });

  it.each([302, 401, 404, 422, 500])(
    "answering %i makes Telegram deliver again, without an acknowledgement",
    async (status) => {
      github.mockImplementation(() => Promise.resolve(new Response("no", { status })));
      const response = await send(tap());
      expect(response.status).toBe(500);
      expect(await response.text()).toBe("");
      expect(logged).toHaveBeenLastCalledWith(
        JSON.stringify({ outcome: "dispatch_failed", code: `http_${status.toString()}` }),
      );
    },
  );

  it("being unreachable makes Telegram deliver again", async () => {
    github.mockRejectedValue(new TypeError("no route, token test-token"));
    expect((await send(tap())).status).toBe(500);
    expect(logged).toHaveBeenLastCalledWith(
      JSON.stringify({ outcome: "dispatch_failed", code: "connection" }),
    );
  });

  it("is given 8 seconds for both answers together", async () => {
    const timeout = vi
      .spyOn(AbortSignal, "timeout")
      .mockImplementation(() => AbortSignal.abort(new DOMException("late", "TimeoutError")));
    github.mockImplementation((_url, init) => {
      init?.signal?.throwIfAborted();
      return Promise.resolve(new Response());
    });
    expect((await send(tap())).status).toBe(500);
    expect(timeout.mock.calls).toEqual([[8000]]);
    expect(tokens.mock.lastCall?.[1]?.signal).toBe(github.mock.lastCall?.[1]?.signal);
    expect(logged).toHaveBeenLastCalledWith(
      JSON.stringify({ outcome: "dispatch_failed", code: "timeout" }),
    );
  });

  it("is asked again when Telegram repeats a delivery after a failure", async () => {
    github.mockImplementationOnce(() => Promise.resolve(new Response(null, { status: 500 })));
    expect((await send(tap())).status).toBe(500);
    expect((await send(tap())).status).toBe(200);
    expect(github).toHaveBeenCalledTimes(2);
  });
});

describe("everybody else gets the same empty answer", () => {
  it.each<[string, Sending]>([
    ["another path", { url: "https://relay.example/telegram/other" }],
    ["a longer path", { url: `${URL_OK}/x` }],
    ["the root", { url: "https://relay.example/" }],
    ["no header", { secret: null }],
    ["a wrong header", { secret: "header-secreT" }],
    ["a GET", { method: "GET" }],
    ["a PUT", { method: "PUT" }],
  ])("%s", async (_name, options) => {
    await expectSilence(await send(tap(), options));
  });

  it.each<[string, unknown]>([
    ["a tap of a stranger", tap({ from: { ...FROM, id: 2 } })],
    ["the owner's id as text", tap({ from: { ...FROM, id: "1001" } })],
    ["a tap in a group", tap({ message: { message_id: 7, chat: { id: -5, type: "group" } } })],
    [
      "a chat with the owner's id that is no private one",
      tap({ message: { message_id: 7, chat: { id: OWNER, type: "group" } } }),
    ],
    [
      "a tap in a private chat of someone else",
      tap({ message: { message_id: 7, chat: { id: 2, type: "private" } } }),
    ],
    ["a tap without its message", tap({ message: undefined })],
    ["a tap without an id", tap({ id: undefined })],
    ["a message of a stranger", message({ from: { ...FROM, id: 2 } })],
    ["a message without a sender", message({ from: undefined })],
    [
      "an edited message",
      { update_id: 1, edited_message: { message_id: 8, chat: CHAT, from: FROM } },
    ],
    ["an update without an id", { ...message(), update_id: undefined }],
    ["an update with a broken id", { ...message(), update_id: 1.5 }],
    ["a message with a broken id", message({ message_id: 0 })],
    // The tap counts, so nobody can hide behind a message of the owner.
    [
      "a stranger's tap next to a message of the owner",
      { ...message(), ...tap({ from: { ...FROM, id: 2 } }) },
    ],
    ["null", null],
    ["a list", []],
    ["a number", 5],
  ])("%s", async (_name, update) => {
    await expectSilence(await send(update));
  });

  it("something that is no JSON", async () => {
    await expectSilence(await send(null, { body: "{" }));
  });

  it("an empty body", async () => {
    await expectSilence(await send(null, { body: "" }));
  });
});

describe("the log says why something was ignored", () => {
  it.each<[string, () => Promise<Response>]>([
    ["wrong_header", () => send(tap(), { secret: "old-secret" })],
    ["wrong_header", () => send(tap(), { secret: null })],
    ["too_large", () => send(null, { body: "a".repeat(MAX_BODY_BYTES + 1) })],
    ["malformed", () => send(null, { body: "{" })],
    ["not_from_owner", () => send(null)],
    ["not_from_owner", () => send(tap({ from: { ...FROM, id: 2 } }))],
  ])("%s", async (code, sending) => {
    await expectSilence(await sending());
    expect(logged.mock.calls).toEqual([[JSON.stringify({ outcome: "ignored", code })]]);
  });

  it("but nothing about somebody who does not know the path", async () => {
    await send(tap(), { url: "https://relay.example/telegram/other", secret: null });
    expect(logged).not.toHaveBeenCalled();
  });
});

describe("the size limit", () => {
  function padded(bytes: number): string {
    const start = JSON.stringify(tap()).slice(0, -1);
    return `${start},"x":"${"a".repeat(bytes - start.length - 8)}"}`;
  }

  it("lets the largest body through", async () => {
    const body = padded(MAX_BODY_BYTES);
    expect(body.length).toBe(MAX_BODY_BYTES);
    await send(null, { body });
    dispatched();
  });

  it("counts bytes that were read, whatever the header says", async () => {
    const bytes = new TextEncoder().encode(padded(MAX_BODY_BYTES + 1));
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(bytes);
        controller.close();
      },
    });
    await expectSilence(await send(null, { body }));
  });

  it("holds for the longest text Telegram can send", async () => {
    const escaped = "\\u0451".repeat(4096);
    const body = JSON.stringify(message({ text: "TEXT" })).replace("TEXT", escaped);
    await send(null, { body });
    expect((dispatched() as { text: string }).text).toBe("ё".repeat(MAX_TEXT));
  });
});

describe("a relay that is not set up", () => {
  it.each([
    "WEBHOOK_SECRET",
    "WEBHOOK_PATH_SECRET",
    "GITHUB_APP_CLIENT_ID",
    "GITHUB_APP_INSTALLATION_ID",
    "GITHUB_APP_PRIVATE_KEY",
    "OWNER_ID",
  ])("refuses everything without %s", async (name) => {
    for (const value of ["", undefined]) {
      const response = await relay.fetch(new Request(URL_OK, { method: "GET" }), {
        ...env,
        [name]: value,
      });
      expect(response.status).toBe(500);
    }
    expect(github).not.toHaveBeenCalled();
  });
});

it("never logs an update, an address or a secret", async () => {
  await send(tap());
  await send(message({ text: "private words" }));
  await send(tap({ from: { ...FROM, id: 2 } }));
  github.mockRejectedValue(new Error("Bearer test-token"));
  await send(tap());
  const lines = logged.mock.calls.map(([line]) => line as string);
  expect(lines).toEqual([
    '{"outcome":"dispatched"}',
    '{"outcome":"dispatched"}',
    '{"outcome":"ignored","code":"not_from_owner"}',
    '{"outcome":"dispatch_failed","code":"connection"}',
  ]);
});
