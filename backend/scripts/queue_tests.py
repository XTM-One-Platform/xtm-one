#!/usr/bin/env python3
"""Run the backend unit tests the merge queue would run for a change, before the push.

A pull request's CI runs the static checks only: the backend suites run in
the merge queue, on the test files ``tests/selection.py`` selects for the
merge group's change. ``sandbox_run_command(check="backend-queue-tests",
affected=true)`` hands this script the files a checkout changed under
``backend/`` (``.xtm-one/checks.toml``, ``affected = "files"``: a checkout
has no git, so the script cannot diff the change itself). It calls
:func:`tests.selection.select_backend` on them with the real graph, prints
each selected file with the first reason it was picked, and runs the ones the
queue's unit job runs (a file marked ``integration`` or ``chromium`` as a
whole is left out, as :func:`tests.selection.plan_backend` leaves it out)
under ``pytest -m "not integration"``, with ``--continue-on-collection-errors``
so a module a narrow checkout cannot import is named and the rest still runs.

When the change runs under every test (a ``conftest.py``, the dependencies,
the selection itself), the queue runs the whole suite: the script says so and
runs nothing, since the whole suite is CI's (``backend-unit`` takes a file).

The check declares ``affected_whole_repository``: a changed file outside
``backend/`` reaches the script too, relative to it (``../docker-compose.yml``),
and counts in the selection as the queue counts it (a test naming a compose
file or a workflow). A deleted file is not passed. The first line says so.

Memory is per process, and the sandbox has 4 GiB (#6442). The selection runs in
pytest processes one after the other, each giving its memory back at exit:

- the files that read ``tests/app_sources.py`` (2.5 to 2.9 GB of parsed source
  each, #6190) ``GATE_BATCH`` at a time, without xdist, as ``scripts/batch_pytest.py``
  runs them;
- the others ``BATCH`` at a time as the queue's unit job runs them: pytest-xdist
  workers with ``--dist loadgroup`` (``WORKERS`` at most). They are handed over as
  CI hands them, a ``PYTEST_SELECTED_FILES`` list: every worker collects, and pytest
  takes about 50 s to collect 80 files named as arguments, 14 s from the list.

Every process has the stall guard of ``tests/stall_guard.py``
(``PYTEST_STALL_SECONDS``, 300 s unless set). Its reports go to ``PYTEST_STALL_DIR``, a
temporary directory unless the caller set one, so a run adds no file to the checkout (#6901).
The stacks of a hung test are printed as soon as its process ends (:func:`print_new_reports`).

The seconds the selection weighs are read from ``tests/shard_durations.json``
(:mod:`tests.sharding`) and printed. A selection heavier than ``--budget`` seconds
(``BUDGET_SECONDS`` by default) is not run whole in one call: the script runs the
selected files closest to the change, up to the budget (:func:`closest`,
:func:`first_run`, #6798), says how many it left out, names the parts and exits 3;
``--part=i/n`` runs one share, dealt out by :func:`tests.sharding.shard_files` so the
parts weigh about the same. The pre-push guard counts the parts 1/n to n/n passed on one
tree as the whole run (``parts_option`` in ``.xtm-one/checks.toml``); a first run that
passed never does.

Usage, from ``backend/``::

    python -m scripts.queue_tests app/x.py tests/test_y.py
    python -m scripts.queue_tests --list app/x.py   # the selection, nothing run
    python -m scripts.queue_tests --part=1/3 app/x.py
    python -m scripts.queue_tests --budget=0 app/x.py   # no budget: the whole selection

Exit: 0 when every pytest process passed, else the first failure's (1 for pytest's own 3,
an internal error: 3 is this script's); 0 when nothing is selected or with ``--list``; 2 on
an unknown or malformed option, and on ``--part`` or ``--budget`` with no changed file (a run
was asked for, nothing would be tested); 3 when the selection is over the budget, no part is
named and the first run did not fail: the rest was not run.
"""

from __future__ import annotations

import math
import os
import posixpath
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tests.selection import Graph

