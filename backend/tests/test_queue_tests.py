"""The merge queue's backend selection run before the push (``scripts/queue_tests.py``, check ``backend-queue-tests``)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.sandbox_workspace import affected
from app.services.sandbox_workspace.checks import CheckSpec, load_checks
from scripts import queue_tests
from tests import selection

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKS = REPO_ROOT / ".xtm-one" / "checks.toml"


def _spec() -> CheckSpec:
    return load_checks(CHECKS.read_text(encoding="utf-8"))["backend-queue-tests"]


def test_the_check_hands_the_script_the_changed_backend_files() -> None:
    spec = _spec()
    assert spec.argv == ("python", "-m", "scripts.queue_tests")
    assert spec.cwd == "backend"
    assert spec.affected == "files"
    assert spec.affected_by_default
    # A compose file or a workflow outside backend/ reaches the queue's selection too (gap pr-ci-selection-misses-guards).
    assert spec.affected_whole_repository
    # The unit job's key: a JWT test fails on an empty one.
    raw = tomllib.loads(CHECKS.read_text(encoding="utf-8"))
    assert raw["check"]["backend-queue-tests"]["env"]["SECRET_KEY"]


def test_options_and_files_are_split_and_an_unknown_option_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    options = queue_tests.parse_args(["--list", "./app/x.py", "--part", "2/3", "--budget", "60", "tests/test_y.py"])
    assert options.files == ["app/x.py", "tests/test_y.py"]
    assert options.listing
    assert options.part == (2, 3)
    assert options.budget == 60.0
    assert options.errors == []
    assert queue_tests.main(["-k", "x"]) == 2
    assert "unknown option -k" in capsys.readouterr().out


@pytest.mark.parametrize("args", [["--part"], ["--part", "4/3"], ["--budget", "soon"]])
def test_a_malformed_option_is_refused(args: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    assert queue_tests.main([*args, "app/x.py"]) == 2
    assert "Options: --list, --part=i/n, --budget=SECONDS." in capsys.readouterr().out


def test_no_changed_file_selects_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert queue_tests.main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("queue_tests: the merge queue's backend selection")
    assert "selects no backend test" in out


def test_a_change_the_queue_runs_whole_for_is_named_not_run(capsys: pytest.CaptureFixture[str]) -> None:
    assert queue_tests.main(["tests/conftest.py"], python="never") == 0
    assert "the queue runs the whole backend suite" in capsys.readouterr().out


def test_the_selection_is_the_queue_s_own() -> None:
    """The script selects what ``select_backend`` selects for the same change, from the repository root."""
    changed = ["app/services/file_responses.py"]
    expected = selection.select_backend([f"backend/{p}" for p in changed], selection.Graph.read())
    full, reasons, run, close = queue_tests.unit_files(changed)
    assert full is None
    assert reasons == expected.reasons
    # The file the queue reached for #405 while its pull request's CI was green.
    assert "tests/test_file_inline_types.py" in reasons
    assert set(run) <= set(reasons)
    assert set(close) <= set(run)


def test_a_change_outside_backend_is_selected_as_the_queue_selects_it() -> None:
    """``../docker-compose.yml`` from ``backend/`` is ``docker-compose.yml`` for ``select_backend``."""
    assert queue_tests.repo_path("../docker-compose.yml") == "docker-compose.yml"
    assert queue_tests.repo_path("app/x.py") == "backend/app/x.py"
    expected = selection.select_backend(["docker-compose.yml"], selection.Graph.read())
    full, reasons, _run, _close = queue_tests.unit_files(["../docker-compose.yml"])
    assert (full, reasons) == (expected.full, ({} if expected.full else expected.reasons))


def test_list_prints_the_selection_and_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        queue_tests, "unit_files", lambda changed: (None, {"tests/test_a.py": "imports app.x"}, ["tests/test_a.py"], {})
    )

    def never(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pytest must not run with --list")

    monkeypatch.setattr(subprocess, "run", never)
    assert queue_tests.main(["--list", "app/x.py"]) == 0
    out = capsys.readouterr().out
    assert "- tests/test_a.py: imports app.x" in out
    assert "1 selected, 1 in the unit job, about 1 s of one worker" in out


def _fake_run(monkeypatch: pytest.MonkeyPatch, code: int = 0) -> list[tuple[list[str], dict[str, str]]]:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], check: bool, env: dict[str, str]) -> SimpleNamespace:
        listed = env.get("PYTEST_SELECTED_FILES")
        # Read now: the script removes the list once its processes ended.
        kept = {**env, "_LISTED": Path(listed).read_text(encoding="utf-8")} if listed else env
        calls.append((argv, kept))
        return SimpleNamespace(returncode=code)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(queue_tests, "workers", lambda: 2)
    monkeypatch.delenv("PYTEST_SELECTED_FILES", raising=False)
    return calls


def _selected(calls: list[tuple[list[str], dict[str, str]]]) -> list[list[str]]:
    """The files each pytest process was given: its ``PYTEST_SELECTED_FILES`` list, else its arguments."""
    marker = "--continue-on-collection-errors"
    return [env["_LISTED"].split() if "_LISTED" in env else argv[argv.index(marker) + 1 :] for argv, env in calls]


@pytest.mark.parametrize("code", [0, 1])
def test_the_unit_job_s_files_run_under_its_marker_with_workers_and_the_stall_guard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    monkeypatch.setattr(
        queue_tests,
        "unit_files",
        lambda changed: (None, {"tests/test_a.py": "r", "tests/test_b.py": "r"}, ["tests/test_a.py"], {}),
    )
    monkeypatch.setattr(queue_tests, "durations", lambda: {"tests/test_a.py": 12.0})
    monkeypatch.delenv("PYTEST_STALL_SECONDS", raising=False)
    calls = _fake_run(monkeypatch, code)
    assert queue_tests.main(["app/x.py"], python="py") == code
    assert [argv for argv, _ in calls] == [
        [
            *("py", "-m", "pytest", "-m", "not integration", "-q", "-n", "2", "--dist", "loadgroup"),
            *("--continue-on-collection-errors", "tests"),
        ]
    ]
    assert _selected(calls) == [["tests/test_a.py"]]
    assert calls[0][1]["PYTEST_STALL_SECONDS"] == "300"
    out = capsys.readouterr().out
    assert "tests/test_b.py: r (integration or chromium as a whole" in out
    assert "about 12 s of one worker (2 worker(s) here)" in out


def test_a_file_reading_the_parsed_source_runs_in_a_process_of_its_own_without_workers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """#6442: two xdist workers holding the parsed source at once passed the sandbox's 4 GiB."""
    files = [f"tests/test_{name}.py" for name in "abcde"]
    monkeypatch.setattr(queue_tests, "is_gate", lambda path: path in (files[1], files[3]))
    monkeypatch.setattr(queue_tests, "BATCH", 2)
    calls = _fake_run(monkeypatch, 1)
    assert queue_tests.run_files("py", files) == 1
    assert _selected(calls) == [[files[0], files[2]], [files[1]], [files[3]], [files[4]]]
    assert ["-n" in argv for argv, _ in calls] == [True, False, False, True]
    out = capsys.readouterr().out
    assert "5 file(s) in 4 pytest process(es), failed: 1 (2 file(s), exit 1); 2 (tests/test_b.py, exit 1)" in out


