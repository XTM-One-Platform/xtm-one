# SPDX-License-Identifier: Apache-2.0

"""#7484: what the checks of a case say of the devices they put on it, read once per case and never differently."""

from __future__ import annotations

import random
from typing import Any

import pytest

from app.services.ctem.assets import case_check_evidence as evidence

HOSTS = tuple(f"srv-{n}" for n in range(6))


def _check(n: int, result: str, hosts: tuple[str, ...], shape: str = "assets", **more: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "result": result,
        "conclusive": True,
        "evidence_type": "exposure",
        "scope": "case_assets",
        "at": f"2026-12-{1 + n % 28:02}T10:00:00+00:00",
        "ref": str(n),
        "asset_count": len(hosts) or None,
    }
    if shape == "assets":
        entry["assets"] = [{"asset_id": f"id-{h}", "name": h, "matched": f"{h}.example.net"} for h in hosts]
    elif hosts:
        entry[shape] = list(hosts)
    return {**entry, **more}


def _random_checks(seed: int) -> list[dict[str, Any]]:
    pick = random.Random(seed)  # noqa: S311 - a seeded shuffle of test data
    out = []
    for n in range(pick.randint(1, 9)):
        hosts = tuple(pick.sample(HOSTS, pick.randint(0, 4)))
        shape = pick.choice(("assets", "run_order", "unresolved", evidence.CHECKED_ASSETS))
        more = pick.choice(({}, {}, {"conclusive": False}, {"scope": "asset_group"}, {"asset_count": 9}))
        out.append(
            _check(
                pick.randint(0, 27) if n % 3 else n, pick.choice(("failed", "failed", "passed")), hosts, shape, **more
            )
        )
    return out


@pytest.mark.parametrize("seed", range(200))
def test_a_device_reads_what_every_check_of_the_case_says(seed: int) -> None:
    """The index of the checks is a shortcut: the answer is the one a read of all of them gives."""
    checks = _random_checks(seed)
    proven = evidence.proven_devices(checks, "close_exposure")
    names = {"srv-0": ""}
    case_names = {*names, *(n for d in proven for n in d.names)}
    expected = []
    for device in proven:
        if device.is_one_of(names):
            continue
        row = {"name": device.name, "asset_id": device.asset_id, "aliases": sorted(device.names)}
        said = evidence.check_of(checks, row, kind="close_exposure", total=len(proven), case_names=case_names)
        expected.append((device, said is None or said["result"] not in evidence.CLEARED))
    assert evidence.added_devices(checks, "close_exposure", names) == expected


def test_a_device_reads_only_the_checks_that_may_speak_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cases list asks this of thousands of cases: 50 checks of 5 servers each are not read 250 times over."""
    checks = [_check(n, "failed", tuple(f"srv-{n}-{i}" for i in range(5))) for n in range(50)]
    read = 0
    covers = evidence.covers

    def _counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal read
        read += 1
        return covers(*args, **kwargs)

    monkeypatch.setattr(evidence, "covers", _counted)
    assert len(evidence.added_devices(checks, "close_exposure", {})) == 250
    assert read <= 50 + 250


@pytest.mark.parametrize("kind", ["patch", "upgrade", "", None])
def test_a_case_a_version_closes_has_no_device_from_its_checks(kind: str | None) -> None:
    assert evidence.added_devices([_check(1, "failed", HOSTS)], kind, {}) == []
