"""rewrite the stored v1 slides and the retired theme name of presentations

#5257 S3-rest part 3 (no legacy, Sam 13 Dec 2026): presentations were read
through an upgrader (``presentation_legacy``) that turned a slide wearing a
retired v1 layout (``two_columns``, ``comparison``, ``generic``, the v1
``dashboard`` shape) into its v2 equivalent on every read and write, and
``LEGACY_THEME_ALIASES`` read the v1 ``filigran`` theme as ``dark``. Those
readers are gone, so the stored values are rewritten here once:

- ``presentations.spec`` and ``presentation_versions.spec``: every v1 slide
  becomes the v2 slide that says the same thing (the frozen copy of the
  upgrader below), and a deck or slide ``theme`` of ``filigran`` becomes
  ``dark``;
- ``presentations.theme``: ``filigran`` becomes ``dark``;
- ``template_containers`` of kind ``presentation``: the v1 layout ids leave
  ``layouts`` and a ``deck_defaults.theme`` of ``filigran`` becomes ``dark``.

The upgrader is written out here (never imported from a service that later
releases may change); only the inline-markup fitting helpers are imported.
Idempotent: a second pass finds nothing. Downgrade is a no-op. No DDL: the
rewrite runs keyset-paged in batches of ``_BATCH_SIZE`` rows on an autocommit
connection, each statement committed on its own under ``lock_timeout``, so no
transaction holds more than one batch of row locks and an interrupted run
resumes by finding only what is left.

Revision ID: u5257presv101
Revises: s5257nolegacy01
Create Date: 2026-12-13 16:05:00.000000
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from html.parser import HTMLParser
from typing import Any

import sqlalchemy as sa

from alembic import op
from app.core.migration_ddl import DEFAULT_LOCK_TIMEOUT
from app.services.presentation_markup import fit_markup, fit_text

revision: str = "u5257presv101"
# NOT a constant: must always be main's CURRENT head, re-pointed whenever main
# gains a migration (backend/AGENTS.md > "Database migrations (safety)", rule 1).
down_revision: str | Sequence[str] | None = "s5257nolegacy01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: The v2 size caps the upgrade fits into, written out (presentation_spec, 13 Dec 2026).
MAX_TITLE_CHARS = 300
MAX_TEXT_CHARS = 500
MAX_LABEL_CHARS = 120
MAX_MARKUP_CHARS = 1500
MAX_BLOCKS_PER_SLIDE = 12
MAX_BLOCKS_PER_COLUMN = 8
MAX_LIST_ITEMS = 12
MAX_GRID_ITEMS = 8

#: The theme name decks were stored with before the theme became a pure scheme.
RETIRED_THEME = "filigran"

#: The v1 layout ids.
RETIRED_LAYOUTS: tuple[str, ...] = ("two_columns", "comparison", "generic")

#: The v1 ``dashboard`` shares its id with the v2 one; its SHAPE tells them
#: apart: no ``tiles`` and no ``panels``.
V1_DASHBOARD_LAYOUT = "dashboard"
_V2_DASHBOARD_FIELDS = frozenset({"tiles", "panels"})

#: The title of the section slide an EMPTY v1 slide becomes when the deck has
#: no title to lend it either.
FALLBACK_SECTION_TITLE = "Section"

#: The v2 size cap of a KPI tile's value / delta (``MetricItem``).
_MAX_METRIC_VALUE_CHARS = 40
_MAX_METRIC_DELTA_CHARS = 50

_HORIZONTAL_SPACE_RE = re.compile(r"[ \t\r\f\v]+")

#: HTML elements that start a new line of words when the fragment is flattened.
_HTML_BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "br",
        "li",
        "ul",
        "ol",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "tr",
        "table",
        "blockquote",
        "pre",
        "section",
        "article",
        "header",
        "footer",
    }
)
#: HTML elements whose content is code or an embed, never the author's words.
_HTML_SKIPPED_TAGS = frozenset({"script", "style", "template", "iframe", "object", "noscript", "svg", "math"})

#: Fields every layout shares (``_SlideBase``), carried over as they are.
_SHARED_FIELDS: tuple[str, ...] = ("id", "notes", "background_image_file_id")


def is_retired_layout(layout: object) -> bool:
    """Is *layout* an id the catalog no longer has?

    An ID check only: ``dashboard`` is a current layout, so it answers ``False``
    here whatever the slide holds - the layout switch relies on that to accept
    it as a destination. Ask :func:`is_retired_slide` about a SLIDE.
    """
    return isinstance(layout, str) and layout in RETIRED_LAYOUTS


def is_retired_slide(slide: Mapping[str, Any]) -> bool:
    """Is *slide* a v1 slide the upgrader rewrites - a retired id, or the v1
    ``dashboard`` shape (no ``tiles``, no ``panels``)?"""
    layout = slide.get("layout")
    if is_retired_layout(layout):
        return True
    return layout == V1_DASHBOARD_LAYOUT and not (_V2_DASHBOARD_FIELDS & set(slide))


# ── Reading v1 values ────────────────────────────────────────────────────────


def _str(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _list(value: object) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _dict(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


class _WordsOfHTML(HTMLParser):
    """The words of an HTML fragment, one line per block-level element.

    A real parser rather than a tag-stripping regex, on purpose: ``html.parser``
    reads an attribute value as an attribute value, so a tag nested inside one
    (``<p srcdoc="<script>x</script>">y</p>``) never reaches the words, and the
    content of ``script`` / ``style`` / an embed is code, not copy - dropped
    whole. Entities are decoded into the words (``&amp;`` -> ``&``).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HTML_SKIPPED_TAGS:
            self._skipping += 1
        elif tag in _HTML_BLOCK_TAGS:
            self.parts.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _HTML_BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_SKIPPED_TAGS:
            self._skipping = max(0, self._skipping - 1)
        elif tag in _HTML_BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def _html_to_text(value: object) -> str | None:
    """The words of a ``rich_text`` fragment, formatting gone, one line per block."""
    if not isinstance(value, str) or not value.strip():
        return None
    parser = _WordsOfHTML()
    parser.feed(value)
    parser.close()
    text = _HORIZONTAL_SPACE_RE.sub(" ", "".join(parser.parts))
    lines = [line.strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line) or None


