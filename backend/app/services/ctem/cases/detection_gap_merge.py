# SPDX-License-Identifier: Apache-2.0

"""The identity of a detection desk gap item (#4380, #5206, #5659).

A gap is keyed by what a person fixes, never by the simulation that showed it: inject ids are per
simulation, so a key that held one filed a second decision item for one fix.

#5206: a gap proposed on a CTEM case is that case's decision. Its item is keyed
``<prefix><case id>:<asset>:<technique>:<root cause>`` (:func:`case_gap_item_key`), so a second case
with the same asset, technique and root cause files its own item and an answer on one case never
settles the other.

#5659: a gap card is one fix. The gaps of one case on one asset sharing a root cause and a remediation
(the drafted rule included) are one item, keyed ``<prefix><case id>:<asset>:fix-<fingerprint>:<root
cause>`` (:func:`fix_fingerprint`), its techniques and injects in ``payload.techniques`` and
``payload.injects``.

#7546: the card of a missing rule says one thing. When a member of the fleet can deploy the draft, it offers
``deploy`` and no Done; when nobody can, it asks the person whether the rule is now deployed. Both say the
rule is not deployed yet (:func:`rule_gap_ask`).
"""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.cases import case_facts

#: The key prefix of a detection desk gap item (``openaev_detection_desk.REMEDIATION_PREFIX``).
GAP_PREFIX = "openaev:detection-desk:gap:"
_FIX_PREFIX = "fix-"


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
    options, Done stays with an effect that says no response action is drafted. A ``no_rule`` card that
    asked to deploy while offering only Done asks whether the rule is now deployed (#7546). Any other ask
    is returned unchanged.
    """
    data = dict(payload or {})
    if str(root_cause or data.get("root_cause") or "").strip() == NO_RULE:
        offers_deploy = any(isinstance(o, dict) and o.get("key") == GAP_DEPLOY for o in ask.get("options") or [])
        return ask if offers_deploy else rule_gap_ask(ask, data)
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


#: The root cause of a gap a new detection rule fixes.
NO_RULE = "no_rule"
#: The option of a missing rule's card that deploys the draft under ctem.production_change (#5180, #7546).
GAP_DEPLOY = "deploy"
_DEPLOY_QUESTION = "Deploy the drafted detection rule?"
_DEPLOYED_QUESTION = "Is the drafted detection rule now deployed?"
_UNDRAFTED_QUESTION = "Is a detection rule now deployed for this gap?"
#: The questions the platform writes on a missing rule's card; another one is its author's and is kept.
_RULE_QUESTIONS = frozenset({_DEPLOY_QUESTION, _DEPLOYED_QUESTION, _UNDRAFTED_QUESTION})
#: What the context of such a card says first (#7546).
RULE_NOT_DEPLOYED = "The drafted rule is not deployed yet."
NO_RULE_DEPLOYED = "No rule is drafted or deployed for this gap yet."


def _drafts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The entries of a card that hold a drafted rule: its own, then those of its other techniques. Pure."""
    from app.services.decision_artifacts import RULE_DRAFTS_KEY

    others = payload.get(RULE_DRAFTS_KEY)
    entries = [payload, *(others if isinstance(others, list) else [])]
    return [e for e in entries if isinstance(e, dict) and str(e.get("rule_draft") or "").strip()]


def undrafted_techniques(payload: dict[str, Any]) -> list[str]:
    """The techniques of a card no drafted rule was written for (#7546). Pure."""
    slots = {_rule_slot(d) for d in _drafts(payload)}
    techniques = _technique_list(payload.get("techniques") or payload.get("technique"))
    return [t for t in techniques if case_facts.normalised_technique(t) not in slots]


def gap_deploy_effect(payload: dict[str, Any]) -> str:
    """The "Deploy" effect of a missing rule's card: what is deployed, what is re-tested (#7546). Pure."""
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    techniques = _technique_list(payload.get("techniques") or payload.get("technique"))
    left = undrafted_techniques(payload)
    covered = [t for t in techniques if t not in left]
    rules = {str(d["rule_draft"]).strip() for d in _drafts(payload)}
    what = "The drafted rules are" if len(rules) > 1 else "The drafted rule is"
    tested = f"{' and '.join(covered)} {'are' if len(covered) > 1 else 'is'}" if covered else "the gap is"
    effect = f"{what} deployed alert-only, read back, then {tested} re-tested."
    if left:
        effect = f"{effect} Deploy does not cover {' and '.join(left)}: no rule is drafted for it."
    return fit(effect, MAX_EFFECT_CHARS)


def rule_gap_texts(payload: dict[str, Any], *, deploy: bool) -> tuple[str, str]:
    """The question of a missing rule's card and the line saying nothing is deployed yet (#7546). Pure."""
    drafted = bool(_drafts(payload))
    line = RULE_NOT_DEPLOYED if drafted else NO_RULE_DEPLOYED
    if deploy:
        return _DEPLOY_QUESTION, line
    return (_DEPLOYED_QUESTION if drafted else _UNDRAFTED_QUESTION), line


def _with_line(text: object, line: str) -> str:
    """*text* saying *line*, in place of the other not-deployed line when it holds that one. Pure."""
    shown = str(text or "").strip()
    if line in shown:
        return shown
    for other in (RULE_NOT_DEPLOYED, NO_RULE_DEPLOYED):
        if other in shown:
            return shown.replace(other, line, 1)
    return f"{line} {shown}".strip()


def rule_gap_ask(
    ask: dict[str, Any], payload: dict[str, Any], *, deploy: bool = False, related: bool = False
) -> dict[str, Any]:
    """The ask of a missing rule's waiting card, its question, options and context agreeing (#7546). Pure.

    With *deploy*, or when the card already offers it, ``deploy`` takes the place of Done: no option then
    says the rule is in place. Otherwise Done stays and the question asks whether the rule is now deployed.
    *related*: a fix is already on the technique elsewhere, so a card turned to ``deploy`` recommends
    keeping it (#6043). A question the platform did not write is left as it is.
    """
    from app.services.decision_ask import FULL_CONTEXT_FIELD, MAX_CONTEXT_CHARS, fit, full_context, with_full_context

    if ask.get("question") not in _RULE_QUESTIONS:
        return ask
    options = [dict(o) for o in ask.get("options") or [] if isinstance(o, dict)]
    offered = any(o.get("key") == GAP_DEPLOY for o in options)
    out = dict(ask)
    if deploy or offered:
        option = {"key": GAP_DEPLOY, "label": "Deploy the rule", "effect": gap_deploy_effect(payload)}
        out["options"] = [option if o.get("key") in ("done", GAP_DEPLOY) else o for o in options]
        if not offered:
            out["recommendation"] = "declined" if related else GAP_DEPLOY
    question, line = rule_gap_texts(payload, deploy=deploy or offered)
    whole = _with_line(full_context(ask), line)
    out.pop(FULL_CONTEXT_FIELD, None)
    out.update(question=question, context=fit(_with_line(ask.get("context"), line), MAX_CONTEXT_CHARS))
    return with_full_context(out, whole)


def _rule_slot(entry: dict[str, Any]) -> str:
    """Which gap of a card a drafted rule belongs to: its technique, else its inject. Pure."""
    return (
        case_facts.normalised_technique(entry.get("technique")) or f"inject-{str(entry.get('inject_id') or '').strip()}"
    )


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
