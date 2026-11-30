"""A take follows the browser tab a step opens, switches back to a tab with no reload and draws a tab strip (#2856).

A click on a ``target=_blank`` link opened a tab the recorder never captured: the video stayed on the first tab. The
recorder now notes every page its context opens, records the tab a step opened from then on (its screencast taking
over on the take's clock), logs ``tab_opened`` with the open tabs, and plays ``switch_tab`` / ``close_tab`` steps. The
planner draws the tab strip from those events and treats a tab switch as a navigation. A take of one tab logs and
plans exactly what it did before.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from app.services.video_studio import capture, page_settle, timeline
from app.services.video_studio.spec import TakeScript, TakeStep


class _Tab:
    def __init__(self, url: str, title: str) -> None:
        self.url, self._title, self.fronted, self.closed = url, title, 0, False

    async def title(self) -> str:
        return self._title

    async def bring_to_front(self) -> None:
        self.fronted += 1

    async def close(self) -> None:
        self.closed = True

    def set_default_timeout(self, _ms: int) -> None:
        return None

    def set_default_navigation_timeout(self, _ms: int) -> None:
        return None

    async def wait_for_load_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class _Cdp:
    def __init__(self, page: _Tab) -> None:
        self.page = page
        self.sent: list[str] = []

    def on(self, _event: str, _handler: Callable[[dict[str, Any]], None]) -> None:
        return None

    async def send(self, method: str, _params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.sent.append(method)
        return {}


class _Context:
    def __init__(self) -> None:
        self.handlers: list[Callable[[_Tab], None]] = []
        self.sessions: list[_Cdp] = []

    def on(self, event: str, handler: Callable[[_Tab], None]) -> None:
        assert event == "page"
        # As Playwright's wrap_handler: a bound method is tagged on its instance, any other handler on itself, which a
        # builtin such as list.append refuses.
        tag = "_pw_impl_instance_"
        if inspect.ismethod(handler):
            setattr(handler.__self__, tag + handler.__name__, handler)
        else:
            setattr(handler, tag, handler)
        self.handlers.append(handler)

    def open(self, tab: _Tab) -> None:
        for handler in self.handlers:
            handler(tab)

    async def new_cdp_session(self, page: _Tab) -> _Cdp:
        session = _Cdp(page)
        self.sessions.append(session)
        return session


class _Screen:
    def __init__(self) -> None:
        self.switched: list[tuple[_Tab, int, int]] = []

    async def switch(self, cdp: _Cdp, width: int, height: int) -> None:
        self.switched.append((cdp.page, width, height))


def _recorder() -> tuple[capture._Recorder, SimpleNamespace, _Context, _Tab, _Screen]:
    first = _Tab("https://a.example/cases/1", "Case 1")
    context = _Context()
    rb = SimpleNamespace(page=first, context=context)
    script = TakeScript.model_validate({"steps": [{"action": "wait", "seconds": 0}], "pace": "fast", "settle_ms": 0})
    recorder = capture._Recorder(cast(Any, rb), script, viewport=(1280, 720), max_seconds=120)
    recorder.t_start = time.time()
    screen = _Screen()
    recorder.screen = cast(Any, screen)
    recorder.watch_tabs((2560, 1440))
    return recorder, rb, context, first, screen


async def test_a_tab_a_step_opens_is_recorded_from_then_on() -> None:
    recorder, rb, context, _first, screen = _recorder()
    second = _Tab("https://b.example/groupings/7", "Grouping 7")
    context.open(second)
    followed = await recorder.follow_new_tab()
    assert followed["tab_opened"] == {"index": 1, "url": "https://b.example/groupings/7"}
    assert followed["tabs"] == ["Case 1", "Grouping 7"] and followed["tab_index"] == 1
    assert recorder.page is second and rb.page is second
    assert screen.switched == [(second, 2560, 1440)]
    # Nothing opened since: the next step follows nothing.
    assert await recorder.follow_new_tab() == {}
    # A tab opened after a follow is still seen.
    third = _Tab("https://c.example/reports/3", "Report 3")
    context.open(third)
    assert (await recorder.follow_new_tab())["tab_opened"]["index"] == 2 and recorder.page is third


async def test_switch_tab_brings_the_first_tab_back_without_reloading_it() -> None:
    recorder, _rb, context, first, _screen = _recorder()
    context.open(_Tab("https://b.example/groupings/7", "Grouping 7"))
    await recorder.follow_new_tab()
    await recorder.run_step(3, TakeStep.model_validate({"action": "switch_tab", "tab": 0}))
    event = recorder.events[-1]
    assert recorder.page is first and first.fronted == 1
    assert event["action"] == "switch_tab" and event["url"] == "https://a.example/cases/1"
    assert event["tabs"] == ["Case 1", "Grouping 7"] and event["tab_index"] == 0
    # By address or title too.
    await recorder.run_step(4, TakeStep.model_validate({"action": "switch_tab", "title_contains": "grouping"}))
    assert recorder.page.url == "https://b.example/groupings/7"
    await recorder.run_step(5, TakeStep.model_validate({"action": "switch_tab", "url_contains": "cases/1"}))
    assert recorder.page is first


async def test_close_tab_returns_to_the_tab_before_and_a_missing_tab_is_named() -> None:
    recorder, _rb, context, first, _screen = _recorder()
    second = _Tab("https://b.example/groupings/7", "Grouping 7")
    context.open(second)
    await recorder.follow_new_tab()
    with pytest.raises(capture.TakeError, match=r"0: Case 1 .*1: Grouping 7"):
        await recorder.run_step(2, TakeStep.model_validate({"action": "switch_tab", "tab": 5}))
    assert "in tab 1 of 2" in recorder.tab_words()
    await recorder.run_step(3, TakeStep.model_validate({"action": "close_tab"}))
    assert second.closed and recorder.page is first and recorder.tabs == [first]
    assert recorder.events[-1]["tabs"] == ["Case 1"] and recorder.tab_words() == ""
    with pytest.raises(capture.TakeError, match="one tab open"):
        await recorder.run_step(4, TakeStep.model_validate({"action": "close_tab"}))


class _Mouse:
    """A page's mouse whose click opens *opens* in the context, as a ``target=_blank`` link under the pointer."""

    def __init__(self, context: _Context, opens: _Tab | None) -> None:
        self.context, self.opens = context, opens

    async def move(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def click(self, *_args: Any, **_kwargs: Any) -> None:
        if self.opens is not None:
            self.context.open(self.opens)


def _pointed(recorder: capture._Recorder, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pointer step's point found at once and the cursor already on it."""

    async def target(_step: TakeStep) -> capture.pointer.Target:
        return capture.pointer.Target((10.0, 10.0), {"x": 0.0, "y": 0.0, "width": 20.0, "height": 20.0})

    async def move_to(_x: float, _y: float) -> None:
        return None

    monkeypatch.setattr(recorder, "_target", target)
    monkeypatch.setattr(recorder, "move_to", move_to)


async def test_a_tab_a_pointer_step_opens_is_followed_by_that_step(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder, _rb, context, first, screen = _recorder()
    _pointed(recorder, monkeypatch)
    # A tab the page opened by itself before the step (window.open from a script) is not the step's.
    stale = _Tab("https://s.example/popup", "Popup")
    context.open(stale)
    second = _Tab("https://b.example/groupings/7", "Grouping 7")
    cast(Any, first).mouse = _Mouse(context, second)
    step = TakeStep.model_validate({"action": "click", "at": {"x": 10, "y": 10}, "hover_ms": 0})
    assert capture.drives_pointer(step)
    await recorder.run_step(1, step)
    event = recorder.events[-1]
    assert event["tab_opened"] == {"index": 1, "url": "https://b.example/groupings/7"}
    assert recorder.page is second and recorder.tabs == [first, second]
    assert screen.switched == [(second, 2560, 1440)]
    # Nothing left queued for the next step.
    assert await recorder.follow_new_tab() == {}


async def test_a_tab_opened_before_a_step_is_dropped_when_it_starts() -> None:
    recorder, _rb, context, first, _screen = _recorder()
    context.open(_Tab("https://s.example/popup", "Popup"))
    await recorder.run_step(1, TakeStep.model_validate({"action": "marker", "label": "popup"}))
    assert await recorder.follow_new_tab() == {} and recorder.page is first and recorder.tabs == [first]


async def test_close_tab_records_the_tab_opened_before_the_closed_one() -> None:
    recorder, _rb, context, first, _screen = _recorder()
    second = _Tab("https://b.example/groupings/7", "Grouping 7")
    third = _Tab("https://c.example/reports/3", "Report 3")
    for tab in (second, third):
        context.open(tab)
        await recorder.follow_new_tab()
    await recorder.run_step(2, TakeStep.model_validate({"action": "switch_tab", "tab": 1}))
    await recorder.run_step(3, TakeStep.model_validate({"action": "close_tab"}))
    assert second.closed and recorder.page is first and recorder.tabs == [first, third]
    assert recorder.events[-1]["tab_index"] == 0
    # The first tab closed: the one after it, now first, is recorded.
    await recorder.run_step(4, TakeStep.model_validate({"action": "close_tab"}))
    assert first.closed and recorder.page is third and recorder.tabs == [third]


def test_switch_tab_names_exactly_one_tab() -> None:
    with pytest.raises(ValidationError, match="names one tab"):
        TakeStep.model_validate({"action": "switch_tab"})
    with pytest.raises(ValidationError, match="names one tab"):
        TakeStep.model_validate({"action": "switch_tab", "tab": 0, "url_contains": "x"})
    with pytest.raises(ValidationError, match="go with a switch_tab"):
        TakeStep.model_validate({"action": "click", "selector": "a", "tab": 1})
    assert TakeStep.model_validate({"action": "close_tab"}).action == "close_tab"


def _media(events: list[dict[str, Any]]) -> Any:
    return SimpleNamespace(events=events)


def test_a_take_of_one_tab_plans_no_tab_strip() -> None:
    events = [
        {"step": 0, "action": "goto", "url": "https://a.example/", "t0": 0.0, "t1": 1.0, "ok": True},
        {"step": 1, "action": "click", "url": "https://a.example/x", "url_before": "https://a.example/", "t0": 1.0},
    ]
    assert timeline.plan_tab_track(_media(events), [(0.0, 0.0), (10.0, 10.0)]) == []


def test_the_tab_strip_follows_the_tab_steps() -> None:
    events = [
        {"step": 0, "action": "click", "ta": 2.0, "tab_opened": {"index": 1}, "tabs": ["A", "B"], "tab_index": 1},
        {"step": 1, "action": "switch_tab", "ta": 5.0, "tabs": ["A", "B"], "tab_index": 0},
    ]
    track = timeline.plan_tab_track(_media(events), [(0.0, 0.0), (10.0, 10.0)])
    assert track == [[0.0, ["A"], 0], [2.0, ["A", "B"], 1], [5.0, ["A", "B"], 0]]


def test_a_tab_switch_reads_as_a_navigation() -> None:
    assert page_settle.opened_page({"action": "click", "tab_opened": {"index": 1}})
    assert page_settle.opened_page({"action": "switch_tab"})
    assert page_settle.opened_page({"action": "close_tab"})
    assert not page_settle.opened_page({"action": "click", "url": "a", "url_before": "a"})
