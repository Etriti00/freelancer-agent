"""The Telegram client end to end over real HTTP to a Bot API stub."""

from __future__ import annotations

import pytest

from freelancer_agent.config import ConfigError
from freelancer_agent.telegram.client import TelegramClient, TelegramError
from freelancer_agent.telegram.prompts import Prompt
from freelancer_agent.telegram.render import Card
from tests.fixtures.telegram_stub import (
    BOT_TOKEN,
    OWNER_CHAT_ID,
    StubTelegram,
    TelegramReply,
    api_error,
)

CARD = Card(
    text="Project: Scraper (#1)\n--- Proposal (rev 1) ---\nHello",
    buttons=((("Approve", "t:" + "A" * 22),), (("Reject", "t:" + "B" * 22),)),
)


def client(stub: StubTelegram, **options: float) -> TelegramClient:
    return TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url=stub.base_url, **options)


def failure(stub: StubTelegram, reply: TelegramReply, **options: float) -> TelegramError:
    stub.queue("sendMessage", reply)
    with pytest.raises(TelegramError) as caught:
        client(stub, **options).send_card(CARD)
    error = caught.value
    # Nothing provider written, and never the URL with the token, is in an error.
    assert BOT_TOKEN not in repr(error)
    assert (error.__cause__, error.__context__) == (None, None)
    return error


class TestSending:
    def test_a_card_is_sent_as_plain_text_with_buttons_to_the_owner(
        self, telegram_stub: StubTelegram
    ) -> None:
        message_id = client(telegram_stub).send_card(CARD)
        (call,) = telegram_stub.calls
        assert call.path == f"/bot{BOT_TOKEN}/sendMessage"
        assert call.body == {
            "chat_id": OWNER_CHAT_ID,
            "text": CARD.text,
            "link_preview_options": {"is_disabled": True},
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "Approve", "callback_data": "t:" + "A" * 22}],
                    [{"text": "Reject", "callback_data": "t:" + "B" * 22}],
                ]
            },
        }
        assert "parse_mode" not in call.body
        assert message_id == 101

    def test_a_question_opens_a_reply_to_it(self, telegram_stub: StubTelegram) -> None:
        assert client(telegram_stub).ask(Prompt("New price?", "450 7")) == 101
        (call,) = telegram_stub.calls
        assert (call.method, call.body) == (
            "sendMessage",
            {
                "chat_id": OWNER_CHAT_ID,
                "text": "New price?",
                "link_preview_options": {"is_disabled": True},
                "reply_markup": {"force_reply": True, "input_field_placeholder": "450 7"},
            },
        )

    def test_an_edit_without_buttons_removes_the_keyboard(
        self, telegram_stub: StubTelegram
    ) -> None:
        client(telegram_stub).edit_card(55, Card(text="Status: Submitted", buttons=()))
        (call,) = telegram_stub.calls
        assert call.method == "editMessageText"
        assert call.body["message_id"] == 55
        assert call.body["chat_id"] == OWNER_CHAT_ID
        assert call.body["reply_markup"] == {"inline_keyboard": []}

    def test_an_edit_to_the_content_already_shown_counts_as_done(
        self, telegram_stub: StubTelegram
    ) -> None:
        not_modified = (
            "Bad Request: message is not modified: specified new message content and reply"
            " markup are exactly the same as a current content and reply markup of the message"
        )
        telegram_stub.queue("editMessageText", api_error(400, not_modified))
        client(telegram_stub).edit_card(55, CARD)
        telegram_stub.queue(
            "editMessageText", api_error(400, "Bad Request: message to edit not found")
        )
        with pytest.raises(TelegramError) as caught:
            client(telegram_stub).edit_card(55, CARD)
        assert caught.value.code == "api_400"