#: What the queue's unit job passes besides the files (``ci.yml``, Run unit tests).
PYTEST = ("-m", "pytest", "-m", "not integration", "-q")
#: Added here only: a narrow checkout (``sub_paths``) lacks files some selected modules read at
#: import (a frontend fixture), and one such collection error would stop every other file from
#: running. The error is still reported and still makes the exit code non-zero.
CONTINUE = ("--continue-on-collection-errors",)
#: The most xdist workers a sandbox run takes: the python-dev container has 2 CPUs and 4 GiB, and each
#: worker collects every file of its process, so more would cost memory and time.
WORKERS = 2
#: Files of one pytest process: its workers keep what its files load until it ends. Two workers on 137 files
#: passed 3.7 GB, on 50 of the same files they peak at 1.9 GB (#6442).
BATCH = 50
#: Files reading the parsed source of one pytest process.
GATE_BATCH = 1
#: Seconds of one worker a selection may weigh before it is run in parts (``--part``).
BUDGET_SECONDS = 900.0
#: The unit job's stall bound (``ci.yml``): a hung test ends its worker with its stacks.
STALL_SECONDS = "300"
#: The selection is over the budget and the rest of it was not run (``parts_exit`` in ``.xtm-one/checks.toml``).
PARTS_EXIT = 3
#: Why a selected file is close to the change, closest first (:func:`closest`).
CLOSEST = ("changed", "names a changed file", "imports a changed module")
#: A dotted name a string starts with: ``"app.services.x"``, ``"app.services.x.function"``.
_QUOTED = re.compile(r"""["']((?:app|scripts|tests)(?:\.\w+)+)""")
SCOPE = (
    "queue_tests: the merge queue's backend selection (tests/selection.py) over {n} changed file(s) "
    "of the repository; deleted files are not seen."
)


@dataclass
class Options:
    """The command line: changed files from ``backend/`` and the options taken."""

    files: list[str] = field(default_factory=list)
    listing: bool = False
    part: tuple[int, int] | None = None
    budget: float = BUDGET_SECONDS
    #: ``--part`` or ``--budget`` was given: the call asks for a run.
    asks_run: bool = False
    errors: list[str] = field(default_factory=list)


def parse_args(args: list[str]) -> Options:
    """Read ``--list``, ``--part=i/n`` and ``--budget=SECONDS`` (or the value as the next argument).

    Anything else starting with ``-`` is an error.
    """
    from tests.sharding import parse_shard

    options = Options()
    queue = list(args)
    while queue:
        arg = queue.pop(0)
        name, joined, value = arg.partition("=")
        if arg == "--list":
            options.listing = True
        elif name in ("--part", "--budget"):
            options.asks_run = True
            if not joined:
                if not queue:
                    options.errors.append(f"{name} takes a value")
                    continue
                value = queue.pop(0)
            try:
                if name == "--part":
                    options.part = parse_shard(value)
                else:
                    options.budget = float(value)
            except ValueError as exc:
                options.errors.append(f"{name} {value}: {exc}")
        elif arg.startswith("-"):
            options.errors.append(f"unknown option {arg}")
        else:
            options.files.append(arg.removeprefix("./"))
    return options


#: ``(why every file runs or None, {selected file: reason}, the files the unit job runs, the closest of them)``.
Selected = tuple[str | None, dict[str, str], list[str], dict[str, str]]


def unit_files(changed: list[str]) -> Selected:
    """What the queue selects for *changed*, and which of it the unit job runs.

    *changed* are paths from ``backend/``, as the check hands them (``../x`` for a file outside it).
    The selection is made in a process of its own: its graph of every source left about 750 MB in this one,
    beside a test file that peaks at 2.9 GB (#6442).
    """
    from concurrent.futures import ProcessPoolExecutor

    with ProcessPoolExecutor(max_workers=1) as pool:
        return pool.submit(_select, changed).result()


def _select(changed: list[str]) -> Selected:
    """:func:`unit_files`, in the calling process."""
    from tests.selection import Graph, _marks_whole_file, select_backend

    graph = Graph.read()
    selection = select_backend([repo_path(path) for path in changed], graph)
    if selection.full:
        return selection.full, {}, [], {}
    run = [path for path in selection.files if not _marks_whole_file(graph.sources.get(path, ""))]
    return None, dict(selection.reasons), run, closest(changed, graph, run)


