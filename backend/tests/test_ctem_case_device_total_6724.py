# SPDX-License-Identifier: Apache-2.0

"""#6724: one device total per case, and the devices listed beside it in a group of their own (pure rules)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.cases import case_asset_table as table
from app.services.ctem.cases import case_owner as owner_of
from app.services.ctem.reporting import case_consistency as consistency

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
LATE = (NOW - timedelta(days=1)).isoformat()
FIX = "24.22.1"
BELOW = {"versions": ["24.16.0"], "status": "below_fixed"}
FIXED = {"versions": [FIX], "status": "fixed", "affected": False}


def _asset(name: str, **over: Any) -> dict[str, Any]:
    asset_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, name))
    return {"name": name, "asset_id": asset_id, "in_inventory": True, "provenance": "issue", **over}


def _joined(name: str, **over: Any) -> dict[str, Any]:
    return _asset(name, joined_from="inventory", **{**BELOW, **over})


def _ran_on(name: str, **over: Any) -> dict[str, Any]:
    return _asset(name, provenance="decision", **over)


def _finding(name: str, **over: Any) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, name)),
        "source_provider": "defender",
        "asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, name)),
        "asset_name": name,
        "state": "open",
        "software": "Node.js",
        "installed_version": "24.16.0",
        "last_seen_at": LATE,
        "first_seen_at": LATE,
        **over,
    }


def _fold(*assets: dict[str, Any], **over: Any) -> dict[str, Any]:
    affected = {"assets": list(assets), **over.pop("affected", {})}
    return table.fold(
        affected=affected,
        findings=over.pop("findings", []),
        products=[("Node.js", FIX)],
        case_fixed_version=FIX,
        now=NOW,
        **over,
    )


def _sizes(out: dict[str, Any]) -> tuple[int, int, int, int]:
    return out["total"], out["to_act_on"], out["added"]["total"], out["added"]["to_act_on"]


def test_the_total_is_the_devices_of_the_case_and_the_added_ones_are_counted_apart() -> None:
    members = [_asset("m-1", **BELOW), _asset("m-2", **FIXED), _asset("m-3", **FIXED)]
    out = _fold(*members, _joined("j-1"), _joined("j-2"))
    assert _sizes(out) == (3, 1, 2, 2)
    assert (out["member_count"], out["joined_count"]) == (3, 2)
    assert sum(out["state_counts"].values()) == 3 and out["added"]["state_counts"]["exposed"] == 2
    assert (out["affected_count"], out["not_affected_count"], out["added"]["affected_count"]) == (1, 2, 2)
    assert {r["name"]: r["on_case"] for r in out["rows"]} == {
        "m-1": True,
        "m-2": True,
        "m-3": True,
        "j-1": False,
        "j-2": False,
    }
    # The ticket and the total read the same members.
    scope = versions.ticket_scope_of({"assets": [*members, _joined("j-1"), _joined("j-2")]})
    assert scope["names"] == ["m-1"] and scope["joined"] == ["j-1", "j-2"]
    assert consistency.table_contradictions(out) == ([], {})


def test_the_closing_line_names_the_two_groups() -> None:
    out = _fold(_asset("m-1", **BELOW), _asset("m-2", **FIXED), _joined("j-1"), _joined("j-2"))
    assert out["closing"]["text"] == (
        f"Closes when 1 device is at or above Node.js {FIX}. "
        "The close also waits for 2 devices not on this case: 2 the inventory reads below the fix."
    )
    assert out["closing"]["counts"]["exposed"] == 1 and out["closing"]["added_holding"] == 2


def test_a_case_with_nothing_left_never_says_it_closes_while_an_added_device_holds_it() -> None:
    out = _fold(_asset("m-1", **FIXED), _joined("j-1"))
    assert out["closing"]["text"] == (
        "Every device of the case is fixed, not affected or accepted. "
        "The close also waits for 1 device not on this case: 1 the inventory reads below the fix."
    )
    assert consistency.table_contradictions(out) == ([], {})
    alone = _fold(_asset("m-1", **FIXED))
    assert alone["closing"]["text"].endswith("the case closes at its next check.")
    assert alone["added"]["total"] == 0 and alone["closing"]["added_holding"] == 0


@pytest.mark.parametrize(
    ("state", "holding", "said"),
    [
        ("open", 1, "The close also waits for 1 device not on this case: 1 a finding is still open on."),
        ("fixed", 0, "the case closes at its next check."),
    ],
)
def test_a_device_only_a_finding_names_holds_the_close_while_it_is_open(state: str, holding: int, said: str) -> None:
    finding = _finding("elsewhere", state=state, installed_version=FIX, fixed_at=LATE if state == "fixed" else None)
    out = _fold(_asset("m-1", **FIXED), findings=[finding])
    assert _sizes(out)[:3] == (1, 0, 1)
    assert next(r for r in out["rows"] if r["name"] == "elsewhere")["added_by"] == "finding"
    assert out["closing"]["added_holding"] == holding and out["closing"]["text"].endswith(said)
    # What a source reports open is said whatever the group, and each group says its part.
    assert out["open_at_source"] == out["added"]["open_at_source"] == holding


def test_a_host_only_a_validation_ran_on_is_listed_apart_and_does_not_hold_the_close() -> None:
    out = _fold(_asset("m-1", **FIXED), _ran_on("lab-1", **BELOW))
    assert _sizes(out) == (1, 0, 1, 1)
    assert next(r for r in out["rows"] if r["name"] == "lab-1")["added_by"] == "validation"
    assert out["closing"]["added_holding"] == 0
    assert out["closing"]["text"] == (
        "Every device of the case is fixed, not affected or accepted: the case closes at its next check. "
        "1 device not on this case does not hold the close."
    )
    assert consistency.table_contradictions(out) == ([], {})


def test_an_added_device_an_issue_then_names_joins_the_case() -> None:
    assert _sizes(_fold(_asset("m-1", **BELOW), _joined("dev-2"))) == (1, 1, 1, 1)
    assert _sizes(_fold(_asset("m-1", **BELOW), _asset("dev-2", **BELOW))) == (2, 2, 0, 0)


@pytest.mark.parametrize(
    ("assets", "findings", "sizes"),
    [
        pytest.param([_ran_on("lab-1"), _joined("j-1")], [], (1, 1), id="hosts-a-validation-ran-on"),
        pytest.param([_joined("j-1")], [_finding("f-1")], (1, 1), id="devices-its-findings-sit-on"),
        pytest.param([_joined("j-1"), _joined("j-2")], [], (2, 0), id="devices-the-inventory-adds"),
    ],
)
def test_a_case_whose_issues_name_no_device_is_about_its_rows(
    assets: list[dict[str, Any]], findings: list[dict[str, Any]], sizes: tuple[int, int]
) -> None:
    out = _fold(*assets, findings=findings)
    assert (out["total"], out["added"]["total"]) == sizes and out["member_count"] == 0
    head = table.with_head_counts({"asset_table": out, "asset_count": None, "asset_count_source": "unknown"})
    assert (head["asset_count"], head["asset_count_source"]) == (sizes[0], "asset_table")
    hidden = table.with_head_counts({"asset_table": out, "asset_count": None, "aggregates_restricted": True})
    assert hidden["asset_count"] is None
    # #2225: a head that counts every device running the product says so, and stays the running versions' count.
    running = table.with_head_counts({"asset_table": out, "asset_count": 9, "asset_count_source": "inventory"})
    assert (running["asset_count"], running["asset_count_source"]) == (9, "inventory")


def test_past_the_cap_the_added_group_says_it_was_not_read() -> None:
    answer = {"assets": [_asset("m-1")], "asset_count": 8, "more_assets": 7}
    read = versions.join_patch_assets(answer, {"other": {"asset_id": "x", **BELOW}})
    out = _fold(affected=read)
    assert out["total"] == 8 and out["not_listed"] == 7 and out["to_act_on"] == 8
    assert out["added"]["total"] == 0 and out["added"]["unread"] is True
    assert _fold(_asset("m-1"))["added"]["unread"] is False


@pytest.mark.parametrize(("more", "covers"), [(1, "it"), (7, "them")])
def test_a_risk_accepted_on_the_case_covers_its_devices_past_the_cap(more: int, covers: str) -> None:
    affected = {"asset_count": 1 + more, "more_assets": more}
    accepted = {"case_state": "accepted_risk", "all_accepted": True}
    out = _fold(_asset("m-1", **BELOW), affected=affected, **accepted)
    assert (out["total"], out["not_listed"], out["to_act_on"]) == (1 + more, more, 0)
    assert out["closing"]["text"].endswith(f"not listed in this table, the acceptance covers {covers} too.")
    # An acceptance of the listed device alone covers none of them.
    alone = _fold(_asset("m-1", **BELOW), affected=affected, accepted_assets=["m-1"])
    assert (alone["rows"][0]["state"], alone["to_act_on"]) == ("accepted", more)


def test_the_added_devices_past_the_cap_are_none_of_the_case(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(versions, "MAX_ASSETS", 2)
    more = {f"j-{i}": {"asset_id": str(uuid.uuid5(uuid.NAMESPACE_DNS, f"j-{i}")), **BELOW} for i in range(3)}
    read = versions.join_patch_assets({"assets": [_asset("m-1", **BELOW)], "asset_count": 1}, more)
    out = _fold(affected=read)
    assert _sizes(out) == (1, 1, 3, 3) and out["not_listed"] == 0
    assert out["added"]["more"] == 2 and out["joined_count"] == 3 and out["closing"]["added_holding"] == 3


def test_a_risk_accepted_on_the_case_covers_none_of_the_added_devices() -> None:
    out = _fold(
        _asset("m-1", **BELOW),
        _joined("j-1"),
        _ran_on("lab-1", **BELOW),
        findings=[_finding("f-1")],
        case_state="accepted_risk",
        all_accepted=True,
        accepted_until="2027-03-20T00:00:00+00:00",
    )
    assert {r["name"]: r["state"] for r in out["rows"]} == {
        "m-1": "accepted",
        "j-1": "exposed",
        "f-1": "exposed",
        "lab-1": "exposed",
    }
    assert _sizes(out) == (1, 0, 3, 3)
    assert "1 device outside the accepted risk runs below the fix" in out["closing"]["text"]
    assert "2 devices not on this case still to act on: the acceptance does not cover them." in out["closing"]["text"]


def test_a_closed_case_over_an_open_finding_of_an_added_device_still_says_so() -> None:
    out = _fold(_asset("m-1", **FIXED), findings=[_finding("f-1")], case_state="resolved")
    assert out["state_conflict"] is True and out["open_at_source"] == 1
    assert out["closing"]["text"].endswith(" 1 device not on this case is still to act on.")
    assert "waits" not in out["closing"]["text"]


@pytest.mark.parametrize(
    ("member", "left", "said"),
    [
        (FIXED, 0, "Every device of the case is fixed, not affected or accepted: the case is closed."),
        (BELOW, 1, "The case is closed, but 1 device of the case is still to act on."),
    ],
)
def test_a_closed_case_never_says_it_will_close(member: dict[str, Any], left: int, said: str) -> None:
    beside = _fold(_asset("m-1", **member), _joined("j-1"), case_state="resolved")
    assert beside["closing"]["text"] == f"{said} 1 device not on this case is still to act on."
    assert (beside["closing"]["closed"], beside["closing"]["case_left"]) == (True, left)
    assert consistency.table_contradictions(beside) == ([], {})
    alone = _fold(_asset("m-1", **member), case_state="resolved")
    assert alone["closing"]["text"] == said
    still_open = _fold(_asset("m-1", **member))["closing"]
    assert (still_open["closed"], still_open["case_left"]) == (False, 0)


#: What the finding a source dropped says of versions: nothing, or the one it was found on and its fix.
ON_FINDING = [{"installed_version": None}, {"installed_version": "24.16.0", "fixed_version": FIX}]


@pytest.mark.parametrize("ended", ["ignored", "deleted"])
@pytest.mark.parametrize("kind", [None, "restore_control"])
@pytest.mark.parametrize("said_on", ON_FINDING)
def test_a_closed_case_leaves_nothing_to_act_on_where_its_source_dropped_the_finding(
    ended: str, kind: str | None, said_on: dict[str, Any]
) -> None:
    """#6858: the source dropped the finding and the case closed on it: said as it is, never as work left nor a fix."""

    def fold(*assets: dict[str, Any], **over: Any) -> dict[str, Any]:
        dropped = _finding("d-1", state=ended, **said_on)
        return _fold(*assets, findings=[dropped], remediation_kind=kind, **over)

    said = "The source ignored or deleted the finding on 1 device: nothing proves it fixed there."
    out = fold(case_state="resolved")
    row = out["rows"][0]
    assert (row["state"], row["state_reason"]) == ("no_data", f"defender {ended} the finding, no fix is proven")
    assert row["running_versions"] == [] and _sizes(out) == (1, 0, 0, 0)
    assert (out["closing"]["case_left"], out["closing"]["case_dropped"]) == (0, 1)
    assert out["closing"]["text"] == f"The case is closed. {said}"
    assert consistency.table_contradictions(out, remediation_kind=kind) == ([], {})
    # Beside the case it is not left to act on either, and an open case still waits for it.
    beside = fold(_asset("m-1", **BELOW), case_state="resolved")
    assert _sizes(beside)[2:] == (1, 0) and "not on this case" not in beside["closing"]["text"]
    still_open = fold()
    assert _sizes(still_open) == (1, 1, 0, 0) and still_open["closing"]["case_dropped"] == 0


