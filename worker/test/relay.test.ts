import { env, exports } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import relay, { MAX_BODY_BYTES } from "../src/index";

const OWNER = 1001;
const URL_OK = "https://relay.example/telegram/path-secret";
const HEADER = "X-Telegram-Bot-Api-Secret-Token";
const DISPATCH =
  "https://api.github.com/repos/Etriti00/freelancer-agent/actions/workflows/telegram-event.yml/dispatches";
const CHAT = { id: OWNER, type: "private" };
const FROM = { id: OWNER, is_bot: false, first_name: "Owner" };

/** What GitHub was asked, and what it answers. */
const github = vi.fn<typeof fetch>();
const logged = vi.spyOn(console, "log");

beforeEach(() => {
  github.mockImplementation(() => Promise.resolve(Response.json({ workflow_run_id: 1 })));
  vi.stubGlobal("fetch", github);
  logged.mockImplementation(() => undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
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
  expect(github).not.toHaveBeenCalled();
}

describe("the owner", () => {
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

  it("can send any text, cut after 4000 whole characters", async () => {
    const text = `it's "quoted" \${{ x }}\n${"😀".repeat(4000)}`;
    await send(message({ text }));
    const kept = (dispatched() as { text: string }).text;
    expect(kept).toBe(Array.from(text).slice(0, 4000).join(""));
    expect(kept.isWellFormed()).toBe(true);
  });
});

describe("GitHub", () => {
  it("is asked with the relay's own token, and no redirect is followed", async () => {
    await send(tap());
    const init = github.mock.lastCall?.[1];
    const headers = new Headers(init?.headers);
    expect(headers.get("Authorization")).toBe("Bearer test-token");
    expect(headers.get("User-Agent")).toBe("telegram-relay");
    expect([init?.method, init?.redirect]).toEqual(["POST", "manual"]);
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

  it("is given 8 seconds", async () => {
    const timeout = vi.spyOn(AbortSignal, "timeout").mockImplementation((ms) => {
      expect(ms).toBe(8000);
      return AbortSignal.abort(new DOMException("late", "TimeoutError"));
    });
    github.mockImplementation((_url, init) => {
      init?.signal?.throwIfAborted();
      return Promise.resolve(new Response());
    });
    expect((await send(tap())).status).toBe(500);
    expect(logged).toHaveBeenLastCalledWith(
      JSON.stringify({ outcome: "dispatch_failed", code: "timeout" }),
    );
    timeout.mockRestore();
  });

  it("starts nothing twice when a delivery is repeated after a failure", async () => {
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
    expect((dispatched() as { text: string }).text).toBe("ё".repeat(4000));
  });
});

describe("a relay that is not set up", () => {
  it.each(["WEBHOOK_SECRET", "WEBHOOK_PATH_SECRET", "GITHUB_TOKEN", "OWNER_ID"])(
    "refuses everything without %s",
    async (name) => {
      for (const value of ["", undefined]) {
        const response = await relay.fetch(
          new Request(URL_OK, { method: "POST", headers: { [HEADER]: "undefined" } }),
          { ...env, [name]: value },
        );
        expect(response.status).toBe(500);
      }
      expect(github).not.toHaveBeenCalled();
    },
  );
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
    '{"outcome":"ignored"}',
    '{"outcome":"dispatch_failed","code":"connection"}',
  ]);
});
