"""``scripts/batch_pytest.py``: test files in pytest processes of at most N, JUnit reports merged (#6190)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from defusedxml.ElementTree import parse

from scripts import batch_pytest


def test_the_plan_splits_options_from_targets_and_reads_the_batch_and_the_report() -> None:
    plan = batch_pytest.plan(
        ["--batch", "2", "-m", "not integration", "-q", "--junitxml=.xtm/p.xml", "tests/a.py", "-k", "x", "tests/b.py"]
    )
    assert plan.batch == 2 and plan.junit == ".xtm/p.xml" and not plan.error
    assert plan.options == ["-m", "not integration", "-q", "-k", "x"]
    assert plan.targets == ["tests/a.py", "tests/b.py"]
    assert batch_pytest.plan(["--batch=3", "--repeat", "5", "tests/a.py::t"]).options == ["--repeat", "5"]
    for bad in (["--batch", "0"], ["--batch", "x"], ["--batch"]):
        assert batch_pytest.plan(bad).error


def test_targets_are_dealt_in_order_and_no_target_is_one_plain_run() -> None:
    assert batch_pytest.batches(["a", "b", "c", "d", "e"], 2) == [["a", "b"], ["c", "d"], ["e"]]
    assert batch_pytest.batches([], 4) == [[]]


def test_each_batch_is_its_own_process_and_the_reports_are_merged(tmp_path: Path) -> None:
    junit = tmp_path / "out" / "pytest.xml"
    seen: list[list[str]] = []

    def run(argv: list[str], check: bool) -> SimpleNamespace:
        seen.append(argv)
        report = next(arg.partition("=")[2] for arg in argv if arg.startswith("--junitxml="))
        Path(report).parent.mkdir(parents=True, exist_ok=True)
        cases = "".join(f'<testcase classname="c" name="{arg}"/>' for arg in argv if arg.startswith("tests/"))
        Path(report).write_text(f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>')
        return SimpleNamespace(returncode=0)

    targets = [f"tests/t{i}.py" for i in range(7)]
    code = batch_pytest.main(["--batch", "4", "-q", f"--junitxml={junit}", *targets], python="py", run=run)

    assert code == 0
    assert [[arg for arg in argv if arg.startswith("tests/")] for argv in seen] == [targets[:4], targets[4:]]
    assert all(argv[:3] == ["py", "-m", "pytest"] and batch_pytest.KEEP_GOING in argv for argv in seen)
    names = [case.get("name") for case in parse(junit).getroot().iter("testcase")]
    assert names == targets
    assert sorted(p.name for p in junit.parent.iterdir()) == ["pytest.xml"]


def test_a_killed_batch_fails_the_run_and_the_others_still_report(tmp_path: Path) -> None:
    junit = tmp_path / "pytest.xml"
    calls = iter([137, 0])

    def run(argv: list[str], check: bool) -> SimpleNamespace:
        code = next(calls)
        if code == 0:
            report = next(arg.partition("=")[2] for arg in argv if arg.startswith("--junitxml="))
            Path(report).write_text('<testsuite name="pytest"><testcase classname="c" name="ok"/></testsuite>')
        return SimpleNamespace(returncode=code)

    code = batch_pytest.main(["--batch", "1", f"--junitxml={junit}", "tests/a.py", "tests/b.py"], run=run)

    assert code == 137
    assert [case.get("name") for case in parse(junit).getroot().iter("testcase")] == ["ok"]


def test_files_reading_the_parsed_source_run_in_processes_of_their_own() -> None:
    gates = {"tests/g1.py", "tests/g2.py", "tests/g3.py"}
    targets = ["tests/a.py", "tests/g1.py", "tests/g2.py", "tests/b.py", "tests/g3.py", "tests/c.py"]

    assert batch_pytest.batches(targets, 4, is_gate=gates.__contains__) == [
        ["tests/a.py", "tests/b.py", "tests/c.py"],
        ["tests/g1.py"],
        ["tests/g2.py"],
        ["tests/g3.py"],
    ]
    assert batch_pytest.batches(targets, 2, gate_size=2, is_gate=gates.__contains__) == [
        ["tests/a.py", "tests/b.py"],
        ["tests/g1.py", "tests/g2.py"],
        ["tests/g3.py"],
        ["tests/c.py"],
    ]
    assert batch_pytest.plan(["--gate-batch=2", "tests/a.py"]).gate_batch == 2
    assert batch_pytest.plan(["--gate-batch", "0"]).error


def test_main_puts_each_gate_in_its_own_process() -> None:
    seen: list[list[str]] = []

    def run(argv: list[str], check: bool) -> SimpleNamespace:
        seen.append([arg for arg in argv if arg.startswith("tests/")])
        return SimpleNamespace(returncode=0)

    targets = ["tests/g1.py", "tests/a.py", "tests/g2.py"]
    assert batch_pytest.main(["--batch", "4", *targets], run=run, is_gate=lambda t: "/g" in t) == 0
    assert seen == [["tests/g1.py"], ["tests/a.py"], ["tests/g2.py"]]


def test_a_real_tripwire_is_recognised_as_reading_the_parsed_source() -> None:
    assert batch_pytest.reads_parsed_source("tests/test_logging_conventions.py")
    assert batch_pytest.reads_parsed_source("tests/test_logging_conventions.py::test_x")
    assert not batch_pytest.reads_parsed_source("tests/test_batch_pytest.py")
    assert not batch_pytest.reads_parsed_source("tests/does_not_exist.py")


def test_the_exit_code_counts_a_batch_with_nothing_collected_as_a_pass_beside_one_that_ran() -> None:
    assert batch_pytest.exit_code([0, 5]) == 0
    assert batch_pytest.exit_code([5, 5]) == 5
    assert batch_pytest.exit_code([0, 1, 2]) == 1
    assert batch_pytest.exit_code([5, 2]) == 2


def test_one_batch_writes_the_report_where_pytest_alone_would() -> None:
    seen: list[list[str]] = []

    def run(argv: list[str], check: bool) -> SimpleNamespace:
        seen.append(argv)
        return SimpleNamespace(returncode=0)

    assert batch_pytest.main(["-q", "--junitxml=.xtm/p.xml", "tests/a.py"], python="py", run=run) == 0
    assert seen == [["py", "-m", "pytest", "-q", batch_pytest.KEEP_GOING, "--junitxml=.xtm/p.xml", "tests/a.py"]]
    seen.clear()
    batch_pytest.main(["-q", "--junitxml=.xtm/p.xml"], python="py", run=run)
    assert seen == [["py", "-m", "pytest", "-q", "--junitxml=.xtm/p.xml"]]
