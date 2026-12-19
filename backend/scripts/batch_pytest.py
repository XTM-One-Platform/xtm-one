#!/usr/bin/env python3
"""Run pytest on test files in batches, one process per batch, and merge their JUnit reports.

Memory is per process. The tripwires that read ``tests/app_sources.py`` hold
its parse cache (about 1.5 GB per process), and a test that imports the whole
app holds that too. Seven such suites in one pytest process pass the 4 GiB of
the python-dev sandbox and are OOM-killed after about 260 s, where three and
four of them in two processes pass in 84 s and 105 s (#6190). A file limit per
call cannot bound that: the seven ratchet gates alone were killed. So the
sandbox's ``backend-unit`` and ``backend-tripwires`` checks run their test
files through this script: at most ``--batch`` files per pytest process, one
process after the other, each one giving its memory back at exit.

Usage, from ``backend/``::

    python -m scripts.batch_pytest --batch 4 -m "not integration" -q --junitxml=.xtm/pytest.xml tests/test_a.py ...

Every argument but ``--batch N`` goes to pytest. The positional arguments
(the test files, node ids or directories) are dealt into batches in their
order; the options go to every batch. With no positional argument, pytest runs
once, as it would alone. With ``--junitxml=PATH`` each batch writes its own
report, and the reports are merged into PATH (one ``<testsuites>`` document)
once every batch ended, so the check's report counts every batch. Every
batch runs with ``--continue-on-collection-errors``, so one file pytest cannot
collect (a fixture outside a narrow checkout) does not stop the rest of its
batch; the error is still reported and still makes the exit non-zero.
Peak memory is released between batches: each batch is a process that exits
before the next starts (measured, run de070574daae: 3,072 MB, 4,093 MB, then
254 MB for the next batch).

A test file that reads ``tests/app_sources.py`` (:func:`tests.app_sources.reads_sources`,
itself or through a helper of its directory) runs in a process of its own: one such
file alone peaks at 2.5 to 2.9 GB, and a batch of four that held two of them reached
4,093 MB of the 4,096 MB limit (#6190, run de070574daae). ``--gate-batch N`` (default
1) sets how many of them share a process; the other files keep ``--batch``.

Exit: 0 when every batch exited 0 (or 5, nothing collected, while another
batch collected tests), else the first non-zero exit of a batch, 2 on a
malformed ``--batch``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, ElementTree

from defusedxml.ElementTree import ParseError, parse

#: Files per pytest process when ``--batch`` is not given.
DEFAULT_BATCH = 4
#: Files reading the parsed source per pytest process when ``--gate-batch`` is not given.
DEFAULT_GATE_BATCH = 1
#: pytest's exit code when a run collected no test.
NO_TESTS = 5
#: The pytest options whose value is the next argument, never a test target.
VALUE_OPTIONS = frozenset(
    {
        "-m",
        "-k",
        "-p",
        "-c",
        "-o",
        "-n",
        "-W",
        "--rootdir",
        "--repeat",
        "--dist",
        "--junitxml",
        "--durations",
        "--deselect",
        "--ignore",
        "--ignore-glob",
        "--maxfail",
        "--tb",
        "--basetemp",
        "--confcutdir",
        "--override-ini",
    }
)
KEEP_GOING = "--continue-on-collection-errors"


@dataclass
class Plan:
    """The command line split: pytest options, test targets, the batch size and the JUnit path."""

    options: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    batch: int = DEFAULT_BATCH
    gate_batch: int = DEFAULT_GATE_BATCH
    junit: str = ""
    error: str = ""


def plan(args: list[str]) -> Plan:
    """Read ``--batch``, ``--gate-batch`` and ``--junitxml``; other options go to pytest, positionals are targets."""
    out = Plan()
    queue = list(args)
    while queue:
        arg = queue.pop(0)
        name = arg.partition("=")[0]
        if name in ("--batch", "--gate-batch"):
            raw = arg.partition("=")[2] if "=" in arg else (queue.pop(0) if queue else "")
            if not raw.isdigit() or int(raw) < 1:
                out.error = f"{name} takes a whole number, 1 or more, not {raw!r}"
                return out
            if name == "--batch":
                out.batch = int(raw)
            else:
                out.gate_batch = int(raw)
        elif arg.startswith("--junitxml="):
            out.junit = arg.partition("=")[2]
        elif arg == "--junitxml":
            out.junit = queue.pop(0) if queue else ""
        elif arg in VALUE_OPTIONS:
            out.options.append(arg)
            if queue:
                out.options.append(queue.pop(0))
        elif arg.startswith("-"):
            out.options.append(arg)
        else:
            out.targets.append(arg)
    return out


def batches(
    targets: list[str], size: int, *, gate_size: int = DEFAULT_GATE_BATCH, is_gate: Callable[[str], bool] | None = None
) -> list[list[str]]:
    """*targets* dealt in order into lists of at most *size*; one empty batch when there is no target.

    A target *is_gate* answers true for (a file reading the parsed source) goes
    into lists of at most *gate_size* of its own, never beside another file.
    """
    if not targets:
        return [[]]
    out: list[list[str]] = []
    open_plain: list[str] | None = None
    open_gates: list[str] | None = None
    for target in targets:
        if is_gate is not None and is_gate(target):
            if open_gates is None or len(open_gates) >= gate_size:
                open_gates = []
                out.append(open_gates)
            open_gates.append(target)
        else:
            if open_plain is None or len(open_plain) >= size:
                open_plain = []
                out.append(open_plain)
            open_plain.append(target)
    return out


def reads_parsed_source(target: str) -> bool:
    """Whether the test file of *target* (a path or node id, from ``backend/``) reads ``tests/app_sources.py``."""
    from tests.app_sources import reads_sources

    path = Path(target.partition("::")[0])
    return path.suffix == ".py" and path.is_file() and reads_sources(path.resolve())


def part_path(junit: str, index: int) -> str:
    """The JUnit report of batch *index* (from 1), beside *junit*."""
    stem, dot, suffix = junit.rpartition(".")
    return f"{stem}.part{index}.{suffix}" if dot else f"{junit}.part{index}"


def batch_argv(python: str, options: list[str], targets: list[str], junit: str) -> list[str]:
    keep_going = [KEEP_GOING] if targets and KEEP_GOING not in options else []
    report = [f"--junitxml={junit}"] if junit else []
    return [python, "-m", "pytest", *options, *keep_going, *report, *targets]


def merge_reports(parts: list[str], target: str) -> int:
    """Merge the ``<testsuite>`` elements of *parts* into one ``<testsuites>`` at *target*; the parts are removed.

    A part that is missing or unreadable (its batch was killed before it wrote) is skipped.
    Returns how many parts were merged.
    """
    root = Element("testsuites")
    merged = 0
    for path in parts:
        try:
            tree = parse(path)
        except (OSError, ParseError):
            continue
        top = tree.getroot()
        for suite in [top] if top.tag == "testsuite" else top.iter("testsuite"):
            root.append(suite)
        merged += 1
        os.remove(path)
    directory = os.path.dirname(target)
    if directory:
        os.makedirs(directory, exist_ok=True)
    ElementTree(root).write(target, encoding="utf-8", xml_declaration=True)
    return merged


def exit_code(codes: list[int]) -> int:
    """0 when every batch passed; a batch that collected nothing is a pass beside one that ran; else the first failure."""
    if all(code == 0 for code in codes):
        return 0
    if all(code in (0, NO_TESTS) for code in codes):
        return 0 if 0 in codes else NO_TESTS
    return next(code for code in codes if code not in (0, NO_TESTS))


def main(
    argv: list[str] | None = None,
    *,
    python: str = sys.executable,
    run: Callable[..., Any] = subprocess.run,
    is_gate: Callable[[str], bool] = reads_parsed_source,
) -> int:
    args = plan(list(sys.argv[1:] if argv is None else argv))
    if args.error:
        print(f"batch_pytest: {args.error}.")
        return 2
    groups = batches(args.targets, args.batch, gate_size=args.gate_batch, is_gate=is_gate)
    several = len(groups) > 1
    if several:
        gates = sum(1 for target in args.targets if is_gate(target))
        print(
            f"batch_pytest: {len(args.targets)} target(s) in {len(groups)} pytest process(es) of at most "
            f"{args.batch}, {gates} reading the parsed source at most {args.gate_batch} per process, "
            "one after the other (the parsed-source cache is per process, #6190)."
        )
    codes: list[int] = []
    parts: list[str] = []
    for index, group in enumerate(groups, start=1):
        junit = part_path(args.junit, index) if args.junit and several else args.junit
        if several and junit:
            parts.append(junit)
        if several:
            print(f"batch_pytest: batch {index}/{len(groups)}: " + " ".join(group), flush=True)
        code = run(batch_argv(python, args.options, group, junit), check=False).returncode
        codes.append(code)
        if several:
            print(f"batch_pytest: batch {index}/{len(groups)} exit {code}", flush=True)
    if parts:
        merged = merge_reports(parts, args.junit)
        if merged < len(parts):
            print(f"batch_pytest: {len(parts) - merged} batch report(s) missing from {args.junit}.")
    final = exit_code(codes)
    if several:
        failed = [str(i) for i, code in enumerate(codes, start=1) if code not in (0, NO_TESTS)]
        print(f"batch_pytest: exit {final}" + (f"; failed batch(es): {', '.join(failed)}" if failed else "") + ".")
    return final


if __name__ == "__main__":
    raise SystemExit(main())
