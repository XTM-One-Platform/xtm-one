"""An argv whose program its image lacks runs on the first configured image that has it, and a history checkout
says when its git history was not built (#6778). An image without python is passed over (#7509)."""

from __future__ import annotations

import asyncio
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.services.sandbox_workspace import commands, detect, remote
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
    """The sandbox API with one PATH per image: ``python`` has no git, ``toolchain-python`` has it.

    The images of ``without_python`` answer the workspace helper as a shell that finds no ``python`` does.
    """
    programs = {
        "python": ("only-here",),
        "toolchain-python": ("git",),
        "toolchain-node": ("git",),
        "nodejs-dev": (),
        "nodejs": ("on-nodejs",),
        "toolchain-jvm": ("on-jvm",),
    }
    monkeypatch.setattr(settings, "opensandbox_images", dict.fromkeys(programs, "image"))
    create = api.create
    api.created = []
    api.closed = []
    api.without_python = {"nodejs"}

    async def no_python(command: str, opts: Any = None) -> Any:
        assert command.startswith("python "), command
        stderr = [SimpleNamespace(text="bash: line 1: python: command not found")]
        return SimpleNamespace(exit_code=127, logs=SimpleNamespace(stdout=[], stderr=stderr))

    async def create_with_path(image: str, lifetime: float) -> Any:
        container = await create(image, lifetime)
        api.created.append(image)

        async def close() -> None:
            api.closed.append(image)

        container.close = close
        if image in api.without_python:
            container.run = no_python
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


def _of(images: Any, image: str) -> Any:
    return next(c for c in images.containers.values() if c.image == image)


def _assert_untouched(images: Any, image: str) -> None:
    """The container of *image* got the helper script and nothing else, was given back its idle lifetime and closed."""
    container = _of(images, image)
    files = [path.relative_to(container.root).as_posix() for path in container.root.rglob("*") if path.is_file()]
    assert files and all(name.startswith(".xtm/ws_tool-") for name in files), files
    assert container.launched == [] and container.processes == []
    assert container.renewals[-1] == settings.code_interpreter_kernel_idle_seconds
    assert image in images.closed


async def _plain_workspace() -> WorkspaceSession:
    workspace: WorkspaceSession = _workspace()
    await workspace.put_tree([("co/x.txt", b"x")])
    return workspace


async def test_an_image_without_python_does_not_hide_the_one_that_has_the_program(images: Any) -> None:
    outcome = await _run(await _plain_workspace(), images, "on-jvm", "--version")
    assert outcome.exit_code == 0 and "here" in outcome.text, outcome.text
    assert images.created == ["python", "toolchain-python", "toolchain-node", "nodejs-dev", "nodejs", "toolchain-jvm"]
    assert (
        "Runs on the image 'toolchain-jvm': on-jvm does not exist on python, toolchain-python, toolchain-node, "
        "nodejs-dev; nodejs could not be used: no python in the image."
    ) in outcome.text
    _assert_untouched(images, "nodejs")


async def test_the_first_image_without_python_is_passed_over_too(images: Any) -> None:
    images.without_python.add("python")
    workspace = await _plain_workspace()
    known = ("python", "nodejs", "toolchain-jvm")
    outcome = await _run(workspace, images, "on-jvm", known=known)
    assert outcome.exit_code == 0 and images.created == ["python", "nodejs", "toolchain-jvm"], outcome.text
    note = "Runs on the image 'toolchain-jvm': python, nodejs could not be used: no python in the image."
    assert note in outcome.text and "does not exist" not in outcome.text
    _assert_untouched(images, "python")
    # A file of the checkout is not looked up, but it needs an image that can receive the checkout as well.
    script = await _run(workspace, images, "./missing", known=known)
    assert script.exit_code == 127 and note in script.text and len(_of(images, "toolchain-jvm").launched) == 2


