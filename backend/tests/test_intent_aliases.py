"""The former ``grc`` vertical and intent namespace are no longer translated (#5257).

Stored rows moved to ``crq`` (revisions ``c1crq2vertical1`` and
``s5257nolegacy01``); a platform sending ``grc`` is no longer read as ``crq``.
"""

from __future__ import annotations

import importlib.util
import inspect

from app.agents.builtin_agents import BUILTIN_AGENTS
from app.agents.seed import _INTENT_DESCRIPTIONS, BUILTIN_INTENT_BINDINGS
from app.api.v1 import intents as intents_api
from app.api.v1 import platform as platform_api

_FORMER = {"grc"}


def test_the_alias_module_is_gone() -> None:
    assert importlib.util.find_spec("app.services.intent_aliases") is None


def test_no_builtin_names_a_former_vertical_or_namespace() -> None:
    for agent in BUILTIN_AGENTS:
        intents = agent.get("supported_intents") or {}
        for name, config in intents.items() if isinstance(intents, dict) else ():
            assert name.partition(".")[0] not in _FORMER, (agent["slug"], name)
            if isinstance(config, dict):
                assert not _FORMER & set(config), (agent["slug"], name)
    assert not _FORMER & {row["vertical"] for row in BUILTIN_INTENT_BINDINGS}
    assert not any(name.partition(".")[0] in _FORMER for name in _INTENT_DESCRIPTIONS)


def test_the_opencrq_assistant_serves_the_crq_vertical() -> None:
    """Bound only to what OpenCRQ sends: rebinding an intent it never sends changes nothing in OpenCRQ."""
    [agent] = [a for a in BUILTIN_AGENTS if a["slug"] == "opencrq-assistant"]
    assert agent["supported_intents"] == {"global.assistant": {"crq": 5}}


def test_registration_and_catalog_no_longer_translate_a_former_name() -> None:
    """A ``grc`` vertical is recorded and read as sent: the translation is refused."""
    assert platform_api._registered_business_vertical(None, "grc") == "grc"
    for source in (
        inspect.getsource(platform_api._sync_platform_intents),
        inspect.getsource(intents_api.get_intent_catalog),
    ):
        assert "canonical_vertical" not in source
        assert "canonical_intent_name" not in source