@pytest.mark.parametrize("ended", ["ignored", "deleted"])
def test_a_dropped_finding_never_hides_what_the_inventory_or_an_open_finding_reads(ended: str) -> None:
    """#6858: only the dropped finding stops counting: every other reading of the device keeps its word."""
    dropped = _finding("d-1", state=ended, fixed_version=FIX)
    read = _fold(_asset("d-1", **BELOW), findings=[dropped], case_state="resolved")
    assert read["rows"][0]["state"] == "exposed" and _sizes(read)[:2] == (1, 1)
    assert read["closing"]["case_dropped"] == 0
    on_fix = _fold(_asset("d-1", **FIXED), findings=[dropped])["rows"][0]
    assert (on_fix["state"], on_fix["running_versions"]) == ("fixed", [f"Node.js {FIX}"])
    still = _finding("d-1", id=str(uuid.uuid4()), source_provider="tenable")
    assert _fold(findings=[dropped, still])["rows"][0]["state"] == "exposed"
    # What the inventory reads on the current record of a replaced one (#6688) is a reading of today.
    current = _fold(findings=[{**dropped, "inventory_version": True}])["rows"][0]
    assert current["state"] == "exposed" and current["running_versions"] == ["Node.js 24.16.0"]


@pytest.mark.parametrize("ended", ["ignored", "deleted"])
@pytest.mark.parametrize("dropped_first", [True, False])
def test_a_fixed_finding_beside_a_dropped_one_is_no_reading_below_the_fix(ended: str, dropped_first: bool) -> None:
    """#6858: one source, two findings on a device: the version the closed one was found on is not run today."""
    closed = _finding("d-1", id=str(uuid.uuid4()), state="fixed", fixed_version=FIX, fixed_at=LATE)
    dropped = _finding("d-1", state=ended, installed_version="24.17.0", fixed_version=FIX)
    row = _fold(findings=[dropped, closed] if dropped_first else [closed, dropped])["rows"][0]
    assert (row["state"], row["state_reason"]) == ("no_data", f"defender {ended} the finding, no fix is proven")
    assert _fold(findings=[closed])["rows"][0]["state"] == "fixed"


