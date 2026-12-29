# SPDX-License-Identifier: Apache-2.0

"""#4418: an OpenAEV finding signal takes its asset as subject, never the finding id."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.integrations.providers.openaev import deliveries as openaev
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.services.ctem.assets import primary_assets as primary
from app.services.ctem.assets.finding_reference import finding_ref_id
from app.services.ctem.cases import view_generation
from app.services.ctem.repairs import finding_subject_repair as repair
from app.services.ctem.reporting import cases_view as view
from app.services.ctem.scoping import fix_resolution
from app.services.ctem.signals import signal_listeners as listeners


def _fields(raw: dict[str, Any]) -> dict[str, Any]:
    payload = openaev_resync.finding_delivery(raw, "https://aev.example/")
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
    # The finding link stays on the signal's evidence: the finding's page (#4566).
    assert fields["evidence"]["platform_url"] == "https://aev.example/admin/findings/f-1"
    fix = fix_resolution.fix_of(_signal(fields))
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
    assert fix_resolution.fix_of(_signal(fields)).key == "close_exposure:finding/f-3"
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
    assert openaev.finding_subject(fields["evidence"], named) == fields["ref"]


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
    assert openaev.finding_subject(fields["evidence"], named) == fields["ref"]


def test_the_stored_asset_names_leave_an_unnamed_asset_id_out() -> None:
    evidence = {"assets": ["3f2b1c4d-0000-4000-8000-000000000001", "host-b", "host-b", ""]}
    assert repair.stored_asset_names(evidence) == ["host-b"]
    assert repair.stored_asset_names({}) == []


@pytest.fixture(autouse=True)
def _no_view_cache(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The repair retires the cached case views it changed; here the retired verticals are recorded."""
    retired: list[str] = []

    async def _forget(vertical: str) -> None:
        retired.append(vertical)

    monkeypatch.setattr(view_generation, "forget_all_views", _forget)
    return retired


def test_an_older_decision_matching_the_finding_id_lists_no_pseudo_asset() -> None:
    """Retest of #4418: a decision stored before the fix matched ``openaev finding <id>`` as an asset."""
    decision = {"reconcile": {"assets": ["openaev finding 78bc7186", "mac-endpoint-1"]}}
    assert primary.decision_assets(decision) == ["mac-endpoint-1"]


def test_the_pseudo_finding_key_moves_once_the_finding_has_an_asset() -> None:
    keys = ["close_exposure:finding/f-12", "close_exposure:asset/host-a"]
    assert repair.pseudo_case_keys(keys, "f-12") == []
    stale = repair.pseudo_case_keys(keys, "f-12", finding_axis=True)
    assert stale == ["close_exposure:finding/f-12"]
    assert repair.replaced_keys(keys, stale, "close_exposure:asset/host-a") == ["close_exposure:asset/host-a"]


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

    async def get(self, _model: Any, ident: uuid.UUID, **_options: Any) -> Any:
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


