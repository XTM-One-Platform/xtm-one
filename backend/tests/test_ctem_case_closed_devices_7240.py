# SPDX-License-Identifier: Apache-2.0

"""#7240: a device the case already closed is settled, and the closing line says what really ends the open ones."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCaseIssue
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import cases_store as store
from app.services.ctem.cases import member_ends
from app.services.ctem.reporting import case_consistency as consistency
from app.services.ctem.reporting import cases_list_query as list_query
from app.services.ctem.scoping import control_signals
from tests.test_ctem_cases_api import _case, _view, api  # noqa: F401  (the shared fixture)

CLOSED_AT = "2026-12-20T09:30:00+00:00"
OFFLINE = "silent_everywhere: no source has seen the device"


def _issues(total: int, still_open: int) -> list[dict[str, Any]]:
    return [
        {
            "source": "signal",
            "external_id": str(uuid.UUID(int=i + 1)),
            "assets": [f"host-{i:03}"],
            "open": i < still_open,
        }
        for i in range(total)
    ]


def _fold(
    issues: list[dict[str, Any]],
    *validations: dict[str, Any],
    kind: str = "restore_coverage",
    state: str = "remediating",
    ends_by: str | None = None,
    findings: tuple[dict[str, Any], ...] = (),
    **over: Any,
) -> dict[str, Any]:
    affected = versions.affected_assets(issues)
    for asset in affected["assets"]:
        if asset["open_issue_count"]:
            asset["ends_by"] = ends_by
        else:
            asset["closed_on_case"] = {"at": CLOSED_AT, "reason": OFFLINE}
    out = table.fold(
        affected=affected, findings=findings, validations=validations, remediation_kind=kind, case_state=state, **over
    )
    assert consistency.table_contradictions(
        out, case_state=state, validations=list(validations), remediation_kind=kind
    ) == ([], {})
    return out


def _failed(at: str, **over: Any) -> dict[str, Any]:
    return {"provider": "openaev", "result": "failed", "conclusive": True, "observed_at": at, "at": at, **over}


def _row(out: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in out["rows"] if r["name"] == name)


@pytest.mark.parametrize(
    ("kind", "total", "left"), [("restore_control", 25, 1), ("restore_coverage", 29, 2), ("manual", 3, 2)]
)
def test_only_the_devices_still_open_are_to_act_on(kind: str, total: int, left: int) -> None:
    out = _fold(_issues(total, left), kind=kind)
    assert (out["total"], out["to_act_on"], out["affected_count"]) == (total, left, left)
    assert out["state_counts"]["closed"] == total - left
    assert (
        out["closing"]["text"] == f"Closes when a check clears {left} device{'s' if left > 1 else ''} still to check."
    )


def test_a_device_closed_as_offline_says_why_and_never_fixed() -> None:
    row = _row(_fold(_issues(2, 1)), "host-001")
    assert (row["state"], row["state_at"], row["affected"]) == ("closed", CLOSED_AT, False)
    assert OFFLINE in row["state_reason"] and "fixed" not in row["state_reason"]


def test_a_case_with_no_open_device_never_says_every_device_is_fixed() -> None:
    out = _fold(_issues(2, 0))
    assert out["to_act_on"] == 0 and out["closing"]["text"] == "No device of the case is left to act on."


def test_a_newer_failed_check_wins_and_an_older_one_does_not() -> None:
    newer = _fold(_issues(2, 1), _failed("2026-12-21T10:00:00+00:00", run_order=["host-001"]))
    assert _row(newer, "host-001")["state"] == "exposed" and newer["to_act_on"] == 2
    older = _fold(_issues(2, 1), _failed("2026-12-19T10:00:00+00:00", run_order=["host-001"]))
    assert _row(older, "host-001")["state"] == "closed" and older["to_act_on"] == 1


def test_a_failed_check_wins_over_a_close_with_no_date() -> None:
    affected = versions.affected_assets(_issues(1, 0))
    check = _failed("2026-12-19T10:00:00+00:00", run_order=["host-000"])
    out = table.fold(affected=affected, findings=[], validations=[check], remediation_kind="restore_control")
    assert out["rows"][0]["state"] == "exposed"


def test_a_source_that_reports_it_open_wins() -> None:
    finding = {
        "id": "f1",
        "source_provider": "defender",
        "asset_name": "host-001",
        "state": "open",
        "last_seen_at": "2026-12-01T00:00:00+00:00",
    }
    out = _fold(_issues(2, 1), findings=(finding,))
    assert _row(out, "host-001")["state"] == "exposed" and out["to_act_on"] == 2


def test_a_device_with_an_issue_still_open_or_reopened_stays_to_act_on() -> None:
    issues = [*_issues(1, 0), {**_issues(1, 1)[0], "external_id": str(uuid.uuid4())}]
    out = _fold(issues)
    assert (out["total"], out["to_act_on"], out["rows"][0]["state"]) == (1, 1, "to_check")


@pytest.mark.parametrize(
    "hidden", [{"restricted": True}, {"source": "opencti", "open": True, "details_unavailable": True}]
)
def test_an_issue_this_reader_cannot_see_closes_no_device(hidden: dict[str, Any]) -> None:
    out = _fold([*_issues(3, 1), hidden])
    assert out["issues_hidden"] is True and out["to_act_on"] == 3 and out["state_counts"]["closed"] == 0


def test_past_the_cap_only_the_devices_still_open_wait() -> None:
    more = versions.MAX_ASSETS + 5
    settled = _fold(_issues(more, 2))
    assert (settled["total"], settled["not_listed"], settled["to_act_on"]) == (more, 5, 2)
    assert settled["closing"]["not_listed"] == 0
    waiting = _fold(_issues(more, versions.MAX_ASSETS + 1))
    assert waiting["to_act_on"] == versions.MAX_ASSETS + 1 and waiting["closing"]["not_listed"] == 1


@pytest.mark.parametrize("state", ["resolved", "accepted_risk", "mitigated_watching"])
def test_a_case_no_longer_worked_reads_as_before(state: str) -> None:
    # The case page serves every issue of such a case as closed (#5169).
    out = _fold(_issues(3, 0), state=state, all_accepted=state == "accepted_risk")
    assert out["state_counts"]["closed"] == 0
    assert {r["state"] for r in out["rows"]} == ({"accepted"} if state == "accepted_risk" else {"to_check"})


@pytest.mark.parametrize("kind", ["patch", "upgrade"])
def test_a_version_case_reads_as_before(kind: str) -> None:
    out = _fold(_issues(3, 1), kind=kind)
    assert out["state_counts"]["closed"] == 0 and out["to_act_on"] == 3


@pytest.mark.parametrize(
    ("ends_by", "text"),
    [
        ("evaluation", "Closes by itself when the daily inventory evaluation finds the gap ended on 2 devices."),
        (
            "control_read",
            "Closes when the read of the control no longer lists 2 devices and a validation confirms it.",
        ),
        ("validation", "Closes when a validation passes on 2 devices."),
        (None, "Closes when a check clears 2 devices still to check."),
    ],
)
def test_the_closing_line_names_what_ends_the_open_issues(ends_by: str | None, text: str) -> None:
    out = _fold(_issues(5, 2), ends_by=ends_by)
    assert out["closing"]["text"] == text
    assert out["closing"]["checks"][ends_by or "to_check"] == 2


def test_a_case_of_several_kinds_names_each_and_does_not_close_by_itself() -> None:
    affected = versions.affected_assets(_issues(3, 3))
    for asset, end in zip(affected["assets"], ("evaluation", "control_read", None), strict=True):
        asset["ends_by"] = end
    text = table.fold(affected=affected, findings=[], remediation_kind="manual", case_state="new")["closing"]["text"]
    assert text.startswith("Closes when the daily inventory evaluation finds the gap ended on 1 device and ")
    assert "no longer lists 1 device" in text and text.endswith("a check clears 1 device still to check.")


def _signal(path: str, key: str = "", **evidence: Any) -> Any:
    return SimpleNamespace(
        trigger_path=path, dedupe_key=key, subject_ref="host-000", subject_kind="asset", evidence=evidence, lens=None
    )


GAP = _signal("blind_spot", "blind_spot:asset:host-000")


def test_what_ends_a_member_follows_the_rules_that_close_it(monkeypatch: pytest.MonkeyPatch) -> None:
    coverage = SimpleNamespace(trigger_path="blind_spot", validation_plan=False, keys=["restore_coverage:x"])
    assert member_ends.member_end(coverage, GAP) == "evaluation"
    planned = SimpleNamespace(trigger_path="blind_spot", validation_plan=True, keys=[])
    assert member_ends.member_end(planned, GAP) == "validation"
    # A gap no rule decides, and one on a case the daily pass never reads.
    assert member_ends.member_end(coverage, _signal("blind_spot", "blind_spot:opencrq:evidence")) is None
    assert member_ends.member_end(SimpleNamespace(**{**vars(coverage), "trigger_path": "manual"}), GAP) is None
    key = f"{control_signals.CONTROL_KEY_PREFIX}sensor-health-inactive"
    control = SimpleNamespace(trigger_path="control_decay", validation_plan=False, keys=[key])
    monkeypatch.setattr(control_signals, "control_fix_of", lambda _s: SimpleNamespace(key=key))
    assert member_ends.member_end(control, _signal("control_decay")) == "control_read"
    # The read of a control says nothing of a coverage gap (#6544).
    assert member_ends.member_end(control, GAP) is None


def test_the_report_flags_a_closed_device_still_to_check() -> None:
    out = _fold(_issues(2, 1))
    old = {**_row(out, "host-001"), "state": "to_check", "affected": True}
    wrong = {**out, "rows": [_row(out, "host-000"), old]}
    assert consistency.table_contradictions(wrong, case_state="remediating")[1] == {
        "host-001": ["to_check_over_closed"]
    }
    lying = {**_row(out, "host-001"), "open_issue_count": 1}
    assert "closed_over_open_issue" in consistency.row_contradictions(lying)


def test_the_list_sorts_by_the_open_devices_of_an_open_case() -> None:
    row = {
        "state": "remediating",
        "remediation_kind": "restore_coverage",
        "asset_count": 29,
        "open_asset_count": 2,
    }
    now = datetime.now(UTC)
    assert list_query.sort_value("assets", row, now, {}) == 2
    for other in (
        {"state": "resolved"},
        {"remediation_kind": "patch"},
        {"aggregates_restricted": True},
        {"open_asset_count": None},
    ):
        assert list_query.sort_value("assets", {**row, **other}, now, {}) == 29


@pytest.mark.parametrize("order", ["desc", "asc"])
async def test_the_list_endpoint_orders_the_cases_by_their_open_devices(
    api: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    order: str,
) -> None:
    """The rows are sorted before the page gets its ``asset_count_source``: the order still follows the open devices."""
    # (devices still open, devices of the case, kind): a patch case keeps its total.
    wanted = [(2, 29, "restore_coverage"), (3, 5, "restore_coverage"), (0, 3, "restore_coverage"), (1, 1, "patch")]
    pairs, issues = [], []
    for n, (still_open, total, kind) in enumerate(wanted):
        case = _case(title=f"{still_open} of {total}", state="remediating", remediation_kind=kind)
        members = [
            CtemCaseIssue(case_id=case.id, source="opencti", external_id=f"vuln--{n}-{i}", open=i < still_open)
            for i in range(total)
        ]
        issues += [
            SourceIssue(source="opencti", external_id=m.external_id, name=m.external_id, assets=(f"host-{n}-{i}",))
            for i, m in enumerate(members)
        ]
        pairs.append((case, members))

    async def _list(_db: Any, **_options: Any) -> list[Any]:
        return list(pairs)

    monkeypatch.setattr(store, "list_cases", _list)
    api.views[str(api.user.id)] = _view(*issues)
    async with api.client as client:
        response = await client.get(
            "/api/v1/ctem-cases", params={"scope": "open", "list_sort": "assets", "list_order": order}
        )
    assert response.status_code == 200
    shown = [(c["open_asset_count"], c["asset_count"], c["asset_count_source"]) for c in response.json()["cases"]]
    largest_first = [(3, 5, "issues"), (2, 29, "issues"), (1, 1, "issues"), (0, 3, "issues")]
    assert shown == (largest_first if order == "desc" else largest_first[::-1])


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> list[Any]:
        return self._rows

    def all(self) -> list[Any]:
        return self._rows


class _Db:
    """Answers the two statements of the read, the signals then the closes."""

    def __init__(self, *answers: list[Any]) -> None:
        self.answers = list(answers)

    def begin_nested(self) -> _Db:
        return self

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, _statement: Any) -> _Result:
        return _Result(self.answers.pop(0))


async def test_the_read_dates_the_close_and_says_what_ends_the_rest() -> None:
    issues = _issues(2, 1)
    signal = SimpleNamespace(**{**vars(GAP), "id": uuid.UUID(issues[0]["external_id"])})
    at = datetime(2026, 12, 20, 9, 30, tzinfo=UTC)
    ref = f"signal:{issues[1]['external_id']}"
    closes = [(ref, at - timedelta(days=3), "first"), (ref, at, OFFLINE)]
    case = SimpleNamespace(
        id=uuid.uuid4(),
        state="remediating",
        remediation_kind="restore_coverage",
        trigger_path="blind_spot",
        validation_plan=False,
        keys=[],
    )
    affected = versions.affected_assets(issues)
    await table._mark_members(_Db([signal], closes), case, issues, affected)  # type: ignore[arg-type]
    by_name = {a["name"]: a for a in affected["assets"]}
    assert by_name["host-000"]["ends_by"] == "evaluation"
    assert by_name["host-001"]["closed_on_case"] == {"at": CLOSED_AT, "reason": OFFLINE}