@pytest.mark.parametrize("callers", [False, True])
def test_a_hung_test_s_stacks_are_printed_though_a_later_process_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], callers: bool
) -> None:
    """#6901: the second process opens the report of the same worker anew; no report is left where pytest runs."""
    (tmp_path / "conftest.py").write_text("from tests.conftest import pytest_runtest_protocol  # noqa: F401\n")
    (tmp_path / "test_hangs.py").write_text("import time\n\ndef test_stuck_forever():\n    time.sleep(60)\n")
    (tmp_path / "test_passes.py").write_text("def test_quick():\n    assert True\n")
    monkeypatch.chdir(tmp_path)
    backend = str(REPO_ROOT / "backend")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [backend, os.environ.get("PYTHONPATH")])))
    monkeypatch.setenv("PYTEST_STALL_SECONDS", "2")
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw9")
    for name in ("PYTEST_STALL_DIR", "PYTEST_MARKED_FILES", "PYTEST_SHARD"):
        monkeypatch.delenv(name, raising=False)
    mine = tmp_path / "mine"
    if callers:
        mine.mkdir()
        (mine / "stall-gw5.log").write_text("an earlier run's stacks")
        monkeypatch.setenv("PYTEST_STALL_DIR", str(mine))
    monkeypatch.setattr(queue_tests, "is_gate", lambda path: True)

    assert queue_tests.run_files(sys.executable, ["test_hangs.py", "test_passes.py"]) == 1

    out = capsys.readouterr().out
    assert "2 pytest process(es), failed: 1 (test_hangs.py, exit 1). Exit 1." in out
    stacks = out.index('test_hangs.py", line 4 in test_stuck_forever')
    assert out.index("process 1 hung") < stacks < out.index("queue_tests: process 2/2")
    assert out.count(" hung, ") == 1
    assert list(tmp_path.glob("stall-*.log")) == []
    if callers:
        assert (mine / "stall-gw5.log").read_text() == "an earlier run's stacks"
        assert "test_stuck_forever" in (mine / "stall-gw9-process-1.log").read_text()