def _list_items(bullets: object) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for bullet in _list(bullets):
        text = fit_markup(bullet, MAX_TEXT_CHARS)
        if text:
            items.append({"text": text})
    return items[:MAX_LIST_ITEMS]


class _Body:
    """The blocks a v1 body becomes, plus what was lost on the way.

    A plain class, never a dataclass: Alembic loads a revision file without
    registering it in sys.modules, and dataclasses reads the module of a class
    whose annotations are strings (from __future__ import annotations).
    """

    __slots__ = ("blocks", "flattened")

    def __init__(self) -> None:
        self.blocks: list[dict[str, Any]] = []
        self.flattened = False

    def add(self, block: dict[str, Any] | None) -> None:
        if block is not None:
            self.blocks.append(block)

    def add_list(self, bullets: object) -> None:
        items = _list_items(bullets)
        if items:
            self.blocks.append({"type": "list", "items": items})

    def add_rich_text(self, value: object, *, room: int) -> None:
        """``rich_text`` as plain ``text`` blocks, one per paragraph group.

        The v1 field held up to 4000 characters, a v2 ``text`` block 1500: the
        words are packed line by line into as many blocks as fit in *room*, so
        a long fragment loses its formatting but not its last paragraphs. Only
        a single line longer than a whole block is cut.
        """
        words = _html_to_text(value)
        if not words:
            return
        chunks: list[str] = []
        current = ""
        for line in words.split("\n"):
            candidate = f"{current}\n{line}" if current else line
            if current and len(candidate) > MAX_MARKUP_CHARS:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        added = False
        for chunk in chunks[: max(room, 1)]:
            content = fit_markup(chunk, MAX_MARKUP_CHARS)
            if content:
                self.blocks.append({"type": "text", "content": content})
                added = True
        if added:
            self.flattened = True

    def add_image(self, file_id: object) -> None:
        image = _str(file_id)
        if image:
            self.blocks.append({"type": "image", "file_id": image})


def _column_body(side: Mapping[str, Any]) -> _Body:
    """One side of a ``two_columns`` slide as leaf blocks."""
    body = _Body()
    heading = fit_markup(side.get("heading"), MAX_TEXT_CHARS)
    if heading:
        body.add({"type": "heading", "content": heading, "level": 3})
    body.add_list(side.get("bullets"))
    image = _str(side.get("image_file_id"))
    # The heading, the list and the image leave the rest of the column to the words.
    body.add_rich_text(side.get("rich_text"), room=MAX_BLOCKS_PER_COLUMN - len(body.blocks) - (1 if image else 0))
    body.add_image(image)
    return body


