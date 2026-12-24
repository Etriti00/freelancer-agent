"""The decide job as the event workflow starts it: a process of its own, the event in
the file GitHub writes, the approver's login, and only stub servers and PostgreSQL around it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from freelancer_agent.runner.dispatch import WORKFLOW
from tests.e2e.test_runner_command import RUN_LINK, Inside, config, inside
from tests.e2e.test_store_decisions import approver_login
from tests.fixtures.drafts import insert_open_draft
from tests.fixtures.hourly_world import MASK, Finished, World, events, server, world
from tests.fixtures.telegram_stub import OWNER_CHAT_ID, api_error

__all__ = ["config", "inside", "server", "world"]

RELAY = "relay-bot"
LIVE = {"DRY_RUN": "false", "SUBMIT_ENABLED": "true"}
RELAYED = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "relay_events.json").read_text(encoding="utf-8")
)
NOTHING = "SELECT (SELECT count(*) FROM telegram_updates), (SELECT count(*) FROM approvals)"


def event(**changes: Any) -> str:
    """One in a shape that the tests of the Worker prove it sends."""
    base = {"update_id": 501, "message_id": 101, "kind": "message"}
    made = base | {"from_id": OWNER_CHAT_ID, "chat_id": OWNER_CHAT_ID} | changes
    shapes = [(case["event"]["kind"], set(case["event"])) for case in RELAYED["cases"]]
    assert (made["kind"], set(made)) in shapes, made
    return json.dumps(made)


def settings(world: World, sent: str, **changes: str | None) -> dict[str, str | None]:
    return {
        "EVENT": sent,
        "GITHUB_ACTOR": RELAY,
        "GITHUB_TRIGGERING_ACTOR": RELAY,
        "RELAY_ACTOR": RELAY,
        "FA_DATABASE_URL": approver_login(world),
        # The decide job has neither of them.
        "FA_FREELANCER_TOKEN": None,
        "FA_HEARTBEAT_URL": None,
        **changes,
    }


def decide(world: World, config: Path, sent: str, **changes: str | None) -> Finished:
    return world.command("telegram_event", config, **settings(world, sent, **changes))


def button(message: dict[str, Any], label: str) -> str:
    keyboard = message["reply_markup"]["inline_keyboard"]
    (data,) = [b["callback_data"] for row in keyboard for b in row if b["text"] == label]
    return data.removeprefix("t:")


def written(config: Path) -> str:
    """What the job left for later steps of the workflow."""
    output = config.with_name("github_output")
    return output.read_text(encoding="utf-8") if output.exists() else ""


def dispatched(world: World) -> list[str]:
    return [r.path for r in world.http.requests if r.path.endswith("/dispatches")]


def test_a_card_is_edited_and_approved_from_the_phone(world: World, config: Path) -> None:
    """Hourly run, tap on Change price, answer, tap on the new Approve: four processes."""
    world.post(1)
    assert world.command("hourly", config, DRY_RUN="false").code == 0
    (card,) = world.cards()
    old = button(card, "Approve")
    tapped = decide(world, config, event(kind="callback", token=button(card, "Change price")))
    assert (tapped.code, tapped.github_output) == (0, "")
    assert world.cards()[-1]["reply_markup"]["force_reply"] is True
    ((low, high),) = world.rows("SELECT floor_minor, ceiling_minor FROM draft_revisions")
    price = (low + high) // 200
    answer = event(update_id=502, message_id=103, text=f"{price} 9", reply_to_message_id=102)
    assert decide(world, config, answer).code == 0
    new = world.edits()[-1]
    assert f"{price:,}.00" in new["text"]
    outdated = decide(world, config, event(update_id=503, kind="callback", token=old), **LIVE)
    assert (outdated.code, outdated.github_output) == (0, "")
    assert world.drafts() == [(1, "awaiting_approval")]
    approve = event(update_id=504, kind="callback", token=button(new, "Approve"))
    done = decide(world, config, approve, **LIVE)
    ((draft_id,),) = world.rows("SELECT id::text FROM drafts")
    assert (done.code, done.github_output) == (0, f"draft_id={draft_id}\n")
    assert events(done.printed) == [{"event": "event_finished", "outcome": "tap_approved"}]
    # The log is public: the token stands in it once, where it tells GitHub to hide it.
    token = button(new, "Approve")
    assert done.printed.startswith(f"{MASK}{token}\n")
    assert done.printed.count(token) == 1
    assert world.drafts() == [(1, "approved")]
    assert world.rows(
        "SELECT a.rev, a.telegram_update_id, r.amount_minor, r.period_days FROM approvals a"
        " JOIN draft_revisions r ON (r.draft_id, r.rev) = (a.draft_id, a.rev)"
    ) == [(2, 504, price * 100, 9)]
    # A second delivery approves nothing again and starts no second submit.
    again = decide(world, config, approve, **LIVE)
    assert (again.code, again.github_output) == (0, "")
    assert world.nothing_was_submitted()


@pytest.mark.parametrize(
    "off", [{"AGENT_ENABLED": None}, {"SUBMIT_ENABLED": None}, {"DRY_RUN": None}]
)
def test_an_approval_is_kept_but_not_submitted_while_a_switch_is_off(
    world: World, inside: Inside, config: Path, off: dict[str, str | None]
) -> None:
    world.post(1)
    assert inside(DRY_RUN="false")[0] == 0
    tap = event(kind="callback", token=button(world.cards()[0], "Approve"))
    output = config.with_name("github_output")
    output.write_text("", encoding="utf-8")
    code, _ = inside("telegram_event", **settings(world, tap, **(LIVE | off)))
    assert (code, output.read_text(encoding="utf-8")) == (0, "")
    assert world.drafts() == [(1, "approved")]


# The second is a run of the Worker that somebody else started again.
@pytest.mark.parametrize("name", ["GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR"])
@pytest.mark.parametrize("forged", ["approve", "/resume", "answer"])
def test_only_the_worker_may_start_the_job(
    world: World, inside: Inside, name: str, forged: str
) -> None:
    world.post(1)
    assert inside(DRY_RUN="false")[0] == 0
    sent = {
        "approve": event(kind="callback", token=button(world.cards()[0], "Approve")),
        "/resume": event(text="/resume"),
        "answer": event(text="450", reply_to_message_id=102),
    }[forged]
    given = settings(world, sent, **LIVE) | {name: "laptop-owner"}
    code, printed = inside("telegram_event", **given)
    assert (code, events(printed)) == (1, [{"event": "rejected_actor"}])
    assert world.cards()[-1]["text"] == (
        "A job was started by laptop-owner, not by the Telegram relay, so it was stopped.\n"
        "Nothing was done. If this was not you, rotate your GitHub tokens.\n"
        f"Run: {RUN_LINK}"
    )
    assert world.rows(NOTHING) == [(0, 0)]
    assert world.drafts() == [(1, "awaiting_approval")]
    noted = "SELECT actor, details FROM audit_log WHERE event = 'rejected_actor'"
    entry = {"github_run_id": 77, "checked": name, "login": "laptop-owner", "is_app": False}
    assert world.rows(noted) == [("owner", entry)]


@pytest.mark.parametrize("name", ["GITHUB_ACTOR", "GITHUB_TRIGGERING_ACTOR"])
@pytest.mark.parametrize("actor", [None, "", "evil\nname", "a" * 200])
def test_a_missing_or_strange_actor_is_refused_and_never_repeated(
    world: World, inside: Inside, name: str, actor: str | None
) -> None:
    code, _ = inside("telegram_event", **(settings(world, event()) | {name: actor}))
    assert code == 1
    assert world.cards()[-1]["text"].startswith("A job was started by an unknown account, not")
    noted = "SELECT details FROM audit_log WHERE event = 'rejected_actor'"
    assert world.rows(noted) == [({"github_run_id": 77, "checked": name},)]


def test_a_refused_app_is_recorded_even_if_the_owner_cannot_be_told(
    world: World, inside: Inside, config: Path
) -> None:
    world.telegram.queue("sendMessage", api_error(403, "blocked"))
    given = settings(world, event(), GITHUB_ACTOR="other-app[bot]")
    assert inside("telegram_event", **given)[0] == 1
    # So the workflow tries to tell the owner itself.
    assert written(config) == ""
    noted = "SELECT details->>'login', details->'is_app' FROM audit_log"
    assert world.rows(noted) == [("other-app", True)]


def test_the_owner_hears_of_a_forged_actor_without_the_database(
    world: World, inside: Inside, config: Path
) -> None:
    down = "postgresql://approver:throwaway@127.0.0.1:1/none"
    changes = settings(world, event(), GITHUB_ACTOR="laptop", FA_DATABASE_URL=down)
    assert inside("telegram_event", **changes)[0] == 1
    assert len(world.cards()) == 1
    assert written(config) == "alerted=true\n"


def test_resume_starts_the_submits_that_wait(world: World, inside: Inside) -> None:
    with world.admin.transaction():
        draft_id = insert_open_draft(world.admin, 1, "approved")
    world.admin.execute("UPDATE runtime_state SET paused = true")
    assert inside("telegram_event", **settings(world, event(text="/resume"), **LIVE))[0] == 0
    assert world.rows("SELECT paused FROM runtime_state") == [(True,)]
    tap = event(update_id=502, kind="callback", token=button(world.cards()[-1], "Resume"))
    world.http.requests.clear()
    assert inside("telegram_event", **settings(world, tap, **LIVE))[0] == 0
    assert world.rows("SELECT paused FROM runtime_state") == [(False,)]
    assert dispatched(world) == [f"/repos/owner/repo/actions/workflows/{WORKFLOW}/dispatches"]
    assert draft_id in str(world.http.requests[0])
    assert "Submit requested for 1 bid." in world.edits()[-1]["text"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"EVENT": "secret-text"}, "event:malformed"),
        ({"EVENT": event(from_id=43)}, "event:not_the_owner"),
        ({"EVENT": None}, "event:missing"),
        ({"GITHUB_EVENT_PATH": None}, "event:missing"),
        ({"GITHUB_EVENT_PATH": "pyproject.toml"}, "event:missing"),
        ({"FA_DATABASE_URL": "postgresql://a:throwaway@127.0.0.1:1/none"}, "store:connection"),
    ],
)
def test_an_event_that_is_lost_is_reported(
    world: World, inside: Inside, config: Path, changes: dict[str, str | None], code: str
) -> None:
    given = settings(world, event(text="/status")) | changes
    result, printed = inside("telegram_event", **given)
    assert (result, written(config)) == (1, "alerted=true\n")
    assert "secret-" not in printed
    assert events(printed)[-1] == {"event": "event_fault", "code": code}
    assert world.cards()[-1]["text"] == (
        f"A tap or message was not finished: {code}\n"
        "It may not be saved. Send /status to check."
        " If the card still has buttons, you can tap again.\n"
        f"Run: {RUN_LINK}"
    )


def test_a_database_refusal_is_reported_and_leaves_the_draft(world: World, inside: Inside) -> None:
    """The tap is answered by the database's own rules, not only by our code."""
    world.post(1)
    assert inside(DRY_RUN="false")[0] == 0
    tap = event(kind="callback", token=button(world.cards()[0], "Approve"))
    world.admin.execute("REVOKE INSERT ON approvals FROM fa_approver")
    code, printed = inside("telegram_event", **settings(world, tap, **LIVE))
    assert (code, events(printed)[-1]["code"]) == (1, "store:42501")
    assert world.drafts() == [(1, "awaiting_approval")]
    world.admin.execute("GRANT INSERT ON approvals TO fa_approver")
    # Nothing was spent, so the same button still works.
    assert inside("telegram_event", **settings(world, tap, **LIVE))[0] == 0
    assert world.drafts() == [(1, "approved")]


