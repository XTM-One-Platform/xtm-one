# SPDX-License-Identifier: Apache-2.0

"""get_github_job_logs names a failed test when the job was cancelled before pytest printed its report (#7525).

In a merge group the first red job cancels the others: a shard that already holds a failed
test then has only the live ``pytest -v`` line for it, neither ``FAILURES`` nor a short summary.
"""

from __future__ import annotations

import time

import pytest

from app.integrations import ci_logs

CANCELLED = "##[error]The operation was canceled."
TEST = "tests/test_a.py::test_b"


def _log(*lines: str, end: str = CANCELLED) -> str:
    return "\n".join(["##[group]Run pytest", "pytest -v", "##[endgroup]", *lines, end, ""])


def _answer(log: str, *, failures_only: bool = True) -> str:
    out = ci_logs.job_log_answer(log, title="job", failures_only=failures_only)
    assert out is not None
    return out


def _findings(log: str) -> list[str]:
    return [line for _, lines in ci_logs.summarize(log).findings for line in lines]


LIVE = {
    "xdist-failed": f"[gw2] [ 23%] FAILED {TEST} ",
    "xdist-error": f"[gw2] [ 23%] ERROR {TEST} ",
    "xdist-count": f"[gw2] [ 12/300] FAILED {TEST} ",
    "xdist-no-progress": f"[gw2] FAILED {TEST} ",
    "plain-failed": f"{TEST} FAILED                                  [  3%]",
    "plain-error": f"{TEST} ERROR [  3%]",
    "plain-count": f"{TEST} FAILED [ 12/300]",
    "plain-no-progress": f"{TEST} FAILED",
    "plain-inherited": f"{TEST} <- tests/base.py FAILED [  3%]",
}


@pytest.mark.parametrize("form", sorted(LIVE))
@pytest.mark.parametrize("failures_only", [True, False], ids=["failures-only", "default"])
def test_a_test_that_failed_before_the_cancellation_is_named(form: str, failures_only: bool) -> None:
    log = _log("tests/test_a.py::test_ok PASSED [  1%]", LIVE[form])
    assert LIVE[form].rstrip() in _findings(log)
    findings = _answer(log, failures_only=failures_only).split("--- findings", 1)[1]
    assert LIVE[form].rstrip() in findings.splitlines()


@pytest.mark.parametrize(
    "test",
    [
        "tests/test_a.py::test_b[a b]",
        "tests/test_a.py::test_b[was PASSED]",
        "tests/test_a.py::test_b[error: 401 - no]",
        "tests/test_a.py::TestC::test_b[x] y]",
    ],
    ids=["space", "outcome-word", "error-word", "bracket"],
)
def test_a_failed_test_is_read_whole_whatever_its_parameters_hold(test: str) -> None:
    for line in (f"[gw0] [  5%] FAILED {test}", f"{test} FAILED [  5%]"):
        assert _findings(_log(line)) == [line]
        # The id is read whole, so the short summary of the same test is recognised.
        assert _findings(_log(line, f"FAILED {test} - assert 1 == 2")) == [f"FAILED {test} - assert 1 == 2"]


@pytest.mark.parametrize("form", ["xdist-failed", "plain-failed", "plain-inherited"])
@pytest.mark.parametrize("reason", [" - assert 1 == 2", ""], ids=["reason", "no-reason"])
def test_a_finished_run_names_the_test_once_by_its_short_summary(form: str, reason: str) -> None:
    log = _log(
        LIVE[form],
        "=================================== FAILURES ===================================",
        "____________________________________ test_b ____________________________________",
        "E       assert 1 == 2",
        "=========================== short test summary info ============================",
        f"FAILED {TEST}{reason}",
        "========================= 1 failed in 0.12s ==========================",
        end="##[error]Process completed with exit code 1.",
    )
    out = _answer(log)
    assert out.count(TEST) == 1
    assert f"FAILED {TEST}{reason}" in out.splitlines()


@pytest.mark.parametrize("name", [f"ERROR {TEST}", f"ERROR at setup of {TEST}"], ids=["released", "with-phase"])
def test_a_setup_error_is_named_once_by_its_short_summary(name: str) -> None:
    log = _log(
        LIVE["xdist-error"],
        "=========================== short test summary info ============================",
        f"{name} - RuntimeError: no database",
        "========================= 1 error in 0.12s ==========================",
        end="##[error]Process completed with exit code 1.",
    )
    assert _answer(log).count(TEST) == 1


def test_a_test_whose_name_starts_another_one_is_still_named() -> None:
    log = _log(LIVE["xdist-failed"], f"FAILED {TEST}_other - assert 1 == 2")
    assert LIVE["xdist-failed"].rstrip() in _findings(log)