@pytest.mark.parametrize("said_on", ON_FINDING)
def test_a_closed_case_tells_what_is_left_from_what_its_source_dropped(said_on: dict[str, Any]) -> None:
    member = _asset("d-1")
    out = _fold(
        member,
        _asset("m-1", **BELOW),
        findings=[_finding("d-1", state="ignored", **said_on)],
        case_state="resolved",
    )
    assert _sizes(out)[:2] == (2, 1)
    assert out["closing"]["text"] == (
        "The case is closed, but 1 device of the case is still to act on. "
        "The source ignored or deleted the finding on 1 device: nothing proves it fixed there."
    )


@pytest.mark.parametrize(
    ("states", "decision"),
    [
        (["no_data"], "read the devices that are not on this case again"),
        (["fix_unknown"], "set the fixed version of the product for the devices that are not on this case"),
        (
            ["fix_unknown", "not_proven"],
            "set the fixed version of the product for the devices that are not on this case and lack one, "
            "and read the others again",
        ),
    ],
)
def test_the_decision_for_an_added_device_is_one_a_person_can_take(states: list[str], decision: str) -> None:
    rows = [{"state": "fixed", "on_case": True}, *({"state": s, "on_case": False, "joined": True} for s in states)]
    out = table.closing(rows)
    assert out["decision"] == decision and out["closable"] is False
    assert (out["added_unsettled"], out["added_fix_unknown"]) == (len(states), states.count("fix_unknown"))


