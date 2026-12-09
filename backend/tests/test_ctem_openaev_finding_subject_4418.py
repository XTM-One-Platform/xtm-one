# SPDX-License-Identifier: Apache-2.0

"""#4418: an OpenAEV finding signal takes its asset as subject, never the finding id."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_loop as loop
from app.services import ctem_cases_view as view
from app.services import ctem_finding_subject_repair as repair
from app.services import ctem_signal_listeners as listeners
from app.services import ctem_signal_resync as resync
from app.services.ctem_signals import finding_ref_id


def _fields(raw: dict[str, Any]) -> dict[str, Any]:
    payload = resync.finding_delivery(raw, "https://aev.example/")
    assert payload is not None
    found = listeners.match("openaev", "finding_created", payload)
    assert found is not None
    return found[1]


def _signal(fields: dict[str, Any], **extra: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "trigger_path": "new_exposure",
        "subject_kind": "asset",
        "subject_ref": fields["ref"],
        "subject_label": fields.get("label"),
        "evidence": fields["evidence"],
        "decision": {},
    }
    return SimpleNamespace(**(values | extra))


@pytest.mark.parametrize(
    ("finding_type", "value"),
    [
        ("cve", "CVE-2026-1234"),
        ("ipv4", "198.51.100.9"),
        ("text", "chat.example.com | A: 203.0.113.7"),
        ("text", "TLS 1.0 enabled"),
    ],
)
def test_a_finding_on_an_asset_has_that_asset_as_subject(finding_type: str, value: str) -> None:
    fields = _fields(
        {
            "finding_id": "f-1",
            "finding_type": finding_type,
            "finding_value": value,
            "finding_name": "discovered_hosts" if finding_type == "text" else "",
            "finding_assets": [{"asset_id": "a-1", "asset_name": "mac-endpoint-1"}],
        }
    )
    assert fields["external_id"] == "f-1"
    assert fields["ref"] == "mac-endpoint-1"
    assert not fields["ref"].startswith("openaev finding")
    # The finding link stays on the signal's evidence.
    assert fields["evidence"]["platform_url"] == "https://aev.example"
    fix = loop.fix_of(_signal(fields))
    assert fix.key == "close_exposure:asset/mac-endpoint-1"
    assert view.signal_detail(
        _signal(fields, first_seen_at=None, source_provider="openaev", source_external_id="f-1", lens="outside")
    )["assets"] == ["mac-endpoint-1"]


def test_a_finding_without_location_takes_the_host_its_value_names() -> None:
    fields = _fields({"finding_id": "f-2", "finding_type": "ipv4", "finding_value": "198.51.100.9"})
    assert fields["ref"] == "198.51.100.9"


def test_a_finding_naming_no_asset_keys_on_the_finding_and_is_no_asset_row() -> None:
    fields = _fields({"finding_id": "f-3", "finding_type": "cve", "finding_value": "CVE-2026-1234"})
    assert fields["ref"] == "openaev finding f-3"
    assert finding_ref_id(fields["ref"]) == "f-3"
    assert loop.fix_of(_signal(fields)).key == "close_exposure:finding/f-3"
    detail = view.signal_detail(
        _signal(fields, first_seen_at=None, source_provider="openaev", source_external_id="f-3", lens="outside")
    )
    assert detail["assets"] == []


def test_a_real_subject_is_never_read_as_a_finding_id() -> None:
    assert finding_ref_id("portal.example.com") is None
    assert finding_ref_id("openaev asset a-1") is None
    assert finding_ref_id("") is None


def test_the_pseudo_case_keys_are_replaced_once() -> None:
    keys = [
        "patch:vulnerability/cve-2026-1234",
        "close_exposure:asset/openaev finding f-9",
        "close_exposure:asset/host-a",
    ]
    stale = repair.pseudo_case_keys(keys, "f-9")
    assert stale == ["close_exposure:asset/openaev finding f-9"]
    out = repair.replaced_keys(keys, stale, "close_exposure:asset/host-a")
    assert out == ["patch:vulnerability/cve-2026-1234", "close_exposure:asset/host-a"]
    assert repair.pseudo_case_keys(out, "f-9") == []
    assert repair.replaced_keys(out, [], "close_exposure:asset/host-a") == out


def test_the_repair_takes_the_named_asset_before_the_host_the_value_names() -> None:
    """The repair re-subjects as the live path does: the named location asset wins over the value's host."""
    raw = {
        "finding_id": "f-11",
        "finding_type": "ipv4",
        "finding_value": "198.51.100.9",
        "finding_assets": [{"asset_id": "a-1", "asset_name": "mac-endpoint-1"}],
    }
    fields = _fields(raw)
    assert fields["ref"] == "mac-endpoint-1"
    named = repair.stored_asset_names(fields["evidence"])
    assert listeners.finding_subject(fields["evidence"], named) == fields["ref"]


