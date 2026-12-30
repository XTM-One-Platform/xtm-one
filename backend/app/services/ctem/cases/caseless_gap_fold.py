# SPDX-License-Identifier: Apache-2.0

"""One decision per asset and fix for the detection gaps outside a CTEM case (#7329).

A simulation that validates no case still shows gaps, and the desk filed one card per technique: 140
cards for three hosts on a live tenant, burying the decisions of the cases. #5659 already folds the gaps
of one case that share an asset, a root cause and a remediation; the caseless path now follows it, held by
the platform and not by a prompt:

- :func:`fix_identity` says what a person decides on a card: the drafted rule, else the remediation
  (:func:`app.services.ctem.cases.detection_gap_merge.fix_fingerprint`). A gap whose cause is not
  established has one thing to do, find the cause, so it is one card per asset; the gaps the desk recommends
  accepting with no fix named are one card per asset and root cause, and one per fix when it names one. Any
  other card that states no fix is never folded;
- :func:`join_open_gap`: a gap filed while such a card waits joins it (``create_work_item``), and a gap a
  card already lists is that card, answered or not;
- :func:`fold_open_gaps`: the background twin for the cards filed before: the oldest keeps the decision, the
  others are cancelled with a result naming it. Idempotent; an answered card is never touched.

Nothing is lost: ``payload.gaps`` lists every gap (its key, inject, simulation, the card it came from), the
description keeps each card's question, options and evidence, and the drafted rules stay beside one another.
A gap of a CTEM case is never read here. No rule depends on a product, a host or a technique.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.cases import case_facts
from app.services.ctem.cases.detection_gap_merge import (
    GAP_PREFIX,
    fix_fingerprint,
    gap_done_effect,
    refresh_drafted_rule,
    techniques_label,
)
from app.services.decision_ask import (
    CUT_MARK,
    MAX_CONTEXT_CHARS,
    REVISION_FIELD,
    card_revision,
    fit,
    full_context,
    with_full_context,
)

#: What two cards share when they are one decision: the asset, the root cause, the fix and the options.
type Decision = tuple[str, str, str, frozenset[str]]
#: The payload list of the gaps a folded card decides, one entry per gap.
GAPS_KEY = "gaps"
#: The payload field holding what a card decides, written once so a later draft never changes it.
FIX_KEY = "fix"
#: The identity of a gap whose cause is not established, and of one the desk recommends accepting.
FIND_CAUSE = "find-cause"
ACCEPT = "accept"
#: The root cause of a gap whose cause is not established.
UNKNOWN = "unknown"
#: The options of a gap card; a card offering another one is never folded.
_DEPLOY = "deploy"
_OPTIONS = frozenset({"done", "accept_unmet", "declined", _DEPLOY})
#: Most open gap cards one :func:`fold_open_gaps` pass reads.
FOLD_BATCH = 1000
#: The room of the techniques in a folded title: past it they are counted, so the cause stays visible in a list.
_TITLE_TECHNIQUES_CHARS = 24
#: What precedes the finding of each gap under the card's "Full context".
_EACH_LEAD = "What the desk found for each technique:"
_REMEDIATION = re.compile(r"\bremediation\s*:\s*(\S.*)$", re.IGNORECASE | re.MULTILINE)
#: The asset as a card names it: "... on <name>", a name and never an article.
_ON_ASSET = re.compile(r"\bon (?!(?:the|this|that|a|an|its|it)\b)([A-Za-z0-9][\w.\-]{1,62})")
_NAME_CHARS = 80
_TECHNIQUES_CHARS = 420
_PRIORITIES = ("low", "medium", "high", "urgent")
#: The heading of a rule a card holds in its description, read there up to the end of the text.
_RULE_HEADING = re.compile(r"^Drafted rule \(", re.MULTILINE)


def caseless_gap(correlation_key: object, payload: object = None) -> tuple[str, str, str] | None:
    """The asset, technique and root cause of a gap outside a case, else ``None``. Pure.

    A case's gap carries the case id first (four parts); a configuration item has no asset.
    """
    if not isinstance(correlation_key, str) or not correlation_key.startswith(GAP_PREFIX):
        return None
    data = payload if isinstance(payload, Mapping) else {}
    if data.get("ctem_case_id") or data.get("case_id"):
        return None
    parts = [p.strip() for p in correlation_key[len(GAP_PREFIX) :].split(":")]
    if len(parts) != 3 or not all(parts):
        return None
    asset, technique, root = case_facts.detection_gap_key(parts[0], parts[1], parts[2]).split(":")
    return asset, technique, root


def gap_key(gap: tuple[str, str, str]) -> str:
    """The canonical correlation key of *gap*. Pure."""
    return f"{GAP_PREFIX}{':'.join(gap)}"


def _one_line(value: object) -> str:
    return " ".join(str(value or "").split())


def remediation_of(payload: object, description: object) -> str:
    """The fix a gap card states: its payload, else its ``Remediation:`` line, ``""`` when none. Pure.

    The last such line is the card's own text: the notes added since stand above it.
    """
    data = payload if isinstance(payload, Mapping) else {}
    stated = _one_line(data.get("remediation")) or _one_line(data.get("control"))
    if stated:
        return stated
    found = _REMEDIATION.findall(str(description or ""))
    return _one_line(found[-1]) if found else ""


def fix_identity(root_cause: str, payload: object, description: object, ask: object) -> str:
    """What a person decides on a caseless gap card, ``""`` when the card states no fix. Pure."""
    data = payload if isinstance(payload, Mapping) else {}
    if data.get(GAPS_KEY) and data.get(FIX_KEY):
        return str(data[FIX_KEY])
    if root_cause == UNKNOWN:
        return FIND_CAUSE
    rule = _one_line(data.get("rule_draft"))
    if rule:
        # The whole rule counts: two rules that open alike are two fixes.
        return fix_fingerprint(hashlib.sha256(rule.encode()).hexdigest())
    stated = fix_fingerprint(remediation_of(data, description))
    if isinstance(ask, Mapping) and ask.get("recommendation") == "accept_unmet":
        # Accepting is the advice, the fix it names still tells two decisions apart.
        return f"{ACCEPT}:{stated}" if stated else ACCEPT
    return stated


def _option_keys(ask: object) -> frozenset[str]:
    options = ask.get("options") if isinstance(ask, Mapping) else None
    return frozenset(str(o.get("key")) for o in options or [] if isinstance(o, Mapping))


def decision_of(gap: tuple[str, str, str], payload: object, description: object, ask: object) -> Decision | None:
    """What makes two caseless gap cards one decision, ``None`` for a card that is never folded. Pure."""
    options = _option_keys(ask)
    if len(options) < 2 or not options <= _OPTIONS:
        return None
    fix = fix_identity(gap[2], payload, description, ask)
    return (gap[0], gap[2], fix, options) if fix else None


def listed_gaps(payload: object) -> list[dict[str, Any]]:
    """The gaps a folded card lists, ``[]`` for a card of one gap. Pure."""
    raw = payload.get(GAPS_KEY) if isinstance(payload, Mapping) else None
    return [dict(g) for g in raw if isinstance(g, dict) and g.get("key")] if isinstance(raw, list) else []


def _entry(gap: tuple[str, str, str], payload: Mapping[str, Any]) -> dict[str, Any]:
    entry = {"key": gap_key(gap), "technique": gap[1]}
    for name in ("inject_id", "simulation_id"):
        if payload.get(name):
            entry[name] = str(payload[name])
    return entry


def _finding(technique: str, ask: object) -> str:
    """One gap's own question and finding, as its card said them. Pure."""
    card = ask if isinstance(ask, Mapping) else {}
    return f"- {technique}: {_one_line(card.get('question'))} {_one_line(full_context(dict(card)))}".strip()