# ── Building the v2 slide ────────────────────────────────────────────────────


def _two_columns(slide: Mapping[str, Any], out: dict[str, Any]) -> bool:
    left = _column_body(_dict(slide.get("left")))
    right = _column_body(_dict(slide.get("right")))
    columns = [body.blocks for body in (left, right) if body.blocks]
    flattened = left.flattened or right.flattened
    if len(columns) == 2:
        out["columns"] = columns
    elif columns:
        # One empty side: the words flow in a single column instead.
        out["blocks"] = columns[0][:MAX_BLOCKS_PER_SLIDE]
    return flattened


def _comparison(slide: Mapping[str, Any], out: dict[str, Any]) -> bool:
    sides: list[tuple[str | None, list[dict[str, Any]]]] = []
    for side_key in ("left", "right"):
        side = _dict(slide.get(side_key))
        sides.append((fit_markup(side.get("label"), MAX_TEXT_CHARS), _list_items(side.get("points"))))
    blocks: list[dict[str, Any]] = []
    if all(label and items for label, items in sides):
        blocks.append(
            {
                "type": "comparison",
                "left": {"label": sides[0][0], "blocks": [{"type": "list", "items": sides[0][1]}]},
                "right": {"label": sides[1][0], "blocks": [{"type": "list", "items": sides[1][1]}]},
            }
        )
    else:
        for label, items in sides:
            if label:
                blocks.append({"type": "section_header", "title": label})
            if items:
                blocks.append({"type": "list", "items": items})
    verdict = fit_markup(slide.get("verdict"), MAX_MARKUP_CHARS)
    if verdict:
        blocks.append({"type": "text", "content": verdict})
    if blocks:
        out["blocks"] = blocks[:MAX_BLOCKS_PER_SLIDE]
    return False


def _dashboard(slide: Mapping[str, Any], out: dict[str, Any]) -> bool:
    tiles: list[dict[str, Any]] = []
    for metric in (_dict(item) for item in _list(slide.get("metrics"))):
        value = fit_text(metric.get("value"), _MAX_METRIC_VALUE_CHARS)
        label = fit_markup(metric.get("label"), MAX_LABEL_CHARS)
        if not value or not label:
            continue
        tile: dict[str, Any] = {"value": value, "label": label}
        delta = fit_text(metric.get("delta"), _MAX_METRIC_DELTA_CHARS)
        if delta:
            tile["delta"] = delta
        if metric.get("trend") in ("up", "down", "flat"):
            tile["trend"] = metric["trend"]
        tiles.append(tile)
    body = _Body()
    if tiles:
        body.add({"type": "metrics_grid", "items": tiles[:MAX_GRID_ITEMS]})
    body.add_rich_text(slide.get("rich_text"), room=MAX_BLOCKS_PER_SLIDE - len(body.blocks))
    if body.blocks:
        out["blocks"] = body.blocks[:MAX_BLOCKS_PER_SLIDE]
    return body.flattened


def _generic(slide: Mapping[str, Any], out: dict[str, Any]) -> bool:
    body = _Body()
    body.add_list(slide.get("bullets"))
    image = _str(slide.get("image_file_id"))
    body.add_rich_text(slide.get("rich_text"), room=MAX_BLOCKS_PER_SLIDE - len(body.blocks) - (1 if image else 0))
    body.add_image(image)
    if body.blocks:
        out["blocks"] = body.blocks[:MAX_BLOCKS_PER_SLIDE]
    return body.flattened


_BUILDERS = {
    "two_columns": _two_columns,
    "comparison": _comparison,
    "dashboard": _dashboard,
    "generic": _generic,
}


