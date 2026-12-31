# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""#1337, #2443: the CTEM reads, now served by the one ``ctem`` group (former ``ctem_read`` id)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.models.ctem_case import CtemCaseEvent
from app.services.builtin_tool_groups import BUILTIN_TOOL_GROUPS
from app.services.builtin_tool_wiring import builtin_wiring_keys
from app.services.builtin_tools import (
    AGENT_KEYED_BUILTIN_TOOL_IDS,
    build_ctem_tools,
    ctem_tools_for,
    offers_ctem_tools,
)
from app.services.builtin_tools.ctem_read import NOT_UPGRADE_RUNNING_VERSIONS, empty_sections, opened_by
from app.services.builtin_tools.ctem_signals import _since
from app.services.ctem.assets import case_versions as ctem_case_versions
from app.services.ctem.assets import inventory_rows
from app.services.ctem.signals.signals import provider_name, to_dict
from app.services.inventory.query import compact_asset
from app.tools.base import ToolCall
from tests.test_ctem_case_tools import AGENT, env  # noqa: F401  (the shared fixture)


@pytest.fixture
def xtm_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "is_copilot_like", property(lambda _s: False), raising=False)


def _custom_agent(**kw: Any) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(), slug=kw.get("slug", "my-reporting-agent"), is_builtin=kw.get("builtin", False)
    )


def test_one_ctem_group_and_no_former_id() -> None:
    """#2443, #5257: one CTEM group; the former ids are no group and wire nothing."""
    assert not {"ctem_read", "ctem_repair"} & {g.id for g in BUILTIN_TOOL_GROUPS}
    assert "ctem" in AGENT_KEYED_BUILTIN_TOOL_IDS


def test_the_ctem_group_serves_the_enriched_case_read_and_the_passes(xtm_one: None) -> None:
    """#2443: the enriched get_ctem_case and the passes read moved into ctem; list_ctem_assets is gone."""
    defs, executor = build_ctem_tools(user_id="", agent_id="")
    names = [d.name for d in defs]
    assert names.count("get_ctem_case") == 1
    assert "list_ctem_attack_surface_passes" in names
    assert "list_ctem_assets" not in names
    # #4249: the one admin repair function is the only repair_ctem_* name; the former ctem_repair ones stay gone.
    assert [n for n in names if n.startswith("repair_ctem_")] == ["repair_ctem_signals"]
    get = next(d for d in defs if d.name == "get_ctem_case")
    assert "who opened it" in get.description and get.source == "builtin:ctem"
    assert executor.handler("list_ctem_attack_surface_passes") is not None


def test_a_ctem_binding_wires_the_ctem_group(xtm_one: None) -> None:
    ids = builtin_wiring_keys(["ctem"], None)
    assert offers_ctem_tools(ids)
    wired = ctem_tools_for(_custom_agent(), ids, user_id=str(uuid.uuid4()))
    assert wired is not None and "get_ctem_case" in {d.name for d in wired[0]}


def test_a_search_row_names_the_id_its_source_knows() -> None:
    """#2385, carried from list_ctem_assets into search_assets: the module tools take the source's external_id."""
    records = [
        {"source": "openaev", "external_id": "E1", "id": "R1"},
        {"source": "opencti", "external_id": "C9"},
        {"source": "openaev", "external_id": "E1"},
        {"source": "intune"},
    ]
    asset = compact_asset({"id": "a1", "records": records})
    assert asset["source_ids"] == [
        {"source": "openaev", "external_id": "E1"},
        {"source": "opencti", "external_id": "C9"},
    ]
    assert "records" not in asset and "R1" not in str(asset)
    assert compact_asset({"id": "a2"}) == {"id": "a2"}