def _asset_name(payload: Mapping[str, Any], *texts: object) -> str:
    """The asset as the desk names it, ``this asset`` when no card does. Pure."""
    stated = _one_line(payload.get("asset_name"))
    if stated:
        return stated[:_NAME_CHARS]
    for text in texts:
        found = _ON_ASSET.findall(_one_line(text))
        if found:
            return str(found[-1]).rstrip(".-")[:_NAME_CHARS]
    return "this asset"


def _named(techniques: list[str]) -> str:
    shown: list[str] = []
    for name in techniques:
        if shown and len(", ".join([*shown, name])) > _TECHNIQUES_CHARS:
            break
        shown.append(name)
    left = len(techniques) - len(shown)
    return f"{', '.join(shown)}{f' and {left} more' if left else ''}"


def folded_title(asset: str, techniques: list[str], root_cause: str) -> str:
    """The title of a folded card: its techniques, its asset, what is missing. Pure."""
    what = "cause not established" if root_cause == UNKNOWN else root_cause.replace("_", " ")
    return f"Detection gaps {techniques_label(techniques, _TITLE_TECHNIQUES_CHARS)} on {asset}: {what}"[:200]


def folded_result(keeper: Any, *, has_rule: bool) -> str:
    """What a person reads on a card folded into *keeper*: the asset and a link to the decision kept. Pure."""
    from app.services.decision_links import work_item_link

    asset = _asset_name(keeper.payload or {}, keeper.title)
    kept = "its evidence and its drafted rule" if has_rule else "its evidence"
    return (
        f"Merged into one decision for {asset}: [open the decision]({work_item_link(keeper.id)}). "
        f"It lists this gap with {kept}, and its answer covers this gap too."
    )