def upgrade_retired_slide(slide: Mapping[str, Any], *, deck_title: str | None = None) -> tuple[dict[str, Any], bool]:
    """Rewrite one v1 slide as the v2 slide that says the same thing.

    Returns ``(slide, flattened)``: the upgraded slide - a ``content`` slide,
    or a ``section`` slide when the body is empty - and whether a
    ``rich_text`` fragment lost its formatting on the way. A slide of a
    current layout (a v2 ``dashboard`` included) is returned as a plain copy,
    untouched, so callers can run this over every slide without checking first.
    """
    if not is_retired_slide(slide):
        return dict(slide), False
    layout = slide.get("layout")

    out: dict[str, Any] = {"layout": "content"}
    for key in _SHARED_FIELDS:
        value = slide.get(key)
        if value is not None and value != "":
            out[key] = value
    title = fit_markup(slide.get("title"), MAX_TITLE_CHARS)
    if title:
        out["title"] = title
    flattened = _BUILDERS[str(layout)](slide, out)

    if "blocks" not in out and "columns" not in out:
        # Nothing to draw: the slide was a divider (a title alone) or empty. A
        # content slide needs a body, a section slide needs a title.
        out["layout"] = "section"
        out["title"] = title or fit_markup(deck_title, MAX_TITLE_CHARS) or FALLBACK_SECTION_TITLE
    return out, flattened


def upgrade_spec(spec: Any) -> Any:
    """Upgrade every retired slide of *spec*; return *spec* itself when there is none.

    Copy-on-write: a deck with no v1 slide - every deck written after the
    retirement - comes back as the SAME object, so the read hook costs one scan
    of the layouts and no allocation on the common path. Anything that is not
    a deck-shaped mapping is returned as is: this runs on a column read, and a
    read must never raise.
    """
    if not isinstance(spec, Mapping):
        return spec
    slides = spec.get("slides")
    if not isinstance(slides, list) or not any(
        isinstance(slide, Mapping) and is_retired_slide(slide) for slide in slides
    ):
        return spec
    deck_title = spec.get("title") if isinstance(spec.get("title"), str) else None
    upgraded = dict(spec)
    upgraded["slides"] = [
        upgrade_retired_slide(slide, deck_title=deck_title)[0] if isinstance(slide, Mapping) else slide
        for slide in slides
    ]
    return upgraded


#: Anything that may need a rewrite: a slide wearing a v1 layout id (the v1
#: ``dashboard`` shape is told apart in Python), or the retired theme name.
_CANDIDATE_PATTERN = (
    '"layout": ?"(two_columns|comparison|generic|dashboard)"|"theme": ?" *[Ff][Ii][Ll][Ii][Gg][Rr][Aa][Nn] *"'
)