def closest(changed: list[str], graph: Graph, run: list[str]) -> dict[str, str]:
    """The files of *run* one step from *changed* -> which step of ``CLOSEST`` (#6798).

    - it is a changed test file;
    - it names a changed file: its name and its directory (``services/x.py``, or ``"services" / "x.py"``), or a
      changed module as a string of its own (``"app.services.x"``). These read the module's source or list it by
      name, which no import shows;
    - it imports a changed module, or writes one of its attributes as a string (a ``monkeypatch`` target).

    A submodule of a changed package names the submodule, not the package: ``"app.services.x.y"`` is not a name of
    ``app/services/x/__init__.py`` when ``app/services/x/y.py`` exists.
    """
    from tests.selection import module_name

    modules = {name for path in changed if (name := module_name(path)) is not None}
    named: set[str] = set()
    for path in map(repo_path, changed):
        directory, name = posixpath.split(path)
        folder = posixpath.basename(directory)
        named |= graph.tests_naming(name) & graph.tests_naming(folder) if folder else graph.tests_naming(name)
    close: dict[str, str] = {}
    for path in run:
        if path in changed:
            close[path] = CLOSEST[0]
        elif path in named or modules & set(_QUOTED.findall(graph.sources[path])):
            close[path] = CLOSEST[1]
        elif modules & graph.names[path]:
            close[path] = CLOSEST[2]
    return close


def first_run(close: dict[str, str], seconds: dict[str, float], budget: float) -> list[str]:
    """The files of *close* that fit in *budget* seconds: the closest step first, the lightest first within a step."""
    taken: list[str] = []
    left = budget
    for path in sorted(close, key=lambda path: (CLOSEST.index(close[path]), weight([path], seconds), path)):
        cost = weight([path], seconds)
        if cost <= left:
            taken.append(path)
            left -= cost
    return taken


def repo_path(path: str) -> str:
    """*path*, given from ``backend/``, as a path from the repository root (``../ci.yml`` -> ``ci.yml``)."""
    return posixpath.normpath(posixpath.join("backend", path))


def durations() -> dict[str, float]:
    """Seconds of one CI worker per test file (``tests/shard_durations.json``)."""
    from tests.sharding import load_durations

    return load_durations()


def weight(files: list[str], seconds: dict[str, float]) -> float:
    """Seconds of one worker *files* weigh; a file the table does not name weighs ``UNTIMED_SECONDS``."""
    from tests.sharding import UNTIMED_SECONDS

    return sum(seconds.get(path, UNTIMED_SECONDS) for path in files)


def workers() -> int:
    return max(1, min(WORKERS, os.cpu_count() or 1))


def is_gate(path: str) -> bool:
    """Whether the test file *path* reads the parsed source (``scripts/batch_pytest.py``)."""
    from scripts.batch_pytest import reads_parsed_source

    return reads_parsed_source(path)


def stall_reports(directory: Path) -> dict[Path, int]:
    """The reports of *directory* that hold a hung test's stacks -> when each was written (``tests/stall_guard.py``)."""
    found = {path: path.stat() for path in sorted(directory.glob("stall-*.log"))}
    return {path: stat.st_mtime_ns for path, stat in found.items() if stat.st_size}


def print_new_reports(directory: Path, before: dict[Path, int], process: int) -> None:
    """Print the reports pytest process number *process* wrote, those of *directory* not in *before*.

    Each is renamed after its process: the next one opens ``stall-<worker>.log`` anew, which would empty it.
    """
    for path, written in stall_reports(directory).items():
        if before.get(path) != written:
            kept = path.replace(path.with_name(f"{path.stem}-process-{process}.log"))
            text = kept.read_text(encoding="utf-8", errors="replace")
            print(f"queue_tests: process {process} hung, {kept.name}:\n{text}", flush=True)