def _heavy(monkeypatch: pytest.MonkeyPatch, close: dict[str, str] | None = None) -> list[str]:
    files = [f"tests/test_{name}.py" for name in "abcd"]
    selected = (None, dict.fromkeys(files, "r"), files, close or {})
    monkeypatch.setattr(queue_tests, "unit_files", lambda changed: selected)
    monkeypatch.setattr(queue_tests, "durations", lambda: dict.fromkeys(files, 500.0))
    return files


def _printed_parts(out: str) -> list[list[str]]:
    """The first and last args the exit 3 message prints, as a caller passes them."""
    return [json.loads(found) for found in re.findall(r'\["--part=[^\]]*\]', out)]


CHANGED, NAMES, IMPORTS = queue_tests.CLOSEST


@pytest.mark.parametrize(
    ("pytest_exit", "expected", "said"),
    [
        (0, 3, "the first run passed"),
        (1, 1, "the first run failed"),
        # pytest's own 3 (an internal error) is a failure for the guard, never "over the budget".
        (3, 1, "the first run failed"),
        (5, 5, "the first run failed"),
    ],
)
def test_over_the_budget_the_closest_files_run_first_up_to_the_budget(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pytest_exit: int,
    expected: int,
    said: str,
) -> None:
    """#6798: nothing ran on a change over the budget, so its own tests first ran in the merge queue."""
    close = {"tests/test_b.py": IMPORTS, "tests/test_c.py": CHANGED, "tests/test_d.py": NAMES}
    _heavy(monkeypatch, close)
    calls = _fake_run(monkeypatch, pytest_exit)
    assert queue_tests.main(["--budget=1000", "app/x.py"], python="py") == expected
    assert _selected(calls) == [["tests/test_c.py", "tests/test_d.py"]]
    out = capsys.readouterr().out
    assert "First run, NOT the whole selection: the 2 selected file(s) closest to the change, about 1000 s." in out
    assert f"- first run: tests/test_c.py: {CHANGED}\n- first run: tests/test_d.py: {NAMES}\n" in out
    assert f"{said}; 2 of the 4 selected file(s) were not run, 1 of them close to the change." in out
    assert _printed_parts(out) == [["--part=1/2"], ["--part=2/2"]]


@pytest.mark.parametrize("option", ["--budget=0", "--part=1/2"])
def test_pytest_s_internal_error_is_never_read_as_over_the_budget(monkeypatch: pytest.MonkeyPatch, option: str) -> None:
    _heavy(monkeypatch)
    _fake_run(monkeypatch, 3)
    assert queue_tests.main([option, "app/x.py"], python="py") == 1


def test_a_file_heavier_than_what_is_left_gives_its_place_to_a_lighter_one() -> None:
    close = {"tests/test_a.py": NAMES, "tests/test_b.py": NAMES, "tests/test_c.py": IMPORTS}
    seconds = {"tests/test_a.py": 80.0, "tests/test_b.py": 30.0, "tests/test_c.py": 40.0}
    assert queue_tests.first_run(close, seconds, 100) == ["tests/test_b.py", "tests/test_c.py"]
    assert queue_tests.first_run(close, seconds, 10) == []


def _graph(tmp_path: Path, files: dict[str, str]) -> selection.Graph:
    for root in selection.GRAPH_ROOTS:
        (tmp_path / root).mkdir()
    for path, source in files.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    return selection.Graph.read(tmp_path)