def test_a_card_that_cannot_be_updated_is_logged_and_the_bid_goes_on(
    world: World, inside: Inside, config: Path
) -> None:
    world.post(1)
    assert inside(DRY_RUN="false")[0] == 0
    ((draft_id,),) = world.rows("SELECT id::text FROM drafts")
    tap = event(kind="callback", token=button(world.cards()[0], "Approve"))
    world.telegram.queue("editMessageText", api_error(400, "message can't be edited"))
    output = config.with_name("github_output")
    output.write_text("", encoding="utf-8")
    code, printed = inside("telegram_event", **settings(world, tap, **LIVE))
    assert (code, output.read_text(encoding="utf-8")) == (0, f"draft_id={draft_id}\n")
    assert events(printed)[-1] == {"event": "card_not_updated", "code": "send_failed:api_400"}
    assert world.cards()[-1]["text"].startswith("Approved. The card may not show it")


def test_an_approval_is_released_even_if_the_owner_could_not_be_told(
    world: World, inside: Inside, config: Path
) -> None:
    world.post(1)
    assert inside(DRY_RUN="false")[0] == 0
    ((draft_id,),) = world.rows("SELECT id::text FROM drafts")
    tap = event(kind="callback", token=button(world.cards()[0], "Approve"))
    world.telegram.queue("editMessageText", api_error(400, "message can't be edited"))
    world.telegram.queue("sendMessage", api_error(403, "blocked"))
    code, _ = inside("telegram_event", **settings(world, tap, **LIVE))
    assert (code, written(config)) == (1, f"draft_id={draft_id}\nalerted=true\n")
    assert world.drafts() == [(1, "approved")]


