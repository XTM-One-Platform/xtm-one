"""sandbox_run_command(affected=true) on a check that declares affected = "files" | "lines" (a formatter)."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from app.services.sandbox_workspace import affected
from app.services.sandbox_workspace import checkout as checkout_mod
from app.services.sandbox_workspace.checkout import CheckoutRecord, advance, build_record, changes_since
from app.services.sandbox_workspace.checks import ChecksError, CheckSpec, command_argv, describe_checks, load_checks
from app.services.sandbox_workspace.manifest import Limits
from app.services.sandbox_workspace.rebase import rebased_record
from app.services.sandbox_workspace.session import WorkspaceSession
from app.services.sandbox_workspace.store import MemoryWorkspaceStore, WorkspaceScope

UNFORMATTED = b"x = {  'a':1 }\n\n\ndef f( a ):\n    return a\n\n\ny=[1,2]\n"
EDITED = b"x = {  'a':1 }\n\n\ndef f( a ):\n    return a\n\n\ndef added(b):\n    return b\n\n\ny=[1,2]\n"


def _workspace() -> WorkspaceSession:
    scope = WorkspaceScope(user_id=uuid.UUID(int=7), conversation_id=uuid.uuid4())
    return WorkspaceSession(
        scope, store=MemoryWorkspaceStore(), limits=Limits(quota_bytes=8 * 1024 * 1024, max_files=200)
    )


def test_line_ranges_are_the_lines_the_change_wrote_merged():
    assert affected.line_ranges("a\nb\nc\n", "a\nB\nnew\nc\nd\n") == [(2, 3), (5, 5)]
    assert affected.line_ranges("a\nb\n", "a\n") == []


def test_globs_match_the_path_or_the_name_and_no_glob_keeps_all():
    assert affected.matches_globs("app/x.py", ["*.py"])
    assert affected.matches_globs("app/x.py", ["app/*"])
    assert not affected.matches_globs("app/x.md", ["*.py", "*.pyi"])
    assert affected.matches_globs("anything.txt", [])


async def test_a_new_file_runs_whole_and_an_edited_unformatted_file_only_on_its_changed_lines():
    """The acceptance of the change: the drift of the existing file's untouched lines is never handed to the formatter."""
    workspace = _workspace()
    tree = [("backend/app/old.py", UNFORMATTED), ("backend/README.md", b"# x\n"), ("frontend/a.py", b"z = 1\n")]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="c" * 40, path="co", sub_paths=[], files=tree
    )
    await workspace.put_tree([(f"co/{p}", d) for p, d in tree] + [(record.record_path, record.to_json())])
    await workspace.put_tree(
        [
            ("co/backend/app/old.py", EDITED),
            ("co/backend/app/new.py", b"def g( ):\n    pass\n"),
            ("co/backend/README.md", b"# x\n\nmore\n"),
            ("co/frontend/a.py", b"z = 2\n"),
        ]
    )
    changes = changes_since(record, await workspace.entries(refresh=True))

    async def read_base(repo_path: str) -> bytes | str:
        return dict(tree)[repo_path]

    files = await affected.changed_files(
        workspace, record, changes, cwd="co/backend", read_base=read_base, globs=["*.py", "*.pyi"], lines=True
    )
    # Outside the check's directory (frontend/) is not named; prose is left out by the globs and said.
    # The four inserted lines (def added, its body, two blank lines); lines 1-7 and the drift on line 12 are not named.
    assert files.args == ["app/new.py", "app/old.py:8-11"]
    assert files.skipped == ["README.md"]
    text = files.describe(mode="lines")
    assert text.startswith("Changed lines: 2 file(s)") and "README.md" in text

    whole = await affected.changed_files(
        workspace, record, changes, cwd="co/backend", read_base=read_base, globs=["*.py"]
    )
    assert whole.args == ["app/new.py", "app/old.py"]

    # A repository-wide selection script takes the files outside its directory too, relative to it.
    every = await affected.changed_files(
        workspace, record, changes, cwd="co/backend", read_base=read_base, whole_repository=True
    )
    assert every.args == ["README.md", "app/new.py", "app/old.py", "../frontend/a.py"]


