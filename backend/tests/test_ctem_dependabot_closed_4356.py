"""A case member whose Dependabot alert is fixed or dismissed at GitHub is closed by the daily pass (#4356).

When the closing delivery of an alert (``dependabot_alert.fixed``, ``dismissed``,
``auto_dismissed``) is missed, the member stayed open: the by-number read answered
200 and its body, which carries ``state``, was discarded. The pass now closes a
member whose alert answers 200 in a closed state; an open alert stays present, a
404 keeps the #4224 behaviour, a 403 or a transport error closes nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.integrations.providers.github import dependabot_gone as gone

ORG = uuid.uuid4()
REPO = "FiligranHQ/example"
GHSA = "GHSA-aaaa-bbbb-cccc"
LISTING = "state=open&per_page=100"


def _member(number: str) -> gone.Member:
    return gone.Member(external_id=f"123:{number}", repository=REPO, number=number, ghsa_id=GHSA, package="glob")


def _get(answers: dict[str, Any]) -> gone.Get:
    async def get(path: str) -> tuple[int, Any]:
        for suffix, answer in answers.items():
            if path.endswith(suffix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        return 500, None

    return get


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "field"),
    [("fixed", "fixed_at"), ("dismissed", "dismissed_at"), ("auto_dismissed", "auto_dismissed_at")],
)
async def test_a_closed_alert_closes_its_member(state: str, field: str) -> None:
    body = {"number": 7, "state": state, field: "2026-12-08T13:00:00Z"}
    get = _get({LISTING: (200, []), "/alerts/7": (200, body)})
    listing, reads = await gone.read_repository(get, REPO, [_member("7")])
    assert reads == {"7": gone.CLOSED}
    closes, errors = gone.decide([_member("7")], listing, reads)
    assert errors == 0
    assert [c.external_id for c in closes] == ["123:7"]
    assert closes[0].reason == f"alert {state} at GitHub on 2026-12-08T13:00:00Z: {REPO} alert 7"
    assert closes[0].evidence == gone.CLOSED_EVIDENCE


@pytest.mark.asyncio
async def test_a_closed_alert_without_a_time_closes_on_its_state_alone() -> None:
    get = _get({LISTING: (200, []), "/alerts/7": (200, {"number": 7, "state": "fixed"})})
    listing, reads = await gone.read_repository(get, REPO, [_member("7")])
    closes, _ = gone.decide([_member("7")], listing, reads)
    assert closes[0].reason == f"alert fixed at GitHub: {REPO} alert 7"


@pytest.mark.asyncio
async def test_an_open_alert_outside_the_listing_stays_present() -> None:
    # The listing is one page: an open alert past it is read by number and answers open.
    get = _get({LISTING: (200, []), "/alerts/7": (200, {"number": 7, "state": "open"})})
    listing, reads = await gone.read_repository(get, REPO, [_member("7")])
    assert reads == {"7": gone.PRESENT}
    assert gone.decide([_member("7")], listing, reads) == ([], 0)


@pytest.mark.asyncio
async def test_a_404_keeps_the_deleted_alert_behaviour() -> None:
    get = _get({LISTING: (200, []), "/alerts/7": (404, None)})
    listing, reads = await gone.read_repository(get, REPO, [_member("7")])
    assert reads == {"7": gone.GONE}
    closes, _ = gone.decide([_member("7")], listing, reads)
    assert closes[0].reason == f"alert deleted at GitHub: {REPO} alert 7"
    assert closes[0].evidence == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [(403, {"message": "forbidden"}), RuntimeError("down")])
async def test_a_refused_or_failed_read_closes_nothing_and_counts_an_error(answer: Any) -> None:
    get = _get({LISTING: (200, []), "/alerts/7": answer})
    listing, reads = await gone.read_repository(get, REPO, [_member("7")])
    assert reads == {"7": gone.UNREADABLE}
    assert gone.decide([_member("7")], listing, reads) == ([], 1)


def test_closed_state_reads_only_the_closed_states() -> None:
    assert gone.closed_state({"state": "fixed", "fixed_at": "t"}) == "fixed on t"
    assert gone.closed_state({"state": "open"}) == ""
    assert gone.closed_state(None) == ""
    assert gone.closed_state([]) == ""


class _Db:
    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_the_pass_closes_a_member_closed_at_source_and_counts_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {REPO: [_member("5"), _member("6"), _member("7")]}

    async def no_closed_members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {}

    monkeypatch.setattr(gone, "open_members", members)
    monkeypatch.setattr(gone, "closed_members", no_closed_members)
    closed: list[tuple[str, str]] = []

    async def close(_db: Any, *, organization_id: Any, provider: str, external_id: str, events: Any, note: str) -> int:
        closed.append((external_id, note))
        return 1

    async def publish(_pending: Any) -> None:
        return None

    from app.services.ctem.cases import case_publish

    monkeypatch.setattr(case_publish, "publish_pending", publish)
    from app.integrations.providers.github import dependabot_close_guard as close_guard

    async def patched(_payload: Any) -> close_guard.Verdict:
        # #4493: the manifest guard reads the pin patched, so the close goes on with its note.
        return close_guard.Verdict(close_guard.CLOSE, "closed at source: glob 9.0.0 in package-lock.json")

    get = _get(
        {
            LISTING: (200, [{"number": 5, "state": "open"}]),
            "/alerts/6": (200, {"number": 6, "state": "fixed", "fixed_at": "2026-12-08T13:00:00Z"}),
            "/alerts/7": (404, None),
        }
    )
    counts = await gone.run_pass(_Db(), ORG, get, close=close, guard=patched)  # type: ignore[arg-type]
    assert closed == [
        (
            "123:6",
            f"alert fixed at GitHub on 2026-12-08T13:00:00Z: {REPO} alert 6;"
            " closed at source: glob 9.0.0 in package-lock.json",
        ),
        ("123:7", f"alert deleted at GitHub: {REPO} alert 7"),
    ]
    assert counts["closed"] == 2 and counts["closed_at_source"] == 1 and counts["superseded"] == 0
    assert counts["errors"] == 0
