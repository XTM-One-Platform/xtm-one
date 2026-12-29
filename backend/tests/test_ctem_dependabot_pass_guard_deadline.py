"""The daily Dependabot pass keeps to its deadline inside a repository (#4502 review).

The #4493 guard reads one manifest per newly closed alert; the pass deadline was read only
between repositories, so a repository with many closed alerts could run past the cycle's grace,
be cancelled and roll back what it had closed. Now the deadline is read before each guard read,
a guard read past it is bounded by ``GUARD_GRACE_SECONDS``, and a cut repository commits what
it closed and names itself in ``stopped_at``.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from app.integrations.providers.github import dependabot_close_guard as close_guard
from app.integrations.providers.github import dependabot_gone as gone
from app.services.ctem.cases import case_publish
from tests.test_ctem_case_loop import ORG

REPO = "FiligranHQ/example"
LISTING = "state=open&per_page=100"


def _alert(number: int) -> dict[str, Any]:
    return {
        "number": number,
        "state": "fixed",
        "fixed_at": "2026-12-02T18:51:09Z",
        "dependency": {"package": {"name": "glob", "ecosystem": "npm"}, "manifest_path": "package-lock.json"},
        "security_vulnerability": {
            "vulnerable_version_range": "< 9.0.0",
            "first_patched_version": {"identifier": "9.0.0"},
        },
    }


async def _get(path: str) -> tuple[int, Any]:
    if path.endswith(LISTING):
        return 200, []
    number = path.rpartition("/")[2]
    if number.isdigit():
        return 200, _alert(int(number))
    return 500, None


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def closed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    found: list[str] = []

    async def members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {
            REPO: [
                gone.Member(external_id=f"123:{n}", repository=REPO, number=str(n), ghsa_id="GHSA-x", package="glob")
                for n in (7, 8)
            ]
        }

    async def none(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {}

    async def publish(_pending: Any) -> None:
        return None

    monkeypatch.setattr(gone, "open_members", members)
    monkeypatch.setattr(gone, "closed_members", none)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    return found


def _close(found: list[str]) -> Any:
    async def close(_db: Any, *, external_id: str, **_kw: Any) -> int:
        found.append(external_id)
        return 1

    return close


async def _never(*_a: Any, **_kw: Any) -> int:
    raise AssertionError("not expected")


@pytest.mark.asyncio
async def test_a_deadline_run_out_between_two_guard_reads_stops_the_repository_and_commits(closed: Any) -> None:
    guarded: list[int] = []

    async def guard(payload: Any) -> close_guard.Verdict:
        guarded.append(payload["alert"]["number"])
        await asyncio.sleep(0.1)
        return close_guard.Verdict(close_guard.CLOSE, "patched")

    db = _Db()
    counts = await gone.run_pass(
        db,  # type: ignore[arg-type]
        ORG,
        _get,
        deadline=time.monotonic() + 0.05,
        close=_close(closed),
        guard=guard,
        contradict=_never,
    )
    assert guarded == [7]
    assert closed == ["123:7"]
    assert counts["stopped_at"] == REPO and counts["errors"] == 0
    assert db.commits == 1


@pytest.mark.asyncio
async def test_a_guard_read_past_the_deadline_and_its_grace_is_given_up(
    closed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gone, "GUARD_GRACE_SECONDS", 0.05)

    async def guard(_payload: Any) -> close_guard.Verdict:
        await asyncio.sleep(5)
        return close_guard.Verdict(close_guard.CLOSE, "patched")

    db = _Db()
    started = time.monotonic()
    counts = await gone.run_pass(
        db,  # type: ignore[arg-type]
        ORG,
        _get,
        deadline=time.monotonic() + 0.05,
        close=_close(closed),
        guard=guard,
        contradict=_never,
    )
    assert time.monotonic() - started < 2
    assert closed == []
    assert counts["stopped_at"] == REPO and counts["errors"] == 1
    assert db.commits == 1


@pytest.mark.asyncio
async def test_the_next_run_from_stopped_at_reads_the_cut_repository_again(
    closed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def still_open(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {
            REPO: [
                gone.Member(external_id=f"123:{n}", repository=REPO, number=str(n), ghsa_id="GHSA-x", package="glob")
                for n in (7, 8)
                if f"123:{n}" not in closed
            ]
        }

    monkeypatch.setattr(gone, "open_members", still_open)
    guarded: list[int] = []

    async def slow(payload: Any) -> close_guard.Verdict:
        guarded.append(payload["alert"]["number"])
        await asyncio.sleep(0.1)
        return close_guard.Verdict(close_guard.CLOSE, "patched")

    first = await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get,
        deadline=time.monotonic() + 0.05,
        close=_close(closed),
        guard=slow,
        contradict=_never,
    )
    assert first["stopped_at"] == REPO and closed == ["123:7"]

    async def fast(payload: Any) -> close_guard.Verdict:
        guarded.append(payload["alert"]["number"])
        return close_guard.Verdict(close_guard.CLOSE, "patched")

    second = await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get,
        after=first["stopped_at"],
        close=_close(closed),
        guard=fast,
        contradict=_never,
    )
    assert guarded == [7, 8]
    assert closed == ["123:7", "123:8"]
    assert second["repositories"] == 1 and second["stopped_at"] == ""


@pytest.mark.asyncio
async def test_without_a_deadline_every_member_is_guarded(closed: Any) -> None:
    async def guard(_payload: Any) -> close_guard.Verdict:
        return close_guard.Verdict(close_guard.CLOSE, "patched")

    counts = await gone.run_pass(
        _Db(),  # type: ignore[arg-type]
        ORG,
        _get,
        close=_close(closed),
        guard=guard,
        contradict=_never,
    )
    assert closed == ["123:7", "123:8"]
    assert counts["stopped_at"] == ""
