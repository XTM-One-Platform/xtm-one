"""A patch case on an operating system reads the assets' OS build, and a finding open at its source is exposure (#6302)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import ctem_case_unaffected_close as close
from app.services import ctem_case_versions as versions
from app.services.ctem.assets import inventory_rows, product_keys
from app.services.ctem.risks import close_reasons

NOW = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
FIXES = {
    "Windows 11 Version 24H2": "10.0.26100.10248",
    "Windows 11 Version 25H2": "10.0.26200.10248",
    "Windows 10 Version 22H2": "10.0.19045.6456",
}


@pytest.mark.parametrize(
    "label",
    [
        "windows_11",
        "Windows 11 Version 25H2",
        "Windows 10 Version 22H2",
        "windows_server_2022",
        "Windows Server 2025 (Server Core installation)",
        "Windows 10 for x64-based Systems",
        "Microsoft Windows",
    ],
)
def test_os_labels_fold_to_their_family(label: str) -> None:
    assert product_keys.os_family_of(label) == "Windows"


def test_other_families_and_products_keep_their_answer() -> None:
    assert product_keys.os_family_of("apple_macos") == "macOS"
    assert product_keys.os_family_of("iphone_os") == "iOS"
    assert product_keys.os_family_of("Google Chrome") is None
    assert product_keys.os_family_of("Windows Defender") is None
    assert product_keys.os_family_of("Microsoft Windows Server Update Services") is None
    assert product_keys.os_family_of("Windows Terminal") is None
    assert product_keys.os_family_of("Cisco IOS") is None


def _asset(name: str, build: str) -> dict[str, Any]:
    return {"asset_id": f"id-{name}", "name": name, "display": name.upper(), "os_version": build, "source": "intune"}


def test_each_os_asset_is_placed_on_its_own_release_fix() -> None:
    assets = [
        _asset("lapt-fili-7618", "10.0.26200.9911"),
        _asset("lapt-24h2", "10.0.26100.10248"),
        _asset("lapt-w10", "10.0.19045.5000"),
        _asset("lapt-23h2", "10.0.22631.4000"),
    ]
    placed, unplaced = versions.os_assets_by_product(assets, [(p, [f]) for p, f in FIXES.items()])
    assert [a["name"] for a in placed["Windows 11 Version 25H2"]] == ["lapt-fili-7618"]
    assert [a["name"] for a in placed["Windows 11 Version 24H2"]] == ["lapt-24h2"]
    assert [a["name"] for a in placed["Windows 10 Version 22H2"]] == ["lapt-w10"]
    assert [a["name"] for a in unplaced] == ["lapt-23h2"]


def test_a_single_product_without_builds_takes_every_asset() -> None:
    assets = [{"asset_id": "m1", "name": "mac-1", "os_version": "15.7.1"}]
    placed, unplaced = versions.os_assets_by_product(assets, [("Apple macOS", ["15.7.3"])])
    assert placed["Apple macOS"] == assets and unplaced == []


def _states(build: str) -> dict[str, Any]:
    product, fixed = "Windows 11 Version 25H2", FIXES["Windows 11 Version 25H2"]
    rows = versions.os_rows([_asset("lapt-fili-7618", build)], product_label=product)
    return inventory_rows.patch_product_states(product, fixed, rows)


def test_a_windows_laptop_below_the_fix_is_read_below_it() -> None:
    seen = _states("10.0.26200.9911")["lapt-fili-7618"]["seen"]
    assert seen["status"] == "below_fixed"
    assert seen["versions"] == ["10.0.26200.9911"]


def test_a_windows_laptop_on_the_fix_is_read_fixed() -> None:
    assert _states("10.0.26200.10248")["lapt-fili-7618"]["seen"]["status"] == "fixed"


def test_a_laptop_on_no_release_line_is_not_comparable_never_product_not_seen() -> None:
    entries = versions.os_unplaced_entries([{**_asset("lapt-23h2", "10.0.22631.4000"), "family": "Windows"}])
    entry = entries["lapt-23h2"]
    assert entry["status"] == "not_comparable"
    assert entry["versions"] == ["Windows 10.0.22631.4000"]
    answer = versions.join_patch_assets(
        {"assets": [{"name": "lapt-23h2", "in_inventory": True}], "asset_count": 1}, entries
    )
    row = answer["assets"][0]
    assert row["product_read"] is True
    marked = versions.set_apart_unaffected(answer)
    assert marked["assets"][0]["affected"] is True and marked["not_affected_count"] == 0


def test_the_line_filter_reads_only_a_products_own_release() -> None:
    products = sorted(FIXES.items())
    assert versions.os_line_filter(products, "Windows 11 Version 25H2") == ("10.0.26200.10248",)
    assert versions.os_line_filter([("Google Chrome", "149.0.1")], "Google Chrome") is None
    assets = [_asset("a", "10.0.26200.9911"), _asset("b", "10.0.26100.1")]
    assert [a["name"] for a in versions.on_os_lines(assets, ("10.0.26200.10248",))] == ["a"]


# The shape of case 4bab235d: three Defender findings open, three fixed; the inventory read "product not seen".
OPEN = ("lapt-fili-0028", "lapt-fili-0045", "lapt-fili-0069")
FIXED = ("lapt-fili0101", "lapt-fili-0062", "lapt-fili-7618")


def test_an_open_finding_at_the_source_is_exposed_whatever_the_inventory_reads() -> None:
    row = {"name": "lapt-fili-0028", "asset_id": "a1", "in_inventory": True, "apart_reason": "product_not_seen"}
    verdict = close.member_verdict({**row, "open_at_source": "defender"}, now=NOW, stale_days=30)
    assert verdict.verdict == close.EXPOSED and "finding open at defender" in verdict.line
    fixed = close.member_verdict({**row, "status": "fixed", "apart_reason": None}, now=NOW, stale_days=30)
    assert fixed.verdict == close_reasons.NOT_AFFECTED


def _signal(name: str) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        source_provider="Defender",
        source_external_id=f"{name}:CVE-2026-145705",
        observed_at=NOW - timedelta(hours=1),
        last_seen_at=NOW - timedelta(hours=1),
        evidence={},
        subject_kind="host",
        subject_ref=name,
        subject_label=name,
    )


async def test_the_close_pass_keeps_open_a_case_with_three_findings_open_at_defender(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import ctem_case_assets as case_assets
    from app.services.ctem.assets import signal_assets

    names = [*OPEN, *FIXED]
    signals = [_signal(n) for n in names]

    async def assets_for_case(_db: Any, _case: Any, _issues: Any) -> dict[str, Any]:
        rows = [{"name": n, "asset_id": f"id-{n}", "in_inventory": True, "product_read": False} for n in names]
        return {"version_source": "inventory", "assets": rows, "asset_count": len(rows), "exposed_count": len(rows)}

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return None

    async def last_seen(_db: Any, ids: list[str]) -> dict[str, tuple[str, datetime]]:
        return {i: ("intune", NOW - timedelta(hours=3)) for i in ids}

    async def live(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    async def software_known(_db: Any, _case: Any, asset_ids: Any) -> set[str]:
        return set(asset_ids)

    class _Rows:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def scalars(self) -> _Rows:
            return self

        def all(self) -> list[Any]:
            return self._rows

    def _open(name: str) -> SimpleNamespace:
        key = f"{name}:CVE-2026-145705"
        about = {"software_vendor": "microsoft", "software_product": "windows"}
        return SimpleNamespace(
            source_provider="Defender", external_id=key, asset_key=name, finding_key=key, state="open", **about
        )

    async def execute(query: Any) -> _Rows:
        # The findings behind the signals, then the replaced EDR records among them (#6688): none.
        return _Rows([_open(n) for n in OPEN] if "FROM exposure_findings" in str(query) else [])

    @asynccontextmanager
    async def nested() -> Any:
        yield

    async def no_other_name(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(case_assets, "matches_of_names", no_other_name)
    monkeypatch.setattr(signal_assets, "case_signal_asset_names", lambda s: [str(s.subject_ref).lower()])
    monkeypatch.setattr(versions, "assets_for_case", assets_for_case)
    monkeypatch.setattr(case_assets, "resolve_named_rows", nothing)
    monkeypatch.setattr(case_assets, "mark_inventory_rows", lambda rows: rows)
    monkeypatch.setattr(close, "_last_seen", last_seen)
    monkeypatch.setattr(close, "_live_assets", live)
    monkeypatch.setattr(versions, "assets_with_known_software", software_known)
    db: Any = SimpleNamespace(execute=execute, begin_nested=nested)
    case = SimpleNamespace(id=uuid.uuid4(), organization_id=uuid.uuid4())
    verdicts = await close.decide_case(db, case, signals, now=NOW, stale_days=30)
    by_name = {v.name: v.verdict for v in verdicts}
    assert [by_name[n] for n in OPEN] == [close.EXPOSED] * 3
    assert [by_name[n] for n in FIXED] == [close_reasons.NOT_AFFECTED] * 3
    assert not close.settles(verdicts)
