from __future__ import annotations

import hashlib

import pytest

from freelancer_agent.telegram.render import CALLBACK_PREFIX, MAX_CALLBACK_BYTES, Action
from freelancer_agent.telegram.tokens import RAW_TOKEN, mint_token_set, token_hash


def test_a_token_set_has_one_distinct_token_per_action() -> None:
    tokens = mint_token_set()
    assert set(tokens.raw) == set(Action)
    assert len(set(tokens.raw.values())) == len(Action)
    for action, raw in tokens.raw.items():
        assert RAW_TOKEN.fullmatch(raw)
        assert tokens.hashes[action] == hashlib.sha256(raw.encode()).hexdigest()
        assert len((CALLBACK_PREFIX + raw).encode()) <= MAX_CALLBACK_BYTES


def test_sets_never_repeat_a_token() -> None:
    seen = {raw for _ in range(200) for raw in mint_token_set().raw.values()}
    assert len(seen) == 200 * len(Action)


def test_a_set_for_some_actions_only() -> None:
    tokens = mint_token_set((Action.APPROVE, Action.REJECT))
    assert set(tokens.raw) == set(tokens.hashes) == {Action.APPROVE, Action.REJECT}


@pytest.mark.parametrize("actions", [(), (Action.APPROVE, Action.APPROVE)])
def test_an_empty_or_repeated_action_list_is_refused(actions: tuple[Action, ...]) -> None:
    with pytest.raises(ValueError, match="distinct"):
        mint_token_set(actions)


@pytest.mark.parametrize("raw", ["", "a" * 21, "a" * 23, "a" * 21 + "=", "a" * 21 + "é"])
def test_only_minted_shapes_are_hashed(raw: str) -> None:
    with pytest.raises(ValueError, match="not a raw approval token"):
        token_hash(raw)
