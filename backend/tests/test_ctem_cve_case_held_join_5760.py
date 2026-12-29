"""A held signal of a CVE patch case joins it; a validation gate targets only the case's assets (#5760).

A per-CVE patch case (key ``patch:vulnerability/<cve>``) kept one device while the same CVE was
known on others: their side-finding and inventory signals were held on ``score_missing`` /
``score_below_policy`` and ``covering_case`` only matched upgrade cases. Now a CVE case covers every
signal naming its CVE, the joined signal reads the scores the case already holds, and a validation
gate naming a host that is not a case asset is refused at the write.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from app.models.ctem_case import CtemCase
from app.services.ctem.reporting import validation_target_checks
from app.services.ctem.risks.signal_facts import signal_own_facts
from app.services.ctem.scoping import admission, case_join, opening_pause
from app.services.ctem.validation import validation_targets as targets

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ctem_signal import CtemSignal

ORG = uuid.uuid4()
CVE = "CVE-2026-12345"


def _case(*, keys: list[str] | None = None, kind: str = "patch", fixed: str | None = None) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=ORG,
        vertical="cyber",
        title=f"Patch {CVE} on laptop-1",
        remediation_kind=kind,
        fixed_version=fixed,
        keys=keys if keys is not None else [f"patch:vulnerability/{CVE.lower()}"],
        state="new",
        demo=False,
    )


def _held(device: str, code: str, *, found_on: uuid.UUID | None = None, cve: str = CVE) -> CtemSignal:
    evidence: dict[str, Any] = {"cves": [cve]}
    if found_on is not None:
        evidence["found_on_case"] = str(found_on)
    return cast(
        "CtemSignal",
        SimpleNamespace(
            id=uuid.uuid4(),
            organization_id=ORG,
            trigger_path="new_vulnerability",
            lens="inside",
            subject_kind="asset",
            subject_ref=device,
            subject_label=device,
            evidence=evidence,
            state="watchlist",
            case_id=None,
            updated_at=None,
            decision={"outcome": "watchlist", "state": "watchlist", "reason_code": code, "scope": {}},
        ),
    )


class _Session:
    """Answers the open cases for the case lookup and the member signals for the score read."""

    def __init__(self, cases: list[CtemCase], members: list[Any] | None = None) -> None:
        self.cases = cases
        self.members = members or []
        self.added: list[object] = []

    def add(self, row: object) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    def begin_nested(self) -> Any:
        import contextlib

        return contextlib.nullcontext()

    async def execute(self, statement: object, *_a: object, **_k: object) -> SimpleNamespace:
        rows = self.members if "ctem_signal" in str(statement) else list(self.cases)
        return SimpleNamespace(scalars=lambda: iter(list(rows)))


def _db(session: _Session) -> AsyncSession:
    return cast("AsyncSession", session)


@pytest.fixture(autouse=True)
def _opening_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def is_on(_db: object, _vertical: str) -> bool:
        return True

    async def no_flag(*_a: object, **_k: object) -> list[Any]:
        return []

    monkeypatch.setattr(opening_pause, "is_on", is_on)
    monkeypatch.setattr(case_join, "flag_decisions_on_join", no_flag)


@pytest.mark.asyncio
async def test_a_side_finding_held_score_missing_joins_its_cve_case() -> None:
    case = _case()
    first = SimpleNamespace(
        case_id=case.id, subject_kind="asset", subject_ref="laptop-1", evidence={"epss": 0.42}, decision={}
    )
    session = _Session([case], [first])
    side = _held("laptop-2", "score_missing", found_on=case.id)
    joined = await case_join.join_held_signal(_db(session), side)
    assert joined is case
    assert side.case_id == case.id
    decision = side.decision or {}
    assert decision["reason_code"] == admission.JOINED_OPEN_CASE_CODE
    assert decision["reason_params"]["held_on"] == "score_missing"
    # The case keeps its CVE key; two signals now name two assets.
    assert case.keys == [f"patch:vulnerability/{CVE.lower()}"]
    from app.services.ctem.assets.signal_assets import asset_names

    assert {n for s in (first, side) for n in asset_names(s)} == {"laptop-1", "laptop-2"}


@pytest.mark.asyncio
async def test_an_inventory_signal_held_below_policy_joins_the_same_case() -> None:
    case = _case()
    session = _Session([case])
    third = _held("server-3", "score_below_policy")
    assert await case_join.join_held_signal(_db(session), third) is case
    assert (third.decision or {})["reason_code"] == admission.JOINED_OPEN_CASE_CODE


@pytest.mark.asyncio
async def test_the_case_it_was_found_on_wins_over_another_case_of_the_cve() -> None:
    other, mine = _case(), _case()
    session = _Session([other, mine])
    side = _held("laptop-2", "score_missing", found_on=mine.id)
    assert await case_join.covering_case(_db(session), side) is mine


@pytest.mark.asyncio
async def test_a_case_of_another_cve_or_an_upgrade_case_does_not_cover_it() -> None:
    session = _Session(
        [_case(keys=["patch:vulnerability/cve-2026-99999"]), _case(kind="upgrade", keys=[f"upgrade:-/x@{CVE}"])]
    )
    assert await case_join.covering_case(_db(session), _held("laptop-2", "score_missing")) is None


@pytest.mark.asyncio
async def test_a_hold_that_is_not_an_admission_code_stays_on_the_watchlist() -> None:
    session = _Session([_case()])
    side = _held("laptop-2", "version_unverified")
    assert await case_join.join_held_signal(_db(session), side) is None
    assert side.case_id is None


@pytest.mark.asyncio
async def test_the_joined_signal_reads_the_scores_the_case_holds() -> None:
    case = _case()
    first = SimpleNamespace(case_id=case.id, evidence={"epss": 0.42, "cvss": 8.1}, decision={})
    session = _Session([case], [first])
    side = _held("laptop-2", "score_missing", found_on=case.id)
    await case_join.join_held_signal(_db(session), side)
    facts = signal_own_facts(side.evidence, side.decision)
    assert facts["epss"] == pytest.approx(0.42)
    assert facts["cvss"] == pytest.approx(8.1)
    # The signal's own score still wins over the case's.
    assert signal_own_facts({"epss": 0.9}, side.decision)["epss"] == pytest.approx(0.9)


def test_named_targets_read_the_payload_and_the_options() -> None:
    payload = {"targets": ["srv-a"], "asset_ids": [{"name": "srv-b"}]}
    ask = {"options": [{"key": "A", "target_assets": ["laptop-1", "srv-a"]}, {"key": "B"}]}
    assert targets.named_targets(payload, ask) == ["srv-a", "srv-b", "laptop-1"]


def test_outside_targets_fold_names_and_accept_ids() -> None:
    held = [{"name": "laptop-1", "asset_id": "1F0E", "source_ids": []}]
    out = targets.outside_targets(["Laptop-1 ", "srv-a", "1f0e"], held)
    assert out == ["srv-a"]


def test_a_target_named_as_the_inventory_names_it_is_in_the_case_when_two_devices_share_the_name() -> None:
    """#6688: the case tells the two apart with the start of their asset id, the target gives the name alone."""
    held = [{"name": f"macbook-pro ({i[:8]})", "asset_id": i} for i in ("aaaa1111-1", "bbbb2222-2")]
    assert targets.outside_targets(["Macbook-Pro", "macbook-pro (aaaa1111)", "macbook"], held) == ["macbook"]


