# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The drafted artefacts a decision card shows as artifacts (#5742). Pure, no write.

A decision that approves a drafted change (a detection rule, a response action) used to carry
its text only inside its context (``Folded draft <key>:`` and ``Drafted text:`` lines, #5558,
#5611), so the person read the rule as flattened prose. The card now shows each draft as an
artifact: title, technique, language and the code itself, read from what the item already keeps:

- its own payload fields ``rule_draft`` (else ``approved_artefact``) and ``rule_language``;
- each entry of ``payload.rule_drafts``: the rule another technique brought to a gap card that groups
  several techniques of one fix (#6542);
- each entry of ``payload.folded_artefacts`` (#5558) that drafts a change;
- else the ``Drafted rule (<language>):`` block of a desk gap card's description.

Nothing is migrated: an item written before #5742 shows its artifacts from the same fields.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: Most characters of one artifact's code: a drafted rule is never cut below it (the fold's cap, #5558).
CODE_CAP = 20000
#: Most artifacts one card shows (a decision keeps at most 50 folded entries).
MAX_ARTIFACTS = 50
#: The block a desk gap card writes its drafted rule under, last in its description (#4380).
_DRAFTED_RULE = re.compile(r"(?:^|\n)Drafted rule \(([^)\n]*)\):\n(.+)\Z", re.DOTALL)
#: The payload key of the rules the other techniques of a grouped gap card brought (#6542): a list of
#: ``{technique, inject_id, rule_draft, rule_language}``, one per technique, the card's own rule left in ``rule_draft``.
RULE_DRAFTS_KEY = "rule_drafts"
#: The payload key of the folded entries (``work_item_case_decision_fold.FOLDED_ARTEFACTS_KEY``).
_FOLDED_KEY = "folded_artefacts"


def _text(value: object, cap: int) -> str:
    return str(value).strip()[:cap] if isinstance(value, str | int | float) else ""


def drafted_rule_block(text: object) -> tuple[str, str] | None:
    """``(language, rule)`` of the ``Drafted rule (<language>):`` block that ends *text*, else ``None``. Pure."""
    found = _DRAFTED_RULE.search(str(text or ""))
    if not found or not found.group(2).strip():
        return None
    return found.group(1).strip(), found.group(2).strip()


def artifact_of(entry: object, *, key: str = "", title: str = "", description: object = None) -> dict[str, Any] | None:
    """One artifact from a payload or a folded entry, else ``None`` when it drafts no text. Pure.

    The code is ``rule_draft``, else ``approved_artefact``, else the drafted rule block of the
    entry's ``text`` (a folded card's description) or of *description*.
    """
    if not isinstance(entry, Mapping):
        return None
    code = _text(entry.get("rule_draft"), CODE_CAP) or _text(entry.get("approved_artefact"), CODE_CAP)
    language = _text(entry.get("rule_language"), 40)
    if not code:
        block = drafted_rule_block(entry.get("text")) or drafted_rule_block(description)
        if block is None:
            return None
        language = language or block[0][:40]
        code = block[1][:CODE_CAP]
    technique = _text(entry.get("technique"), 40)
    return {
        "key": _text(entry.get("key"), 300) or key,
        "title": _text(entry.get("title"), 300) or title,
        "technique": technique or None,
        "language": language or None,
        "code": code,
    }


def _grouped_artifacts(entry: Mapping[str, Any], *, key: str = "") -> list[dict[str, Any]]:
    """The artifacts of the rules the other techniques of a grouped card brought (#6542). Pure."""
    drafts = entry.get(RULE_DRAFTS_KEY)
    made = (artifact_of(draft, key=key) for draft in (drafts if isinstance(drafts, list) else []))
    return [artifact for artifact in made if artifact is not None]


def reference_line(artifact: Mapping[str, Any]) -> str:
    """The one line a context carries instead of an artifact's text (#5742). Pure."""
    what = " ".join(str(artifact.get(n) or "").strip() for n in ("language", "technique")).strip()
    return f"Drafted text of {artifact.get('key') or 'this change'}{f' ({what})' if what else ''}: shown as an artifact on this card."


def decision_artifacts(payload: object, *, title: str = "", description: object = None) -> list[dict[str, Any]]:
    """Every drafted artefact a decision's card shows, its own first, each code once. Pure.

    *title* and *description* are the item's: the own artifact is named after the item, and a
    desk gap card that keeps its rule only in its description shows it too.
    """
    if not isinstance(payload, Mapping):
        payload = {}
    found: list[dict[str, Any]] = []
    own = artifact_of({k: v for k, v in payload.items() if k != "key"}, key="", title=title, description=description)
    if own is not None:
        found.append(own)
    found += _grouped_artifacts(payload)
    for entry in payload.get(_FOLDED_KEY) or []:
        made = artifact_of(entry)
        if made is not None:
            found.append(made)
        if isinstance(entry, Mapping):
            found += _grouped_artifacts(entry, key=_text(entry.get("key"), 300))
    seen: set[str] = set()
    unique = []
    for artifact in found:
        if artifact["code"] in seen:
            continue
        seen.add(artifact["code"])
        unique.append(artifact)
    return unique[:MAX_ARTIFACTS]
