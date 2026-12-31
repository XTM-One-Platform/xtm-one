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

A verdict whose factors are empty, missing or unreadable was not scored (#7397), which is not a
score of 0: its ``score`` and ``relevant`` stay as submitted and ``reason`` says it was not scored
and must be scored again. The checks that need no score still run (the web check, the exposure
reads, the exploitation floor), and a threat not relevant is never settled: ``below_bar_settled``
is false, so no agent closes its case on it.

The bar is the prioritization policy's ``relevance_min_score_threat`` (#2798), read live
at each finalize, ``CTEM_RELEVANCE_MIN_SCORE`` when the profile cannot be read.

The PIR half of the relevance rule (a PIR score at or above the policy's
``pir_min_score_threat``) is the analyst's to apply: a threat it called relevant while its
own score was under the bar was called relevant by that rule, and keeps it when the answer
names an active PIR in ``pir_id`` (#7328). ``pir_score`` and ``pir_bar`` are the figures it
compared, kept for the case's record and cleared when the PIR does not count (#7470).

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
and found no candidate, at least one inventory read and one discovery read, each with the result
``none``. The products are the ones the inventory reads name: the ``product`` of a discovery read is
the surface it covers (``Internet-facing Windows hosts``), never a product owed an inventory read
(#6587). Fail-safe: no reads recorded, a missing inventory or discovery read, a read that failed or
did not run, or a candidate (a product matched by name, a version unknown, a plausible exposure)
keeps it unsettled, and the case keeps moving.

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

Exposure reads are checked against the verdict and the run (#5381). ``exposure_reads`` records every
exposure read of every assessed threat; a read that found the vulnerable version running is
``confirmed``, its ``pointer`` naming the evidence. Run as the pipeline's FINALIZE step, the step
knows the turn's tool calls (``finalize_turn_calls``), spent across every threat of the answer (one
inventory call backs one inventory read of the whole answer): an inventory read with no inventory
tool call left to back it, or a discovery read in a run that made no discovery call, is set to ``not_run``,
so a read that never ran never settles a threat. Then ``exposure_confirmed`` true with no
``confirmed`` read (nor a ``candidate`` with a pointer), or a ``confirmed`` read beside
``exposure_confirmed`` false, is a contradiction: the step marks ``exposure_unbacked`` and says so in
``reason``, and neither the exploitation floor nor the below-bar settle relies on the claim. A threat
with no ``exposure_reads`` list is not checked.

Exposure reads are checked against what the calls returned (#6164). The step also knows each call's
arguments and result (``finalize_turn_results``); a read is matched to the calls of its kind whose
arguments share a word with its ``product`` (a call no word ties to it backs nothing). A ``none``
read whose matched calls returned rows (every one for an inventory read, any one for a discovery
read), and whose ``pointer`` does not name those rows (their
asset id, 8-character id prefix or name), is set to ``candidate``: rows came back, so ``none`` is
not proof of absence. An inventory read of a combined product (``IIS/.NET Framework``) whose
calls searched only some of its parts is set to ``not_run`` for the parts never searched. Both are
stated in ``reason`` as a platform correction, and neither read settles the threat. A call whose
result the turn no longer holds, or whose result carries no row count (the inventory tools write
``N matching``, the findings tools answer their JSON), is never read as rows.

The surface rows are checked whatever the label (#6587). The label of a discovery read names a surface,
so it often ties to no call; every ``none`` discovery read is therefore also checked against the calls
no read of the answer accounts for (:func:`surface_calls`): a call filtered on ``internet_facing``, and
any other call whose product arguments name the product of no read of any threat, or only that of an
inventory read of the threat the call cannot back (a findings read). Each row such a call returned
must be named by a ``pointer`` of the threat's reads, and a page that is not the whole result never
is: else the read is set to ``candidate``. The counts of ``aggregate_inventory`` and the groups of
``list_asset_groups`` name no asset and are not checked. A list call whose result the run lost or that
failed, and that was not read again, also holds the read: its rows are unknown. A read the platform
set to ``candidate`` is a question, not evidence: it never backs ``exposure_confirmed``.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.services.ctem.scoping import active_pirs
from app.tools.base import (
    CallableToolExecutor,
    FinalizeTurnCall,
    ToolDefinition,
    ToolResult,
    finalize_turn_calls,
    finalize_turn_results,
)
from app.tools.effects import Effects

logger = logging.getLogger(__name__)

TOOL_NAME = "ctem_relevance_score"


def _weights() -> tuple[dict[str, int], int]:
    from app.agents.builtin_agents import CTEM_RELEVANCE_MIN_SCORE, CTEM_RELEVANCE_WEIGHTS

    return CTEM_RELEVANCE_WEIGHTS, CTEM_RELEVANCE_MIN_SCORE


def weighted_score(factors: Any, weights: dict[str, int] | None = None) -> int | None:
    """The weighted total of *factors* (``[{name, score, applicable?}]``), rounded half up, or ``None``.

    ``None`` when the factors cannot be read as the fixed set: not a list, an empty one (nothing was
    scored, #7397), a name outside the set or named twice, a score that is not an integer from 0 to
    100, an ``applicable`` that is not a boolean. A factor of the set left out scores 0, as the
    persona says of a factor with no evidence. A factor with ``applicable`` false is left out of the sum and
    of the weights it is divided by, so the total is renormalised over the applicable
    factors (#3948); 0 when no factor applies.
    """
    weights = weights if weights is not None else _weights()[0]
    if not isinstance(factors, list) or not factors:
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
    fires it, nor an ``exposure_confirmed`` its exposure reads contradict (``exposure_unbacked``, #5381).
    """
    return (
        threat.get("known_exploited") is True
        and threat.get("known_exploited_unconfirmed") is not True
        and threat.get("exposure_confirmed") is True
        and threat.get("exposure_unbacked") is not True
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


#: What the finalize step writes in ``reason`` on a threat whose factors it cannot read (#7397).
NOT_SCORED = (
    "this threat was not scored (its factors are empty, missing or unreadable), so its score was not checked; "
    "score it again before acting on this verdict."
)


def override_reason(score: int | None, bar: int) -> str:
    """The ``relevance_override`` of a threat kept relevant by the exploitation floor; *score* ``None``: not scored."""
    figures = "not scored" if score is None else f"score {score} under the bar {bar}"
    return f"Relevant by the exploitation floor: known exploited with a confirmed exposure, {figures}."


#: The ``source`` of an exposure read (#5297): the inventory read of one exploited product
#: (``search_software`` / ``find_assets_running``), or the discovery read of the surface.
READ_INVENTORY = "inventory"
READ_DISCOVERY = "discovery"
#: The only ``result`` of an exposure read that settles: the read ran and found no candidate.
READ_CLEAN = "none"
#: The ``result`` of a read that found the vulnerable version running; ``pointer`` names the evidence (#5381).
READ_CONFIRMED = "confirmed"
READ_CANDIDATE = "candidate"
READ_NOT_RUN = "not_run"
#: The results that say a read ran: each needs a tool call of the run behind it (#5381).
_RAN_RESULTS = frozenset({READ_CLEAN, READ_CANDIDATE, READ_CONFIRMED})
#: The tools an inventory read of one product runs (#5381): one call backs one read.
INVENTORY_READ_TOOLS = frozenset(
    {"search_software", "get_software", "find_assets_running", "search_assets", "lookup_assets", "get_asset"}
)
#: The tools a discovery read of the surface and the managed devices runs (#5381): one call backs the reads.
DISCOVERY_READ_TOOLS = INVENTORY_READ_TOOLS | frozenset(
    {"aggregate_inventory", "list_asset_groups", "list_exposure_findings", "get_exposure_finding"}
)
#: The findings reads: they answer JSON, not the inventory tools' ``N matching`` line (#6587).
_LIST_FINDINGS = "list_exposure_findings"
_GET_FINDING = "get_exposure_finding"
#: The discovery tools whose rows are counts or groups, never assets a pointer can name (#6587).
_NO_ASSET_ROWS = frozenset({"aggregate_inventory", "list_asset_groups"})
#: The reads that answer a list of rows: one whose result is lost or failed may have returned some (#6587).
_LIST_READS = frozenset({"search_assets", "find_assets_running", "search_software", _LIST_FINDINGS})
#: How a result the run no longer holds (cleared from the context) or a failed read opens (#6587).
_NO_RESULT = ("[Earlier ", "[Duplicate ", "[Pruned tool result", "Error")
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


def exposure_reads_holds(threat: dict[str, Any], reading: str | None = None) -> list[str]:
    """What in *threat*'s ``exposure_reads`` keeps it from settling (#6587), empty when they ran clean.

    ``exposure_reads`` is ``[{product, source, result, pointer?}]``: ``source`` ``inventory`` (the read
    of one exploited product) or ``discovery`` (``product`` is the surface or population read),
    ``result`` ``none`` (ran, nothing found), ``candidate``, ``failed``, ``not_run`` or ``unreadable``
    (inventory of a product class no source reads). Each read that is not ``none`` is named with its
    product, source and result, an ``unreadable`` one unless *reading* allows it
    (:data:`UNREAD_CLASS_READING` when None), then a missing inventory or discovery read.
    """
    mode = reading or UNREAD_CLASS_READING
    reads = threat.get("exposure_reads")
    if not isinstance(reads, list) or not reads:
        return ["no exposure read is recorded"]
    holds: list[str] = []
    sources: set[Any] = set()
    for read in reads:
        if not isinstance(read, dict):
            holds.append("an exposure read is not readable")
            continue
        product, source, result = read.get("product"), read.get("source"), read.get("result")
        if not isinstance(product, str) or not product.strip():
            holds.append(f"an exposure read ({source}) names no product")
            continue
        if source not in (READ_INVENTORY, READ_DISCOVERY):
            holds.append(f"the read {product!r} ({source}) is neither an inventory nor a discovery read")
            continue
        sources.add(source)
        allowed = source == READ_INVENTORY and mode == UNREAD_NARROW and not _pointer(read)
        if result != READ_CLEAN and not (result == READ_UNREADABLE and allowed):
            holds.append(f"the read {product!r} ({source}) is {result}")
    holds.extend(
        f"the {source} read is missing" for source in (READ_INVENTORY, READ_DISCOVERY) if source not in sources
    )
    return holds


def exposure_reads_clean(threat: dict[str, Any], reading: str | None = None) -> bool:
    """Whether *threat*'s ``exposure_reads`` prove no candidate exposure to an exploited product (#5297).

    True only when the list holds at least one inventory read and one discovery read and nothing in it
    holds the settle (:func:`exposure_reads_holds`): a missing or failed read is never proof of absence.
    """
    return not exposure_reads_holds(threat, reading)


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
        if threat.get("exposure_unbacked") is True:
            # Reads and verdict disagree on the exposure (#5381): a contradiction never settles.
            return False
        return threat.get("exposure_confirmed") is not True and exposure_reads_clean(threat)
    lifted = [f for f in factors if f.get("name") != "software"]
    lifted.append({"name": "software", "score": 100, "applicable": True})
    ceiling = weighted_score(lifted, weights)
    return ceiling is not None and ceiling < bar


def _settled_why(threat: dict[str, Any], settled: bool | None, score: int | None, bar: int) -> str:
    """Why the finalize step wrote *settled* as the ``below_bar_settled`` of *threat* (*score* ``None``: not scored)."""
    if settled is None:
        return "below_bar_settled cleared: a relevant threat is never settled below the bar."
    if score is None:
        return "below_bar_settled set to false: a threat that was not scored is never settled below the bar."
    if settled and threat.get("known_exploited") is True:
        return (
            "below_bar_settled set to true: known exploited, but every recorded inventory and discovery "
            "read ran and found no candidate exposure."
        )
    if settled:
        return f"below_bar_settled set to true: no unread fact can lift the score to the bar {bar}."
    if threat.get("known_exploited") is True and threat.get("known_exploited_unconfirmed") is True:
        return f"below_bar_settled set to false: known_exploited is unconfirmed ({WEB_CHECK_NOT_RUN})."
    if threat.get("known_exploited") is True:
        holds = exposure_reads_holds(threat) or ["exposure_confirmed and the exposure reads disagree"]
        return (
            "below_bar_settled set to false: a known-exploited threat settles below the bar only when its "
            f"inventory and discovery reads ran and found no candidate; held by: {'; '.join(holds)}."
        )
    return f"below_bar_settled set to false: a confirmed software exposure could lift the score to the bar {bar}."


class ReadBudget:
    """The run's read tool calls, spent by the exposure reads of every threat of one answer (#5381).

    One budget is built per answer and shared across its threats, so one inventory call backs one
    inventory read of the whole answer, never one read per threat.
    """

    def __init__(self, calls: Sequence[str]) -> None:
        self.inventory_calls = sum(1 for name in calls if name in INVENTORY_READ_TOOLS)
        self.discovery_ran = any(name in DISCOVERY_READ_TOOLS for name in calls)


def unbacked_reads(threat: dict[str, Any], calls: Sequence[str] | ReadBudget) -> list[int]:
    """The positions of *threat*'s exposure reads that say they ran with no tool call of *calls* behind them (#5381).

    *calls* names the turn's tool calls, one entry per call, or is the :class:`ReadBudget` the
    answer's threats share (spent in place). Each inventory call backs one inventory read (in read
    order) whose result says it ran (``none``, ``candidate``, ``confirmed``); a discovery read is
    backed when the run made at least one discovery call. ``failed``, ``not_run`` and ``unreadable``
    reads claim no call and are never counted.
    """
    budget = calls if isinstance(calls, ReadBudget) else ReadBudget(calls)
    reads = threat.get("exposure_reads")
    unbacked: list[int] = []
    for index, read in enumerate(reads if isinstance(reads, list) else []):
        if not isinstance(read, dict) or read.get("result") not in _RAN_RESULTS:
            continue
        if read.get("source") == READ_INVENTORY:
            if budget.inventory_calls > 0:
                budget.inventory_calls -= 1
            else:
                unbacked.append(index)
        elif read.get("source") == READ_DISCOVERY and not budget.discovery_ran:
            unbacked.append(index)
    return unbacked


def exposure_contradiction(threat: dict[str, Any], rewritten: Collection[int] = ()) -> str | None:
    """How *threat*'s ``exposure_confirmed`` contradicts its ``exposure_reads`` (#5381), ``None`` when it does not.

    Checked only on a threat that records a non-empty list: ``exposure_confirmed`` true needs a
    ``confirmed`` read (or a ``candidate`` with a pointer naming the evidence), and a ``confirmed``
    read needs ``exposure_confirmed`` true. *rewritten*: the positions of the reads the platform itself
    set to ``candidate`` (#6587), whose pointer was written to explain a ``none`` and is no evidence.
    """
    reads = threat.get("exposure_reads")
    if not isinstance(reads, list) or not reads:
        return None
    entries = [(index, read) for index, read in enumerate(reads) if isinstance(read, dict)]
    confirmed = [read for _, read in entries if read.get("result") == READ_CONFIRMED]
    backing = confirmed or [
        r for index, r in entries if r.get("result") == READ_CANDIDATE and _pointer(r) and index not in rewritten
    ]
    if threat.get("exposure_confirmed") is True and not backing:
        return (
            "exposure_confirmed is true but no exposure read is confirmed (nor a candidate with a pointer "
            "to the evidence)"
        )
    if threat.get("exposure_confirmed") is not True and confirmed:
        return "an exposure read is confirmed but exposure_confirmed is not true"
    return None


#: The row count an inventory tool writes on its first line: ``Assets: 2 matching, rows 1-2``.
_ROWS_HEAD = re.compile(r"^[^\n:]{1,80}: (\d+) matching")
_ROW_ID = re.compile(r'"(?:id|asset_id)": "([0-9a-fA-F-]{8,36})"')
_ROW_NAME = re.compile(r'"(?:name|asset_name)": "([^"\\]{3,120})"')
#: How a combined label names its products: ``IIS/.NET Framework``, ``PAN-OS / GlobalProtect``. Never ``&``
#: nor ``and``, which join the words of one product: ``Veeam Backup & Replication`` is one product (#6426).
_PRODUCT_PARTS = re.compile(r"\s*(?:/|,|\+)\s*")
#: The words a searched value may tie to (#6164): every separator, ``Exchange and Outlook`` included.
_PRODUCT_WORDS = re.compile(r"\s*(?:/|,|\+|&|\band\b)\s*", re.IGNORECASE)
#: A trailing parenthesised note of a label (a CVE id, a version), never part of the product (#6426).
_LABEL_NOTE = re.compile(r"\s*\([^()]*\)\s*$")
#: A joining word that tells no product apart: ``Backup & Replication`` is ``Backup and Replication`` (#6426).
_JOINERS = frozenset({"and"})


def _normalized(text: str) -> str:
    """*text* lower-cased, every run of non-alphanumeric characters one space, joiners dropped.

    ``.NET  Framework`` is ``net framework``; ``Backup & Replication`` and ``Backup and Replication``
    are both ``backup replication`` (#6426).
    """
    return " ".join(word for word in re.findall(r"[a-z0-9]+", text.lower()) if word not in _JOINERS)


def _label(product: str) -> str:
    """*product* without its trailing parenthesised notes: ``Veeam (CVE-2023-27532)`` is ``Veeam`` (#6426)."""
    label = product
    while (stripped := _LABEL_NOTE.sub("", label)) != label and stripped.strip():
        label = stripped
    return label.strip()


def _argument_values(value: Any) -> list[str]:
    """The string values a call was given, normalized, never its argument names (#6164)."""
    if isinstance(value, Mapping):
        return [v for item in value.values() for v in _argument_values(item)]
    if isinstance(value, list | tuple):
        return [v for item in value for v in _argument_values(item)]
    if isinstance(value, str) and (normalized := _normalized(value)):
        return [normalized]
    return []


def _product_parts(product: str) -> list[str]:
    """The normalized words a call may tie to: ``IIS/.NET Framework`` is ``["iis", "net framework"]``."""
    label = _label(product)
    words = (_normalized(p) for p in [label, *_PRODUCT_WORDS.split(label)])
    return list(dict.fromkeys(part for part in words if part))


def _same_product(part: str, value: str) -> bool:
    """Whether a searched *value* names the product *part*: equal, or one opens the other at a word.

    ``windows`` searched ties to ``Windows Server 2019``, ``exchange server`` to ``Exchange``; a value
    that only appears inside the product (``server`` in ``windows server``) ties to nothing.
    """
    return part == value or part.startswith(value + " ") or value.startswith(part + " ")


def _searches(part: str, values: Sequence[str]) -> bool:
    return any(_same_product(part, value) for value in values)


def _covers(part: str, values: Sequence[str]) -> bool:
    """Whether the values of ONE call together name every word of *part* (#6426).

    A vendor and a product given apart cover a label that writes them together: ``palo alto networks``
    with ``pan os`` covers ``palo alto pan os``, and so do the CPE forms ``paloaltonetworks`` with
    ``pan os``. A run of words ties to a word of a value, to a whole value written without spaces, or,
    from two words on, to the start of one (``palo alto`` opens ``paloaltonetworks``).
    """
    words = part.split()
    whole = {value.replace(" ", "") for value in values} | {word for value in values for word in value.split()}
    start = 0
    while start < len(words):
        for end in range(len(words), start, -1):
            run = "".join(words[start:end])
            if run in whole or (end - start > 1 and any(w.startswith(run) for w in whole)):
                start = end
                break
        else:
            return False
    return bool(words)


def _searched(part: str, calls: Sequence[CallRows]) -> bool:
    """Whether a call names the normalized *part*: one of its values (#6164), or its values together (#6426)."""
    return any(_searches(part, call.values) or _covers(part, call.values) for call in calls)


#: The arguments that name what a call looks for; every other one filters or pages (#6587).
_PRODUCT_ARGUMENTS = ("query", "product", "vendor", "cpe", "software", "asset", "values")
#: A scanner or inventory id a pointer may name by its first 8 characters.
_LONG_ID = re.compile(r"[0-9a-f]{8}[0-9a-f-]{8,}")


def _json_body(result: str) -> dict[str, Any] | None:
    """The JSON object *result* carries (after its head line and quarantine markers), ``None`` when cut or absent."""
    start = result.find("{")
    if start < 0:
        return None
    try:
        body, _end = json.JSONDecoder().raw_decode(result, start)
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _row_names(row: Any) -> tuple[str, ...]:
    """What a pointer may call one returned row (#6587): its asset's id, id prefix or name, lower-cased.

    The ``id`` of an exposure finding is the finding's: its asset is its ``asset_key`` (the scanner's own
    id) and its ``identity_keys`` (the host names and addresses the scanner gave).
    """
    if not isinstance(row, Mapping):
        return ()
    identity = row.get("identity_keys")
    values = [row.get(key) for key in ("id", "asset_id", "name", "asset_name", "asset_key")]
    values += identity if isinstance(identity, list) else []
    names = [v.strip().lower() for v in values if isinstance(v, str) and len(v.strip()) >= 3]
    names += [n[:8] for n in names if _LONG_ID.fullmatch(n)]
    return tuple(dict.fromkeys(names))


@dataclass(frozen=True)
class CallRows:
    """What one read tool call of the turn searched and returned (#6164).

    ``rows`` is ``None`` when the result is gone or writes no row count: never read as rows.
    """

    name: str
    values: tuple[str, ...]
    rows: int | None
    ids: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    #: The values of the arguments that name a product, an asset or a CVE, filters left out (#6587).
    searched: tuple[str, ...] = ()
    #: The call is filtered on internet-facing assets: a read of the surface, whatever else it names (#6587).
    surface: bool = False
    #: What a pointer may call each row shown (:func:`_row_names`), one entry a row (#6587).
    shown: tuple[tuple[str, ...], ...] = ()
    #: The rows shown are the whole result: no other page, nothing cut (#6587).
    whole: bool = False
    #: A list read whose result is lost or failed: what it returned is unknown (#6587).
    unread: bool = False

    @classmethod
    def of(cls, call: FinalizeTurnCall) -> CallRows:
        result = call.result if isinstance(call.result, str) else ""
        arguments = dict(call.arguments or {})
        head = _ROWS_HEAD.match(result.lstrip())
        rows = int(head.group(1)) if head else None
        body = _json_body(result) or {}
        listed: Any = body.get("items")
        more = False
        names = _ROW_NAME.findall(result)
        if call.name == _LIST_FINDINGS and '{"findings":' in result:
            listed, total = body.get("findings"), body.get("total")
            # A text search answers no total past its bound (#6146), a cut result neither: the rows seen count.
            seen = len(listed) if isinstance(listed, list) else result.count('"finding_key":')
            rows = max(seen, total) if isinstance(total, int) else seen
            more = bool(body.get("next_cursor"))
        elif call.name == _GET_FINDING and '"finding_key":' in result:
            listed, rows = [body] if body else [], 1
        shown = tuple(_row_names(row) for row in listed) if isinstance(listed, list) else ()
        if call.name in (_LIST_FINDINGS, _GET_FINDING):
            names += [name for row in shown for name in row]
        facing = _argument_values(arguments.get("internet_facing"))
        return cls(
            name=call.name,
            values=tuple(dict.fromkeys(_argument_values(arguments))),
            rows=rows,
            ids=tuple(dict.fromkeys(_ROW_ID.findall(result))),
            names=tuple(dict.fromkeys(names)),
            searched=tuple(
                dict.fromkeys(_argument_values({k: v for k, v in arguments.items() if k in _PRODUCT_ARGUMENTS}))
            ),
            surface=any(value != "no" for value in facing),
            shown=shown,
            whole=not more and rows is not None and len(shown) >= rows,
            unread=call.name in _LIST_READS and rows is None and (not result or result.startswith(_NO_RESULT)),
        )


def read_calls(results: Sequence[FinalizeTurnCall] | None) -> list[CallRows] | None:
    """The turn's read tool calls with what they searched and returned (#6164), ``None`` when unknown."""
    if results is None:
        return None
    return [CallRows.of(call) for call in results if call.name in DISCOVERY_READ_TOOLS]


def _kind_calls(read: dict[str, Any], calls: Sequence[CallRows]) -> list[CallRows]:
    tools = INVENTORY_READ_TOOLS if read.get("source") == READ_INVENTORY else DISCOVERY_READ_TOOLS
    return [call for call in calls if call.name in tools]


def _ties(read: dict[str, Any], values: Sequence[str]) -> bool:
    """Whether the searched *values* name the product of *read* or one of its parts."""
    parts = _product_parts(str(read.get("product") or ""))
    return any(_searches(part, values) for part in parts) or (bool(parts) and _covers(parts[0], values))


def _matched_calls(read: dict[str, Any], calls: Sequence[CallRows]) -> list[CallRows]:
    """The calls behind *read*: those of its kind given a value that names its product or one of its parts.

    A call no argument value ties to the read (a broad surface search) is not in the list: for an
    inventory read its rows may all be other products, so they contradict nothing. For a discovery read
    they are the surface it covers, checked apart by :func:`unexplained_calls` (#6587).
    """
    return [call for call in _kind_calls(read, calls) if _ties(read, call.values)]


def _reads(threat: Any) -> list[dict[str, Any]]:
    reads = threat.get("exposure_reads") if isinstance(threat, dict) else None
    return [read for read in reads if isinstance(read, dict)] if isinstance(reads, list) else []


def _accounted(call: CallRows, own: Sequence[dict[str, Any]], every: Sequence[dict[str, Any]]) -> bool:
    """Whether a read checks the rows of *call* by its product (#6587): one of the threat's *own*, else of *every*.

    An own read accounts only for the calls of its kind: a findings read on the product of an inventory
    read is checked by no inventory rule, so its rows stay the surface's to explain.
    """
    if call.surface:
        return False
    if tied := [read for read in own if _ties(read, call.searched)]:
        return any(_kind_calls(read, [call]) for read in tied)
    return any(_ties(read, call.searched) for read in every)


def surface_calls(threat: dict[str, Any], threats: Sequence[Any], calls: Sequence[CallRows]) -> list[CallRows]:
    """The calls of the run that returned rows no read accounts for by its product, for *threat* (#6587).

    *threats*: every threat of the answer, so the inventory rows of one threat's product are never held
    against the surface read of another. A call is accounted for when its product arguments name the
    product of a read (:func:`_accounted`); its filters do not count (``os_family`` windows is a
    population, not the product Windows). A call filtered on internet-facing assets is never accounted
    for: it reads the surface every threat shares. A finding read by id after the list that returned it
    adds nothing. A list read whose result is lost or failed counts, unless the same call was also read.
    """
    own = _reads(threat)
    every = [read for other in threats for read in _reads(other)]
    listed = {i for call in calls if call.name == _LIST_FINDINGS for i in call.ids}
    read_again = {(call.name, call.values) for call in calls if call.rows is not None}
    return [
        call
        for call in calls
        if (call.rows or (call.unread and (call.name, call.values) not in read_again))
        and call.name not in _NO_ASSET_ROWS
        and not (call.name == _GET_FINDING and call.ids and listed.issuperset(call.ids))
        and not _accounted(call, own, every)
    ]


def unsearched_parts(read: dict[str, Any], calls: Sequence[CallRows]) -> list[str]:
    """The parts of a combined product no inventory call of the turn searched, when another part was (#6164).

    ``IIS/.NET Framework`` read ``none`` after a search for IIS alone answers ``[".NET Framework"]``.
    Empty for a single product, a read of another source, or when no part was searched at all.

    #6426: a trailing note of the label (``(CVE-2023-27532)``) is no part, ``&`` and ``and`` join one
    product (``Veeam Backup & Replication``), a call that names the whole label searched every part,
    and a part is searched when one call's values together name its words (vendor and product apart).
    """
    if read.get("source") != READ_INVENTORY or read.get("result") != READ_CLEAN:
        return []
    label = _label(str(read.get("product") or ""))
    parts = [p.strip() for p in _PRODUCT_PARTS.split(label) if _normalized(p)]
    kind = _kind_calls(read, calls)
    whole = _normalized(label)
    if len(parts) < 2 or any(whole in call.values or _covers(whole, call.values) for call in kind):
        return []
    missing = [part for part in parts if not _searched(_normalized(part), kind)]
    return missing if len(missing) < len(parts) else []


def _pointer_names_rows(read: dict[str, Any], calls: Sequence[CallRows]) -> bool:
    if not _pointer(read):
        return False
    pointer = str(read["pointer"]).lower()
    ids = [i.lower() for call in calls for i in call.ids]
    names = [n.lower() for call in calls for n in call.names]
    if not ids and not names:
        return True
    return any(i in pointer or i[:8] in pointer for i in ids) or any(n in pointer for n in names)


def rows_behind_clean_read(read: dict[str, Any], calls: Sequence[CallRows]) -> list[CallRows]:
    """The calls that returned rows behind a ``none`` *read* its pointer does not name (#6164), else empty.

    An inventory ``none`` is contradicted when every call behind it returned rows (a version-scoped
    call that found nothing beside a name search that did is the analyst's call to make). A
    discovery ``none`` is contradicted when any call behind it returned rows: a surface row of the
    product is a candidate. A call with no readable row count never counts, and a ``pointer`` that
    names the returned rows keeps the read. The calls no word ties to a discovery read are
    :func:`unexplained_calls`'s (#6587).
    """
    if read.get("result") != READ_CLEAN or read.get("source") not in (READ_INVENTORY, READ_DISCOVERY):
        return []
    matched = _matched_calls(read, calls)
    with_rows = [call for call in matched if call.rows is not None and call.rows > 0]
    if not with_rows or (read.get("source") == READ_INVENTORY and len(with_rows) < len(matched)):
        return []
    return [] if _pointer_names_rows(read, with_rows) else with_rows


def _names_row(pointers: str, row: Sequence[str]) -> bool:
    """Whether *pointers* names *row* by one whole word of it: ``web-1`` is not named by ``web-10``."""
    return any(re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-]|\.\w)", pointers) for name in row)


def unexplained_calls(
    read: dict[str, Any], threat: dict[str, Any], surface: Sequence[CallRows]
) -> list[tuple[CallRows, list[tuple[str, ...]]]]:
    """The *surface* calls (:func:`surface_calls`) a ``none`` discovery *read* leaves unexplained (#6587).

    Each with the rows no ``pointer`` of the threat's reads names: every row must be named, one of two is
    not enough. A call that returned more rows than it shows (another page, a result cut) is always
    unexplained: what it does not show cannot be named.
    """
    if read.get("result") != READ_CLEAN or read.get("source") != READ_DISCOVERY:
        return []
    pointers = "\n".join(str(r["pointer"]).lower() for r in _reads(threat) if _pointer(r))
    left = [(call, [row for row in call.shown if not _names_row(pointers, row)]) for call in surface]
    return [(call, rows) for call, rows in left if rows or not call.whole]


def _count_rows(calls: Sequence[CallRows]) -> str:
    return ", ".join(
        f"{call.name} result not read" if call.unread else f"{call.name} {call.rows} row{'s' if call.rows != 1 else ''}"
        for call in calls
    )


def _unexplained_why(read: dict[str, Any], left: Sequence[tuple[CallRows, list[tuple[str, ...]]]]) -> str:
    labels = list(dict.fromkeys(row[-1] for _, rows in left for row in rows if row))
    named = f" ({', '.join(labels[:5])}{', ...' if len(labels) > 5 else ''})" if labels else ""
    cut = "" if all(call.whole or call.unread for call, _ in left) else ", and more rows than the run read"
    return (
        f"exposure read {read.get('product')!r} (discovery) set from none to candidate: the calls of the run "
        f"returned rows ({_count_rows([call for call, _ in left])}) no pointer explains{named}{cut}, so none is "
        "not proof of absence."
    )


def _rows_why(read: dict[str, Any], behind: Sequence[CallRows]) -> str:
    calls = _count_rows(behind)
    ids = [i[:8] for call in behind for i in call.ids][:5]
    named = f" (asset ids {', '.join(ids)})" if ids else ""
    return (
        f"exposure read {read.get('product')!r} ({read.get('source')}) set from none to candidate: "
        f"the calls behind it returned rows ({calls}){named} and its pointer names none of them, "
        "so none is not proof of absence."
    )


def _unsearched_why(read: dict[str, Any], missing: Sequence[str]) -> str:
    return (
        f"exposure read {read.get('product')!r} (inventory) set from none to not_run: no call of the run "
        f"searched {', '.join(missing)}."
    )


def _check_read_results(
    threat: dict[str, Any],
    calls: Sequence[CallRows],
    changes: dict[str, tuple[Any, Any]],
    surface: Sequence[CallRows],
) -> None:
    """Downgrade the ``none`` reads of *threat* that what the calls returned contradicts (#6164), into *changes*.

    *surface*: the calls no read accounts for (:func:`surface_calls`, #6587).
    """
    reads = threat.get("exposure_reads")
    sentences: list[str] = []
    rewritten: list[int] = []
    for index, read in enumerate(reads if isinstance(reads, list) else []):
        if not isinstance(read, dict):
            continue
        # #7176: the coverage note of a zero is about the inventory, not about the part nobody searched.
        missing = unsearched_parts(read, calls)
        if missing:
            read["result"] = READ_NOT_RUN
            sentences.append(_unsearched_why(read, missing))
            continue
        if behind := rows_behind_clean_read(read, calls):
            sentences.append(_rows_why(read, behind))
        elif left := unexplained_calls(read, threat, surface):
            sentences.append(_unexplained_why(read, left))
        else:
            continue
        read["result"] = READ_CANDIDATE
        rewritten.append(index)
    if sentences:
        changes["exposure_reads_results"] = (None, sentences)
    if rewritten:
        changes["exposure_reads_rewritten"] = (None, rewritten)


def _not_run_why(count: int) -> str:
    reads = "read" if count == 1 else "reads"
    return (
        f"{count} exposure {reads} set to not_run: no tool call of the run backs {'it' if count == 1 else 'them'}, "
        "so a read that never ran settles nothing."
    )


def _unbacked_why(contradiction: str) -> str:
    return (
        f"exposure_unbacked set to true: {contradiction}; the exploitation floor and the below-bar settle "
        "do not rely on exposure_confirmed."
    )


def _relevant_why(threat: dict[str, Any], relevant: bool, score: int | None, bar: int) -> str:
    """Why the finalize step wrote *relevant* on *threat*: only the floor changes one not scored (*score* ``None``)."""
    if score is None or (relevant and exploitation_floor(threat) and score < bar):
        why = "known exploited with a confirmed exposure, the exploitation floor"
    elif score >= bar:
        why = f"score {score} at or over the bar {bar}"
    else:
        why = f"score {score} under the bar {bar}"
    return f"relevant set to {str(relevant).lower()}: {why}."


def _state_corrections(
    threat: dict[str, Any], changes: dict[str, tuple[Any, Any]], score: int | None, bar: int
) -> None:
    """Append to ``reason`` the corrections a reader of the verdict would otherwise see contradicted (#5252).

    *score* is the computed one, ``None`` on a threat not scored, which is always stated (#7397).
    ``relevant`` flipped is always stated. A ``below_bar_settled`` is the platform's field: writing
    it over a null is the normal finalize and is stated only when the analyst's ``reason`` names
    it (or says "settled"); rewriting a value the analyst asserted is always stated.
    """
    reason = threat.get("reason")
    prose = reason if isinstance(reason, str) else ""
    sentences: list[str] = []
    if "not_scored" in changes:
        sentences.append(NOT_SCORED)
    if "known_exploited_unconfirmed" in changes:
        sentences.append(_unconfirmed_why())
    if "exposure_reads_not_run" in changes:
        sentences.append(_not_run_why(len(changes["exposure_reads_not_run"][1])))
    if "exposure_reads_results" in changes:
        sentences.extend(changes["exposure_reads_results"][1])
    if "exposure_unbacked" in changes:
        old, new = changes["exposure_unbacked"]
        if new is True:
            _, rewritten = changes.get("exposure_reads_rewritten", (None, ()))
            why = exposure_contradiction(threat, rewritten) or "the exposure reads contradict it"
            sentences.append(_unbacked_why(why))
        elif old is True:
            sentences.append("exposure_unbacked cleared: the exposure reads back exposure_confirmed.")
    if "pir" in changes:
        sentences.append(f"PIR factor not counted: {changes['pir'][1]}.")
    if "relevant" in changes:
        sentences.append(_relevant_why(threat, changes["relevant"][1], score, bar))
    if "below_bar_settled" in changes:
        old, new = changes["below_bar_settled"]
        if isinstance(old, bool) or "settled" in prose.lower():
            sentences.append(_settled_why(threat, new, score, bar))
    if "unread_kinds" in changes:
        # Not a correction: the coverage gap of a settled known-exploited threat, always named (#5297).
        coverage = unread_kinds_why(changes["unread_kinds"][1])
        prose = f"{prose.rstrip()} {coverage}" if prose.strip() else coverage
        threat["reason"] = prose
    if not sentences:
        return
    correction = "Platform correction: " + " ".join(sentences)
    threat["reason"] = f"{prose.rstrip()} {correction}" if prose.strip() else correction


def _check_exposure_reads(
    threat: dict[str, Any],
    calls: ReadBudget | None,
    changes: dict[str, tuple[Any, Any]],
    results: Sequence[CallRows] | None = None,
    threats: Sequence[Any] = (),
) -> None:
    """Check *threat*'s exposure reads against *calls* and its ``exposure_confirmed`` (#5381), into *changes*.

    *calls*: the budget the answer's threats share; ``None``: the run's tool calls are unknown and no
    read is downgraded. *results*: what the read calls searched and returned (#6164); ``None`` when
    unknown, and no ``none`` read is checked against rows. *threats*: every threat of the answer, whose
    reads account for the calls that name their product (#6587).
    """
    reads = threat.get("exposure_reads")
    if calls is not None and isinstance(reads, list):
        unbacked = unbacked_reads(threat, calls)
        if unbacked:
            changes["exposure_reads_not_run"] = (None, unbacked)
            for index in unbacked:
                reads[index]["result"] = READ_NOT_RUN
    if results is not None and isinstance(reads, list):
        _check_read_results(threat, results, changes, surface_calls(threat, threats, results))
    _, rewritten = changes.get("exposure_reads_rewritten", (None, ()))
    flagged = exposure_contradiction(threat, rewritten) is not None
    previous = threat.get("exposure_unbacked")
    if flagged and previous is not True:
        changes["exposure_unbacked"] = (previous, True)
        threat["exposure_unbacked"] = True
    elif not flagged and previous is True:
        changes["exposure_unbacked"] = (True, None)
        threat["exposure_unbacked"] = None


def _uncounted_pir(threat: dict[str, Any], active: frozenset[str] | None) -> str:
    """Take the PIR *threat* cites out of its factors unless it is active (#7328); why, ``""`` when it counts.

    With no active PIR the ``pir`` factor does not apply, so its weight goes to the others. With some, a match on
    another PIR is no match: the factor scores 0. ``None``: the PIRs could not be read and nothing is changed.
    """
    if active is None or active_pirs.pir_key(threat.get("pir_id")) in active:
        return ""
    why = active_pirs.why_not(threat.get("pir_id"), active)
    factors = threat.get("factors")
    for factor in factors if isinstance(factors, list) else []:
        if not isinstance(factor, dict) or factor.get("name") != "pir":
            continue
        if not active and factor.get("applicable", True) is True:
            factor.update(score=0, applicable=False, evidence=why)
            return why
        if factor.get("score"):
            factor.update(score=0, evidence=why)
            return why
    return ""


def _correct_threat(
    threat: dict[str, Any],
    weights: dict[str, int],
    bar: int,
    *,
    search: bool = False,
    calls: ReadBudget | None = None,
    results: Sequence[CallRows] | None = None,
    threats: Sequence[Any] = (),
    active: frozenset[str] | None = None,
) -> dict[str, tuple[Any, Any]] | None:
    """The correction of one threat entry (``{score: (old, new), relevant: (old, new)}``), or ``None``.

    Every correction a reader would see contradicted by the analyst's prose is also stated at the
    end of ``reason`` (:func:`_state_corrections`). *search*: a search integration is bound to the
    analyst, so a ``known_exploited`` with no web evidence is marked unconfirmed (#5344). *calls*: the
    budget of the run's tool calls the answer's threats share, which backs the exposure reads (#5381);
    ``None`` when unknown. *results*: what the run's read calls searched and returned (#6164). *threats*:
    every threat of the answer (#6587). *active*: the organization's active PIRs (#7328), ``None`` when unread.

    A verdict whose factors cannot be read was not scored (#7397): its ``score`` is kept, only the
    exploitation floor changes its ``relevant``, and it is never settled. An entry with no ``score``,
    or with neither readable factors nor a boolean ``relevant``, is not a verdict and is left as written.
    """
    submitted = threat.get("score")
    claimed = threat.get("relevant")
    computed = weighted_score(threat.get("factors"), weights)
    if "score" not in threat or (computed is None and not isinstance(claimed, bool)):
        return None
    changes: dict[str, tuple[Any, Any]] = {}
    if computed is None:
        reason = threat.get("reason")
        if NOT_SCORED not in (reason if isinstance(reason, str) else ""):
            changes["not_scored"] = (None, True)
    elif why := _uncounted_pir(threat, active):
        changes["pir"] = (threat.get("pir_id"), why)
        computed = weighted_score(threat.get("factors"), weights)
    pir_counts = active is None or active_pirs.pir_key(threat.get("pir_id")) in active
    if not pir_counts:
        # The figures of a PIR that does not count never reach the case's record (#7470).
        for figure in ("pir_score", "pir_bar"):
            if threat.get(figure) is not None:
                changes[figure] = (threat[figure], None)
                threat[figure] = None
    if (
        search
        and threat.get("known_exploited") is True
        and threat.get("known_exploited_unconfirmed") is not True
        and not has_web_evidence(threat)
    ):
        changes["known_exploited_unconfirmed"] = (threat.get("known_exploited_unconfirmed"), True)
        threat["known_exploited_unconfirmed"] = True
    _check_exposure_reads(threat, calls, changes, results, threats)
    if computed is not None and submitted != computed:
        changes["score"] = (submitted, computed)
        threat["score"] = computed
    if isinstance(claimed, bool):
        # Relevant by the PIR floor: the analyst said relevant with its own score under the bar.
        by_pir_floor = (
            pir_counts
            and claimed
            and isinstance(submitted, int)
            and not isinstance(submitted, bool)
            and submitted < bar
        )
        kept = claimed if computed is None else computed >= bar or by_pir_floor
        relevant = kept or exploitation_floor(threat)
        if relevant != claimed:
            changes["relevant"] = (claimed, relevant)
            threat["relevant"] = relevant
    if exploitation_floor(threat) and (computed is None or computed < bar):
        reason = override_reason(computed, bar)
        if threat.get("relevance_override") != reason:
            changes["relevance_override"] = (threat.get("relevance_override"), reason)
            threat["relevance_override"] = reason
    if threat.get("relevant") is False:
        settled = False if computed is None else settled_below_bar(threat, weights, bar)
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
        _state_corrections(threat, changes, computed, bar)
    return changes or None


async def live_active_pirs() -> frozenset[str] | None:
    """The organization's active PIRs (#7328), ``None`` when they cannot be read."""
    from app.core.database import async_session

    try:
        async with async_session() as db:
            return await active_pirs.read_active(db)
    except Exception:
        logger.warning("CTEM relevance: the active PIRs were not read", exc_info=True)
        return None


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


def correct_relevance_answer(
    content: str,
    bar: int | None = None,
    *,
    search: bool = False,
    calls: Sequence[str] | None = None,
    results: Sequence[FinalizeTurnCall] | None = None,
    active: frozenset[str] | None = None,
) -> str:
    """*content* with every scored threat's ``score`` and ``relevant`` recomputed, and the others said not scored.

    *bar* is the live relevance bar of the policy (:func:`live_relevance_bar`), the
    default when ``None``. *search*: a search integration is bound to the analyst
    (:func:`search_bound`), so an unconfirmed ``known_exploited`` is marked (#5344).
    *calls*: the run's tool call names (:func:`app.tools.base.finalize_turn_calls`),
    against which the exposure reads are checked (#5381); ``None`` when unknown.
    *results*: the same calls with their arguments and results
    (:func:`app.tools.base.finalize_turn_results`): a ``none`` read the rows
    contradict is downgraded (#6164); ``None`` when unknown.
    *active*: the active PIRs (:func:`live_active_pirs`): another one weighs nothing (#7328).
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
    # One budget for the whole answer: a call backs one read across every threat (#5381).
    budget = None if calls is None else ReadBudget(calls)
    rows = read_calls(results)
    threats = payload["threats"]
    for threat in threats:
        if not isinstance(threat, dict):
            continue
        changes = _correct_threat(
            threat, weights, bar, search=search, calls=budget, results=rows, threats=threats, active=active
        )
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
        # The turn's tool calls, set by the pipeline FINALIZE step (#5381).
        corrected = correct_relevance_answer(
            response,
            await live_relevance_bar(),
            search=search,
            calls=finalize_turn_calls(),
            results=finalize_turn_results(),
            active=await live_active_pirs(),
        )
        return ToolResult(tool_call_id="", content=corrected)

    executor = CallableToolExecutor()
    executor.register(TOOL_NAME, _score)
    definition = ToolDefinition(
        name=TOOL_NAME,
        effects=Effects.ASKS,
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