def _is_retired_theme(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() == RETIRED_THEME


def migrate_spec(spec: object) -> object | None:
    """*spec* with no v1 slide and no retired theme, or ``None`` when nothing changed (pure)."""
    if not isinstance(spec, Mapping):
        return None
    out = upgrade_spec(spec)
    changed = out is not spec
    out = dict(out)
    if _is_retired_theme(out.get("theme")):
        out["theme"] = "dark"
        changed = True
    slides = out.get("slides")
    if isinstance(slides, list) and any(isinstance(s, Mapping) and _is_retired_theme(s.get("theme")) for s in slides):
        out["slides"] = [
            {**s, "theme": "dark"} if isinstance(s, Mapping) and _is_retired_theme(s.get("theme")) else s
            for s in slides
        ]
        changed = True
    return out if changed else None


def _layout_id(entry: object) -> object:
    if isinstance(entry, str):
        return entry
    return entry.get("id") if isinstance(entry, Mapping) else None


def migrate_template_row(layouts: object, extra_metadata: object) -> tuple[object, object] | None:
    """A presentation template's ``layouts`` without the v1 ids and its
    ``deck_defaults.theme`` without the retired name, or ``None`` (pure)."""
    changed = False
    if isinstance(layouts, list):
        kept = [entry for entry in layouts if not is_retired_layout(_layout_id(entry))]
        if len(kept) != len(layouts):
            layouts, changed = kept, True
    if isinstance(extra_metadata, Mapping) and isinstance(extra_metadata.get("deck_defaults"), Mapping):
        defaults = extra_metadata["deck_defaults"]
        if _is_retired_theme(defaults.get("theme")):
            extra_metadata = {**extra_metadata, "deck_defaults": {**defaults, "theme": "dark"}}
            changed = True
    return (layouts, extra_metadata) if changed else None


def _json(value: object) -> object:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


#: Rows read and rewritten per batch: a deck spec is a few KB to a few hundred
#: KB, so a batch stays bounded in memory and in row locks.
_BATCH_SIZE = 200

#: The keyset start: below every UUID.
_FIRST_ID = "00000000-0000-0000-0000-000000000000"


def _with_lock_timeout(conn: Any, work: Any) -> int:
    """Run *work(conn)* with ``lock_timeout`` set for the session, put back after.

    The connection is an autocommit one (every statement is its own
    transaction), so ``SET LOCAL`` would not outlive the statement.
    """
    previous = conn.execute(sa.text("SELECT current_setting('lock_timeout')")).scalar()
    conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": DEFAULT_LOCK_TIMEOUT})
    try:
        return work(conn)
    finally:
        conn.execute(sa.text("SELECT set_config('lock_timeout', :t, false)"), {"t": previous})


def rewrite_theme_column(conn: Any, batch_size: int = _BATCH_SIZE) -> int:
    """``presentations.theme`` ``filigran`` to ``dark``, *batch_size* rows per statement."""
    total = 0
    while True:
        result = conn.execute(
            sa.text(
                "UPDATE presentations SET theme = 'dark' WHERE id IN ("
                "SELECT id FROM presentations WHERE lower(trim(theme)) = :retired ORDER BY id LIMIT :n)"
            ),
            {"retired": RETIRED_THEME, "n": batch_size},
        )
        if not result.rowcount:
            return total
        total += result.rowcount


def rewrite_specs(conn: Any, table: str, batch_size: int = _BATCH_SIZE) -> int:
    """Rewrite the candidate ``spec`` rows of *table*, keyset-paged by ``id``.

    Each page reads at most *batch_size* candidate rows and writes the changed
    ones; on an autocommit connection every statement commits on its own, so an
    interrupted run resumes from the start and finds only what is left.
    """
    after, total = _FIRST_ID, 0
    while True:
        rows = conn.execute(
            sa.text(
                f"SELECT id, spec FROM {table} WHERE id > CAST(:after AS uuid) "  # noqa: S608 - fixed names
                "AND CAST(spec AS TEXT) ~ :pattern ORDER BY id LIMIT :n"
            ),
            {"after": str(after), "pattern": _CANDIDATE_PATTERN, "n": batch_size},
        ).fetchall()
        if not rows:
            return total
        for row in rows:
            new = migrate_spec(_json(row.spec))
            if new is None:
                continue
            conn.execute(
                sa.text(f"UPDATE {table} SET spec = CAST(:spec AS JSON) WHERE id = :id"),  # noqa: S608 - fixed names
                {"id": row.id, "spec": json.dumps(new)},
            )
            total += 1
        after = rows[-1].id


def rewrite_templates(conn: Any, batch_size: int = _BATCH_SIZE) -> int:
    """Rewrite the candidate presentation templates, keyset-paged by ``id``."""
    after, total = _FIRST_ID, 0
    while True:
        rows = conn.execute(
            sa.text(
                "SELECT id, layouts, extra_metadata FROM template_containers "
                "WHERE id > CAST(:after AS uuid) AND kind = 'presentation' "
                "AND (CAST(layouts AS TEXT) ~ :layouts OR CAST(extra_metadata AS TEXT) ~ :theme) "
                "ORDER BY id LIMIT :n"
            ),
            {
                "after": str(after),
                "layouts": '"(two_columns|comparison|generic)"',
                "theme": "[Ff][Ii][Ll][Ii][Gg][Rr][Aa][Nn]",
                "n": batch_size,
            },
        ).fetchall()
        if not rows:
            return total
        for row in rows:
            new_row = migrate_template_row(_json(row.layouts), _json(row.extra_metadata))
            if new_row is None:
                continue
            layouts, extra_metadata = new_row
            conn.execute(
                sa.text(
                    "UPDATE template_containers SET layouts = CAST(:layouts AS JSON), "
                    "extra_metadata = CAST(:extra AS JSON) WHERE id = :id"
                ),
                {"id": row.id, "layouts": json.dumps(layouts), "extra": json.dumps(extra_metadata)},
            )
            total += 1
        after = rows[-1].id


def _rewrite_all(conn: Any) -> int:
    total = rewrite_theme_column(conn)
    for table in ("presentations", "presentation_versions"):
        total += rewrite_specs(conn, table)
    return total + rewrite_templates(conn)


def upgrade() -> None:
    """Bounded batches on an autocommit connection, ``lock_timeout`` on each
    statement (backend/AGENTS.md, migrations rule 4: no unbounded backfill)."""
    with op.get_context().autocommit_block():
        _with_lock_timeout(op.get_bind(), _rewrite_all)


def downgrade() -> None:
    """No-op: the v2 slide and the ``dark`` scheme are what every release since #5257 reads."""