def test_a_signal_names_its_provider_product() -> None:
    """#1782: an agent reads \"Aikido Security\", never the bare key alone."""
    assert provider_name("aikido") == "Aikido Security"
    assert provider_name("OpenAEV") == "OpenAEV"
    assert provider_name("acme") == "acme"
    signal = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="code_flaw",
        lens="inside",
        source_provider="aikido",
        source_external_id="42",
        subject_kind="package",
        subject_ref="lodash",
        subject_label=None,
        observed_at=None,
        first_seen_at=None,
        last_seen_at=None,
        seen_count=1,
        evidence={},
        dedupe_key="k",
        state="new",
        decision=None,
        case_id=None,
        recorded_via="tool",
        recorded_by="u1",
        recorded_by_agent_id=None,
        recorded_by_run_id=None,
        created_at=None,
    )
    source = to_dict(signal)["source"]  # type: ignore[arg-type]
    assert source == {"provider": "aikido", "providers": ["aikido"], "name": "Aikido Security", "external_id": "42"}


def test_since_reads_a_date_or_a_time_as_utc() -> None:
    """#1782: the since filter of list_ctem_signals."""
    assert _since("") is None and _since("not a date") is None
    assert _since("2026-11-20") == datetime(2026, 11, 20, tzinfo=UTC)
    assert _since("2026-11-20T08:00:00Z") == datetime(2026, 11, 20, 8, tzinfo=UTC)


def _event(kind: str, at: datetime, actor: str = "system", **kw: Any) -> CtemCaseEvent:
    return CtemCaseEvent(case_id=uuid.uuid4(), actor=actor, kind=kind, at=at, **kw)


def test_opened_by_is_the_oldest_created_event() -> None:
    now = datetime.now(UTC)
    events = [
        _event("note", now, actor="person"),
        _event("created", now - timedelta(days=2), actor="ctem-signal", to_value="upgrade:x@1"),
        _event("created", now - timedelta(days=1), actor="later", to_value="manual"),
    ]
    assert opened_by(events) == {
        "actor": "ctem-signal",
        "at": (now - timedelta(days=2)).isoformat(),
        "how": "upgrade:x@1",
    }
    assert opened_by([_event("note", now)]) is None


def test_every_empty_section_carries_its_reason() -> None:
    rendered = {"remediation_kind": "manual", "history": [], "tickets": [], "validations": [], "exploitation": []}
    reasons = empty_sections(rendered, None)
    assert set(reasons) >= {
        "exploitation",
        "attack_path",
        "treatment_plan",
        "threat_package",
        "tickets",
        "validations",
        "running_versions",
        "history",
    }
    # #3026: the reason stays true now that a validation can record versions on any case (#2980).
    assert reasons["running_versions"] == NOT_UPGRADE_RUNNING_VERSIONS
    assert "only an upgrade case" not in reasons["running_versions"]
    assert "fixed_version" not in reasons
    full = {
        "remediation_kind": "upgrade",
        "history": [{}],
        "tickets": [{}],
        "validations": [{}],
        "exploitation": [{}],
        "attack_path": {},
        "treatment_plan": {},
        "threat_package": {},
        "details_unavailable": ["openaev"],
    }
    assert empty_sections(full, {"assets": []}) == {"issues": "these source products did not answer for you: openaev"}