async def test_an_empty_change_after_a_commit_says_committed_lines_are_left_out():
    """#11122: once a commit moved the record, an empty change must not read as "the committed lines were checked"."""
    workspace = _workspace()
    tree = [("backend/app/old.py", UNFORMATTED)]
    record = build_record(
        provider="github", repository="o/r", ref="b", commit="c" * 40, path="co", sub_paths=[], files=tree
    )
    await workspace.put_tree([(f"co/{p}", d) for p, d in tree] + [(record.record_path, record.to_json())])
    changes = changes_since(record, await workspace.entries(refresh=True))
    assert changes.empty

    async def read_base(repo_path: str) -> bytes | str:
        return dict(tree)[repo_path]

    files = await affected.changed_files(workspace, record, changes, cwd="co/backend", read_base=read_base)
    assert files.args == []
    assert "commits made from it" in affected.COMMITTED_LEFT_OUT
    assert "as args" in affected.COMMITTED_LEFT_OUT


async def test_an_unreadable_base_passes_the_file_whole_and_a_pure_removal_checks_nothing():
    workspace = _workspace()
    tree = [("backend/a.py", b"a = 1\nb = 2\n"), ("backend/b.py", b"c = 3\n")]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="c" * 40, path="co", sub_paths=[], files=tree
    )
    await workspace.put_tree([(f"co/{p}", d) for p, d in tree] + [(record.record_path, record.to_json())])
    await workspace.put_tree([("co/backend/a.py", b"a = 1\n"), ("co/backend/b.py", b"c = 4\n")])
    changes = changes_since(record, await workspace.entries(refresh=True))

    async def read_base(repo_path: str) -> bytes | str:
        return dict(tree)[repo_path] if repo_path == "backend/a.py" else "not readable"

    files = await affected.changed_files(workspace, record, changes, cwd="co/backend", read_base=read_base, lines=True)
    assert files.args == ["b.py"]
    assert any("passed whole" in n and "b.py" in n for n in files.notes)
    assert any("Only lines removed" in n and "a.py" in n for n in files.notes)
    assert files.removed_only == ["a.py"]


async def test_bare_paths_named_to_a_fixer_are_narrowed_to_the_changed_lines():
    """The acceptance of #11073: naming a modified file to a "lines" check hands it the changed range only."""
    workspace = _workspace()
    tree = [("backend/app/old.py", UNFORMATTED), ("backend/app/same.py", b"q=1\n"), ("backend/app/cut.py", b"a\nb\n")]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="c" * 40, path="co", sub_paths=[], files=tree
    )
    await workspace.put_tree([(f"co/{p}", d) for p, d in tree] + [(record.record_path, record.to_json())])
    await workspace.put_tree(
        [
            ("co/backend/app/old.py", EDITED),
            ("co/backend/app/new.py", b"def g( ):\n    pass\n"),
            ("co/backend/app/cut.py", b"a\n"),
        ]
    )
    changes = changes_since(record, await workspace.entries(refresh=True))

    async def read_base(repo_path: str) -> bytes | str:
        return dict(tree)[repo_path]

    files = await affected.changed_files(
        workspace, record, changes, cwd="co/backend", read_base=read_base, globs=["*.py"], lines=True
    )
    # A bare modified file gets its range; an untouched one passes whole and is said; a ranged arg is kept.
    args, notes = affected.narrow_args(["app/old.py", "app/same.py", "app/x.py:1-2"], files)
    assert args == ["app/old.py:8-11", "app/same.py", "app/x.py:1-2"]
    assert any("Not changed since the checkout" in n and "app/same.py" in n for n in notes)
    # A directory is the changed files under it; a file the change only cut lines from is left out.
    args, notes = affected.narrow_args(["./app/"], files)
    assert args == ["app/new.py", "app/old.py:8-11"]
    args, notes = affected.narrow_args(["app/cut.py"], files)
    assert args == [] and any("Only lines removed" in n for n in notes)
    assert affected.narrow_args(["."], files)[0] == ["app/new.py", "app/old.py:8-11"]
    # An option alone runs on the whole change, as no args would.
    assert affected.narrow_args(["--write"], files) == (["--write", "app/new.py", "app/old.py:8-11"], [])
    assert affected.narrow_args(["--write", "app/old.py"], files)[0] == ["--write", "app/old.py:8-11"]
    # The value of a declared option is not a path (#6442): the change still follows it, in both forms.
    change = ["app/new.py", "app/old.py:8-11"]
    part = ("--part",)
    assert affected.narrow_args(["--part", "1/6"], files, value_options=part) == (["--part", "1/6", *change], [])
    assert affected.narrow_args(["--part=1/6"], files, value_options=part) == (["--part=1/6", *change], [])
    # A path beside it is narrowed, the value kept as given and never said unchanged.
    assert affected.narrow_args(["--part", "1/6", "app/old.py"], files, value_options=part) == (
        ["--part", "1/6", "app/old.py:8-11"],
        [],
    )
    assert affected.names_a_path(["--part", "1/6"]) and not affected.names_a_path(["--part", "1/6"], part)