def test_the_closest_files_are_the_changed_ones_then_those_naming_then_importing_a_changed_module(
    tmp_path: Path,
) -> None:
    tests = {
        "tests/test_changed.py": "",
        "tests/test_reads_path.py": 'SOURCE = "app/pkg/thing.py"\n',
        "tests/test_joins_path.py": 'SOURCE = ROOT / "pkg" / "thing.py"\n',
        "tests/test_lists_module.py": 'READERS = {"app.pkg.thing"}\n',
        "tests/test_imports.py": "from app.pkg import thing\n",
        "tests/test_imports_in_a_test.py": "def test_x():\n    from app.pkg.thing import run\n",
        "tests/test_patches.py": 'TARGET = "app.pkg.thing.run"\n',
        # Another module's file of the same name, a sibling, a submodule of the changed package: not close.
        "tests/test_other_thing.py": 'SOURCE = "app/other/thing.py"\n',
        "tests/test_sibling.py": 'from app.pkg.sibling import run\nNAME = "app.pkg.sibling"\n',
        "tests/test_reaches_deeper.py": "import app.user\n",
    }
    app = {
        "app/__init__.py": "",
        "app/pkg/__init__.py": "",
        "app/pkg/thing.py": "def run(): ...\n",
        "app/pkg/sibling.py": "def run(): ...\n",
        "app/user.py": "from app.pkg import thing\n",
    }
    graph = _graph(tmp_path, app | tests)
    close = queue_tests.closest(["app/pkg/thing.py", "tests/test_changed.py"], graph, sorted(tests))
    assert close == {
        "tests/test_changed.py": CHANGED,
        "tests/test_reads_path.py": NAMES,
        "tests/test_joins_path.py": NAMES,
        "tests/test_lists_module.py": NAMES,
        "tests/test_imports.py": IMPORTS,
        "tests/test_imports_in_a_test.py": IMPORTS,
        "tests/test_patches.py": IMPORTS,
    }
    # A changed package: importing it counts, naming one of its submodules does not.
    package = queue_tests.closest(["app/pkg/__init__.py"], graph, sorted(tests))
    assert "tests/test_sibling.py" not in package
    assert package["tests/test_imports.py"] == IMPORTS


def test_the_files_the_queue_ejected_a_change_on_are_close_to_it() -> None:
    """#6798: the first three went red in the merge queue first; the tests of ``defender`` never write its path."""
    graph = selection.Graph.read()
    for changed, expected in (
        ("app/services/agent_chat.py", "tests/test_email_signature_settings.py"),
        ("app/integrations/providers/jira/ticketing.py", "tests/test_vault_secret_readers.py"),
        ("app/integrations/providers/opencti/_common.py", "tests/test_opencti_draft_context_errors.py"),
        ("app/integrations/providers/defender/__init__.py", "tests/test_defender_detection_rules.py"),
    ):
        assert expected in queue_tests.closest([changed], graph, [expected]), changed


def test_a_selection_over_the_budget_with_no_close_file_says_so_and_names_its_parts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _heavy(monkeypatch)
    calls = _fake_run(monkeypatch)
    assert queue_tests.main(["app/x.py"], python="py") == 3 == _spec().parts_exit
    assert calls == []
    out = capsys.readouterr().out
    assert "no first run: no selected file is changed, names a changed file or imports a changed module" in out
    assert "4 of the 4 selected file(s) were not run" in out
    assert "over the 900 s budget: run it in 3 parts" in out
    assert _printed_parts(out) == [["--part=1/3"], ["--part=3/3"]]


@pytest.mark.parametrize("split", [False, True])
def test_the_printed_part_args_run_a_share_of_the_change_through_narrow_args(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], split: bool
) -> None:
    """#6442: ``--part 1/6`` lost the changed files on the platform's side, ran on no file and exited 0."""
    files = _heavy(monkeypatch)
    calls = _fake_run(monkeypatch)
    change = affected.FileSelection(args=["app/x.py"])
    spec = _spec()
    assert queue_tests.main(["app/x.py"], python="py") == 3
    total = int(_printed_parts(capsys.readouterr().out)[-1][0].rpartition("/")[2])
    for index in range(1, total + 1):
        given = ["--part", f"{index}/{total}"] if split else [f"--part={index}/{total}"]
        args, notes = affected.narrow_args(given, change, value_options=spec.value_options)
        assert args == [*given, "app/x.py"] and notes == []
        assert queue_tests.main(args, python="py") == 0
    shares = _selected(calls)
    assert len(shares) == total and all(shares)
    assert sorted(path for share in shares for path in share) == files


@pytest.mark.parametrize("args", [["--part", "1/6"], ["--part=1/6"], ["--budget=0"]])
def test_a_run_asked_for_with_no_changed_file_is_not_a_pass(
    args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert queue_tests.main(args) == 2
    assert "no changed file was given. Nothing run." in capsys.readouterr().out
    assert queue_tests.main(["--list"]) == 0


def test_budget_zero_runs_the_whole_selection_in_one_call(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _heavy(monkeypatch)
    calls = _fake_run(monkeypatch)
    assert queue_tests.main(["--budget=0", "app/x.py"], python="py") == 0
    assert _selected(calls) == [files]
