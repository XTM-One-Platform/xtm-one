"""The assignment run row lock never blocks a foreign-key insert that names the run.

``file_attachments.assignment_run_id`` (the files a turn checkpoint keeps for
its resume, a tool's generated files) references ``assignment_runs``. The
insert takes ``FOR KEY SHARE`` on the run row, which conflicts with
``FOR UPDATE`` and not with ``FOR NO KEY UPDATE``. A run row held
``FOR UPDATE`` by its own attempt until its next commit made every such
insert wait to the statement timeout (SQLSTATE 57014, "while locking tuple
in relation assignment_runs"). Every lock of a run row that does not delete
the row or change its key is ``FOR NO KEY UPDATE`` (``key_share=True``).
"""

from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.models.assignment import AssignmentRun

_APP = Path(__file__).resolve().parents[1] / "app"

#: A run row locked before it is deleted keeps ``FOR UPDATE``: a delete
#: conflicts with ``FOR KEY SHARE`` whatever the lock taken first.
_DELETING_LOCKS = {
    ("services/agent_deletion.py", "delete(AssignmentRun"),
    ("api/v1/assignments.py", "delete_run_files"),
}


def _run_row_locks() -> list[tuple[str, int, str, str]]:
    found: list[tuple[str, int, str, str]] = []
    for path in sorted(_APP.rglob("*.py")):
        lines = path.read_text(encoding="utf-8").split("\n")
        rel = path.relative_to(_APP).as_posix()
        for index, line in enumerate(lines):
            if ".with_for_update(" not in line:
                continue
            start = index
            while start > 0 and "select(" not in lines[start] and index - start < 15:
                start -= 1
            statement = " ".join(part.strip() for part in lines[start : index + 1])
            if re.search(r"select\(\s*AssignmentRun\b", statement):
                after = "\n".join(lines[index : index + 120])
                found.append((rel, index + 1, line, after))
    return found


def test_the_run_row_lock_compiles_to_for_no_key_update() -> None:
    stmt = select(AssignmentRun.id).where(AssignmentRun.id == AssignmentRun.id).with_for_update(key_share=True)
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "FOR NO KEY UPDATE" in sql


def test_every_run_row_lock_lets_a_foreign_key_insert_through() -> None:
    locks = _run_row_locks()
    assert locks, "the scan found no lock of an assignment run row"
    offenders = []
    for rel, number, line, after in locks:
        if "key_share=True" in line or "skip_locked" in line:
            continue
        if any(rel == path and needle in after for path, needle in _DELETING_LOCKS):
            continue
        offenders.append(f"{rel}:{number}: {line.strip()}")
    assert not offenders, (
        "a run row locked FOR UPDATE blocks every insert naming the run (file_attachments, "
        "the checkpoint's kept results) until the lock holder commits; use "
        "with_for_update(key_share=True) unless the row is deleted: " + "; ".join(offenders)
    )
