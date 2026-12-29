# SPDX-License-Identifier: Apache-2.0

"""#6325: a CVE patch case's running versions read the case's own assets, never the organization's.

A KEV CVE case on one device running Edge WebView2 Runtime 149.0.4022.80 held, after repair #4331,
every product of the advisory (Windows releases, Outlook.com, Microsoft Edge (Chromium-based)
154.0.4258.62). The read compared each map product over the whole inventory: 71 Windows 11 26H2
devices on their fix, "0 below", while the case's only device was below the Edge fix. The close
guard and the set-apart note used the same answer.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import close_hold

EDGE_ADVISORY = "Microsoft Edge (Chromium-based)"
EDGE_FIX = "154.0.4258.62"
WIN_26H2 = "Windows 11 Version 26H2"
DEVICE = "device-d"
FLEET = [f"mdm-{i}" for i in range(71)]


def _case(**kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organization_id": uuid.uuid4(),
        "remediation_kind": "patch",
        "product_label": "edge_webview2_runtime",
        "fixed_version": None,
        "fixed_versions": {
            WIN_26H2: "10.0.26300.9000",
            "Windows Server 2025": "10.0.26100.5000",
            "Outlook.com": "1.0",
            EDGE_ADVISORY: EDGE_FIX,
        },
        "remediation_decision": None,
    }
    return SimpleNamespace(**{**base, **kw})


def _answer(devices: dict[str, tuple[str, str]], fixed: str, members: frozenset[str] | None) -> dict[str, Any]:
    """A ``with_devices`` answer of one product as the scoped read gives it: ``{asset: (version, status)}``."""
    inside = {a: d for a, d in devices.items() if members is None or a in members}
    outside = sorted(a for a in devices if members is not None and a not in members)
    answer: dict[str, Any] = {
        "versions": [
            {"version": v, "platform": None, "asset_count": 1, "asset_ids": [a], "sources": ["edr"]}
            for a, (v, _s) in inside.items()
        ],
        "fixed_version": fixed,
        "devices": {a: {"versions": [v], "status": s, "sources": ["edr"]} for a, (v, s) in inside.items()},
    }
    if outside:
        answer["devices_elsewhere"] = outside
    return answer


#: The name a signal gives the product, as the case reads it.
FOLLOWER = "edge webview2 runtime"
#: What the inventory holds, per read label: the 26H2 fleet on its fix, device D running WebView2 below Edge's fix.
INVENTORY: dict[str, dict[str, tuple[str, str]]] = {
    WIN_26H2: {a: ("10.0.26300.10251", "fixed") for a in FLEET},
    FOLLOWER: {DEVICE: ("149.0.4022.80", "below_fixed")},
}


@pytest.fixture
def scoped_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    calls: list[tuple[str, Any]] = []

    async def _read(_db: Any, _org: Any, **kw: Any) -> dict[str, Any] | None:
        calls.append((kw["product_label"], kw.get("member_ids")))
        found = INVENTORY.get(kw["product_label"], {})
        return _answer(found, kw["fixed_version"] or "", kw.get("member_ids"))

    async def _members(_db: Any, _case: Any) -> tuple[list[str], list[str], frozenset[str] | None]:
        return [DEVICE], ["edge_webview2_runtime"], frozenset({DEVICE})

    monkeypatch.setattr(versions, "read_running_versions", _read)
    monkeypatch.setattr(versions, "patch_case_members", _members)
    return calls


def test_the_read_plan_adds_the_plain_name_and_a_named_product_that_carries_it() -> None:
    plan = versions.patch_read_plan(
        [(EDGE_ADVISORY, EDGE_FIX), (WIN_26H2, "10.0.26300.9000")], ["edge_webview2_runtime"]
    )
    labels = [label for label, _fix in plan]
    assert labels == [EDGE_ADVISORY, "Microsoft Edge", WIN_26H2, FOLLOWER]
    assert all(fix == EDGE_FIX for label, fix in plan if label != WIN_26H2)
    # #6750: the rule is the name, whoever publishes it, and only one fix may be meant.
    assert versions.patch_read_plan([("Acme Portal", "2.4")], ["acme_portal_agent", "Other Agent"]) == [
        ("Acme Portal", "2.4"),
        ("acme portal agent", "2.4"),
    ]
    assert len(versions.patch_read_plan([("Portal", "2.4"), ("Portal Agent", "9.1")], ["portal agent plugin"])) == 2
    # A case that never names the follower never reads it.
    unnamed = versions.patch_read_plan([(EDGE_ADVISORY, EDGE_FIX)], ["Microsoft Edge"])
    assert [label for label, _f in unnamed] == [EDGE_ADVISORY, "Microsoft Edge"]
    # Any other product reads under its own name alone.
    assert versions.patch_read_plan([("Google Chrome", "1.0")]) == [("Google Chrome", "1.0")]


@pytest.mark.asyncio
async def test_acceptance_the_case_reads_its_one_device_below_the_edge_fix(scoped_reads: list[tuple[str, Any]]) -> None:
    answer = await versions.for_case(SimpleNamespace(), _case(), with_devices=True)  # type: ignore[arg-type]
    assert answer is not None
    assert answer["asset_count"] == 1
    assert answer["assets_below_fixed"] == 1
    assert answer["assets_on_fixed"] == 0
    assert answer["fixed_versions"] == {FOLLOWER: EDGE_FIX}
    assert answer["devices"][DEVICE]["versions"] == [f"{FOLLOWER} 149.0.4022.80"]
    assert answer["inventory_scope"] == "case"
    # The 26H2 fleet is outside the case: named apart, never in the totals.
    assert answer["same_product_elsewhere"]["asset_count"] == len(FLEET)
    assert DEVICE not in answer["same_product_elsewhere"]["asset_ids"]
    # Every read is held to the case's members.
    assert {m for _label, m in scoped_reads} == {frozenset({DEVICE})}
    assert not versions.all_on_fixed(answer)


@pytest.mark.asyncio
async def test_acceptance_the_close_guard_holds_below_the_fix(
    scoped_reads: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    case = _case()

    class _Db:
        def begin_nested(self) -> Any:
            class _Nested:
                async def __aenter__(self) -> None:
                    return None

                async def __aexit__(self, *_a: object) -> bool:
                    return False

            return _Nested()

    async def no_gates(_db: Any, _case_id: str) -> set[str]:
        return set()

    from app.services.ctem.cases import open_gates

    monkeypatch.setattr(open_gates, "open_gate_item_keys", no_gates)
    held = await close_hold.source_close_hold(_Db(), case)  # type: ignore[arg-type]
    assert held == close_hold.CLOSE_HELD_BELOW_FIXED.format(count=1)


@pytest.mark.asyncio
async def test_a_member_whose_product_is_not_read_is_not_comparable_never_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _read(_db: Any, _org: Any, **kw: Any) -> dict[str, Any]:
        return _answer(INVENTORY.get(kw["product_label"], {}), kw["fixed_version"] or "", kw.get("member_ids"))

    async def _members(_db: Any, _case: Any) -> tuple[list[str], list[str], frozenset[str] | None]:
        return ["laptop-2"], [], frozenset({"laptop-2"})

    monkeypatch.setattr(versions, "read_running_versions", _read)
    monkeypatch.setattr(versions, "patch_case_members", _members)
    answer = await versions.for_case(SimpleNamespace(), _case(product_label=EDGE_ADVISORY))  # type: ignore[arg-type]
    assert answer is not None
    assert answer["asset_count"] == 1
    assert answer["assets_not_comparable"] == 1
    assert answer["assets_product_not_read"] == {"asset_count": 1, "asset_ids": ["laptop-2"]}
    assert answer["assets_on_fixed"] == 0 and not versions.all_on_fixed(answer)


@pytest.mark.asyncio
async def test_a_multi_product_case_keeps_both_fixes_read_on_its_own_assets(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4331 unchanged: Edge and Chrome both read, each against its own fix, on the case's members only."""
    inventory = {
        "Google Chrome": {"a": ("156.0.1", "below_fixed"), "outside": ("150.0", "below_fixed")},
        "Microsoft Edge": {"b": ("158.0.4370.1", "fixed")},
    }

    async def _read(_db: Any, _org: Any, **kw: Any) -> dict[str, Any]:
        return _answer(inventory.get(kw["product_label"], {}), kw["fixed_version"] or "", kw.get("member_ids"))

    async def _members(_db: Any, _case: Any) -> tuple[list[str], list[str], frozenset[str] | None]:
        return ["a", "b"], ["Microsoft Edge"], frozenset({"a", "b"})

    monkeypatch.setattr(versions, "read_running_versions", _read)
    monkeypatch.setattr(versions, "patch_case_members", _members)
    case = _case(
        product_label="Microsoft Edge, Google Chrome",
        fixed_versions={"Microsoft Edge": "157.0.4341.57", "Google Chrome": "157.0.8103.50"},
    )
    answer = await versions.for_case(SimpleNamespace(), case, with_devices=True)  # type: ignore[arg-type]
    assert answer is not None
    assert answer["fixed_versions"] == {"Google Chrome": "157.0.8103.50", "Microsoft Edge": "157.0.4341.57"}
    assert (answer["asset_count"], answer["assets_below_fixed"], answer["assets_on_fixed"]) == (2, 1, 1)
    assert answer["same_product_elsewhere"] == {"asset_count": 1, "asset_ids": ["outside"]}