async def test_no_usable_image_with_the_program_names_the_one_that_could_not_be_used(images: Any) -> None:
    workspace = await _plain_workspace()
    outcome = await _run(workspace, images, "on-nodejs", known=("python", "nodejs", "toolchain-jvm"))
    assert outcome.exit_code == 127 and not outcome.running and not outcome.run_dir
    assert outcome.text == (
        "argv: nothing ran, on-nodejs exists on none of the images that could be asked (python, toolchain-jvm); "
        "nodejs could not be used: no python in the image."
    )
    images.without_python.add("python")
    alone = await _run(await _plain_workspace(), images, "on-jvm", known=("python",))
    assert alone.exit_code == 127
    assert alone.text == "argv: nothing ran, python could not be used: no python in the image."


async def test_the_next_image_that_does_not_start_is_told_why_it_was_asked(images: Any) -> None:
    create = images.create

    async def refused(image: str, lifetime: float) -> Any:
        if image == "toolchain-jvm":
            raise RuntimeError("no room")
        return await create(image, lifetime)

    images.create = refused
    outcome = await _run(
        await _plain_workspace(), images, "on-jvm", known=("python", "nodejs-dev", "nodejs", "toolchain-jvm")
    )
    assert outcome.refused and "no room" in outcome.text
    assert outcome.text.startswith(
        "on-jvm does not exist on python, nodejs-dev; nodejs could not be used: no python in the image; "
        "asked 'toolchain-jvm' next.\n"
    )


async def test_a_background_run_past_an_image_without_python_and_its_poll_name_the_image(images: Any) -> None:
    workspace = await _plain_workspace()
    outcome = await _run(workspace, images, "on-jvm", known=("python", "nodejs", "toolchain-jvm"), background=True)
    assert outcome.run_id
    for _ in range(50):
        if not outcome.running:
            break
        await asyncio.sleep(0.1)
        outcome = await commands.poll_run(outcome.run_id, workspace=workspace, sandbox_api=images)
    assert outcome.exit_code == 0, outcome.text
    assert (
        "Runs on the image 'toolchain-jvm': on-jvm does not exist on python; "
        "nodejs could not be used: no python in the image."
    ) in outcome.text


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("install_tool", remote.HelperExitError("workspace helper failed (install): killed", 137)),
        ("install_tool", TimeoutError("no answer")),
        ("has_program", remote.HelperExitError("workspace helper failed (which): python: not found", 127)),
    ],
    ids=["another-exit-code", "timeout", "python-hidden-by-the-command-path"],
)
async def test_a_lookup_that_fails_another_way_runs_the_command_as_asked(
    images: Any, monkeypatch: Any, step: str, error: Exception
) -> None:
    original = getattr(remote, step)
    failures = [error]

    async def fails_once(*args: Any, **kwargs: Any) -> Any:
        if failures:
            raise failures.pop()
        return await original(*args, **kwargs)

    monkeypatch.setattr(remote, step, fails_once)
    outcome = await _run(await _plain_workspace(), images, "on-jvm")
    assert not failures and outcome.exit_code == 127 and outcome.run_dir
    assert images.created == ["python"] and "could not be used" not in outcome.text


async def test_the_exit_code_of_a_failed_helper_is_carried_by_its_error() -> None:
    async def run(_command: str, opts: Any = None) -> Any:
        return SimpleNamespace(exit_code=127, logs=SimpleNamespace(stdout=[], stderr=[SimpleNamespace(text="nope")]))

    with pytest.raises(remote.HelperExitError, match=r"workspace helper failed \(list\): nope") as caught:
        await remote._run(SimpleNamespace(commands=SimpleNamespace(run=run)), f"python {remote.TOOL_PATH} list /x")
    assert caught.value.exit_code == remote.NO_PYTHON_EXIT


def test_the_images_asked_next_are_the_configured_ones_of_the_same_stack_first() -> None:
    known = {"python", "nodejs", "toolchain-node", "python-dev", "toolchain-python", "rules"}
    assert detect.other_images("python", known) == ("toolchain-python", "python-dev", "toolchain-node", "nodejs")
    assert detect.other_images("python", {"python"}) == ()