def folded_ask(
    ask: Mapping[str, Any], payload: Mapping[str, Any], *, fix: str, findings: list[str], joining: Mapping[str, Any]
) -> dict[str, Any]:
    """The card of a folded decision: one question for every technique it lists. Pure.

    The recommendation is the one the folded cards share; when they differ, it is to act on the gaps. The
    question asks for that action only when it is the advice: "yes" must never mean the opposite answer.
    """
    asset = str(payload.get("asset_name") or "this asset")
    techniques = [str(t) for t in payload.get("techniques") or []]
    n = len(techniques)
    shared = ask.get("recommendation") == joining.get("recommendation")
    recommended = ask.get("recommendation") if shared else "done"
    if recommended not in _option_keys(ask):
        recommended = ask.get("recommendation")
    whole_lead = ""
    if fix == FIND_CAUSE:
        question = (
            f"Find out why {n} tested techniques on {asset} were missed?"
            if recommended == "done"
            else f"What should be done about {n} missed techniques on {asset}? The cause is not established."
        )
        whole_lead = "The desk did not establish the cause."
        lead = "The desk did not establish the cause; what it found for each is under Full context."
        done = f"You found the cause and fixed it; the desk then re-tests the {n} techniques."
    elif fix.partition(":")[0] == ACCEPT:
        question = f"Accept {n} detection gaps on {asset} as residual risk?"
        note = fit(remediation_of(payload, ""), 280).rstrip(".")
        lead = f"The desk recommends accepting them. Its note on a fix: {note}." if note else "The desk names no fix."
        done = f"You added a control yourself; the desk then re-tests the {n} techniques."
    else:
        question = (
            f"Make one fix on {asset} that closes {n} detection gaps?"
            if recommended in ("done", _DEPLOY)
            else f"What should be done about {n} detection gaps on {asset} that share one fix?"
        )
        remediation = remediation_of(payload, "")
        lead = f"Fix: {fit(remediation, 280).rstrip('.')}." if remediation else "One drafted rule covers them."
        done = gap_done_effect({"techniques": techniques, "control": payload.get("control")}, remediation)
        if CUT_MARK in done:
            done = f"Confirms the fix is made; the desk then re-tests the {n} techniques."
        done = done.replace(f"re-tests {' and '.join(techniques)}", f"re-tests the {n} techniques")
    effects = {
        "done": done,
        "accept_unmet": f"The {n} gaps stay unmet as residual risk; no re-test.",
        "declined": f"The {n} gaps are set aside as not fixed; no re-test.",
        _DEPLOY: f"The drafted rule is deployed alert-only, then the {n} techniques are re-tested.",
    }
    labels = {"done": "Done", "accept_unmet": "Accept as residual risk", "declined": "Declined"}
    options = [
        {**o, "label": labels.get(o["key"], o.get("label")), "effect": effects[o["key"]]}
        for o in ask.get("options") or []
        if isinstance(o, Mapping) and o.get("key") in effects
    ]
    covers = f"One answer covers: {_named(techniques)}."
    shown = fit(f"{lead} {covers}", MAX_CONTEXT_CHARS)
    out = {
        **ask,
        "question": question,
        "context": shown,
        "options": options,
        "recommendation": recommended,
        REVISION_FIELD: card_revision(dict(ask)) + 1,
    }
    return with_full_context(out, "\n".join([f"{whole_lead or lead} {covers}", "", _EACH_LEAD, *findings]))


def _kept_findings(item: Any, gap: tuple[str, str, str]) -> list[str]:
    """The findings already on *item*'s card: each gap's, or its own while it holds one gap. Pure."""
    if not listed_gaps(item.payload):
        return [_finding(gap[1], item.ask)]
    _head, _lead, rest = full_context(dict(item.ask or {})).partition(_EACH_LEAD)
    return [line for line in rest.strip().splitlines() if line.strip()]


def _with_rule(payload: Mapping[str, Any], description: object) -> dict[str, Any]:
    """*payload* of a card of one gap, with the rule only its *description* holds. Pure.

    A rule in the text ends where the text ends: once another gap is written after it, it would take that
    gap's evidence, under the technique of the card.
    """
    from app.services.decision_artifacts import drafted_rule_block

    data = dict(payload)
    block = None if data.get("rule_draft") or listed_gaps(data) else drafted_rule_block(description)
    if block:
        data.update(rule_draft=block[1], rule_language=data.get("rule_language") or block[0] or None)
    return data