def test_a_question_that_was_not_sent_fails_the_job(world: World, inside: Inside) -> None:
    world.post(1)
    assert inside(DRY_RUN="false")[0] == 0
    tap = event(kind="callback", token=button(world.cards()[0], "Edit text"))
    world.telegram.queue("sendMessage", api_error(403, "blocked"))
    code, printed = inside("telegram_event", **settings(world, tap))
    assert (code, events(printed)[-1]["code"]) == (1, "prompt:api_403")
    assert "not finished: prompt:api_403" in world.cards()[-1]["text"]
    # The next hourly run gives the card its buttons back.
    assert inside(DRY_RUN="false")[0] == 0
    shown = (world.cards() + world.edits())[-1]
    assert button(shown, "Edit text")


@pytest.mark.parametrize(
    "changes",
    [
        {"RELAY_ACTOR": None},
        {"RELAY_ACTOR": "not a login"},
        # Identities that others than the Worker have too: the owner of the repository
        # owner/repo, whose laptop may start workflows, and every workflow.
        {"RELAY_ACTOR": "Owner", "GITHUB_ACTOR": "Owner", "GITHUB_TRIGGERING_ACTOR": "Owner"},
        {
            "RELAY_ACTOR": "github-actions[bot]",
            "GITHUB_ACTOR": "github-actions[bot]",
            "GITHUB_TRIGGERING_ACTOR": "github-actions[bot]",
        },
        {"GITHUB_RUN_ID": None},
        {"GITHUB_OUTPUT": "."},
        {"SUBMIT_ENABLED": "yes"},
        {"FA_TELEGRAM_BOT_TOKEN": None},
    ],
)
def test_a_wrong_setup_stops_before_anything(
    world: World, inside: Inside, changes: dict[str, str | None]
) -> None:
    given = settings(world, event(text="/status")) | changes
    code, printed = inside("telegram_event", **given)
    assert (code, printed.startswith("configuration: ")) == (2, True)
    assert world.telegram.calls == []
