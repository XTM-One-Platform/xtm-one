"""A case member whose Dependabot alert GitHub deleted is closed as gone, never open forever (#4224).

GitHub sends no webhook when it deletes an alert (an advisory revision replaces
alert N by alert M for the same GHSA). The daily pass lists the repository's open
alerts, reads each member by number, and closes on a 404 only while the listing
answered; a 403, an error or an unreadable repository closes nothing.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from app.integrations.providers.github import dependabot_gone as gone
from app.services.ctem.scheduling import background_passes as passes

ORG = uuid.uuid4()
REPO = "OpenCTI-Platform/opencti"
GHSA = "GHSA-aaaa-bbbb-cccc"


def _member(number: str, ghsa: str = GHSA, package: str = "glob") -> gone.Member:
    return gone.Member(external_id=f"123:{number}", repository=REPO, number=number, ghsa_id=ghsa, package=package)


def _alert(number: int, ghsa: str = GHSA, package: str = "glob") -> dict[str, Any]:
    return {
        "number": number,
        "security_advisory": {"ghsa_id": ghsa},
        "dependency": {"package": {"name": package}},
    }


def _get(answers: dict[str, tuple[int, Any]]) -> gone.Get:
    asked: list[str] = []

    async def get(path: str) -> tuple[int, Any]:
        asked.append(path)
        for suffix, answer in answers.items():
            if path.endswith(suffix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        return 500, None

    get.asked = asked  # type: ignore[attr-defined]
    return get


def test_member_of_reads_a_dependabot_signal_only() -> None:
    evidence = {"event": "dependabot_alert.reopened", "repository": REPO, "ghsa_id": GHSA, "affected_package": "glob"}
    member = gone.member_of("123:745", evidence)
    assert member == gone.Member("123:745", REPO, "745", GHSA, "glob")
    assert gone.member_of("123:745", {**evidence, "event": "code_scanning_alert.created"}) is None
    assert gone.member_of("123:745", {"event": "dependabot_alert.created", "repository": ""}) is None


@pytest.mark.asyncio
async def test_a_deleted_alert_closes_superseded_by_the_open_alert_of_the_same_ghsa() -> None:
    get = _get({"state=open&per_page=100": (200, [_alert(749)]), "/alerts/745": (404, None)})
    members = [_member("745"), _member("749")]
    listing, reads = await gone.read_repository(get, REPO, members)
    assert reads == {"745": gone.GONE, "749": gone.PRESENT}
    closes, errors = gone.decide(members, listing, reads)
    assert errors == 0
    assert [c.external_id for c in closes] == ["123:745"]
    assert closes[0].reason.startswith("alert deleted at GitHub (superseded by alert 749)")
    # M is open in the listing: it is never read by number, and stays open.
    assert not any(p.endswith("/alerts/749") for p in get.asked)  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_deleted_alert_with_no_successor_closes_as_gone_alone() -> None:
    get = _get({"state=open&per_page=100": (200, [_alert(12, ghsa="GHSA-other")]), "/alerts/745": (404, None)})
    listing, reads = await gone.read_repository(get, REPO, [_member("745")])
    closes, _ = gone.decide([_member("745")], listing, reads)
    assert closes[0].reason == f"alert deleted at GitHub: {REPO} alert 745"


def test_another_package_of_the_same_ghsa_does_not_supersede() -> None:
    listing = gone.Listing(ok=True, open_alerts=[_alert(749, package="minimatch")])
    closes, _ = gone.decide([_member("745")], listing, {"745": gone.GONE})
    assert "superseded" not in closes[0].reason


@pytest.mark.asyncio
async def test_the_cap_counts_only_by_number_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gone, "MAX_MEMBERS_PER_REPOSITORY", 2)
    # Three members open in the listing come first and must not spend the cap.
    listed = [_member("900"), _member("901"), _member("902")]
    unlisted = [_member("30"), _member("10"), _member("20")]
    get = _get(
        {
            "state=open&per_page=100": (200, [_alert(900), _alert(901), _alert(902)]),
            "/alerts/10": (404, None),
            "/alerts/20": (404, None),
        }
    )
    _, reads = await gone.read_repository(get, REPO, listed + unlisted)
    assert {n for n, r in reads.items() if r == gone.PRESENT} == {"900", "901", "902"}
    # The two oldest unlisted alerts are read, in a stable order; the third waits.
    assert {n for n, r in reads.items() if r == gone.GONE} == {"10", "20"}
    assert "30" not in reads


@pytest.mark.asyncio
async def test_a_403_on_the_member_closes_nothing_and_counts_an_error() -> None:
    get = _get({"state=open&per_page=100": (200, [_alert(749)]), "/alerts/745": (403, None)})
    listing, reads = await gone.read_repository(get, REPO, [_member("745")])
    assert reads == {"745": gone.UNREADABLE}
    closes, errors = gone.decide([_member("745")], listing, reads)
    assert closes == [] and errors == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("listing_answer", [(401, None), (403, None), (404, None), RuntimeError("down")])
async def test_an_unreadable_repository_closes_nothing(listing_answer: Any) -> None:
    get = _get({"state=open&per_page=100": listing_answer, "/alerts/745": (404, None)})
    members = [_member("745"), _member("746")]
    listing, reads = await gone.read_repository(get, REPO, members)
    assert listing.ok is False and reads == {}
    closes, errors = gone.decide(members, listing, reads)
    assert closes == [] and errors == 2
    # The by-number reads are not even tried when the listing did not answer.
    assert not any("/alerts/74" in p for p in get.asked)  # type: ignore[attr-defined]


async def _no_closed_members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
    return {}


class _Db:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


@pytest.mark.asyncio
async def test_the_pass_closes_n_keeps_m_and_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {REPO: [_member("745"), _member("749")]}

    monkeypatch.setattr(gone, "open_members", members)
    monkeypatch.setattr(gone, "closed_members", _no_closed_members)
    closed: list[tuple[str, str]] = []

    async def close(_db: Any, *, organization_id: Any, provider: str, external_id: str, events: Any, note: str) -> int:
        assert provider == "github" and organization_id == ORG
        closed.append((external_id, note))
        return 1

    async def publish(_pending: Any) -> None:
        return None

    from app.services.ctem.cases import case_publish

    monkeypatch.setattr(case_publish, "publish_pending", publish)
    get = _get({"state=open&per_page=100": (200, [_alert(749)]), "/alerts/745": (404, None)})
    db = _Db()
    counts = await gone.run_pass(db, ORG, get, close=close)  # type: ignore[arg-type]
    assert closed == [("123:745", f"alert deleted at GitHub (superseded by alert 749): {REPO} alert 745")]
    assert counts == {
        "repositories": 1,
        "read": 2,
        "closed": 1,
        "superseded": 1,
        "archived": 0,
        "reopened": 0,
        "closed_at_source": 0,
        "contradicted": 0,
        "scores_refreshed": 0,
        "errors": 0,
        "stopped_at": "",
    }
    assert db.commits == 1


@pytest.mark.asyncio
async def test_the_pass_stops_at_its_deadline_and_names_the_next_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    async def members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {"a/one": [], "b/two": []}

    monkeypatch.setattr(gone, "open_members", members)
    monkeypatch.setattr(gone, "closed_members", _no_closed_members)

    async def publish(_pending: Any) -> None:
        return None

    from app.services.ctem.cases import case_publish

    monkeypatch.setattr(case_publish, "publish_pending", publish)
    counts = await gone.run_pass(_Db(), ORG, _get({}), deadline=0.0)  # type: ignore[arg-type]
    assert counts["stopped_at"] == "a/one" and counts["repositories"] == 0


def test_the_pass_runs_in_the_background_cycle() -> None:
    assert ("dependabot deleted alerts", passes._dependabot_gone) in passes.PASSES
