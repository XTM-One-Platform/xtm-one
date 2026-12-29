# SPDX-License-Identifier: Apache-2.0

"""The version match of a case as its gate card states it."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import ctem_version_match
from app.services.ctem.assets import gate_case
from app.services.ctem.core.one_line import one_line

logger = logging.getLogger(__name__)


_MAX_CONTEXT_CHARS = 800
#: The most exposure validations named on a card; the rest are counted.
MAX_PROOFS = 2
#: The products a validation provider is named by on a card (#3262), over the signal providers'
#: names (``ctem_signals.provider_names``): the keys only a validation stores (#4818).
_PROVIDER_NAMES = {
    "openaev": "OpenAEV",
    "opencti": "OpenCTI",
    "opencrq": "OpenCRQ",
}


def reader_provider_name(key: object) -> str:
    """The name a person reads on a card for a validation provider key, never the raw key (#3262, #4818).

    A known key reads as its product, a signal provider its ``ctem_signals.provider_names`` name, a vendor
    or product form read through ``ctem_signals.canonical_provider`` (#5629: ``microsoft_defender`` and
    ``microsoft_defender_tvm`` read "Microsoft Defender XDR", the integration's name); an unknown lower-case key is humanized,
    underscores and dashes to spaces in title case (``some_tool`` reads "Some Tool"); a name
    already written with capitals reads as written. A source several providers saw reads each
    name, comma-separated. Pure.
    """
    from app.services.ctem_signals import canonical_provider, provider_keys, provider_names

    text = one_line(key)
    names: list[str] = []
    signal_names = provider_names()
    for part in provider_keys(text) if "+" in text else [text]:
        known = _PROVIDER_NAMES.get(part.casefold()) or signal_names.get(canonical_provider(part))
        if known:
            names.append(known)
        elif part:
            spaced = " ".join(part.replace("_", " ").replace("-", " ").split())
            names.append(spaced.title() if spaced == spaced.lower() else spaced)
    return ", ".join(names)


def _human_day(value: object) -> str:
    """*value* (an ISO-8601 time) as a day a person reads, ``30 Nov 2026``; ``""`` when it is no date (#3262)."""
    from datetime import datetime

    text = one_line(value)
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return f"{moment.day} {moment:%b %Y}"


def _proof_name(proof: Mapping[str, Any]) -> str:
    """A conclusive exposure validation as a person reads it: its product and its day (#3262).

    Never its reference or its stored timestamp: both are ids or machine text the
    card refuses; the case page lists the validations with their references.
    """
    name = reader_provider_name(proof.get("provider"))
    day = _human_day(proof.get("at"))
    parts = [f"by {name}" if name else "", f"on {day}" if day else ""]
    return " ".join(part for part in parts if part)


def _proof_lines(match: Mapping[str, Any]) -> list[str]:
    """What proves or clears the exposure when the affected range is unknown (#3245)."""
    lines: list[str] = []
    fixed = match.get("fixed")
    if str(match.get("affected") or "").startswith(ctem_version_match.UNKNOWN):
        if match.get("fixed_comparison") == "below":
            below = int(match.get("assets_below_fixed") or 0)
            lines.append(
                f"{ctem_version_match.BELOW_FIXED_LEAD} {below} asset(s) below the fixed version {fixed} per the asset inventory."
            )
        elif match.get("fixed_comparison") == "none_below":
            lines.append(
                f"{ctem_version_match.NONE_BELOW_FIXED_LEAD} no asset below the fixed version {fixed} per the asset inventory."
            )
    proofs = [p for p in match.get("exposure_proofs") or () if isinstance(p, Mapping)]
    if proofs:
        # Readable by construction (#3262): the product and the day, never the reference or the timestamp.
        named = [name for name in (_proof_name(p) for p in proofs[:MAX_PROOFS]) if name]
        more = len(proofs) - len(named)
        noun = "validation" if len(proofs) == 1 else "validations"
        tail = f", {more} more" if named and more > 0 else (f" ({len(proofs)})" if not named else "")
        what = f" {', '.join(named)}" if named else ""
        lines.append(f"{ctem_version_match.EXPOSURE_LEAD} conclusive exposure {noun}{what}{tail}.")
    return lines


def card_lines(match: Mapping[str, Any]) -> list[str]:
    """The lines a card carries: the version match, its proof, and when blind the plain statement.

    The action wording "the hosts are not known to be vulnerable" is never written when a
    running version below the fix or a conclusive exposure validation proves them vulnerable
    (#3245).
    """
    lines = [
        f"{ctem_version_match.LINE_LEAD} running {match['running']}; affected {match['affected']}; fixed {match['fixed']}."
    ]
    lines.extend(_proof_lines(match))
    if match.get("blind"):
        reasons = ctem_version_match.blind_reasons(match) or ["versions not compared"]
        lines.append(f"{ctem_version_match.BLIND_LEAD} {', '.join(reasons)}.")
        if not match.get("exposure_proofs"):
            lines.append(ctem_version_match.BLIND_ACTION)
    return lines


def _states_blindness(line: str) -> bool:
    """Whether a context line repeats the blind statement or the blind action of :func:`card_lines`."""
    text = one_line(line).casefold()
    return (
        text.startswith(ctem_version_match.BLIND_LEAD.casefold()) or text == ctem_version_match.BLIND_ACTION.casefold()
    )


def complete_ask(ask: Mapping[str, Any], match: Mapping[str, Any]) -> dict[str, Any]:
    """*ask* with the version match lines first in its context (pure; an ask that has them is kept as is).

    The lines come first so the cut at the context limit takes the agent's
    text, never the version match.
    """
    out = dict(ask)
    if ctem_version_match.has_line(out):
        return out
    from app.services.decision_ask import fit, full_context, with_full_context

    head = "\n".join(card_lines(match))
    # The agent's own blindness lines say what the head now says: never twice (#1598).
    kept = [line for line in full_context(out).splitlines() if not _states_blindness(line)]
    rest = "\n".join(kept).strip()
    whole = f"{head}\n{rest}" if rest else head
    out["context"] = fit(whole, _MAX_CONTEXT_CHARS)
    # What the cut leaves out stays reachable under "Full context" (#2800).
    return with_full_context(out, whole)


async def complete_gate_ask(
    db: AsyncSession, correlation_key: object, ask: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """*ask* completed with the version match when it is a gate card of an upgrade case, else unchanged.

    A card the agent already gave the line keeps its own words. Never fails a
    work item write: a case that cannot be read leaves the ask as given.
    """
    if not ask or ctem_version_match.has_line(ask):
        return ask
    case_id = gate_case.case_id_of(correlation_key)
    if case_id is None:
        return ask
    from app.models.ctem_case import CtemCase

    try:
        case = await db.get(CtemCase, case_id)
        match = await ctem_version_match.match_for_case(db, case) if case is not None else None
    except Exception:  # the card is written whatever the inventory answers
        logger.info("CTEM version match unavailable for %s", case_id, exc_info=True)
        return ask
    return ask if match is None else complete_ask(ask, match)