def test_a_host_a_check_only_ran_on_never_holds_the_close() -> None:
    """#7484: the closing line says what a pass does; a host a check proved exposed is a device of the case."""
    out = table.fold(
        affected={"assets": [_asset("m-1"), _ran_on("lab-1")]},
        findings=[],
        remediation_kind="restore_control",
        now=NOW,
    )
    assert out["led_by_checks"] is True and _sizes(out) == (1, 1, 1, 1)
    assert out["closing"]["text"].endswith("1 device not on this case does not hold the close.")
    assert consistency.table_contradictions(out, remediation_kind="restore_control") == ([], {})


def test_an_agent_reads_the_same_total_with_both_groups_paged() -> None:
    out = _fold(*(_asset(f"m-{i:02}", **BELOW) for i in range(60)), *(_joined(f"j-{i:02}") for i in range(5)))
    read = table.for_agents({"asset_table": out})["asset_table"]
    beside = sum(1 for r in read["rows"] if not r["on_case"])
    assert len(read["rows"]) == table.AGENT_ROWS and read["total"] == 60
    assert read["more"] + (table.AGENT_ROWS - beside) == 60 and read["added"]["more"] + beside == 5
    assert out["more"] == out["added"]["more"] == 0


# --- the owner reason


def test_the_owner_reason_counts_the_devices_of_the_case_never_affected_ones() -> None:
    """A case of 6 devices, 2 of them fixed: nothing calls 6 devices affected."""
    old, new = (f"asset group: Laptops (6 of 6 {w})" for w in ("affected assets", "devices of the case"))
    assert owner_of.worded(old) == owner_of.worded(new) == new
    assert (
        owner_of.basis_of(old)
        == owner_of.basis_of(new)
        == {
            "kind": "asset_group",
            "name": "Laptops",
            "assets": 6,
            "affected": 6,
        }
    )
    assert owner_of.worded("set by hand (6 of 6 affected assets)") == "set by hand (6 of 6 affected assets)"
    assert owner_of.worded(None) is None
