"""An argv whose program its image lacks runs on the first configured image that has it, and a history checkout
says when its git history was not built (#6778)."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

from app.core.config import settings
from app.services.sandbox_workspace import commands, detect
from app.services.sandbox_workspace.history import BUNDLE_NAME, make_bundle
from app.services.sandbox_workspace.session import WorkspaceSession
from tests.test_sandbox_history import _git, origin
from tests.test_sandbox_run_command import _resolve, _workspace, api

__all__ = ["api", "origin"]

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

#: What every image of the tests has: the shell and the tools the history prelude calls.
_BASE = ("sh", "cat", "dirname", "head", "mkdir", "mktemp", "mv", "rm", "sleep", "xargs")


@pytest.fixture
def images(api: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The sandbox API with one PATH per image: ``python`` has no git, ``toolchain-python`` has it."""
    programs = {"python": ("only-here",), "toolchain-python": ("git",), "toolchain-node": ("git",), "nodejs-dev": ()}
    monkeypatch.setattr(settings, "opensandbox_images", dict.fromkeys(programs, "image"))
    create = api.create
    api.created = []

    async def create_with_path(image: str, lifetime: float) -> Any:
        container = await create(image, lifetime)
        api.created.append(image)
        bin_dir = tmp_path / f"bin-{image}"
        if not bin_dir.exists():
            bin_dir.mkdir()
            for name in (*_BASE, *programs[image]):
                found = shutil.which(name)
                if found:
                    (bin_dir / name).symlink_to(found)
                else:
                    (bin_dir / name).write_text("#!/bin/sh\necho here\n")
                    (bin_dir / name).chmod(0o755)
            (bin_dir / "python").write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
            (bin_dir / "python").chmod(0o755)
        container.env = {"PATH": str(bin_dir), "TEST_IMAGE": image}
        return container

    api.create = create_with_path
    return api


async def _history_checkout(origin: Path) -> WorkspaceSession:
    workspace: WorkspaceSession = _workspace()
    bundle = await make_bundle(f"file://{origin}", ref="main", default_branch="main")
    names = _git(origin, "ls-tree", "-r", "--name-only", "main").split()
    files = [(f"co/{name}", _git(origin, "show", f"main:{name}").encode()) for name in names]
    await workspace.put_tree([*files, ("co/.xtm-checkout", b"{}"), (f"co/{BUNDLE_NAME}", bundle.data)])
    return workspace


async def _run(
    workspace: WorkspaceSession, api: Any, *argv: str, known: tuple[str, ...] = (), **call: Any
) -> commands.CommandOutcome:
    known_images = set(known or settings.opensandbox_images)
    command = await _resolve(  # type: ignore[no-untyped-call]
        workspace, argv=list(argv), allow_argv=True, known_images=known_images
    )
    return await commands.run_with_fallback(command, workspace=workspace, sandbox_api=api, **call)


IMAGE = ("python", "-c", "import os; print('ran on', os.environ['TEST_IMAGE'])")


async def test_git_as_argv_reads_the_history_on_the_first_image_that_has_it(images: Any, origin: Any) -> None:
    workspace = await _history_checkout(origin)
    log = await _run(workspace, images, "git", "log", "-1", "--format=%s")
    assert log.exit_code == 0 and "second" in log.text, log.text
    assert "Runs on the image 'toolchain-python': git does not exist on python." in log.text
    base = await _run(workspace, images, "git", "merge-base", "origin/main", "HEAD")
    assert base.exit_code == 0 and _git(origin, "rev-parse", "main").strip() in base.text, base.text
    status = await _run(workspace, images, "git", "status", "--porcelain")
    assert status.exit_code == 0 and "(no output)" in status.text, status.text
    # Two containers, each reused; nothing was sent to or started in the one without the program.
    assert images.created == ["python", "toolchain-python"]
    assert [c.launched for c in images.containers.values() if c.image == "python"] == [[]]


