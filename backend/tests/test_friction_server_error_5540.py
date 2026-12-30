"""A tool error a product answered with an HTTP 5xx is harness, never platform_acceptable (#5540).

Reproduction: CTEM loop members disposed tool_error frictions of an OpenAEV 500
(``manage_openaev_expectation`` target results) and an OpenCTI 500 as
``platform_acceptable -> accepted``, so the product defect never reached the
fleet's gaps register.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.agents.builtin_agents import (
    BUILTIN_AGENTS,
    BUILTIN_ASSIGNMENTS,
    CTEM_FRICTION_CLASSIFICATION_RULE,
    CTEM_GAPS_REGISTER_RULE,
    CTEM_LOOP_FRICTIONS,
    CTEM_LOOP_GAPS_ARCHIVE_KEY,
    CTEM_LOOP_GAPS_KEY,
    CTEM_SEED_GUARDRAILS,
)
from app.agents.seed import SEED_DATA_DIR, _sync_agent_fields
from app.core.config import settings
from app.core.failures import kind_of
from app.models.agent import Agent
from app.services import frictions
from app.services.shared_state import ARCHIVE_STAMP, apply_list_ops, retention_shape, roll_lists
from tests.test_frictions import AGENT, RUN, USER, published, store  # noqa: F401 - fixtures

SERVER_500 = (
    f"{frictions.SERVER_ERROR_MARKER} Error: OpenAEV server error (500) while trying to read expectation target results. "
    "OpenAEV answered: Internal Server Error."
)
NOT_FOUND = "Error: OpenCTI resource not found for read entity after delete."


def _record(evidence: str, kind: str = "tool_error") -> dict:
    scope = frictions.make_scope(AGENT, user_id=USER, run_id=RUN)
    friction, _ = asyncio.run(
        frictions.record_friction(scope, kind=kind, tool="manage_openaev_expectation", evidence=evidence)
    )
    return friction


def _dispose(friction: dict, friction_class: str, disposition: str, ref: str = "") -> dict:
    return asyncio.run(
        frictions.dispose_friction(
            friction["id"],
            agent_id=AGENT,
            user_id=USER,
            friction_class=friction_class,
            disposition=disposition,
            ref=ref,
        )
    )


@pytest.mark.parametrize(
    ("status", "product_failed"),
    [(500, True), (502, True), (503, True), (504, True), (404, False), (401, False), (429, False), (None, False)],
)
def test_the_typed_failure_of_the_result_says_the_product_failed(monkeypatch, status, product_failed) -> None:
    """What the raiser typed decides, never the wording of the answer (#6761)."""
    noted: list[str] = []
    monkeypatch.setattr(frictions, "note_friction", lambda kind, tool, evidence: noted.append(evidence))
    frictions.note_tool_error("read_opencti_entity", "Error: HTTP 500 is a word of this text", kind_of(status))
    assert frictions.carries_server_error(noted[0]) is product_failed
    assert noted[0].endswith("Error: HTTP 500 is a word of this text")


def test_a_500_tool_error_cannot_be_disposed_platform_acceptable(store):  # noqa: F811
    friction = _record(SERVER_500)
    with pytest.raises(ValueError, match="harness"):
        _dispose(friction, "platform_acceptable", "accepted")
    assert store.rows[0].disposition_kind is None


def test_a_500_tool_error_is_disposed_harness_to_the_gaps_register(store):  # noqa: F811
    friction = _record(SERVER_500)
    done = _dispose(friction, "harness", "shared_state", CTEM_LOOP_GAPS_KEY)
    assert done["class"] == "harness" and done["disposition"]["kind"] == "shared_state"


def test_a_not_found_read_back_after_a_delete_may_still_be_accepted(store):  # noqa: F811
    friction = _record(NOT_FOUND)
    done = _dispose(friction, "platform_acceptable", "accepted")
    assert done["disposition"]["kind"] == "accepted"


def test_a_resume_mentioning_500_is_not_a_tool_error(store):  # noqa: F811
    friction = _record("resumed after a rollout, HTTP 500 on the old worker", kind="turn_resumed")
    done = _dispose(friction, "platform_acceptable", "accepted")
    assert done["disposition"]["kind"] == "accepted"


def test_every_seeded_ctem_agent_carries_the_classification_rule() -> None:
    ctem = [a for a in BUILTIN_AGENTS if "ctem" in (a.get("tags") or [])]
    assert ctem
    assert CTEM_FRICTION_CLASSIFICATION_RULE in CTEM_SEED_GUARDRAILS
    for agent in ctem:
        assert CTEM_FRICTION_CLASSIFICATION_RULE in (agent.get("guardrails") or ""), agent["slug"]


def test_the_rule_names_harness_the_gaps_key_and_the_exceptions() -> None:
    rule = CTEM_FRICTION_CLASSIFICATION_RULE
    assert rule.startswith("\n- "), "one guardrail line of its own"
    assert "HTTP 5xx" in rule and "harness" in rule and CTEM_LOOP_GAPS_KEY in rule
    assert "never platform_acceptable" in rule
    assert "rollout or restart resume" in rule and "not-found" in rule


def test_the_register_rule_names_one_identity_and_never_appends_a_listed_gap() -> None:
    """#6837: runs picked id, slug or key and listed the same gap twice, its count split."""
    rule = CTEM_GAPS_REGISTER_RULE
    assert CTEM_LOOP_GAPS_KEY in rule, "the rule names its register: another desk's list has its own identity"
    assert "identifies a gap by `id`" in rule
    assert "fields id, slug, tool, what" in rule, "an entry written under another field is seen by the first read"
    assert "only updated, never appended again" in rule
    assert "update_json matched on `id`" in rule and "count +1" in rule
    assert "append_json with unique_by_json on `id`" in rule
    assert "sets its `id`" in rule, "an entry with no id gets one in the same update"


def test_the_register_rule_gives_a_gap_a_state_and_archives_closed_ones_only() -> None:
    """#7437: with no state, open gaps were archived by age, then deleted with the archive."""
    rule = CTEM_GAPS_REGISTER_RULE
    assert "`state` is `open`, then `closed`" in rule and "no `state` means open" in rule
    assert f"key `{CTEM_LOOP_GAPS_KEY}*`" in rule, "the lookup reads the archive too"
    assert CTEM_LOOP_GAPS_ARCHIVE_KEY.startswith(CTEM_LOOP_GAPS_KEY), "the lookup's prefix reaches the archive"
    assert "the run id, state open)" in rule, "a closed gap that comes back is open again, with its count"
    assert "count 1, state open)" in rule
    # Back on the list before it leaves the archive, and without the stamp the sweep deletes by.
    back = rule.index(f"without `{ARCHIVE_STAMP}`")
    assert back < rule.index("read it back") < rule.index("remove it from the archive")
    assert f"archive_key `{CTEM_LOOP_GAPS_ARCHIVE_KEY}`" in rule and "Archived gaps are deleted" in rule


def test_the_policy_of_the_register_rule_archives_closed_gaps_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The archive_when the rule names keeps an open gap and one with no state, whatever their age."""
    monkeypatch.setattr(settings, "shared_state_value_hard_limit_chars", 0)
    rule = CTEM_GAPS_REGISTER_RULE
    archive_when = json.loads(rule[rule.index("{") : rule.rindex("}") + 1])
    gaps = [
        {"id": f"{state or 'none'}-{n}", "what": "x" * 80, **({"state": state} if state else {})}
        for n in range(3)
        for state in (None, "open", "closed")
    ]
    value = {"gaps": list(gaps)}
    policy = retention_shape(
        {"max_chars": 200, "archive_key": CTEM_LOOP_GAPS_ARCHIVE_KEY, "archive_when": archive_when}
    )
    rolled = roll_lists(value, policy)
    assert [g["id"] for g in rolled["gaps"]] == ["closed-0", "closed-1", "closed-2"]
    assert value["gaps"] == [g for g in gaps if g.get("state") != "closed"]


def test_an_installed_agent_gets_the_rule_at_the_upgrade_and_keeps_its_notes() -> None:
    data = next(a for a in BUILTIN_AGENTS if "ctem" in (a.get("tags") or []))
    agent = Agent(slug=data["slug"], name=data["name"], guardrails="old rule", customer_notes="Our own notes")
    _sync_agent_fields(agent, data)
    assert CTEM_GAPS_REGISTER_RULE in (agent.guardrails or "")
    assert agent.customer_notes == "Our own notes"


def test_the_guardrails_the_sweep_and_the_persona_share_one_register_rule() -> None:
    assert CTEM_GAPS_REGISTER_RULE in CTEM_FRICTION_CLASSIFICATION_RULE
    sweep = next(a for a in BUILTIN_ASSIGNMENTS if a["name"] == CTEM_LOOP_FRICTIONS)["prompt"]
    assert CTEM_GAPS_REGISTER_RULE in sweep
    # Two faults of one tool are two gaps: never matched on the tool alone.
    assert "compare the tool and what went wrong" in sweep
    assert "for the same tool" not in sweep and "where_json on the tool" not in sweep
    persona = (SEED_DATA_DIR / "agent_persona" / "ctem-threat-response-orchestrator.md").read_text(encoding="utf-8")
    line = next(row for row in persona.splitlines() if CTEM_LOOP_GAPS_KEY in row)
    assert "as the friction rule of your guardrails says" in line


def test_a_gap_listed_under_slug_gets_its_id_and_its_count_in_one_write() -> None:
    """The repair the rule asks for: one update, no second item, the history kept."""
    listed = {"slug": "expectation-500", "tool": "manage_openaev_expectation", "count": 5, "first_seen": "2026-12-20"}
    other = {"id": "other", "tool": "manage_openaev_expectation", "count": 1}
    out, changes = apply_list_ops(
        {"gaps": [listed, other]},
        update={
            "gaps": {
                "match": {"slug": "expectation-500"},
                "set": {"id": "expectation-500", "last_seen": "2026-12-27"},
                "unset": ["slug"],
                "increment": {"count": 1},
            }
        },
    )
    assert changes["gaps"]["updated"] == 1
    assert out["gaps"] == [
        {
            "id": "expectation-500",
            "tool": "manage_openaev_expectation",
            "count": 6,
            "first_seen": "2026-12-20",
            "last_seen": "2026-12-27",
        },
        other,
    ]