async def test_lines_a_pushed_commit_wrote_stay_the_branchs_own_after_the_push() -> None:
    """changed-lines-baseline-after-push: once create_github_commit(from_checkout) moved the record, the files the
    branch added stay whole and a modified file is ranged against the commit it was checked out at; the drift main
    already had on untouched lines is still left out."""
    workspace = _workspace()
    tree = [("backend/app/old.py", UNFORMATTED), ("backend/app/same.py", b"q=1\n")]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="a" * 40, path="co", sub_paths=[], files=tree
    )
    new = b"def g( ):\n    x: int = 'no'\n    return x\n"
    pushed = advance(
        record,
        commit="b" * 40,
        ref="fix/x",
        written={"backend/app/new.py": new, "backend/app/old.py": EDITED},
        removed=(),
    )
    assert pushed.commit == "b" * 40 and pushed.baseline == "a" * 40
    assert pushed.branch_paths() == {"backend/app/new.py": "A", "backend/app/old.py": "M"}
    await workspace.put_tree(
        [
            ("co/backend/app/old.py", EDITED),
            ("co/backend/app/new.py", new),
            ("co/backend/app/same.py", b"q=1\n"),
            (pushed.record_path, pushed.to_json()),
        ]
    )
    changes = changes_since(pushed, await workspace.entries(refresh=True))
    assert changes.empty
    reads: list[str] = []

    async def read_base(repo_path: str) -> bytes | str:
        reads.append(repo_path)
        return dict(tree)[repo_path]

    files = await affected.changed_files(
        workspace, pushed, changes, cwd="co/backend", read_base=read_base, globs=["*.py"], lines=True
    )
    # (1) the added file whole: its format and type findings are the branch's; the edit's lines against main.
    # (2) lines 1-7 and the drift on line 12 of old.py, and same.py, are not the branch's: still left out.
    assert files.args == ["app/new.py", "app/old.py:8-11"]
    assert reads == ["backend/app/old.py"]


async def test_after_a_push_a_new_edit_joins_the_committed_change_and_a_fresh_checkout_is_unchanged() -> None:
    """The after-push path: a second edit of a committed file is ranged with the commit's lines; a record no commit
    moved keeps the old baseline (its commit) and the old change."""
    tree = [("backend/app/old.py", UNFORMATTED)]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="a" * 40, path="co", sub_paths=[], files=tree
    )
    assert record.baseline == "a" * 40 and record.branch_paths() == {}
    assert checkout_mod.baseline_origin(record) == checkout_mod.origin(record)
    assert "base" not in json.loads(record.to_json())
    pushed = advance(record, commit="b" * 40, ref="fix/x", written={"backend/app/old.py": EDITED}, removed=())
    again = advance(pushed, commit="c" * 40, ref="fix/x", written={"backend/app/n.py": b"z\n"}, removed=())
    assert again.baseline == "a" * 40
    assert again.branch_paths() == {"backend/app/old.py": "M", "backend/app/n.py": "A"}
    assert "a" * 12 in checkout_mod.baseline_origin(again) and "c" * 12 in checkout_mod.baseline_origin(again)
    # A file the branch added then deleted is no longer part of its change.
    gone = advance(again, commit="d" * 40, ref="fix/x", written={}, removed=["backend/app/n.py"])
    assert gone.branch_paths() == {"backend/app/old.py": "M"}
    # The record round-trips its baseline.
    read = CheckoutRecord.from_json(gone.to_json(), path="co")
    assert read.baseline == "a" * 40 and read.branch_paths() == {"backend/app/old.py": "M"}

    workspace = _workspace()
    third = EDITED + b"\n\ndef more( ):\n    pass\n"
    await workspace.put_tree([("co/backend/app/old.py", third), (gone.record_path, gone.to_json())])
    changes = changes_since(gone, await workspace.entries(refresh=True))
    assert changes.modified == ("backend/app/old.py",)

    async def read_base(repo_path: str) -> bytes | str:
        return dict(tree)[repo_path]

    files = await affected.changed_files(workspace, gone, changes, cwd="co/backend", read_base=read_base, lines=True)
    assert files.args == ["app/old.py:8-11,13-16"]