class TestFailures:
    def test_flood_control_reports_the_wait(self, telegram_stub: StubTelegram) -> None:
        error = failure(telegram_stub, api_error(429, "Too Many Requests", retry_after=7))
        assert (error.code, error.retry_after_s, error.delivered_maybe) == ("api_429", 7.0, False)

    @pytest.mark.parametrize(
        ("reply", "code", "maybe"),
        [
            (api_error(400, "Bad Request: chat not found"), "api_400", False),
            (api_error(403, "Forbidden: bot was blocked by the user"), "api_403", False),
            # A body that is not the Bot API envelope: the status decides.
            (TelegramReply(status=502, raw=b"<html>bad gateway</html>"), "http_502", False),
            (TelegramReply(status=200, raw=b"<html>proxy</html>"), "http_200", True),
            # Redirects are never followed: the token is in the URL.
            (
                TelegramReply(status=302, raw=b"", headers={"Location": "http://127.0.0.1:9/"}),
                "http_302",
                False,
            ),
            (TelegramReply(body={"ok": True, "result": {"text": "x"}}), "bad_response", True),
            (TelegramReply(body={"ok": True, "result": None}), "bad_response", True),
            (TelegramReply(body={"ok": "yes"}), "http_200", True),
            (TelegramReply(body={"ok": False, "error_code": 10**6}), "api_other", False),
        ],
        ids=[
            "bad_request",
            "blocked",
            "gateway_page",
            "proxy_page",
            "redirect",
            "no_message_id",
            "no_result",
            "ok_not_bool",
            "odd_error_code",
        ],
    )
    def test_failures_become_codes(
        self, telegram_stub: StubTelegram, reply: TelegramReply, code: str, maybe: bool
    ) -> None:
        error = failure(telegram_stub, reply)
        assert (error.code, error.delivered_maybe) == (code, maybe)
        assert len(telegram_stub.calls) == 1

    def test_a_reply_from_another_chat_is_refused(self, telegram_stub: StubTelegram) -> None:
        reply = TelegramReply(body={"ok": True, "result": {"message_id": 5, "chat": {"id": 999}}})
        assert failure(telegram_stub, reply).code == "wrong_chat"

    def test_an_oversized_reply_is_not_read_past_the_cap(self, telegram_stub: StubTelegram) -> None:
        error = failure(telegram_stub, TelegramReply(raw=b"x" * (1024 * 1024 + 1)))
        assert (error.code, error.delivered_maybe) == ("bad_response", True)

    def test_a_timeout_may_have_delivered_the_card(self, telegram_stub: StubTelegram) -> None:
        error = failure(telegram_stub, TelegramReply(delay_s=1.0), timeout_s=0.2)
        assert (error.code, error.delivered_maybe) == ("timeout", True)

    def test_a_connection_that_never_opened_delivered_nothing(self) -> None:
        with pytest.raises(TelegramError) as caught:
            TelegramClient(BOT_TOKEN, OWNER_CHAT_ID, base_url="http://127.0.0.1:9").send_card(CARD)
        assert (caught.value.code, caught.value.delivered_maybe) == ("connect", False)


class TestConfiguration:
    @pytest.mark.parametrize(
        "token",
        ["", "abc", "123:short", "123456:ABCdefGHIjklMNOpqrSTU\nX-Evil: 1", "x:" + "A" * 30],
    )
    def test_a_malformed_token_is_refused_without_echoing_it(self, token: str) -> None:
        with pytest.raises(ConfigError, match="telegram_bot_token") as caught:
            TelegramClient(token, OWNER_CHAT_ID)
        assert "X-Evil" not in str(caught.value)

    @pytest.mark.parametrize("chat_id", [0, -1001234567890])
    def test_only_a_private_owner_chat_is_accepted(self, chat_id: int) -> None:
        with pytest.raises(ConfigError, match="chat id"):
            TelegramClient(BOT_TOKEN, chat_id)

    def test_proxy_settings_in_the_environment_are_ignored(
        self, telegram_stub: StubTelegram, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        monkeypatch.delenv("NO_PROXY", raising=False)
        assert client(telegram_stub).send_card(CARD) == 101
