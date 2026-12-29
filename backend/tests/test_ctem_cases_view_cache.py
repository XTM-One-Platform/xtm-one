"""The per-viewer CTEM case view cache (#915): a case opened for everyone drops every viewer's cached view.

``forget_view`` drops the caller's own view after their recompute;
``forget_all_views`` retires every viewer's view of a vertical (a case opened
from a signal, a signal joining a case), so the case is on the board and its
page at once instead of after ``VIEW_TTL_SECONDS``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import view_generation
from app.services.ctem.reporting import cases_view as view_of


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return False
        self.data[key] = str(value)
        return True

    async def delete(self, key):
        self.data.pop(key, None)

    async def incr(self, key):
        self.data[key] = str(int(self.data.get(key) or 0) + 1)
        return int(self.data[key])

    async def expire(self, key, seconds):
        self.expired = [*getattr(self, "expired", []), (key, seconds)]
        return key in self.data


@pytest.fixture
def redis(monkeypatch):
    client = FakeRedis()

    async def _redis():
        return client

    monkeypatch.setattr(view_generation, "redis", _redis)
    return client


@pytest.fixture
def reads(monkeypatch):
    calls: list[str] = []

    async def read_view(db, user_id, vertical):
        calls.append(user_id)
        return view_of.ViewerView(open_ids={f"signal:{len(calls)}"})

    async def signal_members(db: Any, user_id: Any, **_kw: Any) -> set[str]:
        return set()

    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_view", read_view)
    # The signal members are read live from the database on every call, cached or not:
    # out of this test's scope, which is the cached view.
    monkeypatch.setattr(view_of, "signal_members", signal_members)
    return calls


@pytest.mark.asyncio
async def test_the_view_is_cached_per_viewer(redis, reads):
    first = await view_of.viewer_view(None, "u-1", "cyber")
    again = await view_of.viewer_view(None, "u-1", "cyber")
    assert reads == ["u-1"] and again.open_ids == first.open_ids


@pytest.mark.asyncio
async def test_forget_all_views_makes_every_viewer_read_again(redis, reads):
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_of.viewer_view(None, "u-2", "cyber")
    await view_of.viewer_view(None, "u-3", "exposure")
    await view_generation.forget_all_views("cyber")
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_of.viewer_view(None, "u-2", "cyber")
    await view_of.viewer_view(None, "u-3", "exposure")  # another vertical keeps its view
    assert reads == ["u-1", "u-2", "u-3", "u-1", "u-2"]


@pytest.mark.asyncio
async def test_forget_view_still_drops_the_callers_view_after_a_bump(redis, reads):
    await view_generation.forget_all_views("cyber")
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_view("u-1", "cyber")
    await view_of.viewer_view(None, "u-1", "cyber")
    assert reads == ["u-1", "u-1"]


@pytest.fixture
def revalidations(monkeypatch):
    started: list[tuple[str, str, str]] = []
    monkeypatch.setattr(view_of, "_revalidate", lambda u, v, g, **_kw: started.append((u, v, g)))
    return started


@pytest.fixture
def judged(monkeypatch):
    """A source whose view judged ``opencti:a`` (readable) and ``openaev:b`` (product down)."""
    calls: list[str] = []

    async def read_view(db, user_id, vertical):
        calls.append(user_id)
        issue = SourceIssue(source="opencti", external_id="a", name="CVE-1")
        return view_of.ViewerView(issues={"opencti:a": issue}, unavailable={"openaev:b"})

    async def signal_members(db: Any, user_id: Any, **_kw: Any) -> set[str]:
        return set()

    async def source_signal_members(db: Any, seen: Any, **_kw: Any) -> set[str]:
        return set()

    async def signal_member_issues(db: Any, user_id: str, ids: list[str]) -> list[SourceIssue]:
        return []  # a signal member the cached view lacks is read fresh (#2839): none readable here

    async def read_case_view(db: Any, user_id: str, vertical: str, members: list[str]) -> view_of.ViewerView:
        calls.append(f"case:{user_id}")
        issues = {m: SourceIssue(source="opencti", external_id=m.split(":", 1)[1], name=m) for m in members}
        return view_of.ViewerView(issues={m: i for m, i in issues.items() if m.startswith("opencti:")})

    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_view", read_view)
    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_case_view", read_case_view)
    monkeypatch.setattr("app.services.ctem.cases.cases_source.signal_member_issues", signal_member_issues)
    monkeypatch.setattr(view_of, "signal_members", signal_members)
    monkeypatch.setattr(view_of, "source_signal_members", source_signal_members)
    return calls


@pytest.mark.asyncio
async def test_a_case_read_after_a_bump_answers_from_the_older_view_and_rebuilds_in_background(
    redis, judged, revalidations
):
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", "openaev:b", "signal:s"])
    assert judged == ["u-1"]  # no cold source read on the request
    assert view.sees("opencti:a") and view.sees("openaev:b")
    assert "cache-stale" in phases
    assert revalidations == [("u-1", "cyber", "1")]


@pytest.mark.asyncio
async def test_a_member_the_older_view_never_judged_is_read_for_this_case_only(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", "opencti:new"])
    # The case's own members are read with the viewer's credentials; the whole view builds in the background.
    assert judged == ["u-1", "case:u-1"] and revalidations == [("u-1", "cyber", "1")]
    assert view.sees("opencti:new") and "cache-scoped" in phases


@pytest.mark.asyncio
async def test_a_read_without_members_never_takes_the_older_view(redis, judged, revalidations):
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")
    await view_of.viewer_view(None, "u-1", "cyber")  # a change, the list: the current generation
    assert judged == ["u-1", "u-1"] and revalidations == []


@pytest.mark.asyncio
async def test_another_viewers_older_view_is_never_served(redis, judged, revalidations):
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")
    await view_of.viewer_view(None, "u-2", "cyber", members=["opencti:a"])
    # u-2 has no view of its own: its own read of the case, never u-1's view.
    assert judged == ["u-1", "case:u-2"] and revalidations == [("u-2", "cyber", "1")]


@pytest.mark.asyncio
async def test_a_case_read_with_no_view_reads_the_case_and_caches_nothing(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    view = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", "openaev:hidden"])
    assert judged == ["case:u-1"] and revalidations == [("u-1", "cyber", "0")]
    # What the viewer's own read did not return stays Restricted.
    assert view.sees("opencti:a") and not view.sees("openaev:hidden")
    assert not any(k.startswith("ctem:cases:view:") for k in redis.data)


@pytest.mark.asyncio
async def test_a_scoped_read_keeps_the_seen_ids_of_a_product_that_does_not_answer(
    redis: Any, monkeypatch: pytest.MonkeyPatch, revalidations: list[Any]
) -> None:
    async def read_case_view(db: Any, user_id: str, vertical: str, members: list[str]) -> view_of.ViewerView:
        return view_of.ViewerView(missing=["openaev"], reasons={"openaev": "timeout"})

    async def none(db: Any, *a: Any, **_kw: Any) -> set[str]:
        return set()

    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_case_view", read_case_view)
    monkeypatch.setattr(view_of, "signal_members", none)
    monkeypatch.setattr(view_of, "source_signal_members", none)
    redis.data[view_of._seen_key("u-1", "cyber")] = '["openaev:b", "openaev:other-case"]'
    view = await view_of.viewer_view(None, "u-1", "cyber", members=["openaev:b"])
    assert view.unavailable == {"openaev:b"} and view.missing == ["openaev"]


@pytest.mark.asyncio
async def test_a_case_read_waits_for_a_build_in_flight_instead_of_a_scoped_read(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    key = view_generation.view_key("u-1", "cyber", "0")
    async with view_of._singleflight(key):
        task = asyncio.create_task(view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a"]))
        await asyncio.sleep(0)
        assert not task.done()
    await task
    assert judged == ["u-1"] and revalidations == []


@pytest.mark.asyncio
async def test_a_case_read_never_waits_for_a_background_build(
    redis: Any, judged: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    key = view_generation.view_key("u-1", "cyber", "0")
    monkeypatch.setitem(view_of._revalidations, key, None)
    async with view_of._singleflight(key):
        view = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a"])
    assert judged == ["case:u-1"] and view.sees("opencti:a")


@pytest.mark.asyncio
async def test_a_restricted_member_the_older_view_judged_answers_from_it(
    redis: Any, monkeypatch: pytest.MonkeyPatch, revalidations: list[Any]
) -> None:
    """#3164: a member refused to the viewer is judged, so the case read takes the older view."""
    calls: list[str] = []

    async def read_view(db: Any, user_id: str, vertical: str) -> view_of.ViewerView:
        calls.append(user_id)
        issue = SourceIssue(source="opencti", external_id="a", name="CVE-1")
        return view_of.ViewerView(issues={"opencti:a": issue}, judged={"opencti:a", "opencti:hidden"})

    async def read_case_view(db: Any, user_id: str, vertical: str, members: list[str]) -> view_of.ViewerView:
        calls.append(f"case:{user_id}")
        return view_of.ViewerView()

    async def none(db: Any, *a: Any, **_kw: Any) -> set[str]:
        return set()

    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_view", read_view)
    monkeypatch.setattr("app.services.ctem.reporting.cases_view.read_case_view", read_case_view)
    monkeypatch.setattr(view_of, "signal_members", none)
    monkeypatch.setattr(view_of, "source_signal_members", none)
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", "opencti:hidden"])
    assert calls == ["u-1"] and "cache-stale" in phases
    # Still Restricted: the older view never shows what it refused.
    assert view.sees("opencti:a") and not view.sees("opencti:hidden")
    # A member it never judged still waits for a read of this case.
    await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a", "opencti:new"])
    assert calls == ["u-1", "case:u-1"]


