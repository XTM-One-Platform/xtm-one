# SPDX-License-Identifier: Apache-2.0

"""#4380: one-off merge of the detection desk's duplicate gap items, at upgrade.

Before #4380 the detection desk keyed a gap by the simulation's inject and the asset
(``openaev:detection-desk:gap:<inject>:<asset>``). Inject ids are per simulation, so every new
simulation of the same techniques on the same host filed a second decision item for one fix. A
gap is now keyed by what a person fixes, ``<asset>:<technique>:<root cause>``
(:func:`app.services.ctem.cases.case_facts.detection_gap_key`), and this repair collapses what the old
key left behind:

- the open desk gap items that share an asset, a technique and a root cause (read from the item's
  payload, else from the case's ``detection_gap`` event that names the item; the technique is never
  guessed from the item's text) are merged into the oldest: it takes the new key, gets a note
  naming each merged item and its simulation, and every other one is cancelled with a result
  naming it;
- the case's ``detection_gap`` events stored under an ``<inject>:<asset>`` key are re-keyed to the
  gap's identity, and an event naming a cancelled item names the kept one, so the case lists one
  gap with every simulation as a sighting.

An item whose identity cannot be read (no technique, no root cause), the per-platform
configuration items (``...gap:no-platform-``) and an item held by a live run are left as they are.
:func:`run_upgrade_merge` runs it once per :data:`UPGRADE_MERGE_VERSION`, at boot, one replica at
a time under an advisory lock; the merge is idempotent, so a second run finds nothing to do.

#5206: a gap proposed on a CTEM case is that case's decision. Its item is keyed
``<prefix><case id>:<asset>:<technique>:<root cause>`` (:func:`case_gap_item_key`), so a second case
with the same asset, technique and root cause files its own item and an answer on one case never
settles the other. The merge groups by case too (an item names its case in ``payload.ctem_case_id``;
a caseless item keeps the key without a case), and the version bump re-keys the open items filed
before #5206. A case whose gap events name another case's open item gets its own item, a copy of
that one for this case (:func:`plan_case_splits`), and its events name the new item.

#5659: a gap card is one fix. The gaps of one case on one asset sharing a root cause and a remediation
(the drafted rule included) are one item, keyed ``<prefix><case id>:<asset>:fix-<fingerprint>:<root
cause>`` (:func:`fix_fingerprint`), its techniques and injects in ``payload.techniques`` and
``payload.injects``. The merge reads that identity (from ``payload.fix``, else from the item's
remediation paragraph), so the open cards of one fix merge into the oldest. A ``matching_defect`` or
``broken_collector`` card is the collector's miss, never a person's fix: the version bump ends every
open one as the platform (:func:`end_product_defect_items`), the case keeping its gap events.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: The key prefix of a detection desk gap item (``openaev_detection_desk.REMEDIATION_PREFIX``).
GAP_PREFIX = "openaev:detection-desk:gap:"
#: The per-platform configuration items share the prefix and are never per-host gaps.
CONFIGURATION_PREFIX = f"{GAP_PREFIX}no-platform-"
#: The case event kind of a detection gap (``ctem_cases_view.DETECTION_GAP_KIND``).
GAP_EVENT_KIND = "detection_gap"
#: The merge rules the boot run last ran for; a new rule bumps it so the next boot merges again.
#: #5206: per case, and the items of before it re-keyed with their case.
#: #5659: one item per fix (root cause and remediation); product defect cards ended by the platform.
UPGRADE_MERGE_VERSION = "5659"
#: #5659: the root causes of a collector miss (``ctem_cases_view.PRODUCT_DEFECT_CAUSES``).
PRODUCT_DEFECT_CAUSES: tuple[str, ...] = ("matching_defect", "broken_collector")
_FIX_PREFIX = "fix-"
_REMEDIATION_BLOCK = re.compile(r"Root cause:\s*[a-z_]+\.\s*\n\n(.*)", re.IGNORECASE | re.DOTALL)
_RULE_BLOCK = re.compile(r"\n\nDrafted rule \([^)]*\):\n", re.IGNORECASE)
UPGRADE_MARKER_KEY = f"ctem:detection-gap-merge:{UPGRADE_MERGE_VERSION}"
_UPGRADE_LOCK_KEY = "ctem-detection-gap-merge"
_ROOT_CAUSE_LINE = re.compile(r"Root cause:\s*([a-z_]+)", re.IGNORECASE)
_OPEN = ("open", "claimed", "in_progress", "blocked")


def case_gap_item_key(case_id: str, gap_key: str) -> str:
    """The correlation key of a case's gap decision item (#5206): the case, then the gap's identity. Pure.

    ``<prefix><case id>:<asset>:<technique>:<root cause>``, at most 200 characters; an empty case
    keeps the caseless key ``<prefix><asset>:<technique>:<root cause>``.
    """
    case = str(case_id or "").strip()
    return f"{GAP_PREFIX}{case}:{gap_key}"[:200] if case else f"{GAP_PREFIX}{gap_key}"[:200]


def fix_fingerprint(remediation: object) -> str:
    """The identity of one fix (#5659): ``fix-<12 hex>`` of the remediation, ``""`` when none. Pure.

    Case, spacing and line breaks do not count, so the same remediation written for three techniques
    gives one fingerprint. A drafted rule is not part of it: a refreshed draft stays on the same card
    (#4380), its note naming the new draft.
    """
    import hashlib

    text = " ".join(str(remediation or "").lower().split())[:1000]
    if not text:
        return ""
    return f"{_FIX_PREFIX}{hashlib.sha256(text.encode()).hexdigest()[:12]}"


def fix_of_description(description: object) -> str:
    """The fix fingerprint of a gap item filed before #5659, from its description. Pure.

    The tool writes ``CTEM case <id>.``, ``Root cause: <cause>.``, the remediation, then the drafted
    rule under ``Drafted rule (<language>):`` (left out); ``""`` when the description holds no remediation.
    """
    found = _REMEDIATION_BLOCK.search(str(description or ""))
    if not found:
        return ""
    return fix_fingerprint(_RULE_BLOCK.split(found.group(1), maxsplit=1)[0].strip())


def item_case(payload: dict[str, Any] | None) -> str:
    """The CTEM case a desk gap item was filed for (``payload.ctem_case_id``), ``""`` when none. Pure."""
    return str((payload or {}).get("ctem_case_id") or "").strip().lower()


def _legacy_parts(key: str) -> tuple[str, str] | None:
    """``(inject, asset)`` of a pre-#4380 gap key ``<inject>:<asset>``, ``None`` for any other key. Pure."""
    parts = key.split(":")
    if len(parts) != 2 or not all(p.strip() for p in parts):
        return None
    return parts[0].strip(), parts[1].strip()


#: The room of the techniques in a gap card's title before the rest is counted as ``+N`` (#5671).
TITLE_TECHNIQUES_CHARS = 40


def _technique_list(technique: object) -> list[str]:
    """*technique* (one name, or a list of them) as distinct non-empty names, in order. Pure."""
    values = technique if isinstance(technique, (list, tuple)) else [technique]
    return list(dict.fromkeys(str(v).strip() for v in values if str(v or "").strip()))


def techniques_label(technique: object, room: int = TITLE_TECHNIQUES_CHARS) -> str:
    """The techniques of a gap card joined by `` + ``, or ``<first> +N`` past *room* (#5671). Pure."""
    names = _technique_list(technique)
    if not names:
        return ""
    joined = " + ".join(names)
    if len(names) == 1 or len(joined) <= room:
        return joined
    return f"{names[0]} +{len(names) - 1}"


def gap_card_title(case_title: object, technique: object, root_cause: object = None) -> str:
    """The title of a detection gap card, naming its techniques and root cause (#5558, #5671). Pure.

    Two gap cards of one case read apart in the person's list: the techniques (and the root cause)
    come before the case title, which is cut first when the title is too long. *technique* is one
    name or the list a card bundles for one fix (#5659): ``T1087.002 + T1041``, or ``<first> +N``.
    """
    case = str(case_title or "").strip() or "this CTEM case"
    parts = (techniques_label(technique), str(root_cause or "").strip().replace("_", " "))
    what = " ".join(p for p in parts if p)
    head = f"Detection gap {what} on case: " if what else "Detection gap on case: "
    return f"{head}{case}"[:200]


#: Scope words a desk may pass for a control applied to the whole tenant (#5671).
_TENANT_SCOPES = frozenset({"tenant", "tenant-wide", "tenant_wide", "tenant wide", "organization", "global"})

#: The room of the control named in a gap card's "Done" effect (#5671).
DONE_CONTROL_CHARS = 200


def _scope_text(scope: object) -> str:
    """How a control's scope reads on the card: ``tenant-wide``, ``this device only`` or as written. Pure."""
    text = " ".join(str(scope or "").split())
    lowered = text.lower()
    if lowered in _TENANT_SCOPES:
        return "tenant-wide"
    if lowered in ("device", "host", "asset"):
        return "this device only"
    return text


def _first_sentence(remediation: object) -> str:
    """The remediation's first sentence a person can read, cut on a word boundary, ``""`` when none. Pure."""
    from app.services.decision_ask import fit, unreadable_reasons

    text = " ".join(str(remediation or "").split())
    first = next(iter(s for s in re.split(r"(?<=[.!?;])\s+", text) if s), "")
    if not first or unreadable_reasons(first):
        return ""
    return fit(first.rstrip(".;"), DONE_CONTROL_CHARS)


def _lower_first(sentence: str) -> str:
    """The sentence with its first letter lowered, an acronym (``EDR ...``) kept as written. Pure."""
    if not sentence or (len(sentence) > 1 and sentence[1].isupper()):
        return sentence
    return sentence[0].lower() + sentence[1:]


#: A ``control`` that restates the gap instead of naming a drafted fix (#6054): the gap label
#: ("Prevention for <behaviour> (Defender rule N detects it)"), or a detection that already fires.
_RESTATED_GAP = re.compile(r"^\s*(?:prevention|detection|logging|response)\s+for\b|\bdetects?\s+it\b", re.IGNORECASE)

#: The root cause whose card must not recommend "Done" when no control is drafted (#6054).
_NO_RESPONSE = "no_response"


def drafted_control(control: object) -> str:
    """The control a desk drafted, ``""`` when none or when it restates the gap's own label (#6054). Pure."""
    text = " ".join(str(control or "").split())
    return "" if not text or _RESTATED_GAP.search(text) else text


def undrafted_no_response(root_cause: object, control: object) -> bool:
    """Whether a gap is ``no_response`` with no drafted control: Done would confirm nothing (#6054). Pure."""
    return str(root_cause or "").strip() == _NO_RESPONSE and not drafted_control(control)


def gap_recommendation(root_cause: object, control: object, recommendation: object, keys: list[str]) -> str:
    """The recommended option of a gap card, one of *keys* (#6054). Pure.

    The desk's recommendation when it is an option, else ``done``; a ``no_response`` gap with no
    drafted control never recommends ``done``: Accept as residual risk when the card offers it
    (the unmet controls are named), else Declined.
    """
    wanted = str(recommendation or "")
    if undrafted_no_response(root_cause, control) and (wanted == "done" or wanted not in keys):
        return next((k for k in ("accept_unmet", "declined") if k in keys), keys[0])
    return wanted if wanted in keys else "done"


def corrected_gap_ask(ask: dict[str, Any], payload: dict[str, Any] | None, root_cause: object) -> dict[str, Any]:
    """A gap card's kept ask, its Done effect and recommendation re-checked by the rule of #6054. Pure.

    A re-filed card (#5611, #5741) asks what it asked; a ``no_response`` card filed with no drafted
    control (none, or the gap label) never recommends ``done`` and offers no Done (#6099): no fix is
    drafted, so no option may confirm one is made. When dropping Done would leave fewer than two
    options, Done stays with an effect that says no response action is drafted. Any other ask is
    returned unchanged.
    """
    data = dict(payload or {})
    if not undrafted_no_response(root_cause or data.get("root_cause"), data.get("control")):
        return ask
    options = [o for o in ask.get("options") or [] if isinstance(o, dict)]
    keys = [str(o.get("key")) for o in options]
    if not keys:
        return ask
    others = [o for o in options if o.get("key") != "done"]
    if len(others) >= 2:
        fixed = others
    else:
        fixed = [dict(o, effect=UNDRAFTED_DONE_EFFECT) if o.get("key") == "done" else o for o in options]
    kept = [str(o.get("key")) for o in fixed]
    return {
        **ask,
        "options": fixed,
        "recommendation": gap_recommendation(_NO_RESPONSE, None, ask.get("recommendation"), kept),
    }


#: The Done effect of an undrafted ``no_response`` card that must keep Done to stay answerable (#6099).
UNDRAFTED_DONE_EFFECT = (
    "No response action is drafted for this gap: Done records it as handled outside the desk; "
    "the desk then re-tests the gap."
)


def gap_done_effect(payload: dict[str, Any] | None, remediation: object = "") -> str:
    """The "Done" effect of a gap card: what Done confirms, its scope, the techniques re-tested (#5671). Pure.

    Choosing "Done" applies nothing: it confirms the fix is in place and the desk then re-tests (the
    apply path is the rule-change card, #5530). The control and its scope come from the gap's
    structured ``control`` and ``scope`` (the desk passes them), else the remediation's first readable
    sentence; never a fixed sentence alone. When the card has its own control, a bundled technique that
    came with another control, or none, is named as one "Done" does not cover (``payload.controls``
    maps each technique to the control it came with).
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit, unreadable_reasons

    data = payload or {}
    techniques = _technique_list(data.get("techniques") or data.get("technique"))
    # #6054: a control that restates the gap label is no control: Done never confirms it is in place.
    control = drafted_control(data.get("control"))
    if control and unreadable_reasons(control):
        control = ""
    if control:
        control = fit(control, DONE_CONTROL_CHARS)
    sentence = "" if control else _lower_first(_first_sentence(remediation))
    scope = _scope_text(data.get("scope"))
    if scope and unreadable_reasons(scope):
        scope = ""
    stored = data.get("controls")
    controls: dict[str, Any] = stored if isinstance(stored, dict) else {}
    own = drafted_control(data.get("control")).lower()

    def _came_with(technique: str) -> str:
        return drafted_control(controls.get(technique)).lower()

    if own:
        # A technique stored with no control, or another one, is not covered by the card's control.
        uncovered = [t for t in techniques if t in controls and _came_with(t) != own]
    else:
        uncovered = [t for t in techniques if _came_with(t)]
    covered = [t for t in techniques if t not in uncovered]
    retest = f"the desk then re-tests {' and '.join(covered)}" if covered else "the desk then re-tests the gap"
    if control:
        named = f"{control} ({scope})" if scope else control
        effect = f"Confirms {named} is in place; {retest}."
    else:
        detail = ", ".join(part for part in (sentence, scope) if part)
        effect = f"Confirms the fix is made{f' ({detail})' if detail else ''}; {retest}."
    if uncovered:
        effect = f"{effect} Done does not cover {' and '.join(uncovered)}: another control is needed."
    return fit(effect, MAX_EFFECT_CHARS)


def _rule_slot(entry: dict[str, Any]) -> str:
    """Which gap of a card a drafted rule belongs to: its technique, else its inject. Pure."""
    from app.services.ctem.cases.case_facts import normalised_technique

    return normalised_technique(entry.get("technique")) or f"inject-{str(entry.get('inject_id') or '').strip()}"


def refresh_drafted_rule(payload: dict[str, Any], detail: dict[str, Any], description: object = None) -> bool:
    """Write the rule a new sighting drafted on an open gap card's *payload* (#6542); whether the card shows a new text.

    The gap the card was filed for keeps its rule in ``rule_draft`` and ``rule_language``: a changed draft
    replaces them. Another technique of the same fix keeps its own rule in ``rule_drafts``, so its rule is
    shown beside the first and never replaces it. A draft with no language keeps the one its gap had, as the
    case's gap record does. The caller writes it only while the card waits for its answer. *description* is
    the card's, read for a card filed before #6542, whose rule is only there. Mutates *payload*.
    """
    from app.services.decision_artifacts import RULE_DRAFTS_KEY, decision_artifacts, drafted_rule_block

    rule = str(detail.get("rule_draft") or "").strip()
    if not rule:
        return False
    shown = {artifact["code"] for artifact in decision_artifacts(payload, description=description)}
    language = str(detail.get("rule_language") or "").strip() or None
    slot = _rule_slot(detail)
    if slot == _rule_slot(payload):
        block = drafted_rule_block(description)
        payload["rule_language"] = language or payload.get("rule_language") or (block[0] if block else None)
        payload["rule_draft"] = rule
        return rule not in shown
    stored = payload.get(RULE_DRAFTS_KEY)
    drafts = [dict(d) for d in (stored if isinstance(stored, list) else []) if isinstance(d, dict)]
    kept = next((d for d in drafts if _rule_slot(d) == slot), None)
    if kept is None:
        kept = {"technique": detail.get("technique"), "inject_id": detail.get("inject_id")}
        drafts.append(kept)
    kept.update(rule_draft=rule, rule_language=language or kept.get("rule_language"))
    payload[RULE_DRAFTS_KEY] = drafts
    return rule not in shown


def item_identity(
    correlation_key: str, payload: dict[str, Any] | None, texts: list[str], event_detail: dict[str, Any] | None
) -> tuple[str, str, str] | None:
    """``(asset, technique, root cause)`` of one desk gap item, ``None`` when it cannot be read. Pure.

    The item's own payload first (written since #4380), then the case event that names the item,
    then the key (``<inject>:<asset>`` before #4380); the root cause may also come from the item's
    ``Root cause:`` line. The technique is read only from the payload or the event, never from the
    title or description (they hold the drafted rule and remediation prose): an item without one is
    unreadable and stays apart, as the tool keeps a gap without a technique apart (``inject-<id>``).
    """
    from app.services.ctem.cases.case_facts import normalised_technique

    if not correlation_key.startswith(GAP_PREFIX) or correlation_key.startswith(CONFIGURATION_PREFIX):
        return None
    data = dict(payload or {})
    event = dict(event_detail or {})
    rest = correlation_key[len(GAP_PREFIX) :]
    legacy = _legacy_parts(rest)
    asset = str(data.get("asset_id") or event.get("asset_id") or (legacy[1] if legacy else "") or "").strip()
    technique_text = str(data.get("technique") or event.get("technique") or "")
    root = str(data.get("root_cause") or event.get("root_cause") or "").strip()
    if not root:
        found = next((m for t in texts if (m := _ROOT_CAUSE_LINE.search(t or ""))), None)
        root = found.group(1).lower() if found else ""
    technique = normalised_technique(technique_text) if technique_text else ""
    if not asset or not technique or not root:
        return None
    # #5659: an item is one fix: its fingerprint stands for the technique, so the cards of one fix merge.
    fix = str(data.get("fix") or "").strip() or fix_of_description(texts[1] if len(texts) > 1 else "")
    if fix.startswith(_FIX_PREFIX):
        return asset, fix, root
    return asset, technique, root


async def _gap_events(db: AsyncSession) -> list[Any]:
    from app.models.ctem_case import CtemCaseEvent

    return list((await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.kind == GAP_EVENT_KIND))).scalars())


def _detail(row: Any) -> dict[str, Any]:
    try:
        found = json.loads(row.evidence or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _event_detail_by_item(events: list[Any]) -> dict[str, dict[str, Any]]:
    """The newest proposal detail of each item a case event names, with its asset and root cause. Pure."""
    out: dict[str, dict[str, Any]] = {}
    for row in sorted(events, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        to = str(row.to_value or "")
        if to.startswith("answered:"):
            continue
        detail = _detail(row)
        item = str(detail.get("item_id") or "")
        if not item:
            continue
        legacy = _legacy_parts(str(row.from_value or ""))
        out[item] = {
            **detail,
            "asset_id": detail.get("asset_id") or (legacy[1] if legacy else None),
            "root_cause": to,
        }
    return out


def plan_item_merges(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The merges to make: one per group of two or more items with one identity, oldest kept. Pure.

    Each *items* entry carries ``id``, ``created_at``, ``scope`` (who sees it: user, workspace,
    owner), ``identity`` and ``case`` (#5206: the case it was filed for, ``""`` for none); an entry
    without identity is left out. Items of two cases never merge. Each merge names ``keep``,
    ``drop`` (oldest first) and ``identity``; a lone item whose key is still the old one is a
    merge with no ``drop``, so it takes the new key.
    """
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for item in items:
        if item.get("identity") is None:
            continue
        groups[(*item["scope"], str(item.get("case") or ""), *item["identity"])].append(item)
    out: list[dict[str, Any]] = []
    for group in groups.values():
        group.sort(key=lambda i: (i["created_at"], str(i["id"])))
        keep, drop = group[0], group[1:]
        new_key = case_gap_item_key(str(keep.get("case") or ""), ":".join(keep["identity"]))
        if not drop and keep.get("correlation_key") == new_key:
            continue
        out.append({"keep": keep, "drop": drop, "identity": keep["identity"], "key": new_key})
    return out


def plan_event_rekeys(events: list[Any], merged_into: dict[str, str]) -> list[tuple[Any, str, str | None]]:
    """``(event, new key, new item id or None)`` for each gap event to re-key (#4380). Pure.

    A proposal stored under ``<inject>:<asset>`` whose evidence names a technique takes
    ``<asset>:<technique>:<root cause>``; an answer under the same old key follows the newest
    proposal before it. An event naming a merged-away item names the item it was merged into.
    """
    from app.services.ctem.cases.case_facts import detection_gap_key

    out: list[tuple[Any, str, str | None]] = []
    newest: dict[tuple[Any, str], str] = {}
    for row in sorted(events, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC)):
        key = str(row.from_value or "")
        legacy = _legacy_parts(key)
        to = str(row.to_value or "")
        detail = _detail(row)
        item = str(detail.get("item_id") or "")
        new_item = merged_into.get(item)
        if legacy is None:
            if new_item:
                out.append((row, key, new_item))
            continue
        if to.startswith("answered:"):
            target = newest.get((row.case_id, key))
            if target:
                out.append((row, target, None))
            continue
        technique = str(detail.get("technique") or "")
        if not technique or not to:
            if new_item:
                out.append((row, key, new_item))
            continue
        target = detection_gap_key(legacy[1], technique, to)
        newest[(row.case_id, key)] = target
        out.append((row, target, new_item))
    return out


async def merge_duplicate_gap_items(db: AsyncSession, *, dry_run: bool = True) -> dict[str, Any]:
    """Merge the open desk gap items sharing asset, technique and root cause; re-key the case gaps.

    Dry run by default: answers the counts and writes nothing. The items are written through the
    work item service (its note, its cancellation, its events), the case events in *db*.
    """
    from app.models.work_item import WorkItem

    rows = list(
        (
            await db.execute(
                select(WorkItem).where(
                    WorkItem.correlation_key.like(f"{GAP_PREFIX}%"),
                    WorkItem.status.in_(_OPEN),
                    WorkItem.action_mode.is_(None),
                )
            )
        ).scalars()
    )
    events = await _gap_events(db)
    by_item = _event_detail_by_item(events)
    items = [
        {
            "id": str(row.id),
            "row": row,
            "created_at": row.created_at or datetime.min.replace(tzinfo=UTC),
            "correlation_key": row.correlation_key,
            "scope": (str(row.user_id), str(row.workspace_id), str(row.owner_agent_id), bool(row.is_company_managed)),
            "case": item_case(row.payload if isinstance(row.payload, dict) else None),
            "identity": item_identity(
                str(row.correlation_key or ""),
                row.payload if isinstance(row.payload, dict) else None,
                [row.title or "", row.description or ""],
                by_item.get(str(row.id)),
            ),
        }
        for row in rows
        if not str(row.correlation_key or "").startswith(CONFIGURATION_PREFIX)
    ]
    # #5659: a collector miss is never a person's card: its open cards are ended first, never merged.
    defects = [i for i in items if _item_root(i, by_item) in PRODUCT_DEFECT_CAUSES]
    ended = 0 if dry_run else end_product_defect_items([i["row"] for i in defects], by_item)
    defect_ids = {i["id"] for i in defects}
    items = [i for i in items if i["id"] not in defect_ids]
    merges = plan_item_merges(items)
    out: dict[str, Any] = {
        "product_defects_ended": len(defects) if dry_run else ended,
        "items_read": len(items) + len(defects),
        "unreadable": sum(1 for i in items if i["identity"] is None),
        "groups": len(merges),
        "cancelled": 0,
        "kept_held": 0,
        "rekeyed_items": 0,
        "rekeyed_events": 0,
    }
    merged_into: dict[str, str] = {}
    for merge in merges:
        keep = merge["keep"]
        if dry_run:
            out["cancelled"] += len(merge["drop"])
            continue
        done = await _apply_merge(merge, by_item)
        out["cancelled"] += len(done)
        out["kept_held"] += len(merge["drop"]) - len(done)
        out["rekeyed_items"] += 1
        for dropped in done:
            merged_into[dropped] = keep["id"]
    rekeys = plan_event_rekeys(events, merged_into if not dry_run else {})
    out["rekeyed_events"] = len(rekeys)
    # #5206: a case whose gap names another case's open item gets its own.
    by_id: dict[str, dict[str, Any]] = {str(i["id"]): i for i in items if i["identity"] is not None}
    splits = plan_case_splits(
        events,
        {k: v for k, v in by_id.items() if k not in merged_into},
        merged_into,
        await _closed_cases(db, {str(e.case_id) for e in events if e.case_id}),
        {id(row): key for row, key, _ in rekeys},
    )
    out["split_items"] = len(splits)
    if dry_run:
        return out
    for split in splits:
        new_id = await _apply_split(db, split)
        if not new_id:
            out["split_items"] -= 1
            continue
        for row in split["events"]:
            detail = _detail(row)
            detail["item_id"] = new_id
            row.evidence = json.dumps(detail, ensure_ascii=False)
    for row, key, new_item in rekeys:
        row.from_value = key
        if new_item:
            detail = _detail(row)
            detail["item_id"] = new_item
            row.evidence = json.dumps(detail, ensure_ascii=False)
    await db.flush()
    logger.info("CTEM #4380 detection gap merge: %s", out)
    return out


def plan_case_splits(
    events: list[Any],
    items: dict[str, dict[str, Any]],
    merged_into: dict[str, str] | None = None,
    closed_cases: set[str] | None = None,
    event_keys: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    """The case items to file (#5206): one per case whose gap proposals name another case's open item. Pure.

    *items* maps an open desk gap item id to its entry (``case``, ``identity``, ``row``); an event
    naming a merged-away item (*merged_into*) names the item it was merged into. Each split names
    ``case_id``, ``source`` (the other case's item entry), ``key`` (the case-scoped key) and
    ``events`` (this case's proposals naming the source item, to point to the new one). An item
    with no case, or of the same case, is never split. A case no longer waiting on the decision gets
    no card, since nothing would ever settle it: a case in *closed_cases* (``CLOSED_STATES``, the
    tool files no card there either), and a gap whose newest event on the case is an answer.
    *event_keys* maps ``id(event)`` to the gap key the event re-key gives it (``plan_event_rekeys``).
    """
    merged = merged_into or {}
    closed = {str(c).strip().lower() for c in (closed_cases or set())}
    keys = event_keys or {}
    ordered = sorted(events, key=lambda e: e.at or datetime.min.replace(tzinfo=UTC))

    def gap_of(row: Any) -> tuple[str, str]:
        return str(row.case_id or "").strip().lower(), keys.get(id(row), str(row.from_value or ""))

    answered: dict[tuple[str, str], bool] = {}
    for row in ordered:
        answered[gap_of(row)] = str(row.to_value or "").startswith("answered:")
    splits: dict[tuple[str, str], dict[str, Any]] = {}
    for row in ordered:
        if str(row.to_value or "").startswith("answered:"):
            continue
        named = str(_detail(row).get("item_id") or "")
        source = items.get(merged.get(named, named))
        case = str(row.case_id or "").strip().lower()
        if source is None or not case or not source.get("case") or source["case"] == case:
            continue
        if case in closed or answered.get(gap_of(row)):
            continue
        split = splits.setdefault(
            (case, source["id"]),
            {
                "case_id": case,
                "source": source,
                "key": case_gap_item_key(case, ":".join(source["identity"])),
                "events": [],
            },
        )
        split["events"].append(row)
    return list(splits.values())


def _item_root(item: dict[str, Any], by_item: dict[str, dict[str, Any]]) -> str:
    """The root cause of one desk gap item entry: its identity, its payload, else its case event (#5659). Pure."""
    if item.get("identity") is not None:
        return str(item["identity"][2])
    row = item.get("row")
    payload = row.payload if row is not None and isinstance(row.payload, dict) else {}
    return str(payload.get("root_cause") or (by_item.get(str(item.get("id"))) or {}).get("root_cause") or "")


def end_product_defect_items(rows: list[Any], by_item: dict[str, dict[str, Any]], now: datetime | None = None) -> int:
    """End the open ``matching_defect`` / ``broken_collector`` gap cards as the platform (#5659); how many.

    Cancelled with ``PLATFORM_CANCEL_KEY`` (never a person's cancel), the ask cleared, the result naming
    the case and its evidence: the case's gap events stay, so nothing a person saw is lost. An item a
    live run holds is left to that run.
    """
    from app.services.work_item_case_decision_fold import platform_cancel

    at = now or datetime.now(UTC)
    ended = 0
    for row in rows:
        if getattr(row, "claimed_by_run_id", None) is not None:
            continue
        payload = row.payload if isinstance(row.payload, dict) else {}
        case = item_case(payload) or "unknown"
        root = str(payload.get("root_cause") or (by_item.get(str(row.id)) or {}).get("root_cause") or "")
        technique = str(payload.get("technique") or "").strip() or "its technique"
        platform_cancel(
            row,
            (
                f"Ended by the platform (#5659): a {root or 'collector'} gap means the detection fired and the "
                "collector did not attribute it to the inject, a product defect, never a fix a person makes. "
                f"The evidence stays on CTEM case {case} (its detection gap of {technique}); the next simulation "
                "reads the detection from the security platform directly."
            ),
            at,
        )
        ended += 1
    return ended


async def _closed_cases(db: AsyncSession, case_ids: set[str]) -> set[str]:
    """The ids among *case_ids* of the cases in ``CLOSED_STATES`` (#5206 split guard)."""
    from app.models.ctem_case import CLOSED_STATES, CtemCase

    ids: list[uuid.UUID] = []
    for case_id in case_ids:
        try:
            ids.append(uuid.UUID(case_id))
        except ValueError:
            continue
    if not ids:
        return set()
    rows = await db.execute(select(CtemCase.id).where(CtemCase.id.in_(ids), CtemCase.state.in_(CLOSED_STATES)))
    return {str(i).lower() for i in rows.scalars()}


async def _apply_split(db: AsyncSession, split: dict[str, Any]) -> str:
    """File the case's own decision item, a copy of the other case's (#5206); its id, ``""`` when refused."""
    from app.models.ctem_case import CtemCase
    from app.services.company_managed_writes import agent_writer
    from app.services.work_item import create_work_item

    source = split["source"]
    row = source["row"]
    case_id = split["case_id"]
    try:
        case = await db.get(CtemCase, uuid.UUID(case_id))
        other = await db.get(CtemCase, uuid.UUID(source["case"]))
    except ValueError:
        case = other = None
    title = str(getattr(case, "title", "") or "").strip()
    other_title = str(getattr(other, "title", "") or "").strip()
    ask = dict(row.ask) if isinstance(row.ask, dict) else None
    if ask and title and other_title:
        # The card names this case, never the other one.
        ask["context"] = str(ask.get("context") or "").replace(other_title, title, 1)
    title = title or "this CTEM case"
    description = str(row.description or "").replace(f"CTEM case {source['case']}.", f"CTEM case {case_id}.", 1)
    note = (
        f"Filed for this case at upgrade (#5206): the gap was recorded on item {source['id']} of case {source['case']}."
    )
    try:
        made = await create_work_item(
            user_id=str(row.user_id) if row.user_id else None,
            title=gap_card_title(
                title,
                (row.payload or {}).get("technique") if isinstance(row.payload, dict) else None,
                (row.payload or {}).get("root_cause") if isinstance(row.payload, dict) else None,
            ),
            description=f"{description}\n\n{note}".strip(),
            owner_agent_id=str(row.owner_agent_id) if row.owner_agent_id else None,
            created_by_agent_id=str(row.created_by_agent_id) if row.created_by_agent_id else None,
            priority=str(row.priority or "high"),
            correlation_key=split["key"],
            payload={**(row.payload if isinstance(row.payload, dict) else {}), "ctem_case_id": case_id},
            is_company_managed=bool(row.is_company_managed),
            workspace_id=row.workspace_id,
            needs_human=True,
            ask=ask,
            dedupe=True,
            dedupe_by="key",
            writer=agent_writer(is_company_managed=bool(row.is_company_managed), agent_id=row.owner_agent_id),
        )
    except Exception as exc:
        logger.info("CTEM #5206 gap split: case %s not filed (%s)", case_id, format_exception_message(exc))
        return ""
    return str((made or {}).get("id") or "")


async def _apply_merge(merge: dict[str, Any], by_item: dict[str, dict[str, Any]]) -> list[str]:
    """Re-key the kept item, note what it absorbs, cancel the rest; the ids actually cancelled."""
    from app.services.company_managed_writes import agent_writer
    from app.services.work_item import complete_work_item, update_work_item

    keep = merge["keep"]
    row = keep["row"]
    user = str(row.user_id) if row.user_id else None
    writer = agent_writer(is_company_managed=bool(row.is_company_managed), agent_id=row.owner_agent_id)
    asset, technique, root = merge["identity"]
    done: list[str] = []
    lines: list[str] = []
    for dropped in merge["drop"]:
        try:
            await complete_work_item(
                dropped["id"],
                user_id=str(dropped["row"].user_id) if dropped["row"].user_id else None,
                status="cancelled",
                result=(
                    f"Merged into {keep['id']}: the same detection gap ({technique}, {root}) on asset {asset}, "
                    "seen by another simulation (#4380)."
                ),
                writer=writer,
            )
        except Exception as exc:
            # A live run holds it, or it changed since the read: left as it is.
            logger.info("CTEM #4380 gap merge: %s kept (%s)", dropped["id"], format_exception_message(exc))
            continue
        done.append(dropped["id"])
        payload = dropped["row"].payload if isinstance(dropped["row"].payload, dict) else {}
        simulation = payload.get("simulation_id") or (by_item.get(dropped["id"]) or {}).get("simulation_id")
        lines.append(f"- {dropped['id']} (simulation {simulation or 'unknown'}, key {dropped['correlation_key']})")
    note = None
    if lines:
        note = "Merged duplicates of this gap (#4380 upgrade); their evidence is this item's:\n" + "\n".join(lines)
    payload = dict(row.payload or {}) if isinstance(row.payload, dict) else {}
    if str(technique).startswith(_FIX_PREFIX):
        # #5659: one fix: its techniques and injects gathered on the kept item, the fingerprint kept.
        payload["fix"] = technique
        for name, single in (("techniques", "technique"), ("injects", "inject_id")):
            gathered = [str(v) for v in (payload.get(name) or []) if v]
            for source in (row, *(d["row"] for d in merge["drop"])):
                data = source.payload if isinstance(source.payload, dict) else {}
                for value in [*(data.get(name) or []), data.get(single)]:
                    if value and str(value) not in gathered:
                        gathered.append(str(value))
            payload[name] = gathered
    else:
        payload["technique"] = payload.get("technique") or technique
    payload["asset_id"] = payload.get("asset_id") or asset
    payload.setdefault("root_cause", root)
    await update_work_item(
        keep["id"],
        user_id=user,
        correlation_key=merge["key"],
        payload=payload,
        note=note,
        stamp_note=bool(note),
        writer=writer,
    )
    return done


async def _upgrade_done() -> bool | None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        return bool(await client.exists(UPGRADE_MARKER_KEY))
    except Exception as exc:
        logger.warning("CTEM detection gap merge: marker not read (%s)", format_exception_message(exc))
        return None


async def _mark_upgrade_done() -> None:
    try:
        from app.core.redis import redis_client

        client: Any = await redis_client()
        await client.set(UPGRADE_MARKER_KEY, datetime.now(UTC).isoformat())
    except Exception as exc:
        logger.warning("CTEM detection gap merge: marker not written (%s)", format_exception_message(exc))


async def run_upgrade_merge() -> dict[str, Any]:
    """#4380: merge the duplicate detection gap items once per merge version, at boot. Never raises."""
    from app.core.database import async_session

    out: dict[str, Any] = {}
    try:
        if await _upgrade_done():
            return out
        async with async_session() as lock_db:
            taken = await lock_db.scalar(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY}
            )
            if not taken:
                return out
            try:
                async with async_session() as db:
                    out = await merge_duplicate_gap_items(db, dry_run=False)
                    await db.commit()
                await _mark_upgrade_done()
            finally:
                await lock_db.execute(text("SELECT pg_advisory_unlock(hashtext(:key))"), {"key": _UPGRADE_LOCK_KEY})
        logger.info("CTEM #4380 detection gap merge at upgrade: %s", out)
    except Exception as exc:
        logger.error("CTEM detection gap merge at upgrade not run: %s", format_exception_message(exc))
    return out