def _evidence(gap: tuple[str, str, str], title: object, description: object, ask: object) -> str:
    """What a folded card said, whole: its question, context, options and description. Pure.

    Its rule is on the payload (:func:`_with_rule`), so its text never reads as the rule of the card kept.
    """
    card = ask if isinstance(ask, Mapping) else {}
    options = "; ".join(
        f"{o.get('label') or o.get('key')}: {_one_line(o.get('effect'))}"
        for o in card.get("options") or []
        if isinstance(o, Mapping)
    )
    lines = [f"Also decides {gap[1]}: {_one_line(title)}", _finding(gap[1], card)[2:]]
    if options:
        lines.append(f"Answers it offered: {options}")
    lines.append(_RULE_HEADING.sub(f"Rule drafted for {gap[1]} (", str(description or "").strip()))
    return "\n".join(line for line in lines if line)


def absorb(
    keeper: Any,
    gap: tuple[str, str, str],
    *,
    title: object,
    description: object,
    payload: object,
    ask: object,
    now: datetime,
    item_id: object = None,
    priority: object = None,
) -> None:
    """Write *gap*, with everything its card said, on the *keeper* card of the same asset and fix."""
    own = caseless_gap(keeper.correlation_key, keeper.payload)
    if own is None:
        return
    data = _with_rule(payload if isinstance(payload, Mapping) else {}, description)
    fix = fix_identity(own[2], keeper.payload, keeper.description, keeper.ask)
    merged = _with_rule(keeper.payload or {}, keeper.description)
    findings = [*_kept_findings(keeper, own), _finding(gap[1], ask)]
    remediation = remediation_of(merged, keeper.description)
    brought = listed_gaps(data) or [_entry(gap, data)]
    if item_id:
        # The card that gap was on, now cancelled: the desk's state follows it to this one.
        brought = [{**g, "item_id": str(item_id)} for g in brought]
    gaps = {g["key"]: g for g in listed_gaps(merged) or [_entry(own, merged)]}
    for found in brought:
        gaps.setdefault(found["key"], found)
    # A thin card holds only its simulation: the key says the rest.
    merged.update({"asset_id": own[0], "technique": merged.get("technique") or own[1], "root_cause": own[2]})
    if remediation and fix not in (FIND_CAUSE, ACCEPT):
        merged["remediation"] = remediation[:1000]
    merged[FIX_KEY] = fix
    refresh_drafted_rule(merged, {**data, "technique": gap[1]}, keeper.description)
    for draft in data.get("rule_drafts") or []:
        # A card that was already folded brings the rule of each of its techniques.
        if isinstance(draft, Mapping):
            refresh_drafted_rule(merged, dict(draft), keeper.description)
    merged[GAPS_KEY] = list(gaps.values())
    merged["techniques"] = list(dict.fromkeys(str(g.get("technique") or "") for g in merged[GAPS_KEY]))
    merged["injects"] = list(dict.fromkeys(str(g["inject_id"]) for g in merged[GAPS_KEY] if g.get("inject_id")))
    missing = [str(m) for d in (merged, data) if isinstance(d.get("missing"), list) for m in d["missing"] if m]
    if missing:
        merged["missing"] = list(dict.fromkeys(missing))
    asked = keeper.ask if isinstance(keeper.ask, Mapping) else {}
    joining = ask if isinstance(ask, Mapping) else {}
    if not merged.get("asset_name"):
        name = _asset_name(data, keeper.title, asked.get("question"), title, joining.get("question"))
        if name != "this asset":
            merged["asset_name"] = name
    keeper.payload = merged
    keeper.description = "\n\n".join(
        part for part in (str(keeper.description or "").strip(), _evidence(gap, title, description, ask)) if part
    )
    keeper.ask = folded_ask(asked, merged, fix=fix, findings=findings, joining=joining)
    keeper.title = folded_title(str(merged.get("asset_name") or "this asset"), merged["techniques"], own[2])
    if priority in _PRIORITIES and keeper.priority in _PRIORITIES:
        keeper.priority = max(str(priority), str(keeper.priority), key=_PRIORITIES.index)
    keeper.last_activity_at = now


def _waits(item: Any) -> bool:
    """Whether a card still waits for its first answer. Pure."""
    payload = item.payload if isinstance(item.payload, Mapping) else {}
    return bool(item.needs_human) and isinstance(item.ask, Mapping) and not payload.get("answer")


