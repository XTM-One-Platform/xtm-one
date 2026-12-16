"""No workflow starts on its own in the private mirror.

``security-mirror-sync.yml`` pushes ``main`` to the ``upstream`` branch of the
private mirror ``XTM-One-Platform/xtm-one-security``, without the tags. There,
a workflow can only start on its own from an event that reads the workflow
files of the pushed ref (``push``, ``create``, ``release``): a schedule and
every other event read the default branch, and the mirror's holds no workflow.
So a ``push`` trigger filters on branches that never match ``upstream``, and
the tag, ``create`` and ``release`` triggers stay in the workflows that deploy,
publish or write outside the repository, whose self-starting jobs also carry
the strict guard on the repository.
"""

from __future__ import annotations

import re
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import pytest
import yaml

REPOSITORY = "XTM-One-Platform/xtm-one"
MIRROR = "XTM-One-Platform/xtm-one-security"
SYNCED_BRANCH = "upstream"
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
STRICT_ONLY_TRIGGERS = ("create", "release")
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


def _workflows() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.y*ml")) if WORKFLOWS.is_dir() else []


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


def _trigger_problems(name: str, triggers: dict[str, Any]) -> list[str]:
    problems = []
    if "push" in triggers:
        push = triggers["push"] or {}
        if "branches-ignore" in push:
            problems.append("push uses branches-ignore, which matches the synced branch")
        elif "branches" not in push and "tags" not in push:
            problems.append("push has no branches filter, so it matches the synced branch")
        problems += [
            f"push branch pattern {pattern!r} matches {SYNCED_BRANCH!r}"
            for pattern in push.get("branches") or []
            if fnmatch(SYNCED_BRANCH, str(pattern))
        ]
        if name not in STRICT and ("tags" in push or "tags-ignore" in push):
            problems.append("push on tags outside the strict workflows")
    if name not in STRICT:
        problems += [
            f"{trigger} trigger outside the strict workflows" for trigger in STRICT_ONLY_TRIGGERS if trigger in triggers
        ]
    return problems


def test_the_workflows_are_found() -> None:
    names = {path.name for path in _workflows()}
    if not names:
        pytest.skip("no .github/workflows next to the backend")
    assert names >= STRICT, f"strict workflows missing: {sorted(STRICT - names)}"


@pytest.mark.parametrize("path", _workflows(), ids=lambda path: path.stem)
def test_no_trigger_fires_on_the_synced_branch(path: Path) -> None:
    problems = _trigger_problems(path.name, _triggers(_load(path)))
    assert not problems, f"{path.name} would start in the mirror:\n" + "\n".join(problems)


@pytest.mark.parametrize(
    ("name", "triggers", "expected"),
    [
        ("ci.yml", {"push": {"branches": ["main"]}, "schedule": None}, []),
        ("ci.yml", {"push": None}, ["push has no branches filter, so it matches the synced branch"]),
        ("ci.yml", {"push": {"branches": ["**"]}}, ["push branch pattern '**' matches 'upstream'"]),
        (
            "ci.yml",
            {"push": {"branches-ignore": ["main"]}},
            ["push uses branches-ignore, which matches the synced branch"],
        ),
        ("ci.yml", {"push": {"tags": ["*.*.*"]}}, ["push on tags outside the strict workflows"]),
        ("ci.yml", {"release": None}, ["release trigger outside the strict workflows"]),
        ("deploy.yml", {"push": {"branches": ["main"], "tags": ["*.*.*"]}}, []),
    ],
)
def test_the_trigger_rules(name: str, triggers: dict[str, Any], expected: list[str]) -> None:
    assert _trigger_problems(name, triggers) == expected


@pytest.mark.parametrize("name", sorted(STRICT))
def test_strict_jobs_that_start_on_their_own_carry_the_guard(name: str) -> None:
    path = WORKFLOWS / name
    if not path.is_file():
        pytest.skip("no .github/workflows next to the backend")
    unguarded = [
        f"{job_name}: if: {_condition(job) or '(none)'}"
        for job_name, job in _load(path)["jobs"].items()
        if _starts_on_its_own(job) and not _carries(_condition(job), STRICT_GUARD)
    ]
    assert not unguarded, (
        f"{name}: these jobs could run in the mirror; their `if` must be `{STRICT_GUARD}`"
        f" or `({STRICT_GUARD}) && (<the job's own condition>)`:\n" + "\n".join(unguarded)
    )


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        (STRICT_GUARD, True),
        (f"({STRICT_GUARD}) && (github.event_name != 'pull_request')", True),
        (f"({STRICT_GUARD}) && (always() && contains(fromJSON('[\"a\"]'), 'a'))", True),
        (f"({STRICT_GUARD}) && (always()) || (always())", False),
        (f"{STRICT_GUARD} && always()", False),
        ("always()", False),
    ],
)
def test_the_guard_shape_is_checked(condition: str, expected: bool) -> None:
    assert _carries(condition, STRICT_GUARD) is expected


def test_the_mirror_sync_workflow() -> None:
    if not WORKFLOWS.is_dir():
        pytest.skip("no .github/workflows next to the backend")
    assert SYNC.is_file(), "security-mirror-sync.yml is missing"
    document = _load(SYNC)
    triggers = _triggers(document)
    assert triggers["push"] == {"branches": ["main"]}, "main only: a pushed tag would start workflows in the mirror"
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
    assert f"origin/main:refs/heads/{SYNCED_BRANCH}" in script
    assert "--tags" not in script and "refs/tags" not in script, "tags are not pushed to the mirror"
    assert not re.search(r"--force|\s-f\b|\s\+\S", script), "the mirror is updated by fast-forward only"
    for step in job["steps"]:
        uses = str(step.get("uses", ""))
        if uses:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses.split(" ")[0]), f"pin {uses} to a commit"
