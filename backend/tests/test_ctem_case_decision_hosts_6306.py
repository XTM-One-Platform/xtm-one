"""#6306: the host a case's evidence requests are about joins its assets and holds the unaffected close."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.services import ctem_case_assets as case_assets
from app.services import ctem_case_unaffected_close as close
from app.services.ctem.risks import close_reasons

T0 = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
LAPTOPS = [f"lapt-{n}" for n in range(1, 8)]


def _request(what: str, assets: str | None, status: str = "open", minutes: int = 0) -> Any:
    return SimpleNamespace(
        kind="evidence_request", to_value=status, reason=what, evidence=assets, at=T0 + timedelta(minutes=minutes)
    )


def _verdicts(names: list[str]) -> list[close_reasons.Verdict]:
    return [close_reasons.Verdict(n, close_reasons.NOT_AFFECTED, f"{n}: not affected, product not seen") for n in names]


def test_the_host_an_evidence_request_asks_about_joins_the_case_assets_once() -> None:
    events = [_request("Confirm the server is patched", "srv-web-01"), _request("Is it exposed?", "SRV-WEB-01")]
    issues = [{"assets": LAPTOPS}]
    assets = case_assets.merged_assets(issues, [], case_assets.decision_hosts(events))
    assert [a["name"] for a in assets] == [*LAPTOPS, "srv-web-01"]
    assert assets[-1]["provenance"] == case_assets.PROVENANCE_DECISION


def test_a_host_a_member_already_names_is_never_listed_twice() -> None:
    events = [_request("Confirm the version", "lapt-1, srv-web-01")]
    assets = case_assets.merged_assets([{"assets": LAPTOPS}], [], case_assets.decision_hosts(events))
    assert [a["name"] for a in assets].count("lapt-1") == 1
    assert [a["name"] for a in assets][-1] == "srv-web-01"


def test_a_sentence_an_opaque_id_or_an_answer_is_never_read_as_a_host() -> None:
    events = [
        _request("Confirm the owner", "the internet facing server"),
        _request("Confirm the id", "d08d26c6-e8ed-4e75-8669-a944b6b9a806"),
        _request("Confirm the version", "answered-host", status="answered"),
        _request("Confirm both", "web-1.example.com; 10.0.0.4 and db-2"),
    ]
    assert case_assets.decision_hosts(events) == ["web-1.example.com", "10.0.0.4", "db-2"]


def test_the_decided_hosts_are_capped() -> None:
    events = [_request("Confirm all", ", ".join(f"host-{n}" for n in range(30)))]
    assert len(case_assets.decision_hosts(events)) == case_assets.MAX_DECISION_HOSTS


def test_a_decided_host_resolves_like_an_issue_named_row() -> None:
    assert case_assets.PROVENANCE_DECISION in case_assets._NAMED_PROVENANCES


def test_an_open_request_about_a_non_member_host_holds_the_unaffected_close() -> None:
    events = [_request("Confirm the server is patched", "srv-web-01")]
    assert close.unweighed_hosts(events, _verdicts(LAPTOPS)) == ["srv-web-01"]


def test_an_answered_request_or_one_about_a_member_does_not_hold_it() -> None:
    answered = [
        _request("Confirm the server is patched", "srv-web-01"),
        _request("Confirm the server is patched", None, status="answered", minutes=5),
    ]
    assert close.unweighed_hosts(answered, _verdicts(LAPTOPS)) == []
    about_member = [_request("Confirm the version", "LAPT-3")]
    assert close.unweighed_hosts(about_member, _verdicts(LAPTOPS)) == []
    assert close.unweighed_hosts([], _verdicts(LAPTOPS)) == []