async def join_open_gap(
    db: AsyncSession,
    gap: tuple[str, str, str],
    *,
    user_id: uuid.UUID | None,
    owner_agent_id: uuid.UUID | None,
    workspace_id: uuid.UUID | None,
    waits_for_user_id: uuid.UUID | None,
    waits_for_group_ids: list[str] | None,
    title: str,
    description: str | None,
    payload: Mapping[str, Any] | None,
    ask: Mapping[str, Any] | None,
    priority: str,
    now: datetime,
) -> tuple[Any, bool] | None:
    """The open card *gap* belongs to and whether it was added now; ``None`` to file a new one.

    The caller holds the lock of the asset and commits.
    """
    from app.a2a.partner_scope import queued_partner_task
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem

    if owner_agent_id is None:
        return None
    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key.startswith(f"{GAP_PREFIX}{gap[0]}:", autoescape=True),
                    WorkItem.owner_agent_id == owner_agent_id,
                    WorkItem.user_id == user_id,
                    WorkItem.workspace_id == workspace_id,
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                )
                .order_by(WorkItem.created_at, WorkItem.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    cards = [row for row in rows if not queued_partner_task(row.payload)]
    for card in cards:
        # Answered or not: the gap is that card's until it ends.
        if gap_key(gap) in {g["key"] for g in listed_gaps(card.payload)}:
            return card, False
    wanted = decision_of(gap, payload, description, ask)
    if wanted is None:
        return None
    for card in cards:
        own = caseless_gap(card.correlation_key, card.payload)
        if own is None or own == gap or not _waits(card):
            continue
        if (card.waits_for_user_id, card.waits_for_group_ids or None) != (
            waits_for_user_id,
            waits_for_group_ids or None,
        ):
            continue
        if decision_of(own, card.payload, card.description, card.ask) == wanted:
            absorb(
                card, gap, title=title, description=description, payload=payload, ask=ask, now=now, priority=priority
            )
            return card, True
    return None


def joined_answer(item: Mapping[str, Any]) -> str:
    """What ``create_work_item`` answers a gap that belongs to an open card. Pure."""
    head = f"**{item.get('title') or 'untitled'}** (id: `{item['id']}`, status: {item.get('status') or 'unknown'})"
    if item.get("gap_joined"):
        return (
            f"Joined (#7329): this gap has the same asset and fix as the open decision {head}. It was added to it "
            "with its evidence and its drafted rule: no second card, nothing to add by hand. Use this item id as "
            "the gap's remediation item."
        )
    return (
        f"Not created (#7329): the open decision {head} already lists this gap. Add a note to it naming the "
        "simulation, the inject and the evidence, and use this item id as the gap's remediation item."
    )


async def fold_open_gaps(db: AsyncSession, *, now: datetime | None = None, limit: int = FOLD_BATCH) -> int:
    """Fold the open caseless gap cards of one asset and fix into the oldest; how many. Idempotent.

    The rows are read under their locks, a row being answered left to the next pass. The caller commits.
    """
    from app.a2a.partner_scope import queued_partner_task
    from app.models.work_item import WORK_ITEM_TERMINAL_STATUSES, WorkItem
    from app.services.decision_artifacts import decision_artifacts
    from app.services.work_item_case_decision_fold import platform_cancel

    now = now or datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(WorkItem)
                .where(
                    WorkItem.correlation_key.startswith(GAP_PREFIX, autoescape=True),
                    WorkItem.needs_human.is_(True),
                    WorkItem.status.not_in(WORK_ITEM_TERMINAL_STATUSES),
                )
                .order_by(WorkItem.created_at, WorkItem.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    keepers: dict[tuple[Any, ...], Any] = {}
    folded = 0
    for item in rows:
        gap = caseless_gap(item.correlation_key, item.payload)
        if gap is None or item.owner_agent_id is None or not _waits(item) or queued_partner_task(item.payload):
            continue
        decision = decision_of(gap, item.payload, item.description, item.ask)
        if decision is None:
            continue
        people = (str(item.waits_for_user_id), tuple(item.waits_for_group_ids or ()))
        scope = (str(item.user_id), str(item.owner_agent_id), str(item.workspace_id), people, decision)
        keeper = keepers.setdefault(scope, item)
        if keeper is item:
            continue
        absorb(
            keeper,
            gap,
            title=item.title,
            description=item.description,
            payload=item.payload,
            ask=item.ask,
            now=now,
            item_id=item.id,
            priority=item.priority,
        )
        has_rule = bool(decision_artifacts(item.payload, description=item.description))
        platform_cancel(item, folded_result(keeper, has_rule=has_rule), now)
        item.waits_for_user_id = None
        item.waits_for_group_ids = None
        folded += 1
    if folded:
        await db.flush()
    return folded