@pytest.mark.asyncio
async def test_a_case_device_read_below_the_fix_is_never_set_apart(
    scoped_reads: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.ctem.assets import case_assets as ctem_case_assets
    from app.services.ctem.assets import signal_assets

    async def _resolve(_db: Any, _org: Any, names: list[str]) -> dict[str, dict[str, Any]]:
        return {n: {"asset_id": DEVICE, "name": n} for n in names}

    monkeypatch.setattr(signal_assets, "asset_names", lambda _s: [DEVICE])
    monkeypatch.setattr(ctem_case_assets, "resolve_names", _resolve)
    answer = await versions.patch_versions(SimpleNamespace(), _case(), with_devices=True)  # type: ignore[arg-type]
    assert answer is not None and DEVICE in answer["devices"]
    apart = sorted(n for n in [DEVICE] if n not in answer["devices"])
    assert apart == []


def test_without_members_the_read_keeps_the_product_wide_view() -> None:
    """No member ids (the signals name no asset): the merge is today's, nothing named elsewhere."""
    chrome = _answer({"a": ("158.0.8127.10", "fixed")}, "157.0.8103.50", None)
    merged = versions.merge_product_answers([("Google Chrome", "157.0.8103.50", chrome)])
    assert merged is not None
    assert merged["asset_count"] == 1 and "same_product_elsewhere" not in merged
    assert "inventory_scope" not in merged and "assets_product_not_read" not in merged


def test_a_strict_empty_scope_keeps_no_row_and_the_loose_one_keeps_every_row() -> None:
    rows = [{"vendor": "Google", "product": "Chrome", "version": "1", "asset_ids": ["a"]}]
    assert versions.split_scope(rows, set(), product_label="Google Chrome") == (rows, [])
    assert versions.split_scope(rows, set(), product_label="Google Chrome", strict=True) == ([], ["a"])
    assert versions.split_scope(rows, None, product_label="Google Chrome", strict=True) == (rows, [])


def test_the_follower_is_compared_for_the_unverified_rows() -> None:
    plan = versions.patch_read_plan([(EDGE_ADVISORY, EDGE_FIX)], ["edge_webview2_runtime"])
    unverified = versions.patch_unverified(
        {"devices": {DEVICE: {"status": "below_fixed"}}},
        products=["edge_webview2_runtime"],
        compared=[p for p, _f in plan],
        rows=[{"name": DEVICE, "asset_id": DEVICE}],
    )
    assert unverified["count"] == 0
