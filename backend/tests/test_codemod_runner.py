"""The Python codemod runner (scripts/codemod.py), alone and under sandbox_codemod (#7267)."""

from __future__ import annotations

import json
import posixpath
import uuid
from pathlib import Path

import pytest

from app.services.sandbox_workspace import codemod, commands
from app.services.sandbox_workspace.checks import CHECKS_FILE, ChecksError, load_checks
from app.services.sandbox_workspace.run import WorkspaceCall, _note_source_writes
from scripts import codemod as runner
from tests.test_sandbox_workspace_tools import _call, _composite, _put, _workspace_bytes, store  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
FRONTEND = '[check.frontend-codemod]\nargv = ["node", "scripts/codemod.mjs"]\ncwd = "frontend"\nimage = "nodejs-dev"\n'
BACKEND = '[check.backend-codemod]\nargv = ["python", "-m", "scripts.codemod"]\ncwd = "backend"\nimage = "python-dev"\n'
JS = 'codemod = { transforms = [".mjs", ".js"], files = ["*.ts", "*.tsx"] }\n'
PY = 'codemod = { transforms = [".py"], files = ["*.py"] }\n'
RENAME = b"def transform(path, source, parse):\n    return source.replace('from old import', 'from new import')\n"


# -- the runner ---------------------------------------------------------------


def _run(tmp_path: Path, monkeypatch, transform: str, files: dict[str, bytes]) -> tuple[dict, Path]:
    """The result of the runner over *files*, called from repo/backend as the check calls it, and the staging directory."""
    cwd = tmp_path / "repo" / "backend"
    staging = tmp_path / codemod.STAGING_DIR / "r1"
    for directory in (cwd, staging, tmp_path / "work"):
        directory.mkdir(parents=True, exist_ok=True)
    (tmp_path / "work" / "t.py").write_text(transform)
    for path, data in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    root = codemod.root_from("repo/backend")
    request = codemod.request(transform="work/t.py", files=list(files), root=root)
    (staging / codemod.REQUEST_FILE).write_bytes(request)
    monkeypatch.chdir(cwd)
    assert runner.main([f"{root}/{codemod.STAGING_DIR}/r1"]) == 0
    return json.loads((staging / codemod.RESULT_FILE).read_text()), staging


def test_the_runner_stages_the_text_as_returned_and_never_writes_a_source(tmp_path, monkeypatch):
    odd = b"\xef\xbb\xbfx  =  1\r\ny = 'a'\r\n"
    result, staging = _run(
        tmp_path,
        monkeypatch,
        "def transform(*, path, source, parse):\n    parse(source)\n    return source.replace('1', '2') if path.endswith('a.py') else None\n",
        {"repo/backend/a.py": odd, "repo/backend/b.py": b"z = 1\n"},
    )
    assert result == {
        "files": [
            {"path": "repo/backend/a.py", "changed": True, "parse_errors": []},
            {"path": "repo/backend/b.py", "changed": False},
        ]
    }
    # The byte order mark, the spacing and the line endings are the transform's own output.
    assert (staging / codemod.OUTPUT_DIR / "repo/backend/a.py").read_bytes() == odd.replace(b"1", b"2")
    assert (tmp_path / "repo/backend/a.py").read_bytes() == odd


def test_the_runner_names_each_file_that_fails_and_goes_on(tmp_path, monkeypatch):
    transform = (
        "def transform(path, source, parse):\n"
        "    if 'broken' in path:\n        return source + 'def (:\\n'\n"
        "    if 'boom' in path:\n        raise KeyError('missing')\n"
        "    if 'exit' in path:\n        raise SystemExit(3)\n"
        "    if 'typed' in path:\n        return parse(source)\n"
        "    return source + 'y = 2\\n'\n"
    )
    names = ["broken", "boom", "exit", "typed", "fine"]
    result, _staging = _run(tmp_path, monkeypatch, transform, {f"repo/backend/{n}.py": b"x = 1\n" for n in names})
    broken, boom, exited, typed, fine = result["files"]
    assert broken["changed"] and broken["parse_errors"] == ["invalid syntax (line 2)"]
    assert boom["error"] == "KeyError: 'missing'"
    assert exited["error"] == "SystemExit: 3"
    assert typed["error"] == "TypeError: transform returned Module, not the new text or None"
    assert fine == {"path": "repo/backend/fine.py", "changed": True, "parse_errors": []}


@pytest.mark.parametrize(
    ("transform", "expected"),
    [
        ("x = 1\n", "defines no transform(path, source, parse) function"),
        ("def (:\n", "SyntaxError"),
        ("raise SystemExit(1)\n", "SystemExit: 1"),
    ],
)
def test_a_module_that_cannot_be_used_is_said_in_the_result(tmp_path, monkeypatch, transform, expected):
    result, _staging = _run(tmp_path, monkeypatch, transform, {"repo/backend/a.py": b"x = 1\n"})
    assert result["files"] == []
    assert result["error"].startswith("work/t.py: ") and expected in result["error"]


