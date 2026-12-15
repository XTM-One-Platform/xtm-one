"""A browser command names the runner's browser profile of the person it acts for.

The runner's own browser keeps one profile per person, so the sessions one
person signed in to on a shared or company-managed runner are never driven by
another person's agents. The platform names the profile when the command is
delivered (``delivery_payload`` → ``with_browser_profile``), from the runner and
the command's ``user_id``.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services import runner_transport
from app.services.runners import (BROWSER_PROFILE_KEY, delivery_payload,
                                  with_browser_profile)


def _key(runner_id, user_id) -> str:
    return with_browser_profile({}, runner_id, user_id)[BROWSER_PROFILE_KEY]


def test_each_person_gets_a_profile_of_their_own():
    runner, alice, bob = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    of_alice = _key(runner, alice)
    assert with_browser_profile({"action": "screenshot"}, runner, alice)[BROWSER_PROFILE_KEY] == of_alice
    assert _key(str(runner), str(alice)) == of_alice
    assert _key(runner, bob) != of_alice
    # An opaque folder name the runner accepts, never the user id itself.
    assert re.fullmatch(r"[0-9a-f]{32}", of_alice)
    assert str(alice) not in of_alice


def test_another_runner_starts_from_new_profiles():
    """A machine enrolled as another runner reaches nothing signed in under the old one."""
    alice = uuid.uuid4()
    old, new = uuid.uuid4(), uuid.uuid4()
    assert _key(old, alice) != _key(new, alice)
    assert _key(old, None) != _key(new, None)


def test_a_command_that_acts_for_nobody_gets_the_runners_own_profile():
    runner = uuid.uuid4()
    nobody = _key(runner, None)
    assert re.fullmatch(r"[0-9a-f]{32}", nobody)
    assert nobody != _key(runner, uuid.uuid4())


def test_a_supplied_profile_is_replaced_never_trusted():
    runner, alice, bob = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    of_bob = _key(runner, bob)
    forged = {"action": "navigate", BROWSER_PROFILE_KEY: of_bob}
    assert with_browser_profile(forged, runner, alice)[BROWSER_PROFILE_KEY] != of_bob
    assert forged[BROWSER_PROFILE_KEY] == of_bob, "the stored payload is not modified"


def _runner():
    return SimpleNamespace(
        id=uuid.uuid4(),
        is_active=True,
        permission_mode="restricted",
        capabilities=["browser_control", "run_shell"],
        allowed_paths=None,
        allowed_shell_commands=None,
        blocked_shell_commands=None,
        require_approval=False,
    )


def test_delivery_names_the_profile_of_a_browser_command_only():
    runner, alice = _runner(), uuid.uuid4()
    delivered = delivery_payload(runner, "browser_control", {"action": "navigate"}, user_id=alice)
    assert delivered[BROWSER_PROFILE_KEY] == _key(runner.id, alice)
    assert BROWSER_PROFILE_KEY not in delivery_payload(runner, "run_shell", {"command": "ls"}, user_id=alice)


def _session(command, runner):
    class _Session:
        def __init__(self):
            self.commit = AsyncMock()
            self.rollback = AsyncMock()

        async def execute(self, _statement):
            return SimpleNamespace(scalar_one_or_none=lambda: command)

        async def get(self, _model, _key, **_options):
            return runner

    return _Session()


def _command(runner, kind: str, payload: dict, user_id):
    return SimpleNamespace(
        id=uuid.uuid4(),
        runner_id=runner.id,
        kind=kind,
        payload=payload,
        user_id=user_id,
        status="pending",
        dispatched_at=None,
    )


@pytest.mark.asyncio
async def test_a_delivered_browser_command_names_the_profile_of_its_person(monkeypatch):
    monkeypatch.setattr(
        runner_transport,
        "restored_command_payload",
        AsyncMock(side_effect=lambda _s, cmd: (dict(cmd.payload), set())),
    )
    runner, alice, bob = _runner(), uuid.uuid4(), uuid.uuid4()
    forged = _key(runner.id, bob)
    command = _command(runner, "browser_control", {"action": "navigate", BROWSER_PROFILE_KEY: forged}, alice)

    delivered = await runner_transport.claim_next_command(_session(command, runner), runner.id)

    assert delivered["payload"][BROWSER_PROFILE_KEY] == _key(runner.id, alice)
    assert command.payload[BROWSER_PROFILE_KEY] == forged, "the stored payload stays what was asked"


@pytest.mark.asyncio
async def test_other_commands_carry_no_profile(monkeypatch):
    monkeypatch.setattr(
        runner_transport,
        "restored_command_payload",
        AsyncMock(side_effect=lambda _s, cmd: (dict(cmd.payload), set())),
    )
    runner = _runner()
    command = _command(runner, "run_shell", {"command": "ls"}, uuid.uuid4())

    delivered = await runner_transport.claim_next_command(_session(command, runner), runner.id)

    assert BROWSER_PROFILE_KEY not in delivered["payload"]
