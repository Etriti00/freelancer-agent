/**
 * The few fields of a Telegram update that the decide job needs (design, section 6.4).
 * `telegram/event.py` reads them again and refuses anything else.
 */

const TOKEN_PREFIX = "t:";
/** Counted in code points, as Python does. */
export const MAX_TEXT = 4000;

export interface RelayEvent {
  kind: "callback" | "message";
  update_id: number;
  from_id: number;
  chat_id: number;
  message_id: number;
  token?: string;
  reply_to_message_id?: number;
  text?: string;
}

export interface Relayed {
  event: RelayEvent;
  /** Set for a tap: what the acknowledgement has to name. */
  callbackQueryId?: string;
}

type Fields = Record<string, unknown>;

function fields(value: unknown): Fields {
  return typeof value === "object" && value !== null ? (value as Fields) : {};
}

function isId(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0;
}

/** The event to pass on, or null unless the owner sent it in their private chat. */
export function relayed(update: unknown, ownerId: number): Relayed | null {
  const { update_id: updateId, callback_query: query, message: sent } = fields(update);
  const tap = query === undefined ? null : fields(query);
  const message = fields(tap === null ? sent : tap["message"]);
  const chat = fields(message["chat"]);
  const messageId = message["message_id"];
  const from = fields(tap === null ? message["from"] : tap["from"]);
  if (from["id"] !== ownerId || chat["id"] !== ownerId || chat["type"] !== "private") return null;
  if (!isId(updateId) || !isId(messageId)) return null;
  const event: RelayEvent = {
    kind: tap === null ? "message" : "callback",
    update_id: updateId,
    from_id: ownerId,
    chat_id: ownerId,
    message_id: messageId,
  };
  if (tap !== null) {
    const { id, data } = tap;
    if (typeof id !== "string") return null;
    if (typeof data === "string" && data.startsWith(TOKEN_PREFIX)) {
      event.token = data.slice(TOKEN_PREFIX.length).toWellFormed();
    }
    return { event, callbackQueryId: id };
  }
  const repliedTo = fields(message["reply_to_message"])["message_id"];
  if (isId(repliedTo)) event.reply_to_message_id = repliedTo;
  const text = message["text"];
  // Half an emoji would make the event invalid, whether it came like that or was cut.
  if (typeof text === "string") {
    event.text = Array.from(text.toWellFormed()).slice(0, MAX_TEXT).join("");
  }
  return { event };
}