@pytest.mark.parametrize("finding_type", ["computer", "asset"])
def test_the_repair_leaves_a_computer_value_out_of_the_named_assets(finding_type: str) -> None:
    """A computer or asset value that is no host name is in the stored assets, never a named asset."""
    raw = {
        "finding_id": "f-12",
        "finding_type": finding_type,
        "finding_value": "DC01",
        "finding_assets": [{"asset_id": "a-2", "asset_name": "dc01-endpoint"}],
    }
    fields = _fields(raw)
    assert fields["ref"] == "dc01-endpoint"
    named = repair.stored_asset_names(fields["evidence"])
    assert named == ["dc01-endpoint"]
    assert listeners.finding_subject(fields["evidence"], named) == fields["ref"]


def test_the_stored_asset_names_leave_an_unnamed_asset_id_out() -> None:
    evidence = {"assets": ["3f2b1c4d-0000-4000-8000-000000000001", "host-b", "host-b", ""]}
    assert repair.stored_asset_names(evidence) == ["host-b"]
    assert repair.stored_asset_names({}) == []


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows


class _Db:
    """The rows the repair query would answer (every pseudo-subject signal), and the cases by id."""

    def __init__(self, signals: list[Any], cases: dict[uuid.UUID, Any]) -> None:
        self.signals, self.cases, self.flushed = signals, cases, 0

    async def execute(self, _query: Any) -> _Result:
        return _Result([s for s in self.signals if finding_ref_id(s.subject_ref)])

    async def get(self, _model: Any, ident: uuid.UUID) -> Any:
        return self.cases.get(ident)

    async def flush(self) -> None:
        self.flushed += 1


@pytest.mark.asyncio
async def test_the_repair_resubjects_and_merges_the_case_key_and_a_second_run_changes_nothing() -> None:
    fields = _fields(
        {
            "finding_id": "f-9",
            "finding_type": "cve",
            "finding_value": "CVE-2026-1234",
            "finding_assets": [{"asset_id": "a-1", "asset_name": "host-a"}],
        }
    )
    case_id = uuid.uuid4()
    case = SimpleNamespace(id=case_id, keys=["close_exposure:asset/host-a", "close_exposure:asset/openaev finding f-9"])
    row = _signal(fields, id=uuid.uuid4(), subject_ref="openaev finding f-9", case_id=case_id, updated_at=None)
    orphan_fields = _fields({"finding_id": "f-10", "finding_type": "cve", "finding_value": "CVE-2026-1"})
    orphan = _signal(orphan_fields, id=uuid.uuid4(), case_id=None, updated_at=None)
    db = _Db([row, orphan], {case_id: case})

    dry = await repair.repair_finding_subjects(db, uuid.uuid4())  # type: ignore[arg-type]
    assert dry["dry_run"] and dry["resubjected"] == 1 and dry["no_asset"] == 1 and dry["case_keys"] == 1
    assert row.subject_ref == "openaev finding f-9" and len(case.keys) == 2

    applied = await repair.repair_finding_subjects(db, uuid.uuid4(), dry_run=False)  # type: ignore[arg-type]
    assert applied["resubjected"] == 1 and applied["case_keys"] == 1
    assert row.subject_ref == "host-a"
    assert case.keys == ["close_exposure:asset/host-a"]
    # The finding with no asset keeps its id (never shown as an asset) and is counted again, harmlessly.
    assert orphan.subject_ref == "openaev finding f-10"

    again = await repair.repair_finding_subjects(db, uuid.uuid4(), dry_run=False)  # type: ignore[arg-type]
    assert again["resubjected"] == 0 and again["case_keys"] == 0
    assert case.keys == ["close_exposure:asset/host-a"]
