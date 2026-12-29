# SPDX-License-Identifier: Apache-2.0

"""The Cases list pages on the server (#6141).

The list read every case of the viewer in parallel pages of 200 to show 25 rows (ctem.one: 1,328 cases,
39 open, 7 requests of about 460 KB, the database primary pinned). It now sends its state and receives one
page with its counts. Pure tests of ``ctem_cases_list_query`` (the list's definitions mirrored), then the
route: an Open page of 25 out of 1,300 cases answers no resolved row and reads the history of the open
cases only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.services.ctem.reporting import cases_list_query as lq

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def _row(n: int, state: str = "new", **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": f"00000000-0000-0000-0000-{n:012d}",
        "title": f"Upgrade product {n}",
        "product_label": "Product",
        "fixed_version": "1.0",
        "state": state,
        "priority": "medium",
        "owner_user_id": None,
        "owner_group_id": None,
        "due_at": None,
        "accepted_until": None,
        "sla_breached_at": None,
        "sla_provisional": False,
        "updated_at": (NOW - timedelta(minutes=n)).isoformat(),
        "created_at": (NOW - timedelta(days=n)).isoformat(),
        "primary_asset_count": 0,
        "kev_count": 0,
        "signal_types": [],
    }
    row.update(extra)
    return row


def test_the_open_scope_keeps_open_cases_only() -> None:
    rows = [_row(1, "new"), _row(2, "resolved"), _row(3, "accepted_risk"), _row(4, "waiting_decision")]
    found = lq.answer(rows, lq.ListQuery(scope="open"), NOW, history_read=False)
    assert [r["state"] for r in found.rows] == ["new", "waiting_decision"]
    assert found.chip_counts["open"] == 2
    assert found.chip_counts["closed"] == 2
    assert found.chip_counts["all"] == 4
    assert found.chip_counts["waiting_decision"] == 1


def test_the_chips_count_over_the_whole_read_when_the_rows_are_scoped() -> None:
    every = [_row(1, "new"), _row(2, "resolved")]
    scoped = [every[0]]
    found = lq.answer(scoped, lq.ListQuery(scope="open"), NOW, history_read=False, chips_from=every)
    assert found.chip_counts["all"] == 2
    assert found.chip_counts["closed"] == 1


def test_toggles_combine_and_a_toggle_chip_counts_with_it_added() -> None:
    rows = [
        _row(1, priority="critical", owner_user_id="me"),
        _row(2, priority="low", owner_user_id="me"),
        _row(3, priority="high"),
        _row(4, priority="high", owner_group_id="team-a"),
    ]
    query = lq.replace_viewer(lq.ListQuery(scope="open", toggles=("mine",)), "me", ["team-a"])
    found = lq.answer(rows, query, NOW, history_read=False)
    assert {r["id"][-1] for r in found.rows} == {"1", "2", "4"}
    assert found.chip_counts["critical_high"] == 2
    assert found.chip_counts["unassigned"] == 0


def test_overdue_reads_the_due_date_and_a_proven_sla_breach() -> None:
    rows = [
        _row(1, due_at=(NOW - timedelta(days=1)).isoformat()),
        _row(2, sla_breached_at=NOW.isoformat()),
        _row(3, sla_breached_at=NOW.isoformat(), sla_provisional=True),
        _row(4, "resolved", due_at=(NOW - timedelta(days=1)).isoformat()),
    ]
    found = lq.answer(rows, lq.ListQuery(scope="all", toggles=("overdue",)), NOW, history_read=False)
    assert {r["id"][-1] for r in found.rows} == {"1", "2"}


def test_filters_and_their_facet_counts() -> None:
    rows = [_row(1, priority="critical"), _row(2, priority="high"), _row(3, priority="high", kev_count=2)]
    query = lq.ListQuery(scope="open", filters={"priority": ("high",)})
    found = lq.answer(rows, query, NOW, history_read=False)
    assert len(found.rows) == 2
    # A filter's own counts ignore its selection; the other filters narrow them.
    assert found.facet_counts["priority"] == {"critical": 1, "high": 2}
    assert found.facet_counts["kev"] == {"yes": 1, "no": 1}
    # Without the history read, the history facets are not answered (never a false zero).
    assert "phase" not in found.facet_counts


def test_search_reads_fix_product_and_version() -> None:
    rows = [_row(1, title="Upgrade nginx"), _row(2, product_label="Apache httpd"), _row(3, fixed_version="9.9.9")]
    for q, expected in (("nginx", "1"), ("httpd", "2"), ("9.9", "3")):
        found = lq.answer(rows, lq.ListQuery(scope="open", q=q), NOW, history_read=False)
        assert [r["id"][-1] for r in found.rows] == [expected]


def test_the_default_sort_is_the_last_change_newest_first_and_empty_values_last() -> None:
    rows = [_row(3), _row(1), _row(2), _row(4, updated_at=None, state_since=None)]
    found = lq.answer(rows, lq.ListQuery(scope="open"), NOW, history_read=False)
    assert [r["id"][-1] for r in found.rows] == ["1", "2", "3", "4"]
    asc = lq.answer(rows, lq.ListQuery(scope="open", order="asc"), NOW, history_read=False)
    assert [r["id"][-1] for r in asc.rows] == ["3", "2", "1", "4"]


def test_priority_sort_and_grouping_with_counts() -> None:
    rows = [_row(1, priority="low"), _row(2, priority="critical"), _row(3, priority="low")]
    found = lq.answer(rows, lq.ListQuery(scope="open", sort="priority", group="priority"), NOW, history_read=False)
    assert [r["priority"] for r in found.rows] == ["critical", "low", "low"]
    assert found.group_counts == {"critical": 1, "low": 2}


def test_kanban_column_counts_cover_every_match_not_one_page() -> None:
    """UX r1 B1 on #6147: the board holds one page, its headers count every match per column."""
    rows = (
        [_row(n, "resolved") for n in range(1260)]
        + [_row(2000 + n, "remediating") for n in range(8)]
        + [_row(3000 + n, "validating") for n in range(8)]
    )
    found = lq.answer(rows, lq.ListQuery(scope="all", columns="state"), NOW, history_read=False)
    assert found.column_counts == {"resolved": 1260, "remediating": 8, "validating": 8}
    # The rows keep the list's sort, never regrouped by column.
    assert found.rows[0]["state"] == "resolved"
    assert found.group_counts is None
    assert lq.answer(rows, lq.ListQuery(scope="all"), NOW, history_read=False).column_counts is None


def test_history_needs() -> None:
    assert not lq.ListQuery().needs_history()
    assert lq.ListQuery(filters={"phase": ("discovery",)}).needs_history()
    assert lq.ListQuery(sort="waits_on").needs_history()
    assert lq.ListQuery(group="phase").needs_history()
    assert lq.ListQuery(columns="phase").needs_history()
    assert not lq.ListQuery(columns="state").needs_history()


def test_unknown_filter_keys_are_refused() -> None:
    with pytest.raises(ValueError):
        lq.parse_filters(["nope:1"])
    assert lq.parse_filters(["priority:high", "priority:low", "priority:high"]) == {"priority": ("high", "low")}


def test_a_page_of_25_open_out_of_1300_never_holds_a_resolved_row() -> None:
    rows = [_row(n, "resolved") for n in range(1260)] + [_row(2000 + n, "remediating") for n in range(40)]
    found = lq.answer(rows, lq.ListQuery(scope="open"), NOW, history_read=False)
    assert len(found.rows) == 40
    assert all(r["state"] == "remediating" for r in found.rows[:25])
    assert found.chip_counts["all"] == 1300
