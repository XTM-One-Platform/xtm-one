"""video_projects: every voice-over follows the platform's speech model (#3006)

A video spec's ``voiceover.provider_id`` / ``voiceover.model`` (and the legacy
``voiceover.provider``) pinned a speech model of its own over Settings > AI and
models > Media > Speech generation. Every video now narrates with the platform's
speech model: this revision strips the three keys from every stored spec that
carries one, bumps the video's revision and records it in
``video_project_revisions`` (summary and changed paths), so ``get_video`` and
the history say what changed. A voice of another speech model is not rewritten
here (its counterpart depends on the voices the configured model lists): the
render speaks it by its counterpart (``voice.VOICE_COUNTERPARTS``) and the next
save writes it.

``video_projects`` is cold (a person's edit), so a plain row-by-row update in
the migration's transaction is safe. Downgrade restores nothing: the pins are
kept in the revision recorded before this one.

Revision ID: v3006spkdflt1
Revises: s2971sigrecby1
Create Date: 2026-11-29 08:20:00.000000
"""

import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from alembic import op

revision: str = "v3006spkdflt1"
down_revision: str | Sequence[str] | None = "s2971sigrecby1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROJECTS = "video_projects"
_REVISIONS = "video_project_revisions"
_KEYS = ("provider_id", "model", "provider")
_SUMMARY = "voiceover provider_id and model removed: every video narrates with the platform's speech model (#3006)"


def stripped(spec: object) -> tuple[dict, list[str]] | None:
    """*spec* without the voice-over's speech model keys and the paths removed, or ``None`` when it names none."""
    if not isinstance(spec, dict) or not isinstance(spec.get("voiceover"), dict):
        return None
    voiceover = dict(spec["voiceover"])
    removed = [
        key for key in _KEYS if key in voiceover and not (key == "provider" and voiceover[key] in (None, "auto"))
    ]
    if not removed:
        return None
    for key in _KEYS:
        voiceover.pop(key, None)
    return {**spec, "voiceover": voiceover}, [f"voiceover.{key}" for key in removed]


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(_PROJECTS):
        return
    record = inspector.has_table(_REVISIONS)
    rows = conn.execute(sa.text(f"SELECT id, spec, revision FROM {_PROJECTS} WHERE spec IS NOT NULL")).fetchall()  # noqa: S608
    for project_id, raw, current in rows:
        spec = json.loads(raw) if isinstance(raw, str) else raw
        found = stripped(spec)
        if found is None:
            continue
        new_spec, paths = found
        new_revision = int(current or 1) + 1
        conn.execute(
            sa.text(f"UPDATE {_PROJECTS} SET spec = CAST(:spec AS json), revision = :revision WHERE id = :id"),  # noqa: S608
            {"spec": json.dumps(new_spec), "revision": new_revision, "id": project_id},
        )
        if record:
            conn.execute(
                sa.text(
                    f"INSERT INTO {_REVISIONS} (id, project_id, revision, spec, summary, changed, author_label, via, "  # noqa: S608
                    "created_at) VALUES (:id, :project_id, :revision, CAST(:spec AS json), CAST(:summary AS json), "
                    "CAST(:changed AS json), NULL, 'studio', :created_at) ON CONFLICT DO NOTHING"
                ),
                {
                    "id": uuid.uuid4(),
                    "project_id": project_id,
                    "revision": new_revision,
                    "spec": json.dumps(new_spec),
                    "summary": json.dumps([_SUMMARY]),
                    "changed": json.dumps({"video": paths}),
                    "created_at": datetime.now(UTC),
                },
            )


def downgrade() -> None:
    # The pins are kept in the revision recorded before the one this migration wrote; nothing is restored.
    return None