def test_a_rebase_moves_the_branch_baseline_to_the_ref() -> None:
    tree = [("backend/app/old.py", UNFORMATTED)]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="a" * 40, path="co", sub_paths=[], files=tree
    )
    pushed = advance(record, commit="b" * 40, ref="fix/x", written={"backend/app/old.py": EDITED}, removed=())
    moved = rebased_record(pushed, ref="main", commit="e" * 40, theirs=dict(tree))
    assert moved.baseline == "e" * 40 and moved.branch_paths() == {}


def test_checks_toml_declares_the_affected_mode_and_its_globs():
    specs = load_checks(
        '[check.fmt]\nargv = ["fmt"]\naffected = "lines"\naffected_globs = ["*.py"]\n[check.unit]\nargv = ["pytest"]\n'
    )
    assert specs["fmt"].affected == "lines" and specs["fmt"].affected_globs == ("*.py",)
    assert specs["unit"].affected == "tests" and specs["unit"].affected_globs == ()
    listing = describe_checks(specs)
    assert "[affected=true: the changed lines]" in listing and "unit: pytest" in listing
    with pytest.raises(ChecksError, match="affected must be one of"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "everything"\n')
    with pytest.raises(ChecksError, match="affected_globs applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected_globs = ["*.py"]\n')


def test_checks_toml_declares_the_ratchet_gates_a_tests_check_always_runs():
    specs = load_checks('[check.unit]\nargv = ["vitest"]\naffected_always = ["tests_unit/*-gate.test.ts"]\n')
    assert specs["unit"].affected_always == ("tests_unit/*-gate.test.ts",)
    with pytest.raises(ChecksError, match="affected_always applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "lines"\naffected_always = ["a.test.ts"]\n')
    with pytest.raises(ChecksError, match="affected_always must be a list"):
        load_checks('[check.x]\nargv = ["x"]\naffected_always = "a.test.ts"\n')


def test_checks_toml_declares_the_source_scan_gate_patterns_of_a_tests_check() -> None:
    specs = load_checks('[check.unit]\nargv = ["pytest"]\naffected_scan_patterns = ["from tests import app_sources"]\n')
    assert specs["unit"].affected_scan_patterns == ("from tests import app_sources",)
    with pytest.raises(ChecksError, match="affected_scan_patterns applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "lines"\naffected_scan_patterns = ["a"]\n')
    with pytest.raises(ChecksError, match="is not a regular expression"):
        load_checks('[check.x]\nargv = ["x"]\naffected_scan_patterns = ["("]\n')


def test_checks_toml_declares_the_source_scan_gate_limit_of_a_tests_check() -> None:
    specs = load_checks('[check.unit]\nargv = ["pytest"]\naffected_scan_limit = 8\n')
    assert specs["unit"].affected_scan_limit == 8
    assert load_checks('[check.unit]\nargv = ["pytest"]\n')["unit"].affected_scan_limit == 0
    with pytest.raises(ChecksError, match="affected_scan_limit applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "lines"\naffected_scan_limit = 3\n')
    for bad in ("-1", "true", '"8"'):
        with pytest.raises(ChecksError, match="affected_scan_limit must be"):
            load_checks(f'[check.x]\nargv = ["x"]\naffected_scan_limit = {bad}\n')


def test_the_repository_backend_unit_check_caps_its_source_scan_gates() -> None:
    """#6190: about 50 app_sources tripwires in one process were OOM-killed at the sandbox's 4 GiB."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    spec = load_checks((root / ".xtm-one" / "checks.toml").read_text(encoding="utf-8"))["backend-unit"]
    assert 0 < spec.affected_scan_limit <= 10
    # 56 files with 8 gates were still OOM-killed at 4 GiB; 19 passed in 98 s. The gates and the
    # always gates fit under the run limit beside some named hits.
    assert len(spec.affected_always) + spec.affected_scan_limit < spec.affected_run_limit <= 30
    # The 7 always gates alone were still OOM-killed in one process: the files run 4 per process.
    assert spec.argv[:5] == ("python", "-m", "scripts.batch_pytest", "--batch", "4")


def test_checks_toml_declares_the_run_limit_of_a_tests_check() -> None:
    specs = load_checks('[check.unit]\nargv = ["pytest"]\naffected_run_limit = 24\n')
    assert specs["unit"].affected_run_limit == 24
    assert load_checks('[check.unit]\nargv = ["pytest"]\n')["unit"].affected_run_limit == 0
    with pytest.raises(ChecksError, match="affected_run_limit applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "files"\naffected_run_limit = 3\n')
    for bad in ("-1", "true", '"24"'):
        with pytest.raises(ChecksError, match="affected_run_limit must be"):
            load_checks(f'[check.x]\nargv = ["x"]\naffected_run_limit = {bad}\n')


def test_the_repository_backend_unit_check_selects_the_app_sources_tripwires() -> None:
    """#659 was dequeued on a flag-tier guard of test_assignment_visibility.py that affected=true never ran."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    spec = load_checks((root / ".xtm-one" / "checks.toml").read_text(encoding="utf-8"))["backend-unit"]
    guard = (root / "backend" / "tests" / "test_assignment_visibility.py").read_text(encoding="utf-8")
    assert any(re.search(pattern, guard) for pattern in spec.affected_scan_patterns)


def test_the_repository_frontend_unit_check_always_runs_the_form_ratchet_gates():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    spec = load_checks((root / ".xtm-one" / "checks.toml").read_text(encoding="utf-8"))["frontend-unit"]
    assert "tests_unit/form-controls-gate.test.ts" in spec.affected_always
    assert "src/pages/settings/settings-form-kit.test.ts" in spec.affected_always
    for path in spec.affected_always:
        assert (root / "frontend" / path).is_file(), path


def test_the_repository_frontend_unit_check_runs_the_affected_tests_without_args() -> None:
    """A bare frontend-unit call never starts the 855-file suite (337 s on ECONNREFUSED 127.0.0.1:3100)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    spec = load_checks((root / ".xtm-one" / "checks.toml").read_text(encoding="utf-8"))["frontend-unit"]
    assert spec.affected == "tests" and spec.affected_by_default
    assert 0 < spec.whole_timeout < spec.timeout
    # The whole suite ran 889 s in the sandbox on 14 Nov 2026 (#11815): its bound keeps headroom over that.
    assert spec.whole_timeout >= 1200
    # The sharded opt-in, as ci.yml splits the suite, is named where the listing shows it.
    assert "--shard=K/3" in spec.description


@pytest.mark.parametrize("name", ["backend-format", "backend-format-fix"])
def test_the_repository_format_checks_run_on_the_changed_files(name: str) -> None:
    spec = _repository_check(name)
    # Whole files, never line ranges: writing part of a statement ruff lays out again changes the code (#6759).
    assert spec.affected == "files" and "*.py" in spec.affected_globs
    # A checkout has no .git: without args the check runs on the change, never the whole backend.
    assert spec.affected_by_default
    # A directory named as an arg is narrowed to its changed files; --whole takes it as given.
    assert spec.affected_narrows_args


def test_affected_by_default_is_a_files_or_lines_switch_shown_in_the_listing():
    specs = load_checks('[check.fmt]\nargv = ["fmt"]\naffected = "lines"\naffected_by_default = true\n')
    assert specs["fmt"].affected_by_default
    assert "[no args: affected=true; --whole alone: the whole run, at most 600 s]" in describe_checks(specs)
    assert not load_checks('[check.fmt]\nargv = ["fmt"]\naffected = "lines"\n')["fmt"].affected_by_default
    with pytest.raises(ChecksError, match="affected_by_default must be true or false"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "files"\naffected_by_default = "yes"\n')


def test_a_tests_check_may_run_on_the_change_by_default_with_a_bounded_whole_run() -> None:
    specs = load_checks(
        '[check.unit]\nargv = ["vitest"]\ntimeout = 1800\naffected_by_default = true\nwhole_timeout = 900\n'
    )
    assert specs["unit"].affected == "tests" and specs["unit"].affected_by_default
    assert specs["unit"].whole_timeout == 900
    assert "--whole alone: the whole run, at most 900 s" in describe_checks(specs)
    # The bound never exceeds the check's own timeout.
    capped = load_checks('[check.u]\nargv = ["v"]\ntimeout = 60\naffected_by_default = true\nwhole_timeout = 900\n')
    assert capped["u"].whole_timeout == 60
    # On a tests check whole_timeout alone turns it on: a parser older than the key ignores it.
    assert load_checks('[check.u]\nargv = ["v"]\nwhole_timeout = 900\n')["u"].affected_by_default
    with pytest.raises(ChecksError, match="whole_timeout applies to"):
        load_checks('[check.u]\nargv = ["v"]\naffected = "files"\nwhole_timeout = 900\n')
    with pytest.raises(ChecksError, match="whole_timeout must be a positive number"):
        load_checks('[check.u]\nargv = ["v"]\naffected_by_default = true\nwhole_timeout = "long"\n')


def test_affected_narrows_args_is_a_files_or_lines_switch_shown_in_the_listing():
    specs = load_checks('[check.fix]\nargv = ["fix"]\naffected = "lines"\naffected_narrows_args = true\n')
    assert specs["fix"].affected_narrows_args
    assert "[args narrowed to the changed lines; --whole: as given]" in describe_checks(specs)
    with pytest.raises(ChecksError, match="affected_narrows_args applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected_narrows_args = true\n')
    with pytest.raises(ChecksError, match="affected_narrows_args must be true or false"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "lines"\naffected_narrows_args = 1\n')


def test_affected_whole_repository_is_a_files_switch_shown_in_the_listing():
    specs = load_checks('[check.q]\nargv = ["q"]\naffected = "files"\naffected_whole_repository = true\n')
    assert specs["q"].affected_whole_repository
    assert "changed files of the whole repository" in describe_checks(specs)
    with pytest.raises(ChecksError, match="affected_whole_repository applies"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "lines"\naffected_whole_repository = true\n')
    with pytest.raises(ChecksError, match="affected_whole_repository must be true or false"):
        load_checks('[check.x]\nargv = ["x"]\naffected = "files"\naffected_whole_repository = 1\n')


def test_the_repository_lint_checks_take_a_path_and_cover_the_lab():
    from pathlib import Path

    from app.services.sandbox_workspace.checks import command_argv

    text = (Path(__file__).resolve().parents[2] / ".xtm-one" / "checks.toml").read_text(encoding="utf-8")
    checks = load_checks(text)
    backend = checks["backend-lint"]
    assert command_argv(backend)[-1] == "."
    assert command_argv(backend, ["app/x.py"])[-1] == "app/x.py" and "." not in command_argv(backend, ["app/x.py"])
    lab = checks["lab-lint"]
    assert lab.cwd == ".xtm-one" and lab.report == "sarif"
    assert "--isolated" in lab.argv and lab.default_args == ("lab", "stores.py")
    assert command_argv(lab, ["lab/lab_asgi.py"])[-1] == "lab/lab_asgi.py"


REPOSITORY = Path(__file__).resolve().parents[2]


def _repository_check(name: str) -> CheckSpec:
    return load_checks((REPOSITORY / ".xtm-one" / "checks.toml").read_text(encoding="utf-8"))[name]


def _run_formatter(name: str, args: list[str], backend: Path) -> subprocess.CompletedProcess[str]:
    """The declared check *name* on *args*, its own argv run in *backend* with the ruff of this environment."""
    ruff = shutil.which("ruff") or shutil.which("ruff", path=str(Path(sys.executable).parent))
    if ruff is None:
        pytest.skip("ruff is not installed")
    argv = command_argv(_repository_check(name), args)
    assert argv[0] == "ruff"
    return subprocess.run([ruff, *argv[1:]], cwd=backend, capture_output=True, text=True, check=False)  # noqa: S603


@pytest.fixture
def backend(tmp_path: Path) -> Path:
    """A backend/ directory with the repository's own formatter configuration."""
    shutil.copy(REPOSITORY / "backend" / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / "app").mkdir()
    return tmp_path


#: The statement of #6759: ruff lays its three lines out another way, still on three lines.
RELAID = '''"""A module."""


def decide(version, known, product):
    status, reason = FixResolver(
        None, None, (), platform_neutral=True, lines=known, product=product
    ).status(version, None)
    return status, reason
'''
RELAID_FORMATTED = '''"""A module."""


def decide(version, known, product):
    status, reason = FixResolver(None, None, (), platform_neutral=True, lines=known, product=product).status(
        version, None
    )
    return status, reason
'''


def test_a_statement_laid_out_again_keeps_its_arguments(backend: Path) -> None:
    """#6759: the fixer wrote the middle line of the new layout between the outer lines of the old one."""
    target = backend / "app" / "x.py"
    target.write_text(RELAID, encoding="utf-8")
    checked = _run_formatter("backend-format", ["app/x.py"], backend)
    assert checked.returncode == 1 and "+        version, None" in checked.stdout
    assert target.read_text(encoding="utf-8") == RELAID
    assert _run_formatter("backend-format-fix", ["app/x.py"], backend).returncode == 0
    assert target.read_text(encoding="utf-8") == RELAID_FORMATTED
    assert ast.dump(ast.parse(RELAID_FORMATTED)) == ast.dump(ast.parse(RELAID))
    assert _run_formatter("backend-format", ["app/x.py"], backend).returncode == 0


async def test_the_fixer_formats_the_changed_files_whole_and_no_other(backend: Path) -> None:
    """Without args: a new file is formatted whole, a formatted file only moves where the change drifted."""
    formatted = 'first = {"a": 1}\n\n\ndef f(a):\n    return a\n\n\nlast = [1, 2]\n'
    drifted = formatted.replace("    return a\n", "    return  g( a,'b' )\n")
    before = {"backend/app/old.py": formatted, "backend/app/same.py": "q=1\n"}
    after = {**before, "backend/app/old.py": drifted, "backend/app/new.py": "y=[1,2]\ndef h( ):\n    pass\n"}
    workspace = _workspace()
    tree = [(path, text.encode()) for path, text in before.items()]
    record = build_record(
        provider="github", repository="o/r", ref="main", commit="c" * 40, path="co", sub_paths=[], files=tree
    )
    await workspace.put_tree([(f"co/{p}", d) for p, d in tree] + [(record.record_path, record.to_json())])
    await workspace.put_tree([(f"co/{path}", text.encode()) for path, text in after.items()])
    changes = changes_since(record, await workspace.entries(refresh=True))

    async def read_base(repo_path: str) -> bytes | str:
        return before[repo_path].encode()

    spec = _repository_check("backend-format-fix")
    files = await affected.changed_files(
        workspace,
        record,
        changes,
        cwd="co/backend",
        read_base=read_base,
        globs=spec.affected_globs,
        lines=spec.affected == "lines",
    )
    assert files.args == ["app/new.py", "app/old.py"]
    # A directory named as an arg is the same change, never the file it did not touch.
    assert affected.narrow_args(["."], files) == (["app/new.py", "app/old.py"], [])
    for path, text in after.items():
        (backend / path.removeprefix("backend/")).write_text(text, encoding="utf-8")
    assert _run_formatter("backend-format-fix", files.args, backend).returncode == 0
    old = (backend / "app" / "old.py").read_text(encoding="utf-8")
    assert old == formatted.replace("    return a\n", '    return g(a, "b")\n')
    assert (backend / "app" / "new.py").read_text(encoding="utf-8") == "y = [1, 2]\n\n\ndef h():\n    pass\n"
    assert (backend / "app" / "same.py").read_text(encoding="utf-8") == "q=1\n"


@pytest.mark.parametrize("check", ["backend-format", "backend-format-fix"])
def test_a_line_range_is_refused_and_nothing_is_written(check: str, backend: Path) -> None:
    target = backend / "app" / "x.py"
    target.write_text(RELAID, encoding="utf-8")
    done = _run_formatter(check, ["app/x.py:6-6"], backend)
    assert done.returncode == 2 and "app/x.py:6-6" in done.stderr
    assert target.read_text(encoding="utf-8") == RELAID


def test_a_file_the_configuration_excludes_stays_as_it_is_when_named(backend: Path) -> None:
    (backend / "pyproject.toml").write_text('[tool.ruff]\nextend-exclude = ["app/vendored.py"]\n', encoding="utf-8")
    target = backend / "app" / "vendored.py"
    target.write_text("q=1\n", encoding="utf-8")
    assert _run_formatter("backend-format-fix", ["app/vendored.py"], backend).returncode == 0
    assert target.read_text(encoding="utf-8") == "q=1\n"
    assert _run_formatter("backend-format", ["app/vendored.py"], backend).returncode == 0
