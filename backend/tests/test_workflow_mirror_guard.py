"""Workflows started by a push or a schedule do not run in the private mirror.

``security-mirror-sync.yml`` pushes every commit of ``main`` and every release
tag to the ``upstream`` branch of the private mirror
``XTM-One-Platform/xtm-one-security``. A push made with an App token starts the
mirror's workflows, so every job that can start on its own (no ``needs``, or a
status function such as ``always()`` that runs it after a skipped job) carries a
guard on the repository. The usual guard still
lets a pull request or a manual run use the mirror's CI; the strict one, for the
workflows that deploy, publish or write outside the repository, never does.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY = "XTM-One-Platform/xtm-one"
MIRROR = "XTM-One-Platform/xtm-one-security"
GUARD = (
    f"github.repository == '{REPOSITORY}'"
    " || github.event_name == 'pull_request'"
    " || github.event_name == 'workflow_dispatch'"
)
STRICT_GUARD = f"github.repository == '{REPOSITORY}'"
STRICT = frozenset(
    {
        "deploy.yml",
        "docs-pages.yml",
        "feature-branch-deploy.yml",
        "mcp-registry.yml",
        "merge-notice.yml",
        "migration-rebase-notice.yml",
        "sandbox-image-pin.yml",
        "security-mirror-sync.yml",
    }
)
STATUS_FUNCTIONS = ("always()", "cancelled()", "failure()")
WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
SYNC = WORKFLOWS / "security-mirror-sync.yml"


def _load(path: Path) -> dict[Any, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), path.name
    return document


def _triggers(document: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML reads the bare key ``on`` as the boolean True.
    on = document.get(True, document.get("on"))
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return dict.fromkeys(on)
    return dict(on or {})


def _guarded_workflows() -> list[Path]:
    if not WORKFLOWS.is_dir():
        return []
    return [
        path
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        if path.name in STRICT or {"push", "schedule"} & set(_triggers(_load(path)))
    ]


def _condition(job: dict[str, Any]) -> str:
    condition = " ".join(str(job.get("if", "")).split())
    if condition.startswith("${{") and condition.endswith("}}"):
        condition = condition[3:-2].strip()
    return condition


def _one_group(text: str) -> bool:
    """True when ``text`` never closes a parenthesis it did not open (quotes aside)."""
    depth, quoted = 0, False
    for char in text:
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _carries(condition: str, guard: str) -> bool:
    if condition == guard:
        return True
    prefix = f"({guard}) && ("
    return condition.startswith(prefix) and condition.endswith(")") and _one_group(condition[len(prefix) : -1])


def _starts_on_its_own(job: dict[str, Any]) -> bool:
    return not job.get("needs") or any(function in _condition(job) for function in STATUS_FUNCTIONS)


def test_the_guarded_workflows_are_found() -> None:
    names = {path.name for path in _guarded_workflows()}
    if not names:
        pytest.skip("no .github/workflows next to the backend")
    assert {"ci.yml", "e2e.yml", "deploy.yml", "feature-branch-deploy.yml"} <= names


@pytest.mark.parametrize("path", _guarded_workflows(), ids=lambda path: path.stem)
def test_jobs_that_start_on_their_own_carry_the_mirror_guard(path: Path) -> None:
    guard = STRICT_GUARD if path.name in STRICT else GUARD
    jobs = _load(path)["jobs"]
    unguarded = [
        f"{name}: if: {_condition(job) or '(none)'}"
        for name, job in jobs.items()
        if _starts_on_its_own(job) and not _carries(_condition(job), guard)
    ]
    assert not unguarded, (
        f"{path.name}: these jobs would run in the mirror; their `if` must be `{guard}`"
        f" or `({guard}) && (<the job's own condition>)`:\n" + "\n".join(unguarded)
    )


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        (GUARD, True),
        (f"({GUARD}) && (github.event_name != 'pull_request')", True),
        (f"({GUARD}) && (always() && contains(fromJSON('[\"a\"]'), 'a'))", True),
        (f"({GUARD}) && (always()) || (always())", False),
        (f"{GUARD} && always()", False),
        ("always()", False),
        (STRICT_GUARD, False),
    ],
)
def test_the_guard_shape_is_checked(condition: str, expected: bool) -> None:
    assert _carries(condition, GUARD) is expected


def test_the_mirror_sync_workflow() -> None:
    if not WORKFLOWS.is_dir():
        pytest.skip("no .github/workflows next to the backend")
    assert SYNC.is_file(), "security-mirror-sync.yml is missing"
    document = _load(SYNC)
    triggers = _triggers(document)
    assert triggers["push"] == {"branches": ["main"], "tags": ["*.*.*"]}
    assert "schedule" in triggers and "workflow_dispatch" in triggers
    assert document.get("permissions") == {"contents": "read"}
    assert document.get("concurrency", {}).get("cancel-in-progress") is False
    jobs = document["jobs"]
    assert len(jobs) == 1
    job = next(iter(jobs.values()))
    assert _condition(job) == f"({STRICT_GUARD}) && (vars.SECURITY_MIRROR_SYNC == 'true')"
    assert job.get("environment") == "security-mirror-sync"
    token = next(
        step.get("with", {}) for step in job["steps"] if "create-github-app-token" in str(step.get("uses", ""))
    )
    assert token.get("repositories") == MIRROR.split("/")[1], "the token reaches the mirror only"
    assert {key: token.get(key) for key in ("permission-contents", "permission-workflows")} == {
        "permission-contents": "write",
        "permission-workflows": "write",
    }, "the token asks for what the push needs only"
    script = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert f"github.com/{MIRROR}.git" in script
    assert "origin/main:refs/heads/upstream" in script and "--tags" in script
    assert not re.search(r"--force|\s-f\b|\s\+\S", script), "the mirror is updated by fast-forward only"
    for step in job["steps"]:
        uses = str(step.get("uses", ""))
        if uses:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses.split(" ")[0]), f"pin {uses} to a commit"