@pytest.mark.asyncio
async def test_a_scoped_case_view_is_kept_for_the_next_read_of_the_same_case(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    """#3164: while the whole view builds, the second read of a case answers the scoped view kept."""
    members = ["opencti:a", "openaev:hidden"]
    first = await view_of.viewer_view(None, "u-1", "cyber", members=members)
    phases = view_of.start_timing()
    again = await view_of.viewer_view(None, "u-1", "cyber", members=list(reversed(members)))
    assert judged == ["case:u-1"] and "cache-case-hit" in phases
    assert again.sees("opencti:a") and not again.sees("openaev:hidden") and again.issues.keys() == first.issues.keys()
    # Another case, another viewer or another generation never takes it.
    await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a"])
    await view_of.viewer_view(None, "u-2", "cyber", members=members)
    await view_generation.forget_all_views("cyber")
    await view_of.viewer_view(None, "u-1", "cyber", members=members)
    assert judged == ["case:u-1", "case:u-1", "case:u-2", "case:u-1"]


@pytest.mark.asyncio
async def test_a_list_read_after_a_bump_answers_the_older_view_and_rebuilds_in_background(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    """#2092: a list read never builds the whole view on the request after a drain bumped the generation."""
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_generation.forget_all_views("cyber")
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert judged == ["u-1"] and view.sees("opencti:a")
    assert "cache-stale" in phases and revalidations == [("u-1", "cyber", "1")]


@pytest.mark.asyncio
async def test_a_list_read_with_no_view_waits_briefly_then_says_it_is_rebuilding(
    redis: Any, judged: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()

    async def slow() -> None:
        await gate.wait()

    tasks: list[asyncio.Task[None]] = []

    def revalidate(user_id: str, vertical: str, generation: str, **_kw: Any) -> asyncio.Task[None]:
        tasks.append(asyncio.create_task(slow()))
        return tasks[-1]

    monkeypatch.setattr(view_of, "_revalidate", revalidate)
    monkeypatch.setattr(view_of, "LIST_BUILD_WAIT_SECONDS", 0.01)
    with pytest.raises(view_of.ViewRebuildingError) as raised:
        await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert judged == [] and raised.value.retry_after == view_of.LIST_RETRY_AFTER_SECONDS
    # The background build is never cancelled by the request that gave up waiting.
    assert not tasks[0].cancelled()
    gate.set()
    await tasks[0]


def test_the_rebuilding_message_never_guesses_that_new_cases_opened() -> None:
    # #2287: a deletion, a reset or a reconcile also rebuilds the view; the message names no cause.
    message = str(view_of.ViewRebuildingError(30))
    assert "new cases opened" not in message
    assert "after a change to the cases" in message and "retry in 30 s" in message


def test_a_list_read_gives_up_waiting_for_the_build_within_two_seconds() -> None:
    # #2139: a 503 held 10 s on ctem.one was no fail-fast answer.
    assert 0 < view_of.LIST_BUILD_WAIT_SECONDS <= 2.0
    assert view_of.LIST_RETRY_AFTER_SECONDS > view_of.LIST_BUILD_WAIT_SECONDS


@pytest.mark.asyncio
async def test_a_list_read_with_no_view_answers_the_build_that_finished_in_the_wait(
    redis: Any, judged: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def revalidate(user_id: str, vertical: str, generation: str, **_kw: Any) -> asyncio.Task[Any]:
        client = redis
        return asyncio.create_task(view_of._build_view(None, client, user_id, vertical, generation))

    monkeypatch.setattr(view_of, "_revalidate", revalidate)
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert judged == ["u-1"] and view.sees("opencti:a") and "cache-built" in phases


@pytest.mark.asyncio
async def test_a_list_read_answers_the_view_another_pod_writes_during_the_wait(
    redis: Any, judged: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2232: another pod holds the build, so this pod's task ends at once; the read still finds its view."""
    built = view_of.ViewerView(issues={"opencti:a": SourceIssue(source="opencti", external_id="a", name="x")})

    async def nothing() -> None:
        return None

    def revalidate(user_id: str, vertical: str, generation: str, **_kw: Any) -> asyncio.Task[None]:
        return asyncio.create_task(nothing())

    async def other_pod() -> None:
        await asyncio.sleep(0.03)
        redis.data[view_generation.view_key("u-1", "cyber", "0")] = built.to_json()

    monkeypatch.setattr(view_of, "_revalidate", revalidate)
    monkeypatch.setattr(view_of, "LIST_POLL_SECONDS", 0.01)
    monkeypatch.setattr(view_of, "LIST_BUILD_WAIT_SECONDS", 1.0)
    writer = asyncio.create_task(other_pod())
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    await writer
    assert judged == [] and view.sees("opencti:a") and "cache-built" in phases


@pytest.mark.asyncio
async def test_a_kept_view_is_decoded_once_per_worker(
    redis: Any, judged: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2232: a list read of a warm view never decodes its JSON again; each read gets its own copy."""
    view_of._decoded.clear()
    decodes: list[int] = []
    original = view_of.ViewerView.from_json

    def counting(raw: Any) -> view_of.ViewerView:
        decodes.append(1)
        return original(raw)

    monkeypatch.setattr(view_of.ViewerView, "from_json", staticmethod(counting))
    await view_of.viewer_view(None, "u-1", "cyber")
    first = await view_of.viewer_view(None, "u-1", "cyber")
    phases = view_of.start_timing()
    second = await view_of.viewer_view(None, "u-1", "cyber")
    assert len(decodes) == 1 and "decode-memo" in phases and {"redis", "copy"} <= set(phases)
    first.open_ids.add("opencti:z")
    first.stale = True
    assert "opencti:z" not in second.open_ids and not second.stale
    third = await view_of.viewer_view(None, "u-1", "cyber")
    assert "opencti:z" not in third.open_ids and not third.stale


@pytest.mark.asyncio
async def test_the_worker_that_builds_a_view_seeds_its_decode_memo(
    redis: Any, judged: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4152: the first list read after a build on the building worker is a memo hit, never a decode."""
    view_of._decoded.clear()
    await view_of.viewer_view(None, "u-1", "cyber")
    assert judged == ["u-1"] and len(view_of._decoded) == 1
    decodes: list[int] = []
    original = view_of.ViewerView.from_json

    def counting(raw: Any) -> view_of.ViewerView:
        decodes.append(1)
        return original(raw)

    monkeypatch.setattr(view_of.ViewerView, "from_json", staticmethod(counting))
    phases = view_of.start_timing()
    read = await view_of.viewer_view(None, "u-1", "cyber")
    assert decodes == [] and "decode-memo" in phases and read.sees("opencti:a")


def test_the_decoded_views_stay_bounded() -> None:
    view_of._decoded.clear()
    for n in range(view_of.DECODED_VIEWS_MAX + 5):
        view_of._decode_view(view_of.ViewerView(missing=[f"p{n}"]).to_json())
    assert len(view_of._decoded) == view_of.DECODED_VIEWS_MAX


def test_a_viewer_keeps_its_current_view_and_the_one_before() -> None:
    """#6299: every rebuild has another digest; one viewer's old states filled the memo of the worker."""
    view_of._decoded.clear()
    view_of._decoded_viewer.clear()
    stored = [view_of.ViewerView(missing=[f"p{n}"]).to_json() for n in range(10)]
    view_of._decode_view(view_of.ViewerView(missing=["other"]).to_json(), "viewer-2")
    for raw in stored:
        view_of._decode_view(raw, "viewer-1")
    kept = sorted(view.missing[0] for view in view_of._decoded.values())
    assert kept == ["other", "p8", "p9"]
    assert set(view_of._decoded_viewer) == set(view_of._decoded)
    # A state read again is served from the memo, and stays one entry.
    view_of._decode_view(stored[-1], "viewer-1")
    assert len(view_of._decoded) == 3


@pytest.mark.asyncio
async def test_rebuilt_views_of_one_viewer_do_not_pile_up(redis: Any, judged: list[str]) -> None:
    """#6299: through the real build and read paths, the memo holds two states of a viewer at most."""
    view_of._decoded.clear()
    view_of._decoded_viewer.clear()
    for _ in range(6):
        await view_of.viewer_view(None, "u-1", "cyber", fresh=True)
        await view_of.viewer_view(None, "u-1", "cyber")
    assert len(judged) == 6 and 1 <= len(view_of._decoded) <= view_of.DECODED_VIEW_STATES


@pytest.mark.asyncio
async def test_a_list_read_answers_the_previous_view_after_its_generation_key_expired(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    """#2232: a build longer than VIEW_TTL_SECONDS still leaves the list the previous view, never a 503."""
    await view_of.viewer_view(None, "u-1", "cyber")
    redis.data.pop(view_generation.view_key("u-1", "cyber", "0"))  # the generation's own copy expired
    await view_generation.forget_all_views("cyber")
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert judged == ["u-1"] and view.sees("opencti:a") and view.stale
    assert "cache-stale" in phases and revalidations == [("u-1", "cyber", "1")]


@pytest.mark.asyncio
async def test_a_list_read_answers_the_kept_view_of_the_same_generation_after_its_ttl(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    """ctem.one, 25 Nov 2026: no case change, the view's own copy expired, and every list read 503'd."""
    await view_of.viewer_view(None, "u-1", "cyber")
    redis.data.pop(view_generation.view_key("u-1", "cyber", "0"))  # VIEW_TTL_SECONDS passed, no generation bump
    phases = view_of.start_timing()
    view = await view_of.viewer_view(None, "u-1", "cyber", stale_ok=True)
    assert judged == ["u-1"] and view.sees("opencti:a") and view.stale
    # One background build of the same generation, never a wait on the request.
    assert "cache-stale" in phases and revalidations == [("u-1", "cyber", "0")]


@pytest.mark.asyncio
async def test_a_case_read_never_takes_a_previous_view_older_than_the_view_ttl(
    redis: Any, judged: list[str], revalidations: list[Any]
) -> None:
    await view_of.viewer_view(None, "u-1", "cyber")
    key = view_of._previous_key("u-1", "cyber")
    old = view_of.ViewerView.from_json(redis.data[key])
    old.built_at = datetime.now(UTC) - timedelta(seconds=view_of.VIEW_TTL_SECONDS + 60)
    redis.data[key] = old.to_json()
    await view_generation.forget_all_views("cyber")
    phases = view_of.start_timing()
    await view_of.viewer_view(None, "u-1", "cyber", members=["opencti:a"])
    # The case is read for its own members, never answered from a view past its TTL.
    assert judged == ["u-1", "case:u-1"] and "cache-scoped" in phases


@pytest.mark.asyncio
async def test_one_pod_builds_a_view_while_another_pod_holds_its_build_lock(redis: Any, judged: list[str]) -> None:
    """#2232: both pods rebuilt the same view after the drain; the second one now stands down."""
    redis.data[view_of._build_lock_key("u-1", "cyber", "0")] = "1"  # another pod builds it
    task = view_of._revalidate("u-1", "cyber", "0")
    assert task is not None
    await task
    assert judged == []


@pytest.mark.asyncio
async def test_the_build_lock_is_taken_once_and_released_after_the_build(redis: Any) -> None:
    key = view_of._build_lock_key("u-1", "cyber", "3")
    assert await view_of._take_build_lock(redis, key)
    assert not await view_of._take_build_lock(redis, key)
    await view_of._release_build_lock(redis, key)
    assert await view_of._take_build_lock(redis, key)
    # No Redis: the pod builds by itself, as before.
    assert await view_of._take_build_lock(None, key)


def test_the_previous_view_outlives_a_slow_build_and_a_dead_pod_frees_its_lock_fast() -> None:
    # ctem.one, 25 Nov 2026: rollouts killed 100-640 s builds; a 1 h previous view expired and the list 503'd.
    assert view_of.STALE_VIEW_TTL_SECONDS >= 24 * 3600
    # A lock left by a stopped pod frees within a minute; the live builder refreshes it well before.
    assert view_of.BUILD_LOCK_SECONDS <= 60
    assert view_of.BUILD_LOCK_REFRESH_SECONDS * 2 < view_of.BUILD_LOCK_SECONDS


@pytest.mark.asyncio
async def test_the_building_pod_keeps_its_lock_alive_until_the_build_ends(redis: Any, monkeypatch) -> None:
    key = view_of._build_lock_key("u-1", "cyber", "4")
    assert await view_of._take_build_lock(redis, key)
    monkeypatch.setattr(view_of, "BUILD_LOCK_REFRESH_SECONDS", 0)
    keep = asyncio.create_task(view_of._keep_build_lock(redis, key))
    for _ in range(5):
        await asyncio.sleep(0)
    keep.cancel()
    assert (key, view_of.BUILD_LOCK_SECONDS) in redis.expired
    await view_of._keep_build_lock(None, key)  # no Redis: nothing to keep


@pytest.mark.asyncio
async def test_no_redis_reads_the_source_every_time(monkeypatch, reads):
    async def _none():
        return None

    monkeypatch.setattr(view_generation, "redis", _none)
    await view_generation.forget_all_views("cyber")  # nothing to drop, no error
    await view_of.viewer_view(None, "u-1", "cyber")
    await view_of.viewer_view(None, "u-1", "cyber")
    assert reads == ["u-1", "u-1"]