def test_a_test_printed_twice_is_named_once() -> None:
    assert _findings(_log(LIVE["xdist-failed"], LIVE["plain-failed"])) == [LIVE["xdist-failed"].rstrip()]


NOT_FAILED = [
    f"{form.format(test=test, outcome=outcome)}"
    for test in ("tests/test_a.py::test_b[FAILED x]", "tests/test_a.py::test_b[error: ERROR 401]")
    for outcome in ("PASSED", "SKIPPED", "XFAIL", "XPASS", "RERUN")
    for form in ("[gw1] [ 31%] {outcome} {test} ", "[gw1] {outcome} {test} ", "{test} {outcome} [ 31%]")
] + [
    # A test about to run, and a skip or xfail that says why.
    "tests/test_a.py::test_b[FAILED x] ",
    "tests/test_a.py::test_b[error: ERROR 401] ",
    "tests/test_a.py::test_b[error: x] SKIPPED (the last run FAILED) [ 31%]",
    "tests/test_a.py::test_b XFAIL (known ERROR) [ 31%]",
]


@pytest.mark.parametrize("line", NOT_FAILED, ids=[str(i) for i in range(len(NOT_FAILED))])
def test_a_test_that_did_not_fail_is_left_out(line: str) -> None:
    summary = ci_logs.summarize(_log(line))
    assert summary.findings == []
    assert [block for _, block in summary.blocks] == [[CANCELLED]]


def test_a_test_that_passed_on_its_rerun_is_no_failure() -> None:
    # pytest-rerunfailures writes RERUN for an attempt it runs again, FAILED only for the last one.
    rerun = f"[gw1] [ 31%] RERUN {TEST} "
    assert _findings(_log(rerun, f"[gw1] [ 31%] PASSED {TEST} ")) == []
    assert _findings(_log(rerun, LIVE["xdist-failed"])) == [LIVE["xdist-failed"].rstrip()]


def test_a_captured_run_inside_the_report_is_no_live_failure() -> None:
    log = _log(
        "=================================== FAILURES ===================================",
        "----------------------------- Captured stdout call -----------------------------",
        "inner/test_x.py::test_y FAILED [100%]",
    )
    assert _findings(log) == []
    assert "inner/test_x.py::test_y FAILED [100%]" in _answer(log)


def test_live_lines_never_push_out_a_finding_with_its_reason() -> None:
    live = [f"[gw0] [ 10%] FAILED tests/test_a.py::test_{i} " for i in range(500)]
    reason = "app/a.py:12: error: Incompatible return value type  [return-value]"
    out = _answer(_log(*live) + _log(reason, end="##[error]Process completed with exit code 1."))
    assert reason in out.splitlines()
    assert "tests/test_a.py::test_0" in out
    assert "more finding line(s) not shown" in out
    assert len(out) <= ci_logs.MAX_SUMMARY_CHARS + 300


@pytest.mark.parametrize(
    "line",
    [
        "SHA256 digest of downloaded artifact is abc",
        "SHA512 digest is abc",
        "AES256 key loaded",
        "RFC7231 says so",
    ],
)
def test_a_line_that_only_starts_like_a_rule_is_no_finding(line: str) -> None:
    for log in (line, _log(line), _log(line, "", "next line of the step")):
        assert ci_logs.summarize(log).findings == []


def test_a_ruff_rule_line_is_a_finding_with_and_without_its_fix_marker() -> None:
    lines = ["E501 Line too long (190 > 180)", " --> app/y.py:12:181", "F401 [*] `os` imported but unused"]
    assert _findings(_log(*lines, "  --> app/my file.py:1:8"))[:3] == lines


def test_a_ruff_rule_line_cut_before_its_location_counts_once_ruff_is_recognised() -> None:
    first = ["E501 Line too long (190 > 180)", " --> app/y.py:12:181"]
    assert _findings(_log(*first, "   |", "F821 Undefined name `x`")) == [*first, "F821 Undefined name `x`"]


def test_the_patterns_stay_linear_on_a_long_line() -> None:
    size = ci_logs.MAX_SCAN_LINE_CHARS - 100
    hostile = [
        "[gw0] [  1%] FAILED " + "a::" * (size // 3),
        "a.py::t[" + "] " * (size // 2) + "FAILED",
        "a.py::t[x]" + " " * size + "FAILED x",
        "a." * (size // 2) + "ERROR",
        "E501 --> " + ":1" * (size // 2),
    ]
    started = time.perf_counter()
    for line in hostile * 20:
        ci_logs._live_failure(line)
        ci_logs._is_ruff_rule(["E501 x", line], 0, ruff_ran=False)
    assert time.perf_counter() - started < 5
