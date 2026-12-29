# SPDX-License-Identifier: Apache-2.0

"""#3044: ``version_not_verified`` signals never left ``to_validate``.

Three causes, each tested here:

- an exact-version reference (an old affected-version CPE such as ``google chrome 6.0.425.0``)
  that no installed version matched was never compared with the CVE's known fix;
- the lookup retry pass took every OpenCTI read of its batch before deciding any row, so a
  slow OpenCTI spent the whole deadline and every row came back ``deferred``, forever;
- the held backlog was selected by no pass once the rule changed: a decision records its
  ``version_rule`` and the retry pass decides an older one again.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import primary_assets as pa
from app.services.ctem.scheduling import background_passes as passes
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store
from app.services.organization import profile as oc

TODAY = date(2026, 11, 29)
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
WORKSTATIONS = "Employee workstations"
CHROME_REF = "google chrome 6.0.425.0"
CHROME_FIX = "157.0.8103.50"


@pytest.fixture(autouse=True)
def _no_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pa, "_platform_of_ref", lambda _ref: None)


def _device(name: str, *versions: str) -> pa.Reacher:
    label = "Google Chrome"
    reacher = pa.Reacher(
        name=name,
        keys={name.lower()},
        products={label.lower(): label, "windows": "Windows"},
        os_family="Windows",
        versioned={label},
        versions={label: set(versions)},
    )
    reacher.links.append((pa.Link(pa.primary_asset_key(WORKSTATIONS), "rule", ("used_by",)), "asset", name))
    return reacher


def _index(*reachers: pa.Reacher) -> pa.PrimaryAssetIndex:
    return pa.PrimaryAssetIndex(loaded=True, reachers=list(reachers))


def _profile() -> oc.OrganizationProfile:
    return oc.parse_profile(
        {
            "primary_assets": [{"name": WORKSTATIONS, "criticality": "critical"}],
            "prioritization_policy": {"min_primary_asset_criticality": "medium"},
        }
    )


def _chrome_cve(*, fixed_version: str | None = CHROME_FIX) -> gate.SignalFacts:
    evidence: dict[str, object] = {"software": [CHROME_REF], "cve": "CVE-2026-134401", "cvss": 8.8}
    if fixed_version:
        evidence["fixed_version"] = fixed_version
    return gate.SignalFacts(
        trigger_path="new_vulnerability",
        lens="world",
        subject_kind="vulnerability",
        subject_ref="CVE-2026-134401",
        source_provider="opencti",
        evidence=evidence,
    )


# ── the version check: an exact-version reference falls back to the fix ────


def test_an_installed_version_below_the_fix_is_verified_on_an_exact_version_reference() -> None:
    assert pa.version_in_reference("Google Chrome", {"156.0.8078.79"}, CHROME_REF, fixed_version=CHROME_FIX)
    hits = _index(_device("WS-01", "156.0.8078.79")).reach([CHROME_REF], fixed_version=CHROME_FIX)
    assert [h["version_verified"] for h in hits] == [True]


def test_an_installed_version_at_or_above_the_fix_is_not_affected() -> None:
    for installed in ("158.0.8200.10", CHROME_FIX):
        assert not pa.version_in_reference("Google Chrome", {installed}, CHROME_REF, fixed_version=CHROME_FIX)
    hits = _index(_device("WS-02", "158.0.8200.10")).reach([CHROME_REF], fixed_version=CHROME_FIX)
    assert [h["version_verified"] for h in hits] == [False]


def test_an_exact_version_reference_with_no_fix_stays_unverified() -> None:
    assert not pa.version_in_reference("Google Chrome", {"156.0.8078.79"}, CHROME_REF)
    assert not pa.version_in_reference("Google Chrome", {"156.0.8078.79"}, CHROME_REF, fixed_version=[])


def test_the_exact_version_itself_still_matches_without_a_fix() -> None:
    assert pa.version_in_reference("Google Chrome", {"6.0.425.0"}, CHROME_REF)


def test_a_range_reference_never_falls_back_to_the_fix() -> None:
    # A range is a statement about the running versions: above it, the fix is not read.
    assert not pa.version_in_reference("Google Chrome", {"156.0"}, "Google Chrome < 100.0", fixed_version=CHROME_FIX)


def test_a_cpe_exact_version_falls_back_to_the_fix() -> None:
    cpe = "cpe:2.3:a:google:chrome:6.0.425.0:*:*:*:*:*:*:*"
    assert pa.version_in_reference("Google Chrome", {"156.0.8078.79"}, cpe, fixed_version=CHROME_FIX)
    assert not pa.version_in_reference("Google Chrome", {"158.0"}, cpe, fixed_version=CHROME_FIX)


def test_one_fix_per_branch_compares_each_installed_version_with_its_branch() -> None:
    fixes = ["156.0.8078.90", "157.0.8103.50"]
    assert pa.version_in_reference("Google Chrome", {"156.0.8078.79"}, CHROME_REF, fixed_version=fixes)
    assert not pa.version_in_reference("Google Chrome", {"156.0.8078.95"}, CHROME_REF, fixed_version=fixes)


def test_the_gate_takes_a_chrome_cve_below_the_fix_to_the_policy_checks() -> None:
    below = gate.decide(
        _profile(), _chrome_cve(), primary_assets=_index(_device("WS-01", "156.0.8078.79")), today=TODAY
    )
    assert below.record["reason_code"] != "version_not_verified"
    assert below.record["reconcile"]["primary_assets"][0]["version_verified"] is True


def test_the_gate_closes_a_chrome_cve_above_the_fix_not_affected_with_its_rule() -> None:
    # #5238: a running version at or above the fix is proven not affected, never held as unverified.
    # #6750: on a later major, the affected range its source states is the proof.
    facts = replace(_chrome_cve(), cve_ranges=((f"Chrome {CHROME_FIX}", f"<{CHROME_FIX}"),))
    above = gate.decide(_profile(), facts, primary_assets=_index(_device("WS-02", "158.0.8200.10")), today=TODAY)
    assert above.outcome == "discarded"
    assert above.record["reason_code"] == gate.VERSION_NOT_AFFECTED_CODE
    assert above.record["version_rule"] == gate.VERSION_RULE


# ── the retry pass: the backlog is selected, a slow read never starves it ──


def _sql(statement: Any) -> str:
    from sqlalchemy.dialects import postgresql

    compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[no-untyped-call]
    return f"{compiled} {sorted(map(str, compiled.params.values()))}"


async def test_the_retry_pass_selects_version_not_verified_of_an_older_rule() -> None:
    statements: list[str] = []

    class _Result:
        def scalars(self) -> Any:
            return iter([])

    class _Db:
        info: dict[str, Any] = {}

        async def execute(self, statement: Any) -> _Result:
            statements.append(_sql(statement))
            return _Result()

    db: Any = _Db()
    assert await store.recheck_lookup_failed(db, now=NOW, batch=50) == {}
    discards, sql = statements
    assert "version_not_affected" in discards and str(gate.VERSION_RULE) in discards
    assert "version_not_verified" in sql and "version_rule" in sql and "fixed_version_source" in sql
    assert str(gate.HELD_VERSION_RULE) in sql
    assert "incomplete" in sql and "LIMIT" in sql


def _row(n: int) -> Any:
    return SimpleNamespace(
        id=f"row-{n}", organization_id=uuid.UUID(int=1), state="to_validate", decision={}, recorded_by=None
    )


async def test_a_slow_read_still_leaves_the_prepared_rows_decided(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    prepared: list[str] = []
    decided: list[str] = []

    async def _profile_of(_db: Any, _org: Any) -> None:
        return None

    async def _reader(_db: Any) -> None:
        return None

    async def _scenarios(_db: Any, *, user_id: Any, **_kw: Any) -> gate.ScenarioIndex:
        return gate.ScenarioIndex()

    async def _remote(_db: Any, row: Any, *_a: Any, **_kw: Any) -> None:
        # One OpenCTI read times out per row: 15 s each.
        prepared.append(row.id)
        clock.now += 15.0

    async def _evaluate(_db: Any, row: Any, **_kw: Any) -> None:
        decided.append(row.id)
        row.state = "watchlist"

    monkeypatch.setattr(store, "_profile", _profile_of)
    monkeypatch.setattr(store, "_primary_assets", _profile_of)
    monkeypatch.setattr(store, "default_scenario_reader", _reader)
    monkeypatch.setattr(store, "read_scenarios", _scenarios)
    monkeypatch.setattr(store, "scenario_reader", lambda _row, _fallback: None)
    monkeypatch.setattr(store, "facts_of", lambda _row: _chrome_cve())
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    monkeypatch.setattr(store, "evaluate", _evaluate)

    rows = [_row(n) for n in range(27)]
    db: Any = SimpleNamespace(info={}, in_nested_transaction=lambda: False)
    counts = await store._decide_again(db, rows, now=NOW, deadline=20.0)
    # Before #3044 the 27 reads ran first and every row was deferred; now the read stops at the
    # deadline less the decide reserve and the rows read are decided.
    assert decided and decided == prepared[: len(decided)]
    assert counts["watchlist"] == len(decided)
    assert counts["deferred"] == len(rows) - len(decided)


async def test_prepare_cve_reads_always_reads_the_first_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    seen: list[str] = []

    async def _remote(_db: Any, row: Any, *_a: Any, **_kw: Any) -> None:
        seen.append(row.id)

    monkeypatch.setattr(store, "facts_of", lambda _row: _chrome_cve())
    monkeypatch.setattr(store, "_with_remote_software", _remote)
    rows = [_row(n) for n in range(3)]
    db: Any = SimpleNamespace(info={}, in_nested_transaction=lambda: False)
    org = rows[0].organization_id
    done = await store.prepare_cve_reads(db, rows, profiles={org: None}, links={org: None}, deadline=1.0)
    assert done == 1 and seen == ["row-0"]
    assert await store.prepare_cve_reads(db, rows, profiles={org: None}, links={org: None}) == 3


def test_the_lookup_retry_runs_on_a_pass_of_its_own() -> None:
    names = [name for name, _ in passes.PASSES]
    assert names.index("lookup retry") == names.index("new-signal recheck") + 1
    import inspect

    assert "recheck_lookup_failed" not in inspect.getsource(passes._new_signal_recheck)
    assert "recheck_lookup_failed" in inspect.getsource(passes._lookup_retry)
