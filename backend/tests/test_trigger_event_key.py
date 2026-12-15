"""An integration-event trigger names its event under ``event``; ``event_type`` is refused (#5257).

The former ``event_type`` key is no longer read: revision ``s5257nolegacy01``
moved every stored one to ``event``, and a new or edited trigger that sends it
is refused.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from app.api.v1.schemas.assignment import (CreateAssignmentRequest,
                                           UpdateAssignmentRequest)
from app.models import assignment as assignment_model
from app.models.assignment import new_trigger_config, read_trigger_config
from pydantic import ValidationError

BACKEND = Path(__file__).resolve().parents[1]
_MIGRATION = BACKEND / "alembic/versions/s5257nolegacy01_move_former_identifiers_and_event_type.py"


def _migration():
    spec = importlib.util.spec_from_file_location("s5257nolegacy01", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_former_key_reader_is_gone():
    for name in ("LEGACY_TRIGGER_EVENT_KEY", "normalize_trigger_event_key", "event_read_from_legacy_key"):
        assert not hasattr(assignment_model, name), name


def test_a_stored_config_is_read_as_it_is():
    config = {"provider": "github", "event": "pull_request"}
    assert read_trigger_config("integration_event", config) is config


def test_a_new_trigger_naming_event_type_is_refused():
    with pytest.raises(ValueError, match="event_type"):
        new_trigger_config("integration_event", {"provider": "microsoft", "event_type": "new_email"})


def test_a_new_trigger_naming_event_is_marked_exact():
    config = new_trigger_config("integration_event", {"provider": "microsoft", "event": "new_email"})
    assert config["event"] == "new_email"
    assert "event_type" not in config


def test_the_rest_create_refuses_event_type():
    with pytest.raises(ValidationError, match="event_type"):
        CreateAssignmentRequest(
            agent_id="00000000-0000-0000-0000-000000000001",
            name="t",
            prompt="p",
            trigger_type="integration_event",
            trigger_config={"provider": "microsoft", "event_type": "new_email"},
        )


def test_the_rest_update_refuses_event_type():
    with pytest.raises(ValidationError, match="event_type"):
        UpdateAssignmentRequest(trigger_config={"provider": "microsoft", "event_type": "new_email"})


def test_the_migration_moves_event_type_to_event_on_an_exact_trigger():
    move = _migration().move_event_type
    exact = {"event_matching": "exact"}
    assert move({**exact, "provider": "x", "event_type": "a"}) == {**exact, "provider": "x", "event": "a"}
    assert move({**exact, "event": "b", "event_type": "a"}) == {**exact, "event": "b"}
    assert move({**exact, "event": "", "event_type": "a"}) == {**exact, "event": "a"}


def test_the_migration_drops_event_type_unread_on_a_non_exact_trigger():
    # Never read nor polled there: moving it to ``event`` would make the poller
    # pick the row up with no cursor and run the provider's latest page.
    move = _migration().move_event_type
    assert move({"provider": "x", "event_type": "a"}) == {"provider": "x"}
    assert move({"event": "b", "event_type": "a"}) == {"event": "b"}


def test_the_migration_keeps_a_config_without_event_type():
    move = _migration().move_event_type
    canonical = {"event": "b"}
    assert move(canonical) is canonical
    assert move(None) is None


def test_the_migration_is_main_s_single_new_head():
    module = _migration()
    assert module.revision == "s5257nolegacy01"
    assert module.FORMER_IDENTIFIERS == {"openbas": "openaev", "opengrc": "opencrq"}
    assert module.FORMER_VERTICALS == {"grc": "crq"}


def test_the_agent_builder_documents_the_key_the_readers_use():
    from app.services.builtin_tools.agent_builder import \
        build_agent_builder_tool

    definitions, _ = build_agent_builder_tool(None, "")
    by_name = {d.name: d for d in definitions}
    for name in ("create_assignment", "update_assignment"):
        description = by_name[name].input_schema["properties"]["trigger_config"]["description"]
        assert '"event_type"' not in description
    assert (
        '"event": "new_email"'
        in (by_name["create_assignment"].input_schema["properties"]["trigger_config"]["description"])
    )


def test_create_assignment_writes_a_new_trigger():
    source = (BACKEND / "app/services/builtin_tools/agent_builder.py").read_text(encoding="utf-8")
    assert "trigger_type, new_trigger_config(trigger_type, trig_config)" in source
