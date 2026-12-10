# SPDX-License-Identifier: Apache-2.0

"""#4671 item 5: /api/v1/activity/stats and /api/v1/roi name the time of each phase in one log line.

Both read over 1 s on ctem.one with no phase log (2.40 to 2.98 s, p90 1.37 s): the fix is chosen
from what these lines show, so each read keeps writing them.
"""

from __future__ import annotations

import inspect
import logging

import pytest

from app.api.v1 import activity, roi
from app.core.phase_log import PhaseLog


def test_a_phase_log_names_each_phase_and_the_total(caplog: pytest.LogCaptureFixture) -> None:
    phases = PhaseLog("Activity stats (user, all)")
    phases.lap("agents")
    phases.lap("runs")
    phases.lap("runs")
    with caplog.at_level(logging.INFO, logger="test.phase_log"):
        phases.log(logging.getLogger("test.phase_log"), "3 agents")
    line = caplog.records[-1].getMessage()
    assert line.startswith("Activity stats (user, all) in ")
    assert "agents " in line and "runs " in line and line.endswith("(3 agents)")
    assert list(phases.laps) == ["agents", "runs"]


def test_the_activity_stats_read_logs_its_phases() -> None:
    source = inspect.getsource(activity.dashboard_stats)
    assert "PhaseLog(" in source and "_phases.log(logger)" in source
    for phase in ("agents", "runs", "agent_list", "agent_counts", "agent_last_runs", "agent_chats"):
        assert f'_phases.lap("{phase}")' in source
    for phase in ("agent_summaries", "top_users", "top_channels"):
        assert f'_phases.lap("{phase}")' in source


def test_the_last_run_per_agent_is_one_distinct_on_read_of_the_columns_shown() -> None:
    """#4671 item 5: ``agent_summaries`` was 0.3 to 2.4 s on ctem.one, a window ranking every run
    of every agent with its whole row. The last run is read with DISTINCT ON along the
    ``(agent_id, created_at)`` index, the five columns the summary shows and nothing else."""
    source = inspect.getsource(activity.dashboard_stats)
    assert "row_number()" not in source
    assert ".distinct(AssignmentRun.agent_id)" in source
    assert "AssignmentRun.created_at.desc(), AssignmentRun.id.desc()" in source


def test_the_roi_report_logs_its_phases() -> None:
    report = inspect.getsource(roi.get_roi_report)
    figures = inspect.getsource(roi._with_ledger_figures)
    assert "PhaseLog(" in report and report.count("phases=phases") == 3
    for phase in ("viewer", "figures", "audit", "labels"):
        assert f'phases.lap("{phase}")' in figures
    assert "phases.log(logger)" in figures