def test_a_path_outside_its_tree_is_refused(tmp_path):
    assert runner.inside(tmp_path, "a/b.py") == tmp_path / "a" / "b.py"
    for path in ("../b.py", "a/../../b.py", str(tmp_path / "b.py"), "."):
        with pytest.raises(ValueError, match="outside"):
            runner.inside(tmp_path, path)


def test_the_runner_needs_its_staging_directory(capsys):
    assert runner.main([]) == 2
    assert "usage" in capsys.readouterr().err


# -- which check runs a transform ---------------------------------------------


def test_this_repository_runs_each_transform_with_its_own_runner():
    specs = load_checks((REPO / CHECKS_FILE).read_text(encoding="utf-8"))
    assert codemod.pick_check(specs, "work/t.py", "repo") == "backend-codemod"
    assert codemod.pick_check(specs, "work/t.mjs", "repo") == "frontend-codemod"
    assert codemod.pick_check(specs, "work/t.js", "repo") == "frontend-codemod"
    assert specs["backend-codemod"].argv == ("python", "-m", "scripts.codemod")
    assert specs["backend-codemod"].image == "python-dev"


def test_the_only_check_without_a_declaration_takes_any_transform():
    specs = load_checks(FRONTEND)
    assert codemod.pick_check(specs, "work/t.mjs", "repo") == "frontend-codemod"
    assert codemod.pick_check(specs, "work/t.ts", "repo") == "frontend-codemod"


def test_several_matches_or_none_is_refused_with_the_checks_named():
    twice = load_checks(BACKEND + PY + BACKEND.replace("backend-codemod", "tools-codemod") + PY)
    with pytest.raises(codemod.CodemodError, match=r"several codemod checks .*: backend-codemod, tools-codemod\. "):
        codemod.pick_check(twice, "work/t.py", "repo")
    both = load_checks(FRONTEND + JS + BACKEND + PY)
    with pytest.raises(codemod.CodemodError, match=r"a \.rb transform: backend-codemod \(\.py\); frontend-codemod \("):
        codemod.pick_check(both, "work/t.rb", "repo")
    undeclared = load_checks(FRONTEND + BACKEND)
    with pytest.raises(codemod.CodemodError, match=r"backend-codemod \(declares no transform extension\)"):
        codemod.pick_check(undeclared, "work/t.py", "repo")
    with pytest.raises(codemod.CodemodError, match="declares no codemod check"):
        codemod.pick_check(load_checks('[check.lint]\nargv = ["true"]\n'), "work/t.py", "repo")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('[check.lint]\nargv = ["true"]\n' + PY, "a name ending in codemod"),
        (BACKEND + 'codemod = ".py"\n', "must be a table"),
        (BACKEND + 'codemod = { transforms = [".py"], language = "python" }\n', "must be a table"),
        (BACKEND + 'codemod = { files = ["*.py"] }\n', "lower-case file extensions"),
        (BACKEND + 'codemod = { transforms = ["py"] }\n', "lower-case file extensions"),
        (BACKEND + 'codemod = { transforms = [".py"], files = "*.py" }\n', "codemod.files must be a list"),
    ],
)
def test_a_malformed_declaration_is_refused(text, expected):
    with pytest.raises(ChecksError, match=expected):
        load_checks(text)


# -- the tool over the runner -------------------------------------------------


@pytest.fixture
def offered(monkeypatch, store):  # noqa: F811
    from app.core.config import settings

    monkeypatch.setattr("app.services.builtin_tools.sandbox_workspace.commands_offered", lambda: True)
    monkeypatch.setattr(settings, "opensandbox_images", {"nodejs-dev": "n", "python-dev": "p"})
    return store


def _in_container(tmp_path: Path, monkeypatch) -> list[commands.ResolvedCommand]:
    """run_with_fallback replaced by the real Python runner over the workspace files, mounted under *tmp_path*."""
    seen: list[commands.ResolvedCommand] = []

    async def run(command, *, workspace, **_kwargs):
        seen.append(command)
        for path in await workspace.entries(refresh=True):
            _entry, data = await workspace.get_bytes(path)
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / path).write_bytes(data)
        with monkeypatch.context() as patch:
            patch.chdir(tmp_path / command.cwd)
            runner.run(command.argv[-1])
        staging = posixpath.normpath(posixpath.join(command.cwd, command.argv[-1]))
        await workspace.put_tree(
            [(str(p.relative_to(tmp_path)), p.read_bytes()) for p in (tmp_path / staging).rglob("*") if p.is_file()]
        )
        return commands.CommandOutcome(text=f"{command.check}: exit 0", exit_code=0)

    monkeypatch.setattr(commands, "run_with_fallback", run)
    return seen


async def _seed(composite, transform: bytes, checks: str = FRONTEND + JS + BACKEND + PY) -> None:
    await _put(composite, "repo/.xtm-one/checks.toml", checks.encode())
    for name in ("a", "b", "c"):
        await _put(composite, f"repo/backend/app/{name}.py", f"from old import {name}\n".encode())
    await _put(composite, "work/t.py", transform)