@pytest.fixture
def read(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:  # noqa: F811
    async def _versions(_db: Any, _case: Any) -> None:
        return None

    monkeypatch.setattr(ctem_case_versions, "for_case", _versions)

    async def _sources(_db: Any, _org: Any) -> None:
        return None

    monkeypatch.setattr(ctem_case_versions, "inventory_sources", _sources)

    def _for(user_id: str) -> Any:
        _, executor = build_ctem_tools(user_id=user_id, agent_id=AGENT)

        async def call(name: str, **args: Any) -> str:
            result = await executor.execute_tool(ToolCall(id="r1", name=name, arguments=args))
            return result.content if isinstance(result.content, str) else str(result.content)

        return call

    env.read_for = _for
    return env


async def test_get_answers_the_case_with_who_opened_it_and_the_empty_reasons(read: SimpleNamespace) -> None:
    read.db.added.append(
        _event("created", datetime.now(UTC), actor="ctem-signal", to_value="upgrade:apache/tomcat@9.0.98")
    )
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    assert body["title"] == "Upgrade Apache Tomcat to 9.0.98"
    assert body["opened_by"]["actor"] == "ctem-signal"
    assert body["history_total"] == 1
    assert body["empty_sections"]["running_versions"] == "no running version read for this upgrade"
    assert "tickets" in body["empty_sections"]
    # #1359: the signal rule that applied is said, never left to a guess.
    assert body["scope"]["applied"] == "own" and body["scope"]["acting_user"] == str(read.user_id)
    assert body["scope"]["reason"] == "not an administrator"


def test_an_upgrade_no_asset_runs_names_the_inventory_sources_checked() -> None:
    """#1736: the loop is told which imports answered nothing before it asks a person."""
    rendered = {"remediation_kind": "upgrade"}
    reason = empty_sections(rendered, None, ["defender", "intune"])["running_versions"]
    assert "inventory sources checked: defender, intune" in reason
    assert "before asking the asset owner" in reason
    assert empty_sections(rendered, None, [])["running_versions"] == "no running version read for this upgrade"


async def test_get_names_the_inventory_sources_when_no_asset_runs_the_product(
    read: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _sources(_db: Any, _org: Any) -> list[str]:
        return ["intune"]

    monkeypatch.setattr(ctem_case_versions, "inventory_sources", _sources)
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    assert "inventory sources checked: intune" in body["empty_sections"]["running_versions"]


async def test_get_carries_the_running_versions_per_platform(
    read: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1572: the read tool answers the platform rows and the per-platform fix as the store gives them."""
    running = ctem_case_versions.running_versions(
        [{"vendor": "Acme", "product": "Browser", "version": "36.0", "asset_ids": ["m1", "w1"], "sources": ["intune"]}],
        product_label="Acme Browser",
        fixed_version="36.0",
        asset_platforms={"m1": "macOS", "w1": "Windows"},
    )

    async def _versions(_db: Any, _case: Any) -> Any:
        return running

    monkeypatch.setattr(ctem_case_versions, "for_case", _versions)
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    rows = {v["platform"]: v for v in body["running_versions"]["versions"]}
    assert set(rows) == {"Windows", "macOS"}
    assert rows["macOS"]["asset_ids"] == ["m1"]
    assert rows["macOS"]["status_reason"] == inventory_rows.FIX_NOT_KNOWN_FOR_PLATFORM
    assert body["running_versions"]["platform_unverified"] is True
    assert "running_versions" not in body["empty_sections"]


def _conclusive_exposure(*versions: str) -> list[dict[str, Any]]:
    return [
        {
            "provider": "defender",
            "ref": "scan-1",
            "at": "2026-11-28T10:00:00+00:00",
            "evidence_type": "exposure",
            "conclusive": True,
            "running_versions": [
                {"asset": f"host-{i}", "product": "Chrome", "version": v} for i, v in enumerate(versions)
            ],
        }
    ]


async def test_get_reads_the_empty_reasons_from_the_validated_running_versions(
    read: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3026: a patch case whose conclusive validation read versions serves them and no empty reason."""
    from app.services.ctem.reporting import validation_steps

    async def no_source(_db: object, _user_id: str, _case: object, view: object) -> object:
        return view

    # Which platforms the viewer reads (#7475) is not what this test is about.
    monkeypatch.setattr(validation_steps, "readable_sources", no_source)
    read.case.remediation_kind = "patch"
    read.case.validations = _conclusive_exposure("120.0", "121.0")
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    assert len(body["running_versions"]["validated"]) == 2
    assert "running_versions" not in body["empty_sections"]


async def test_get_a_patch_case_without_validated_versions_says_why_none_is_read(read: SimpleNamespace) -> None:
    """#3026: without a validated version the reason is served and names both ways a version is read."""
    read.case.remediation_kind = "patch"
    read.case.validations = []
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    assert body["running_versions"] is None
    assert body["empty_sections"]["running_versions"] == NOT_UPGRADE_RUNNING_VERSIONS


def test_a_fix_per_product_says_why_fixed_version_is_null() -> None:
    """#3026: a multi-product case keeps fixed_version null and the read says why."""
    rendered = {"remediation_kind": "patch", "fixed_version": None, "fixed_versions": {"Chrome": "121", "Edge": "120"}}
    assert "see fixed_versions" in empty_sections(rendered, None)["fixed_version"]
    assert "fixed_version" not in empty_sections({**rendered, "fixed_version": "121"}, None)
    assert "fixed_version" not in empty_sections({**rendered, "fixed_versions": {}}, None)


async def test_get_carries_the_running_versions_history(read: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exposed-device count that moved is explained on the read tool too, as on the case tools (#1694)."""
    from app.services.ctem.assets import case_version_history as version_history

    running = ctem_case_versions.running_versions(
        [{"vendor": "Acme", "product": "Browser", "version": "36.0", "asset_ids": ["w1"], "sources": ["intune"]}],
        product_label="Acme Browser",
        fixed_version="36.0",
    )

    async def _versions(_db: Any, _case: Any) -> Any:
        return running

    monkeypatch.setattr(ctem_case_versions, "for_case", _versions)
    read.db.added.append(
        _event(
            version_history.KIND,
            datetime.now(UTC),
            to_value="5 devices -> 3 devices",
            evidence=json.dumps({"changes": ["w2: 35.0 -> removed (intune)"]}),
        )
    )
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    history = body["running_versions"]["history"]
    assert history[0]["summary"] == "5 devices -> 3 devices"
    assert history[0]["changes"] == ["w2: 35.0 -> removed (intune)"]


async def test_get_keeps_running_versions_null_without_a_read(read: SimpleNamespace) -> None:
    body = json.loads(await read.read_for(str(read.user_id))("get_ctem_case", case_id=str(read.case.id)))
    assert body["running_versions"] is None


async def test_the_case_list_counts_the_case_bound_signals_the_scope_hides(
    read: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1359: a case's signal members are the person's own; the rest is a count, never named."""

    async def _execute(_statement: Any) -> Any:
        return SimpleNamespace(scalar_one=lambda: 2)

    monkeypatch.setattr(read.db, "execute", _execute, raising=False)
    listed = json.loads(await read.read_for(str(uuid.uuid4()))("list_ctem_cases"))
    assert listed["scope"]["applied"] == "own"
    assert listed["scope"]["hidden_by_scope"] == 2
    assert listed["scope"]["note"].startswith("2 signals exist")


async def test_the_case_read_counts_only_the_hidden_signals_of_that_case(
    read: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1359 review: a single-case read counts the signals bound to that case alone, never the organization's."""
    seen: list[str] = []
    answers = iter([0, 1])
    original = getattr(read.db, "execute", None)

    async def _execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
        text = str(statement)
        if "count(" not in text:
            if original is None:
                return SimpleNamespace(scalars=lambda: [], scalar_one=lambda: 0)
            return await original(statement, *args, **kwargs)
        seen.append(text)
        value = next(answers)
        return SimpleNamespace(scalar_one=lambda: value)

    monkeypatch.setattr(read.db, "execute", _execute, raising=False)
    call = read.read_for(str(read.user_id))
    none_hidden = json.loads(await call("get_ctem_case", case_id=str(read.case.id)))
    assert "hidden_by_scope" not in none_hidden["scope"] and "note" not in none_hidden["scope"]
    one_hidden = json.loads(await call("get_ctem_case", case_id=str(read.case.id)))
    assert one_hidden["scope"]["hidden_by_scope"] == 1
    assert one_hidden["scope"]["note"].startswith("1 signal exists on this case")
    assert seen and all("ctem_signals.case_id = " in s and "recorded_by != " in s for s in seen)


async def test_a_person_who_sees_no_issue_reads_no_case(read: SimpleNamespace) -> None:
    other = read.read_for(str(uuid.uuid4()))
    assert "No case" in await other("get_ctem_case", case_id=str(read.case.id))
    listed = json.loads(await other("list_ctem_cases"))
    assert listed["cases"] == []
    assert listed["scope"]["applied"] == "own" and listed["scope"]["is_admin"] is False
    assert "No case" in await read.read_for("")("get_ctem_case", case_id=str(read.case.id))
    # Not an id nor an 8+ character id prefix (#2103): no case, and the answer says what case_id takes.
    assert "case_id is the id list_ctem_cases answers" in await read.read_for(str(read.user_id))(
        "get_ctem_case", case_id="nope"
    )
    assert read.db.commits == 0