@pytest.mark.asyncio
async def test_a_legacy_finding_with_no_asset_in_its_evidence_is_located_in_openaev_once(
    monkeypatch: pytest.MonkeyPatch, _no_view_cache: list[str]
) -> None:
    """Retest of #4418: the stored evidence holds only the event line; OpenAEV names the location."""
    reads: list[str] = []

    async def _located(evidence: dict[str, Any], finding_id: str) -> list[str] | None:
        reads.append(finding_id)
        return {"78bc7186": ["Deborahs-MacBook-Air"], "gone-1": []}.get(finding_id)

    monkeypatch.setattr(repair, "read_location_names", _located)
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE

    legacy_evidence = {
        "event": "finding_created",
        "resource_type": "finding",
        "message": "[finding] Cve created",
        INTEGRATION_EVIDENCE: "int-1",
    }
    case_id = uuid.uuid4()
    case = SimpleNamespace(
        id=case_id,
        vertical="cyber",
        keys=["patch:vulnerability/cve-2026-1", "close_exposure:finding/78bc7186"],
    )
    row = SimpleNamespace(
        id=uuid.uuid4(),
        trigger_path="new_exposure",
        subject_kind="asset",
        subject_ref="openaev finding 78bc7186",
        subject_label="CVE-2026-1",
        evidence=dict(legacy_evidence),
        decision={},
        case_id=case_id,
        updated_at=None,
    )
    gone = SimpleNamespace(
        **{**vars(row), "id": uuid.uuid4(), "subject_ref": "openaev finding gone-1", "case_id": None}
    )
    unread = SimpleNamespace(**{**vars(row), "id": uuid.uuid4(), "subject_ref": "openaev finding x-1", "case_id": None})
    db = _Db([row, gone, unread], {case_id: case})

    dry = await repair.repair_finding_subjects(db, uuid.uuid4())  # type: ignore[arg-type]
    assert reads == [] and dry["no_asset"] == 3 and row.subject_ref == "openaev finding 78bc7186"

    applied = await repair.repair_finding_subjects(db, uuid.uuid4(), dry_run=False)  # type: ignore[arg-type]
    assert reads == ["78bc7186", "gone-1", "x-1"]
    assert applied["located"] == 1 and applied["unread"] == 1 and applied["no_asset"] == 2
    assert row.subject_ref == "Deborahs-MacBook-Air"
    assert row.evidence["assets"] == ["Deborahs-MacBook-Air"]
    assert row.evidence["message"] == legacy_evidence["message"]
    assert case.keys == ["patch:vulnerability/cve-2026-1", "close_exposure:asset/deborahs-macbook-air"]
    assert _no_view_cache == ["cyber"]
    # The case view now lists the real host from the signal, never the finding id.
    detail = view.signal_detail(
        SimpleNamespace(
            **vars(row), first_seen_at=None, source_provider="openaev", source_external_id="78bc7186", lens="outside"
        )
    )
    assert detail["assets"] == ["Deborahs-MacBook-Air"]

    # A second run changes nothing on the repaired row (it is no longer a pseudo subject).
    # The finding OpenAEV answered with no location is flagged and never read again; the unread one is.
    assert gone.evidence.get(repair.LOCATION_READ_EVIDENCE) is True
    assert repair.LOCATION_READ_EVIDENCE not in unread.evidence
    again = await repair.repair_finding_subjects(db, uuid.uuid4(), dry_run=False)  # type: ignore[arg-type]
    assert again["located"] == 0 and again["case_keys"] == 0 and again["resubjected"] == 0
    assert reads == ["78bc7186", "gone-1", "x-1", "x-1"] and again["unread"] == 1
    assert row.subject_ref == "Deborahs-MacBook-Air"
    assert case.keys == ["patch:vulnerability/cve-2026-1", "close_exposure:asset/deborahs-macbook-air"]


@pytest.mark.asyncio
async def test_the_location_read_is_bounded_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _located(evidence: dict[str, Any], finding_id: str) -> list[str] | None:
        calls.append(finding_id)
        return None

    monkeypatch.setattr(repair, "read_location_names", _located)
    monkeypatch.setattr(repair, "MAX_READS_PER_RUN", 2)
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE

    rows = [
        SimpleNamespace(
            id=uuid.uuid4(),
            trigger_path="new_exposure",
            subject_kind="asset",
            subject_ref=f"openaev finding f-{n}",
            subject_label=None,
            evidence={INTEGRATION_EVIDENCE: "int-1"},
            decision={},
            case_id=None,
            updated_at=None,
        )
        for n in range(5)
    ]
    out = await repair.repair_finding_subjects(_Db(rows, {}), uuid.uuid4(), dry_run=False)  # type: ignore[arg-type]
    assert len(calls) == 2 and out["unread"] == 2 and out["capped"] == 3 and out["no_asset"] == 5


@pytest.mark.asyncio
async def test_a_finding_with_no_integration_is_flagged_without_a_read_or_a_cap_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second retest of #4418: a finding that can never be read never takes a read of the cap."""
    calls: list[str] = []

    async def _located(evidence: dict[str, Any], finding_id: str) -> list[str] | None:
        calls.append(finding_id)
        return ["host-x"]

    monkeypatch.setattr(repair, "read_location_names", _located)
    monkeypatch.setattr(repair, "MAX_READS_PER_RUN", 1)
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE

    def _row(n: int, evidence: dict[str, Any]) -> Any:
        return SimpleNamespace(
            id=uuid.uuid4(),
            trigger_path="new_exposure",
            subject_kind="asset",
            subject_ref=f"openaev finding g-{n}",
            subject_label=None,
            evidence=evidence,
            decision={},
            case_id=None,
            updated_at=None,
        )

    orphans = [_row(n, {}) for n in range(3)]
    readable = _row(9, {INTEGRATION_EVIDENCE: "int-1"})
    out = await repair.repair_finding_subjects(_Db([*orphans, readable], {}), uuid.uuid4(), dry_run=False)  # type: ignore[arg-type]
    assert calls == ["g-9"] and out["capped"] == 0 and out["located"] == 1 and out["settled"] == 4
    assert readable.subject_ref == "host-x"
    assert all(o.evidence.get(repair.LOCATION_READ_EVIDENCE) is True for o in orphans)