def run_files(python: str, files: list[str]) -> int:
    """Run *files* in pytest processes one after the other, bounded in memory; the first failure's exit code.

    Never ``PARTS_EXIT``: pytest exits 3 on an internal error, which the pre-push guard would read as "over the budget".
    """
    from scripts.batch_pytest import NO_TESTS, batches, exit_code

    gates = {path for path in files if is_gate(path)}
    groups = batches(files, BATCH, gate_size=GATE_BATCH, is_gate=gates.__contains__)
    codes: list[int] = []
    failed: list[str] = []
    with tempfile.TemporaryDirectory(prefix="queue-tests-") as directory:
        stall_dir = Path(os.environ.get("PYTEST_STALL_DIR") or directory)
        env = {
            **os.environ,
            "PYTEST_STALL_SECONDS": os.environ.get("PYTEST_STALL_SECONDS") or STALL_SECONDS,
            "PYTEST_STALL_DIR": str(stall_dir),
        }
        for index, group in enumerate(groups, start=1):
            if group[0] in gates:
                argv, called, shown = [python, *PYTEST, *CONTINUE, *group], env, " ".join(group)
            else:
                selected = os.path.join(directory, f"selected-{index}.txt")
                with open(selected, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(group) + "\n")
                argv = [python, *PYTEST, "-n", str(workers()), "--dist", "loadgroup", *CONTINUE, "tests"]
                called, shown = {**env, "PYTEST_SELECTED_FILES": selected}, f"{len(group)} file(s)"
            print(f"queue_tests: process {index}/{len(groups)}: {shown}", flush=True)
            before = stall_reports(stall_dir)
            code = subprocess.run(argv, check=False, env=called).returncode
            print_new_reports(stall_dir, before, index)
            codes.append(code)
            if code not in (0, NO_TESTS):
                failed.append(f"{index} ({shown}, exit {code})")
    final = exit_code(codes)
    final = 1 if final == PARTS_EXIT else final
    said = f"failed: {'; '.join(failed)}" if failed else "every process passed"
    print(f"queue_tests: {len(files)} file(s) in {len(groups)} pytest process(es), {said}. Exit {final}.", flush=True)
    return final


def main(argv: list[str] | None = None, *, python: str = sys.executable) -> int:
    options = parse_args(list(sys.argv[1:] if argv is None else argv))
    if options.errors:
        print(f"queue_tests: {'; '.join(options.errors)}. Options: --list, --part=i/n, --budget=SECONDS.")
        return 2
    print(SCOPE.format(n=len(options.files)))
    if not options.files and options.asks_run and not options.listing:
        print(
            "queue_tests: --part and --budget run the selection of a change, and no changed file was given. Nothing run."
        )
        return 2
    if not options.files:
        print("queue_tests: no changed file, the queue selects no backend test for it.")
        return 0
    full, reasons, run, close = unit_files(options.files)
    if full:
        print(f"queue_tests: the queue runs the whole backend suite: {full}. Not run here; CI runs it.")
        return 0
    for path, why in reasons.items():
        kept = "" if path in run else " (integration or chromium as a whole: not in the unit job)"
        print(f"- {path}: {why}{kept}")
    seconds = durations()
    total = weight(run, seconds)
    print(
        f"queue_tests: {len(reasons)} selected, {len(run)} in the unit job, "
        f"about {total:.0f} s of one worker ({workers()} worker(s) here)."
    )
    if options.listing or not run:
        return 0
    if options.part is not None:
        from tests.sharding import shard_files

        index, parts = options.part
        run = sorted(shard_files(run, seconds, index, parts))
        print(f"queue_tests: part {index}/{parts}: {len(run)} file(s), about {weight(run, seconds):.0f} s.")
        if not run:
            return 0
    elif 0 < options.budget < total:
        return run_over_budget(python, run, close, seconds, options.budget)
    return run_files(python, run)


def run_over_budget(
    python: str, run: list[str], close: dict[str, str], seconds: dict[str, float], budget: float
) -> int:
    """Run the files of *run* closest to the change, up to *budget*, then name the parts of the whole selection."""
    first = first_run(close, seconds, budget)
    parts = math.ceil(weight(run, seconds) / budget)
    code = 0
    if first:
        print(
            f"queue_tests: the selection is over the {budget:.0f} s budget. First run, NOT the whole selection: the "
            f"{len(first)} selected file(s) closest to the change, about {weight(first, seconds):.0f} s."
        )
        for path in first:
            print(f"- first run: {path}: {close[path]}")
        code = run_files(python, first)
        said = f"the first run {'failed' if code else 'passed'}"
    elif close:
        said = "no first run: each file close to the change is over the budget by itself"
    else:
        said = "no first run: no selected file is changed, names a changed file or imports a changed module"
    print(
        f"queue_tests: {said}; {len(run) - len(first)} of the {len(run)} selected file(s) were not run, "
        f"{len(close) - len(first)} of them close to the change. The selection is over the {budget:.0f} s budget: "
        f'run it in {parts} parts, args ["--part=1/{parts}"] to ["--part={parts}/{parts}"] '
        '(or ["--budget=0"] for one call).'
    )
    return code or PARTS_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