async def test_a_python_transform_previews_then_writes_every_file_in_one_call(offered, monkeypatch, tmp_path):
    conversation = uuid.uuid4()
    composite, _ = _composite(conversation, uuid.uuid4())
    await _seed(composite, RENAME)
    seen = _in_container(tmp_path / "ws", monkeypatch)
    args = {"checkout": "repo", "transform": "work/t.py", "path_prefix": "repo/backend/app"}
    preview = await _call(composite, "sandbox_codemod", dry_run=True, **args)
    assert not preview.is_error, preview.content
    assert preview.content.startswith("Dry run, nothing written: 3 file(s) changed of 3 transformed")
    assert await _workspace_bytes(offered, conversation, "repo/backend/app/a.py") == b"from old import a\n"
    done = await _call(composite, "sandbox_codemod", **args)
    assert not done.is_error, done.content
    assert "+from new import a" in done.content
    for name in ("a", "b", "c"):
        data = await _workspace_bytes(offered, conversation, f"repo/backend/app/{name}.py")
        assert data == f"from new import {name}\n".encode()
    assert [c.check for c in seen] == ["backend-codemod", "backend-codemod"]


async def test_one_file_that_no_longer_parses_refuses_them_all(offered, monkeypatch, tmp_path):
    conversation = uuid.uuid4()
    composite, _ = _composite(conversation, uuid.uuid4())
    await _seed(
        composite,
        b"def transform(path, source, parse):\n    return 'def (:\\n' if path.endswith('b.py') else 'x = 1\\n'\n",
    )
    _in_container(tmp_path / "ws", monkeypatch)
    refused = await _call(
        composite,
        "sandbox_codemod",
        checkout="repo",
        transform="work/t.py",
        include_globs=["app/*.py", "a.py", "b.py", "c.py"],
    )
    assert refused.is_error
    assert "repo/backend/app/b.py: no longer parses: invalid syntax (line 1)" in refused.content
    for name in ("a", "b", "c"):
        data = await _workspace_bytes(offered, conversation, f"repo/backend/app/{name}.py")
        assert data == f"from old import {name}\n".encode()


async def test_the_named_check_wins_and_an_ambiguous_transform_runs_nothing(offered, monkeypatch, tmp_path):
    composite, _ = _composite(uuid.uuid4(), uuid.uuid4())
    tools = BACKEND.replace("backend-codemod", "tools-codemod")
    await _seed(composite, RENAME, checks=BACKEND + PY + tools + PY)
    seen = _in_container(tmp_path / "ws", monkeypatch)
    args = {"checkout": "repo", "transform": "work/t.py", "path_prefix": "repo/backend/app", "dry_run": True}
    refused = await _call(composite, "sandbox_codemod", **args)
    assert refused.is_error and "backend-codemod, tools-codemod" in refused.content
    assert seen == []
    named = await _call(composite, "sandbox_codemod", check="tools-codemod", **args)
    assert not named.is_error, named.content
    assert [c.check for c in seen] == ["tools-codemod"]


# -- the code_interpreter hint ------------------------------------------------


class _Session:
    """What _note_source_writes reads of a workspace session."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    async def entries(self) -> dict[str, bytes]:
        return self.files

    async def get_bytes(self, path: str) -> tuple[None, bytes]:
        if path not in self.files:
            raise FileNotFoundError(path)
        return None, self.files[path]


@pytest.mark.parametrize(
    ("checks", "count", "suffix", "backend", "named"),
    [
        (FRONTEND + JS + BACKEND + PY, codemod.MANY_FILES, "py", True, True),
        (FRONTEND + JS + BACKEND + PY, codemod.MANY_FILES - 1, "py", True, False),
        (FRONTEND + JS + BACKEND + PY, codemod.MANY_FILES, "md", True, False),
        (FRONTEND + JS, codemod.MANY_FILES, "py", True, False),
        ("not toml [", codemod.MANY_FILES, "py", True, False),
        (None, codemod.MANY_FILES, "py", True, False),
        (FRONTEND + JS + BACKEND + PY, codemod.MANY_FILES, "py", False, False),
    ],
)
async def test_the_source_write_hint_names_the_codemod_that_fits(monkeypatch, checks, count, suffix, backend, named):
    monkeypatch.setattr(commands, "commands_offered", lambda: backend)
    written = [f"xo/backend/app/m{i}.{suffix}" for i in range(count)]
    files = {"xo/.xtm-checkout": b"", **dict.fromkeys(written, b"")}
    if checks is not None:
        files[f"xo/{CHECKS_FILE}"] = checks.encode()
    call = WorkspaceCall(mounted=True)
    await _note_source_writes(_Session(files), written, call)
    (hint,) = call.hints
    assert "sandbox_edit_file" in hint
    assert ("sandbox_codemod (backend-codemod takes a .py transform)" in hint) is named
    assert ("sandbox_codemod" in hint) is named
