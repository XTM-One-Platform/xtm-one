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

"""The relevance score of the Threat Relevance Analyst, computed, never added up by the model.

The analyst scores six factors with fixed weights (``CTEM_RELEVANCE_WEIGHTS``); the
score is their weighted sum, rounded half up. A model doing that arithmetic slips
(#2763: a right ``score`` of 58 next to a ``reason`` "correcting" it to 56), and near
the bar of ``CTEM_RELEVANCE_MIN_SCORE`` a slip in ``score`` flips ``relevant``.

``ctem_relevance_score`` is the analyst's finalize step: it reads the answer, recomputes
the score of every threat whose factors it can read, overwrites a mismatching ``score``
and the ``relevant`` it decided, and logs the correction. An answer already right, or
one it cannot read (another shape, a caller's own schema), is returned unchanged,
byte for byte.

The bar is the prioritization policy's ``relevance_min_score_threat`` (#2798), read live
at each finalize, ``CTEM_RELEVANCE_MIN_SCORE`` when the profile cannot be read.

The PIR half of the relevance rule (a PIR score at or above the policy's
``pir_min_score_threat``) is not in the answer: a threat the analyst called relevant
while its own score was under the bar was called relevant by that rule, and keeps it.

The exploitation floor of the rule (#3948) is in the answer: a threat with
``known_exploited`` and ``exposure_confirmed`` both true (in CISA KEV or exploited in the
wild, on a running version proven vulnerable) is relevant whatever its score, and the
finalize step writes why in ``relevance_override`` when the score is under the bar.

A factor written with ``applicable`` false (a ``sector`` or ``region`` with nothing to
match, an untargeted vulnerability) leaves the weighted sum, which is taken over the
applicable factors' weights (#3948): "nothing to match" is not evidence against the threat.

A threat ruled not relevant also gets ``below_bar_settled`` (#4125): true when no unread fact
can lift it to the bar, that is when it is not known exploited and its score stays under the
bar even with a confirmed software exposure (the ``software`` factor at 100, the most an unread
installed version can add). The loop then closes it at scoping instead of filing an evidence
request that a person would have to answer for nothing.

A known-exploited threat under the bar (#5297) is lifted only by the exploitation floor, that
is by a confirmed exposure: it settles when the analyst's ``exposure_reads`` show the reads ran
and found no candidate, an inventory read of every exploited product and a discovery read, each
with the result ``none``. Fail-safe: no reads recorded, a read that failed or did not run, a
candidate (a product matched by name, a version unknown, a plausible exposure), or an exploited
product with no inventory read keeps it unsettled, and the case keeps moving.

A correction is stated in the verdict itself (#5252): the analyst's ``reason`` was written before
the finalize step, so when the step flips ``relevant`` or rewrites a ``below_bar_settled`` the
analyst asserted (or named in its ``reason``), it appends a "Platform correction:" sentence to
``reason`` saying what it set and why. The fields and the prose never contradict each other.

A ``known_exploited`` the web did not confirm (#5344): when a search integration is bound to the
analyst, a threat marked ``known_exploited`` with no ``web`` entry in ``known_exploited_evidence``
skipped the mandated KEV and in-the-wild check. The step marks it ``known_exploited_unconfirmed``
and says "web KEV check not run" in ``reason``, on every verdict (first score or rescore, either
side of the bar, relevant by the PIR rule included). An unconfirmed value never fires the
exploitation floor and never settles the threat below the bar: it keeps the case moving.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.tools.base import CallableToolExecutor, ToolDefinition, ToolResult

logger = logging.getLogger(__name__)

TOOL_NAME = "ctem_relevance_score"


def _weights() -> tuple[dict[str, int], int]:
    from app.agents.builtin_agents import CTEM_RELEVANCE_MIN_SCORE, CTEM_RELEVANCE_WEIGHTS

    return CTEM_RELEVANCE_WEIGHTS, CTEM_RELEVANCE_MIN_SCORE


def weighted_score(factors: Any, weights: dict[str, int] | None = None) -> int | None:
    """The weighted total of *factors* (``[{name, score, applicable?}]``), rounded half up, or ``None``.

    ``None`` when the factors cannot be read as the fixed set: not a list, a name outside
    the set or named twice, a score that is not an integer from 0 to 100, an ``applicable``
    that is not a boolean. A factor of the set left out scores 0, as the persona says of a
    factor with no evidence. A factor with ``applicable`` false is left out of the sum and
    of the weights it is divided by, so the total is renormalised over the applicable
    factors (#3948); 0 when no factor applies.
    """
    weights = weights if weights is not None else _weights()[0]
    if not isinstance(factors, list):
        return None
    seen: dict[str, int] = {}
    not_applicable: set[str] = set()
    for factor in factors:
        if not isinstance(factor, dict):
            return None
        name, score = factor.get("name"), factor.get("score")
        if name not in weights or name in seen:
            return None
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
            return None
        applicable = factor.get("applicable", True)
        if not isinstance(applicable, bool):
            return None
        seen[name] = score
        if not applicable:
            not_applicable.add(name)
    total_weight = sum(weight for name, weight in weights.items() if name not in not_applicable)
    if total_weight <= 0:
        return 0
    weighted = sum(score * weights[name] for name, score in seen.items() if name not in not_applicable)
    # Half up of weighted / total_weight in integers (total_weight 100: (weighted + 50) // 100).
    return (2 * weighted + total_weight) // (2 * total_weight)


def exploitation_floor(threat: dict[str, Any]) -> bool:
    """Whether *threat* is known exploited with a confirmed exposure: relevant whatever its score (#3948).

    A ``known_exploited`` the web check did not confirm (``known_exploited_unconfirmed``, #5344) never
    fires it.
    """
    return (
        threat.get("known_exploited") is True
        and threat.get("known_exploited_unconfirmed") is not True
        and threat.get("exposure_confirmed") is True
    )


#: The ``source`` of a ``known_exploited_evidence`` entry read on the open web (#5344).
EVIDENCE_WEB = "web"
#: The phrase the finalize step writes in ``reason`` on an unconfirmed ``known_exploited`` (#5344).
WEB_CHECK_NOT_RUN = "web KEV check not run"


def has_web_evidence(threat: dict[str, Any]) -> bool:
    """Whether *threat*'s ``known_exploited_evidence`` holds a ``web`` entry naming its source (#5344)."""
    evidence = threat.get("known_exploited_evidence")
    for entry in evidence if isinstance(evidence, list) else []:
        if not isinstance(entry, dict) or entry.get("source") != EVIDENCE_WEB:
            continue
        if any(isinstance(entry.get(key), str) and entry[key].strip() for key in ("ref", "url")):
            return True
    return False


def search_bound(bindings: Any) -> bool:
    """Whether *bindings* (an agent's ``integration_bindings``) bind a Search engine provider (#5344)."""
    if not isinstance(bindings, dict) or not bindings:
        return False
    try:
        from app.api.v1.integration_catalog import PROVIDER_CATALOG
        from app.services.fleet_capability_slots import bound_ids, providers_for

        held = {provider for provider, ids in bound_ids(bindings).items() if ids}
        return bool(held & providers_for("search_engine", PROVIDER_CATALOG))
    except Exception:  # the check is a guard: an unreadable catalog leaves the verdict as written
        logger.warning("CTEM relevance: the search binding was not read", exc_info=True)
        return False


def _unconfirmed_why() -> str:
    return (
        f"known_exploited_unconfirmed set to true: {WEB_CHECK_NOT_RUN} (a search integration is bound and "
        "no web source is cited in known_exploited_evidence); the exploitation floor and the below-bar "
        "settle do not rely on it."
    )


def override_reason(score: int, bar: int) -> str:
    """The ``relevance_override`` the finalize step records on a threat kept relevant by the exploitation floor."""
    return (
        f"Relevant by the exploitation floor: known exploited with a confirmed exposure, "
        f"score {score} under the bar {bar}."
    )


#: The ``source`` of an exposure read (#5297): the inventory read of one exploited product
#: (``search_software`` / ``find_assets_running``), or the discovery read of the surface.
READ_INVENTORY = "inventory"
READ_DISCOVERY = "discovery"
#: The only ``result`` of an exposure read that settles: the read ran and found no candidate.
READ_CLEAN = "none"
#: The ``result`` of an inventory read of a product class no connected source reads (an appliance,
#: a hypervisor): nothing could be read; ``pointer`` names what read points at that class, if anything.
READ_UNREADABLE = "unreadable"
#: How an unreadable product class is weighed (#5297 open point, settled by the owner: the narrow reading).
#: ``literal``: every unreadable class holds the threat unsettled.
#: ``narrow``: it holds only when a ``pointer`` says something read points at that class being present
#: (an inventory asset of that type, a profile product, a name or CPE hit, the vendor on the read
#: surface); without one it is a coverage gap named in the close reason (:func:`unread_kinds`), not a hold.
UNREAD_LITERAL = "literal"
UNREAD_NARROW = "narrow"
UNREAD_CLASS_READING = UNREAD_NARROW


def _pointer(read: dict[str, Any]) -> bool:
    pointer = read.get("pointer")
    return isinstance(pointer, str) and bool(pointer.strip())


def exposure_reads_clean(threat: dict[str, Any], reading: str | None = None) -> bool:
    """Whether *threat*'s ``exposure_reads`` prove no candidate exposure to an exploited product (#5297).

    ``exposure_reads`` is ``[{product, source, result, pointer?}]``: ``source`` ``inventory`` (the read
    of one exploited product) or ``discovery`` (the surface and managed devices), ``result`` ``none``
    (ran, nothing found), ``candidate``, ``failed``, ``not_run`` or ``unreadable`` (inventory of a
    product class no source reads). True only when the list holds an inventory read of every product
    it names and at least one discovery read, every result is ``none``, and each ``unreadable`` read
    is allowed by *reading* (:data:`UNREAD_CLASS_READING` when None). Anything else is False: a
    missing or failed read is never proof of absence.
    """
    mode = reading or UNREAD_CLASS_READING
    reads = threat.get("exposure_reads")
    if not isinstance(reads, list) or not reads:
        return False
    inventory: set[str] = set()
    products: set[str] = set()
    discovery = False
    for read in reads:
        if not isinstance(read, dict):
            return False
        product, source, result = read.get("product"), read.get("source"), read.get("result")
        if not isinstance(product, str) or not product.strip():
            return False
        if result == READ_UNREADABLE and source == READ_INVENTORY:
            if mode != UNREAD_NARROW or _pointer(read):
                return False
        elif result != READ_CLEAN:
            return False
        key = product.strip().lower()
        products.add(key)
        if source == READ_INVENTORY:
            inventory.add(key)
        elif source == READ_DISCOVERY:
            discovery = True
        else:
            return False
    return discovery and bool(inventory) and products <= inventory


def unread_kinds(threat: dict[str, Any]) -> list[str]:
    """The product classes of *threat* no connected source reads and nothing read points at (#5297).

    The ``unreadable`` inventory reads without a ``pointer``, in read order, each named once: under the
    narrow reading they do not hold the settle, so the close reason names them as a coverage gap.
    """
    reads = threat.get("exposure_reads")
    kinds: list[str] = []
    for read in reads if isinstance(reads, list) else []:
        if not isinstance(read, dict) or read.get("result") != READ_UNREADABLE:
            continue
        product = read.get("product")
        if read.get("source") == READ_INVENTORY and not _pointer(read) and isinstance(product, str):
            name = product.strip()
            if name and name.lower() not in {k.lower() for k in kinds}:
                kinds.append(name)
    return kinds


def unread_kinds_why(kinds: list[str]) -> str:
    """The close reason sentence naming the unread *kinds* of a settled known-exploited threat (#5297)."""
    return (
        f"Not read: {', '.join(kinds)} (no connected source reads this kind of system and nothing read "
        "points at it being present); a human check is suggested, or better coverage: an inventory or "
        "integration bound to the loop that reads it."
    )


def settled_below_bar(threat: dict[str, Any], weights: dict[str, int], bar: int) -> bool | None:
    """Whether no unread fact can lift *threat* to *bar* (#4125), ``None`` when its factors cannot be read.

    A known exploited threat is lifted only by the exploitation floor, that is a confirmed exposure:
    it is settled when its exposure reads ran clean (:func:`exposure_reads_clean`, #5297) and its
    exposure is not confirmed, else never. Otherwise the ceiling is the score with the ``software``
    factor at 100 and applicable: an unread installed version can only confirm the software exposure.
    """
    factors = threat.get("factors")
    if not isinstance(factors, list) or weighted_score(factors, weights) is None:
        return None
    if threat.get("known_exploited") is True:
        if threat.get("known_exploited_unconfirmed") is True:
            # Unconfirmed (#5344): the web check that could lift it never ran, so it never settles.
            return False
        return threat.get("exposure_confirmed") is not True and exposure_reads_clean(threat)
    lifted = [f for f in factors if f.get("name") != "software"]
    lifted.append({"name": "software", "score": 100, "applicable": True})
    ceiling = weighted_score(lifted, weights)
    return ceiling is not None and ceiling < bar


def _settled_why(threat: dict[str, Any], settled: bool | None, bar: int) -> str:
    """Why the finalize step wrote *settled* as the ``below_bar_settled`` of *threat*."""
    if settled is None:
        return "below_bar_settled cleared: a relevant threat is never settled below the bar."
    if settled and threat.get("known_exploited") is True:
        return (
            "below_bar_settled set to true: known exploited, but the inventory read of every exploited "
            "product and the discovery read ran and found no candidate exposure."
        )
    if settled:
        return f"below_bar_settled set to true: no unread fact can lift the score to the bar {bar}."
    if threat.get("known_exploited") is True and threat.get("known_exploited_unconfirmed") is True:
        return f"below_bar_settled set to false: known_exploited is unconfirmed ({WEB_CHECK_NOT_RUN})."
    if threat.get("known_exploited") is True:
        return (
            "below_bar_settled set to false: a known-exploited threat settles below the bar only when its "
            "exposure reads ran and found no candidate (an inventory read of every exploited product and a "
            "discovery read, each with the result none); a candidate, a failed or missing read keeps it open."
        )
    return f"below_bar_settled set to false: a confirmed software exposure could lift the score to the bar {bar}."


def _relevant_why(threat: dict[str, Any], relevant: bool, score: int, bar: int) -> str:
    """Why the finalize step wrote *relevant* on *threat*."""
    if relevant and exploitation_floor(threat) and score < bar:
        why = "known exploited with a confirmed exposure, the exploitation floor"
    elif score >= bar:
        why = f"score {score} at or over the bar {bar}"
    else:
        why = f"score {score} under the bar {bar}"
    return f"relevant set to {str(relevant).lower()}: {why}."


def _state_corrections(threat: dict[str, Any], changes: dict[str, tuple[Any, Any]], bar: int) -> None:
    """Append to ``reason`` the corrections a reader of the verdict would otherwise see contradicted (#5252).

    ``relevant`` flipped is always stated. A ``below_bar_settled`` is the platform's field: writing
    it over a null is the normal finalize and is stated only when the analyst's ``reason`` names
    it (or says "settled"); rewriting a value the analyst asserted is always stated.
    """
    reason = threat.get("reason")
    prose = reason if isinstance(reason, str) else ""
    sentences: list[str] = []
    if "known_exploited_unconfirmed" in changes:
        sentences.append(_unconfirmed_why())
    if "relevant" in changes:
        sentences.append(_relevant_why(threat, changes["relevant"][1], threat["score"], bar))
    if "below_bar_settled" in changes:
        old, new = changes["below_bar_settled"]
        if isinstance(old, bool) or "settled" in prose.lower():
            sentences.append(_settled_why(threat, new, bar))
    if "unread_kinds" in changes:
        # Not a correction: the coverage gap of a settled known-exploited threat, always named (#5297).
        coverage = unread_kinds_why(changes["unread_kinds"][1])
        prose = f"{prose.rstrip()} {coverage}" if prose.strip() else coverage
        threat["reason"] = prose
    if not sentences:
        return
    correction = "Platform correction: " + " ".join(sentences)
    threat["reason"] = f"{prose.rstrip()} {correction}" if prose.strip() else correction


def _correct_threat(
    threat: dict[str, Any], weights: dict[str, int], bar: int, *, search: bool = False
) -> dict[str, tuple[Any, Any]] | None:
    """The correction of one threat entry (``{score: (old, new), relevant: (old, new)}``), or ``None``.

    Every correction a reader would see contradicted by the analyst's prose is also stated at the
    end of ``reason`` (:func:`_state_corrections`). *search*: a search integration is bound to the
    analyst, so a ``known_exploited`` with no web evidence is marked unconfirmed (#5344).
    """
    computed = weighted_score(threat.get("factors"), weights)
    submitted = threat.get("score")
    if computed is None or "score" not in threat:
        return None
    changes: dict[str, tuple[Any, Any]] = {}
    if (
        search
        and threat.get("known_exploited") is True
        and threat.get("known_exploited_unconfirmed") is not True
        and not has_web_evidence(threat)
    ):
        changes["known_exploited_unconfirmed"] = (threat.get("known_exploited_unconfirmed"), True)
        threat["known_exploited_unconfirmed"] = True
    if submitted != computed:
        changes["score"] = (submitted, computed)
        threat["score"] = computed
    claimed = threat.get("relevant")
    if isinstance(claimed, bool):
        # Relevant by the PIR floor: the analyst said relevant with its own score under the bar.
        by_pir_floor = claimed and isinstance(submitted, int) and not isinstance(submitted, bool) and submitted < bar
        relevant = computed >= bar or by_pir_floor or exploitation_floor(threat)
        if relevant != claimed:
            changes["relevant"] = (claimed, relevant)
            threat["relevant"] = relevant
    if exploitation_floor(threat) and computed < bar:
        reason = override_reason(computed, bar)
        if threat.get("relevance_override") != reason:
            changes["relevance_override"] = (threat.get("relevance_override"), reason)
            threat["relevance_override"] = reason
    if threat.get("relevant") is False:
        settled = settled_below_bar(threat, weights, bar)
        if settled is not None and threat.get("below_bar_settled") is not settled:
            changes["below_bar_settled"] = (threat.get("below_bar_settled"), settled)
            threat["below_bar_settled"] = settled
    elif threat.get("below_bar_settled") is not None:
        # A relevant threat is never settled below the bar: the flag is cleared, never left stale.
        changes["below_bar_settled"] = (threat["below_bar_settled"], None)
        threat["below_bar_settled"] = None
    if threat.get("below_bar_settled") is True and threat.get("known_exploited") is True:
        kinds = unread_kinds(threat)
        reason = threat.get("reason")
        if kinds and unread_kinds_why(kinds) not in (reason if isinstance(reason, str) else ""):
            changes["unread_kinds"] = (None, kinds)
    if changes:
        _state_corrections(threat, changes, bar)
    return changes or None


async def live_relevance_bar() -> int:
    """The policy's ``relevance_min_score_threat`` (#2798), ``CTEM_RELEVANCE_MIN_SCORE`` when unreadable."""
    from app.core.database import async_session
    from app.services.organization import profile as org_context

    default = _weights()[1]
    try:
        async with async_session() as db:
            _row, profile = await org_context.current_profile(db)
    except Exception:
        logger.warning("CTEM relevance bar: the organization profile was not read", exc_info=True)
        return default
    value = getattr(getattr(profile, "prioritization_policy", None), "relevance_min_score_threat", None)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def correct_relevance_answer(content: str, bar: int | None = None, *, search: bool = False) -> str:
    """*content* with every readable threat's ``score`` and ``relevant`` recomputed.

    *bar* is the live relevance bar of the policy (:func:`live_relevance_bar`), the
    default when ``None``. *search*: a search integration is bound to the analyst
    (:func:`search_bound`), so an unconfirmed ``known_exploited`` is marked (#5344).
    Returned unchanged (the same string) when nothing needed a
    correction or the answer is not a JSON object with a ``threats`` list.
    """
    from app.services.structured_output import extract_json_text

    try:
        payload = json.loads(extract_json_text(content or ""))
    except (ValueError, TypeError):
        return content
    if not isinstance(payload, dict) or not isinstance(payload.get("threats"), list):
        return content
    weights, default = _weights()
    bar = default if bar is None else bar
    corrected = False
    for threat in payload["threats"]:
        if not isinstance(threat, dict):
            continue
        changes = _correct_threat(threat, weights, bar, search=search)
        if changes:
            corrected = True
            logger.warning(
                "CTEM relevance score corrected for %s: %s",
                threat.get("stix_id") or threat.get("name") or "a threat",
                ", ".join(f"{field} {old!r} -> {new!r}" for field, (old, new) in changes.items()),
            )
    return json.dumps(payload, ensure_ascii=False) if corrected else content


def build_ctem_relevance_score_tool(*, search: bool = False) -> tuple[list[ToolDefinition], CallableToolExecutor]:
    """The analyst's finalize tool: one ``response`` string in, the corrected answer out.

    *search*: a search integration is bound to the agent the step finalizes (#5344).
    """

    async def _score(response: str = "") -> ToolResult:
        corrected = correct_relevance_answer(response, await live_relevance_bar(), search=search)
        return ToolResult(tool_call_id="", content=corrected)

    executor = CallableToolExecutor()
    executor.register(TOOL_NAME, _score)
    definition = ToolDefinition(
        name=TOOL_NAME,
        description=(
            "Recompute each threat's relevance score as the weighted sum of its six factor "
            "scores and its relevant flag from that score."
        ),
        input_schema={
            "type": "object",
            "properties": {"response": {"type": "string", "description": "The analyst's JSON answer."}},
            "required": ["response"],
        },
        source="builtin:ctem",
    )
    return [definition], executor
