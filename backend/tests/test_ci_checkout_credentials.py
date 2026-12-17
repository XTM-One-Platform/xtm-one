"""Every ``actions/checkout`` step says whether it keeps the job token.

The action's default, ``persist-credentials: true``, leaves the job's token in
the clone's git config for every later step of the job. A step states the
option instead: ``false`` unless a later step of its job pushes or fetches with
git through that token, which only the steps listed below do.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
GITHUB = REPO_ROOT / ".github"

# (file, job) whose checkout keeps the token, and why.
KEEPS_THE_TOKEN = {
    ("workflows/docs-pages.yml", "build"): "mike pushes gh-pages",
}


def _checkouts() -> list[tuple[str, str, dict]]:
    found = []
    for path in sorted([*GITHUB.glob("workflows/*.yml"), *GITHUB.glob("actions/*/action.yml")]):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        name = str(path.relative_to(GITHUB))
        jobs = doc.get("jobs") or {"composite": doc.get("runs") or {}}
        for job, body in jobs.items():
            for step in (body or {}).get("steps") or []:
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    found.append((name, job, step.get("with") or {}))
    return found


def test_the_workflows_have_checkouts():
    assert len(_checkouts()) > 40


def test_every_checkout_states_persist_credentials():
    missing = [f"{name} [{job}]" for name, job, options in _checkouts() if "persist-credentials" not in options]
    assert not missing, f"set persist-credentials (false unless the job pushes with git): {missing}"


def test_only_the_jobs_that_push_keep_the_token():
    keeping = {(name, job) for name, job, options in _checkouts() if options.get("persist-credentials") is True}
    assert keeping == set(KEEPS_THE_TOKEN)
