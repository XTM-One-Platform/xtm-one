# SPDX-License-Identifier: Apache-2.0

"""#6760: the CTEM resync reads what each source declares and names none.

An invented source, declared like a provider package does, gets its line in the purge
dialog, its window, its place in the job, its preflight and its read, with no change in
``ctem_signal_resync``. The routes the shipped sources declare are pinned beside it.
"""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Any

import pytest

from app.integrations import signal_resync as registry
from app.integrations.providers.openaev import signal_resync as openaev_resync
from app.integrations.signal_resync import SignalResync
from app.services.ctem.scheduling import signal_purge as purge
from app.services.ctem.scheduling import signal_resync as resync

MODULE = "tests.invented_scanner_signal_resync"


@pytest.fixture
def invented(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The source ``zeta_scan``, read by an invented module, and ``eta_scan``, that nothing lists."""
    resync.all_windows()  # every provider package is imported, so the registry holds the shipped sources
    monkeypatch.setattr(registry, "_ROUTES", dict(registry._ROUTES))
    module = ModuleType(MODULE)
    monkeypatch.setitem(sys.modules, MODULE, module)
    registry.register_signal_resync("zeta_scan", SignalResync("Zeta findings", MODULE, default_days=14))
    registry.register_signal_resync(
        "eta_scan", SignalResync("Eta findings", note="Recorded by its sync", unlisted="Run a sync of Eta")
    )
    return module


def test_the_shipped_sources_declare_the_routes_they_had() -> None:
    inside = {row["key"]: row for row in resync.describe_windows() if row["group"] == "inside"}
    assert list(inside) == ["aikido", "github", "gitlab", "openaev_findings", "openaev"]
    read = {"group": "inside", "default": None, "windowed": True, "selectable": True, "note": None}
    assert inside["aikido"] == {"key": "aikido", "label": "Aikido open issues", **read}
    assert inside["github"] == {"key": "github", "label": "GitHub Dependabot alerts", **read}
    assert inside["gitlab"] == {
        "key": "gitlab",
        "group": "inside",
        "label": "GitLab dependency findings",
        "default": None,
        "windowed": False,
        "selectable": False,
        "note": "Recorded by the GitLab asset sync",
    }
    assert resync.unlisted() == {
        "gitlab": "GitLab dependency findings are recorded by the GitLab asset sync: run a sync of the GitLab source",
        "openaev": "Simulation results and score degradations are transitions: run a simulation to raise them again",
    }
    assert resync.route_keys()[8:] == (
        "pir",
        "third_party",
        "aikido",
        "github",
        "openaev_findings",
        "attack_surface",
        "evidence_health",
        "inventory_staleness",
    )


def test_every_declared_module_reads_and_checks() -> None:
    for key in resync.source_keys():
        reader = resync._reader(key)
        assert callable(reader.resync_signals) and callable(reader.check_signals), key


def test_a_new_source_is_in_the_dialog_the_plan_and_the_job(invented: ModuleType) -> None:
    rows = {row["key"]: row for row in resync.describe_windows()}
    assert rows["zeta_scan"]["label"] == "Zeta findings" and rows["zeta_scan"]["group"] == "inside"
    assert rows["zeta_scan"]["default"] == 14 and rows["zeta_scan"]["selectable"] is True
    assert rows["eta_scan"]["selectable"] is False and rows["eta_scan"]["note"] == "Recorded by its sync"

    planned = resync.plan(None, {"zeta_scan": {"window": 6, "unit": "hours"}})
    assert planned["spans"]["zeta_scan"] == 6
    assert resync.validate_windows({"zeta_scan": None})["zeta_scan"] is None
    with pytest.raises(resync.WindowError):
        resync.plan(None, {"eta_scan": {"enabled": False}})

    assert "zeta_scan" in resync.route_keys() and "eta_scan" not in resync.route_keys()
    assert "zeta_scan" not in purge.routes_plan(["zeta_scan"])["skip"]


async def test_a_new_source_is_read_as_the_administrator_and_checked_first(
    invented: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, Any, Any]] = []

    async def _read(sessions: Any, *, actor_id: Any, windows: Any, **_kw: Any) -> dict[str, Any]:
        asked.append(("read", actor_id, windows["zeta_scan"]))
        assert resync.current_route() == "zeta_scan"
        return {**resync.route_counts("zeta_scan", windows), "read": 2, "recorded": 2}

    async def _check(sessions: Any, actor_id: Any) -> list[str]:
        asked.append(("check", actor_id, None))
        return ["ok", "Zeta lab: no credential"]

    invented.resync_signals = _read  # type: ignore[attr-defined]
    invented.check_signals = _check  # type: ignore[attr-defined]

    async def _nothing(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _off(_sessions: Any) -> bool:
        return True

    monkeypatch.setattr(openaev_resync, "_openaev_findings_excluded", _off)
    monkeypatch.setattr(resync, "resync_passes", _nothing)
    monkeypatch.setattr(resync, "by_trigger_path", _nothing)
    others = {key: {"enabled": False} for key in resync.route_keys() if key != "zeta_scan"}
    planned = resync.plan(None, others)

    assert await resync.preflight(None, actor_id="admin", skip=planned["skip"]) == {
        "zeta_scan": "Zeta lab: no credential"
    }
    reported: dict[str, int] = {}

    async def _progress(key: str, recorded: int) -> None:
        reported[key] = recorded

    out = await resync.resync(
        sessions=None,
        actor_id="admin",  # type: ignore[arg-type]
        progress=_progress,
        spans=planned["spans"],
        skip=planned["skip"],
    )
    assert asked == [("check", "admin", None), ("read", "admin", 14 * 24)]
    assert out["routes"]["zeta_scan"]["recorded"] == reported["zeta_scan"] == 2
    assert out["routes"]["aikido"]["skipped"] == resync.NOT_SELECTED
    assert out["routes"]["eta_scan"]["skipped"] == "Run a sync of Eta"


async def test_a_source_that_fails_costs_its_route_only(invented: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("down")

    invented.check_signals = _boom  # type: ignore[attr-defined]
    skip = [key for key in resync.route_keys() if key != "zeta_scan"]
    assert await resync.preflight(None, actor_id="admin", skip=skip) == {"zeta_scan": "not checked: RuntimeError"}