async def test_a_program_its_image_has_stays_on_it_with_and_without_history(images: Any, origin: Any) -> None:
    for workspace in (await _history_checkout(origin), _workspace()):
        await workspace.put_tree([("co/x.txt", b"x")])
        images.created.clear()
        outcome = await _run(workspace, images, *IMAGE)
        assert outcome.exit_code == 0 and "ran on python" in outcome.text, outcome.text
        assert images.created == ["python"] and "Runs on the image" not in outcome.text


async def test_a_command_that_ran_and_exited_127_is_not_run_again(images: Any) -> None:
    workspace = _workspace()
    await workspace.put_tree([("co/x.txt", b"x")])
    outcome = await _run(workspace, images, "sh", "-c", "echo once >>count.txt; git log")
    assert outcome.exit_code == 127 and images.created == ["python"], outcome.text
    _entry, count = await workspace.get_bytes("co/count.txt")
    assert count == b"once\n"
    # A file of the checkout is the same on every image: it is run as asked, never looked for elsewhere.
    missing = await _run(workspace, images, "./missing")
    assert missing.exit_code == 127 and images.created == ["python"], missing.text


async def test_a_program_no_configured_image_has_is_named(images: Any, origin: Any) -> None:
    workspace = await _history_checkout(origin)
    outcome = await _run(workspace, images, "git", "log", known=("python",))
    assert outcome.exit_code == 127 and not outcome.running
    assert outcome.text == "argv: nothing ran, git exists on none of the images configured for commands (python)."


async def test_background_goes_to_the_same_image_and_its_poll_says_so(images: Any, origin: Any) -> None:
    workspace = await _history_checkout(origin)
    outcome = await _run(workspace, images, "git", "log", "-1", "--format=%s", background=True)
    for _ in range(50):
        if not outcome.running:
            break
        await asyncio.sleep(0.1)
        outcome = await commands.poll_run(outcome.run_id, workspace=workspace, sandbox_api=images)
    assert outcome.exit_code == 0 and "second" in outcome.text
    assert "Runs on the image 'toolchain-python': git does not exist on python." in outcome.text
    slow = await _run(workspace, images, "python", "-c", "import time; time.sleep(30)", background=True)
    assert slow.running
    # The container that lacks the program is busy with another command: the lookup neither waits for it nor cuts it.
    held = next(c for c in images.containers.values() if c.image == "python")
    renewals = len(held.renewals)
    again = await _run(workspace, images, "git", "log", "-1", "--format=%s")
    assert again.exit_code == 0 and "second" in again.text, again.text
    assert min(held.renewals[renewals:]) > settings.code_interpreter_kernel_idle_seconds
    await commands.poll_run(slow.run_id, workspace=workspace, sandbox_api=images, stop=True)


async def test_a_command_on_an_image_without_git_is_told_the_history_was_not_built(images: Any, origin: Any) -> None:
    workspace = await _history_checkout(origin)
    shell = await _run(workspace, images, "sh", "-c", "git log | head -n 1")
    assert "git history was not built: the image 'python' has no git" in shell.text
    assert 'argv=["git", "log", "-1"]' in shell.text
    # Outside the checkout no bundle covers the directory, and without a bundle there is nothing to say.
    elsewhere = commands.ResolvedCommand(check="", argv=("sh", "-c", "true"), cwd="", timeout=60, image="python")
    assert "history" not in (await commands.run_command(elsewhere, workspace=workspace, sandbox_api=images)).text


async def test_a_failed_lookup_runs_the_command_as_asked(images: Any, monkeypatch: Any) -> None:
    async def broken(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("no answer")

    monkeypatch.setattr("app.services.sandbox_workspace.remote.has_program", broken)
    workspace = _workspace()
    await workspace.put_tree([("co/x.txt", b"x")])
    outcome = await _run(workspace, images, "git", "log")
    assert outcome.exit_code == 127 and images.created == ["python"]
    assert outcome.run_dir


def test_the_images_asked_next_are_the_configured_ones_of_the_same_stack_first() -> None:
    known = {"python", "nodejs", "toolchain-node", "python-dev", "toolchain-python", "rules"}
    assert detect.other_images("python", known) == ("toolchain-python", "python-dev", "toolchain-node", "nodejs")
    assert detect.other_images("python", {"python"}) == ()