@pytest.mark.asyncio
async def test_the_boot_repairs_an_organization_in_passes_until_nothing_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Second retest of #4418: 2,298 of 2,501 findings were capped and left for a boot that never came."""
    from app.core import database

    left = {"capped": 5}
    passes: list[int] = []

    async def _repair(_db: Any, _org: uuid.UUID, *, dry_run: bool = True) -> dict[str, Any]:
        settled = min(2, left["capped"])
        left["capped"] -= settled
        passes.append(settled)
        return {"scanned": 7, "no_asset": 7, "located": settled, "settled": settled, "capped": left["capped"]}

    async def _no_sleep(_seconds: float) -> None:
        return None

    import asyncio

    monkeypatch.setattr(database, "async_session", _LockSession)
    monkeypatch.setattr(repair, "repair_finding_subjects", _repair)
    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    out = await repair._repair_organization(uuid.uuid4())
    assert passes == [2, 2, 1] and out["passes"] == 3
    assert out["located"] == 5 and out["capped"] == 0 and out["scanned"] == 7

    # A pass that settles nothing (OpenAEV unreachable) stops the loop: the next boot retries.
    async def _stuck(_db: Any, _org: uuid.UUID, *, dry_run: bool = True) -> dict[str, Any]:
        return {"scanned": 3, "unread": 3, "settled": 0, "capped": 9}

    monkeypatch.setattr(repair, "repair_finding_subjects", _stuck)
    stuck = await repair._repair_organization(uuid.uuid4())
    assert stuck["passes"] == 1 and stuck["capped"] == 9

    # The pass budget bounds one boot.
    monkeypatch.setattr(repair, "MAX_PASSES_PER_BOOT", 2)

    async def _endless(_db: Any, _org: uuid.UUID, *, dry_run: bool = True) -> dict[str, Any]:
        return {"settled": 1, "capped": 50}

    monkeypatch.setattr(repair, "repair_finding_subjects", _endless)
    bounded = await repair._repair_organization(uuid.uuid4())
    assert bounded["passes"] == 2 and bounded["capped"] == 50


class _LockSession:
    """The session ``run_upgrade_repair`` opens: the advisory lock is taken and one organization listed."""

    async def __aenter__(self) -> _LockSession:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def scalar(self, *_args: Any) -> bool:
        return True

    async def execute(self, *_args: Any) -> _Result:
        return _Result([uuid.uuid4()])

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("counts", "marked"),
    [
        ({"unread": 0, "capped": 0}, True),
        ({"unread": 1, "capped": 0}, False),
        ({"unread": 0, "capped": 4}, False),
    ],
)
async def test_the_boot_repair_is_recorded_done_only_when_no_finding_is_left_unlocated(
    monkeypatch: pytest.MonkeyPatch, counts: dict[str, int], marked: bool
) -> None:
    from app.core import database

    marks: list[bool] = []

    async def _not_done() -> bool:
        return False

    async def _mark() -> None:
        marks.append(True)

    async def _repair(_db: Any, _org: uuid.UUID, *, dry_run: bool = True) -> dict[str, Any]:
        return {"scanned": 1, **counts}

    monkeypatch.setattr(database, "async_session", _LockSession)
    monkeypatch.setattr(repair, "_upgrade_done", _not_done)
    monkeypatch.setattr(repair, "_mark_upgrade_done", _mark)
    monkeypatch.setattr(repair, "repair_finding_subjects", _repair)
    totals = await repair.run_upgrade_repair()
    assert totals["organizations"] == 1 and totals["unread"] == counts["unread"]
    assert totals["capped"] == counts["capped"]
    assert marks == ([True] if marked else [])


@pytest.mark.asyncio
async def test_the_location_names_are_read_from_the_finding_then_its_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.cases import openaev_events as events
    from app.services.ctem.repairs import openaev_finding_relabel as relabel
    from app.services.ctem.scoping import openaev_injects

    async def _read(integration_id: str, finding_id: str) -> Any:
        return {"finding_id": finding_id, "finding_type": "cve", "finding_assets": ["a-1", "a-2"]}

    async def _facts(integration_id: str, asset_id: str) -> dict[str, Any] | None:
        return {"a-1": {"asset_name": "Deborahs-MacBook-Air"}, "a-2": {}}.get(asset_id)

    monkeypatch.setattr(relabel, "_read", _read)
    monkeypatch.setattr(events, "read_asset_facts", _facts)
    from app.services.ctem.signals.signals import INTEGRATION_EVIDENCE

    evidence = {INTEGRATION_EVIDENCE: "int-1"}
    assert await repair.read_location_names(evidence, "78bc7186") == ["Deborahs-MacBook-Air"]
    # No integration on the evidence: it can never be read, so it is not retried at every boot.
    assert await repair.read_location_names({}, "78bc7186") == []

    async def _gone(integration_id: str, finding_id: str) -> Any:
        return openaev_injects.GONE

    monkeypatch.setattr(relabel, "_read", _gone)
    assert await repair.read_location_names(evidence, "78bc7186") == []
