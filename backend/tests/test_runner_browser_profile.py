"""A browser command names the browser profile of the person it acts for.

The runner's own browser keeps one profile per person, so the sessions one
person signed in to on a shared or company-managed runner are never driven by
another person's agents. The platform names the profile when the command is
delivered (``with_browser_profile``), from the command's ``user_id``.
"""

from __future__ import annotations

import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import runner_transport
from app.services.runners import BROWSER_PROFILE_KEY, with_browser_profile


def test_each_person_gets_a_profile_of_their_own():
    alice, bob = uuid.uuid4(), uuid.uuid4()
    of_alice = with_browser_profile({"action": "navigate"}, alice)[BROWSER_PROFILE_KEY]
    assert with_browser_profile({"action": "screenshot"}, alice)[BROWSER_PROFILE_KEY] == of_alice
    assert with_browser_profile({"action": "navigate"}, str(alice))[BROWSER_PROFILE_KEY] == of_alice
    assert with_browser_profile({"action": "navigate"}, bob)[BROWSER_PROFILE_KEY] != of_alice
    # An opaque folder name the runner accepts, never the user id itself.
    assert re.fullmatch(r"[0-9a-f]{32}", of_alice)
    assert str(alice) not in of_alice


def test_a_command_that_acts_for_nobody_gets_the_company_profile():
    company = with_browser_profile({}, None)[BROWSER_PROFILE_KEY]
    assert re.fullmatch(r"[0-9a-f]{32}", company)
    assert company != with_browser_profile({}, uuid.uuid4())[BROWSER_PROFILE_KEY]


def test_a_supplied_profile_is_replaced_never_trusted():
    alice, bob = uuid.uuid4(), uuid.uuid4()
    of_bob = with_browser_profile({}, bob)[BROWSER_PROFILE_KEY]
    forged = {"action": "navigate", BROWSER_PROFILE_KEY: of_bob}
    assert with_browser_profile(forged, alice)[BROWSER_PROFILE_KEY] != of_bob
    assert forged[BROWSER_PROFILE_KEY] == of_bob, "the stored payload is not modified"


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


def _command(kind: str, payload: dict, user_id):
    return SimpleNamespace(
        id=uuid.uuid4(),
        runner_id=uuid.uuid4(),
        kind=kind,
        payload=payload,
        user_id=user_id,
        status="pending",
        dispatched_at=None,
    )


def _runner():
    return SimpleNamespace(
        is_active=True,
        permission_mode="restricted",
        capabilities=["browser_control", "run_shell"],
        allowed_paths=None,
        allowed_shell_commands=None,
        blocked_shell_commands=None,
        require_approval=False,
    )


@pytest.mark.asyncio
async def test_a_delivered_browser_command_names_the_profile_of_its_person(monkeypatch):
    monkeypatch.setattr(
        runner_transport, "restored_command_payload", AsyncMock(side_effect=lambda _s, cmd: (dict(cmd.payload), set()))
    )
    alice, bob = uuid.uuid4(), uuid.uuid4()
    forged = with_browser_profile({}, bob)[BROWSER_PROFILE_KEY]
    command = _command("browser_control", {"action": "navigate", BROWSER_PROFILE_KEY: forged}, alice)

    delivered = await runner_transport.claim_next_command(_session(command, _runner()), command.runner_id)

    assert delivered["payload"][BROWSER_PROFILE_KEY] == with_browser_profile({}, alice)[BROWSER_PROFILE_KEY]
    assert command.payload[BROWSER_PROFILE_KEY] == forged, "the stored payload stays what was asked"


@pytest.mark.asyncio
async def test_other_commands_carry_no_profile(monkeypatch):
    monkeypatch.setattr(
        runner_transport, "restored_command_payload", AsyncMock(side_effect=lambda _s, cmd: (dict(cmd.payload), set()))
    )
    command = _command("run_shell", {"command": "ls"}, uuid.uuid4())

    delivered = await runner_transport.claim_next_command(_session(command, _runner()), command.runner_id)

    assert BROWSER_PROFILE_KEY not in delivered["payload"]