@pytest.mark.asyncio
async def test_a_validation_gate_naming_a_non_case_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = uuid.uuid4()

    async def held(_db: object, _case_id: uuid.UUID, _reader: object = None) -> list[dict[str, object]]:
        return [{"name": "laptop-1", "asset_id": "a1"}, {"name": "laptop-2", "asset_id": "a2"}]

    monkeypatch.setattr(validation_target_checks, "case_assets", held)
    key = f"ctem:validation:{case_id}"
    with pytest.raises(ValueError, match="not assets of its case: srv-a") as refused:
        await validation_target_checks.refuse_targets_outside_case(
            cast("AsyncSession", None), key, {"targets": ["srv-a", "laptop-1"]}, {}
        )
    assert "Bring each asset into the case first" in str(refused.value)
    # Case assets only: accepted, on both keys of the gate.
    await validation_target_checks.refuse_targets_outside_case(
        cast("AsyncSession", None), key, {"targets": ["laptop-1"]}, {}
    )
    await validation_target_checks.refuse_targets_outside_case(
        cast("AsyncSession", None), f"ctem:f2:validate:{case_id}", {}, {"options": [{"asset_ids": ["LAPTOP-2"]}]}
    )


@pytest.mark.asyncio
async def test_no_target_another_gate_or_an_unreadable_case_is_never_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    case_id = uuid.uuid4()

    async def unreadable(_db: object, _case_id: uuid.UUID, _reader: object = None) -> None:
        return None

    monkeypatch.setattr(validation_target_checks, "case_assets", unreadable)
    db = cast("AsyncSession", None)
    await validation_target_checks.refuse_targets_outside_case(
        db, f"ctem:validation:{case_id}", {"targets": ["srv-a"]}, {}
    )
    await validation_target_checks.refuse_targets_outside_case(db, f"ctem:validation:{case_id}", {}, {})
    await validation_target_checks.refuse_targets_outside_case(db, f"ctem:review:{case_id}", {"targets": ["srv-a"]}, {})
