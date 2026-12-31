# SPDX-License-Identifier: Apache-2.0

"""What accepting the risk covers, on every decision card of a case that offers it (#7282).

The platform knows it from what the case holds, so the card says it in one line and the decision keeps it as data
(``accepted_risks.OFFER_KEY``). The answer reads the data, never the line. Both are written again each time the
card is, whatever its agent wrote: the line and the entry never differ.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.assets.settled_devices import distinct_names
from app.services.ctem.cases import proven_devices
from app.services.ctem.cases.gate_answers import case_decision_key
from app.services.ctem.core.card_leads import ACCEPT_COVERS_LEAD
from app.services.ctem.decisions.gate_answer import option_accepts
from app.services.ctem.risks.accepted_risks import (
    EVERYWHERE,
    OFFER_KEY,
    Item,
    fold,
    item_of,
    offered_in,
    offers_more,
)
from app.services.ctem.scoping.acceptance_cover import NOT_COVERED, Held, offer_of
from app.services.decision_ask import (
    MAX_CONTEXT_CHARS,
    REVISION_FIELD,
    card_revision,
    compose_context,
    full_context,
    unreadable_reasons,
    with_full_context,
)

logger = logging.getLogger(__name__)

#: The names the card lists of each kind, in this many characters at most; the count is always whole.
CARD_NAMES = 5
CARD_NAMES_CHARS = 120
#: The same for the answer the filing agent reads.
AGENT_NAMES = 50
AGENT_NAMES_CHARS = 3000

#: What a subject that is no flaw and no device is called.
_NOUNS = {
    "threat": ("threat", "threats"),
    "identity": ("account", "accounts"),
    "software": ("product", "products"),
    "third_party": ("supplier", "suppliers"),
    "code": ("code finding", "code findings"),
}
_OTHER = ("subject", "subjects")
UNREAD_WARNING = (
    "The platform could not read what accepting the risk covers on this case, so the card does not say it. "
    "File the card again."
)


def _listed(names: Sequence[str], most: int, chars: int) -> str:
    """The first of *names* a person can read, and how many are left out (pure)."""
    shown: list[str] = []
    for name in names:
        if len(shown) == most or len(", ".join([*shown, name])) > chars:
            break
        if not unreadable_reasons(name):
            shown.append(name)
    left = len(names) - len(shown)
    if not shown:
        return ""
    return ", ".join(shown) + (f" and {left} more" if left else "")


def _count(n: int, nouns: tuple[str, str]) -> str:
    return f"{n} {nouns[0] if n == 1 else nouns[1]}"


def _left_text(left: Sequence[str], most: int, chars: int) -> str:
    """What the line says of the proven devices accepting leaves out (pure, #7465)."""
    if not left:
        return ""
    names = _listed(left, most, chars)
    it = "it" if len(left) == 1 else "them"
    count = _count(len(left), ("device", "devices"))
    return (
        f" Not covered, though a check proved {it} exposed: {count}{': ' + names if names else ''}. "
        f"The case stays open on {it}."
    )


def covers_text(
    items: Iterable[Item],
    devices: Sequence[str],
    labels: Mapping[tuple[str, str], str],
    on_any_device: Iterable[tuple[str, str]],
    *,
    already: bool = False,
    left: Sequence[str] = (),
    most: int = CARD_NAMES,
    chars: int = CARD_NAMES_CHARS,
) -> str:
    """The line of the card (pure): the counts in its first sentence, which no cut takes, then the names.

    *devices* are the distinct ones, *labels* what each subject is called. One flaw on devices is not named: the card
    is about it. *left* are the devices a check proved exposed that accepting does not cover (#7465).
    """
    items = list(items)
    cves = {cve for item in items for cve in item.cves}
    subjects = {s for item in items for s in item.subjects if s[0] != "asset" and s[1].upper() not in cves}
    flaws = sorted(cves | {labels.get(s, s[1]) for s in subjects if s[0] == "vulnerability"})
    groups: list[tuple[str, str]] = []
    if devices:
        groups.append((_count(len(devices), ("device", "devices")), _listed(devices, most, chars)))
    if flaws and (len(flaws) > 1 or not devices):
        groups.append((_count(len(flaws), ("flaw", "flaws")), _listed(flaws, most, chars)))
    others: dict[tuple[str, str], list[str]] = {}
    for subject in sorted(subjects):
        if subject[0] != "vulnerability":
            others.setdefault(_NOUNS.get(subject[0], _OTHER), []).append(labels.get(subject, subject[1]))
    groups += [(_count(len(names), nouns), _listed(names, most, chars)) for nouns, names in others.items()]
    if not groups and (issues := {issue for item in items for issue in item.issues}):
        groups.append((_count(len(issues), ("finding", "findings")), ""))
    if not groups:
        return f"{ACCEPT_COVERS_LEAD}this case alone: it names no flaw and no device.{_left_text(left, most, chars)}"
    counts = [count for count, _ in groups]
    said = counts[0] if len(counts) == 1 else f"{', '.join(counts[:-1])} and {counts[-1]}"
    if len(groups) == 1:
        text = f"{ACCEPT_COVERS_LEAD}{said}{': ' + groups[0][1] if groups[0][1] else ''}."
    else:
        text = f"{ACCEPT_COVERS_LEAD}{said}."
        text += "".join(f" {count[:1].upper()}{count[1:]}: {names}." for count, names in groups if names)
    text += _left_text(left, most, chars)
    wide = {_NOUNS.get(s[0], _OTHER) for s in on_any_device if s in subjects}
    if any(item.where == EVERYWHERE for item in items):
        text += " Part of it is accepted on every device."
    elif wide and devices:
        # The ledger holds a threat on its subject: a later signal of it is held on any device.
        nouns = sorted(one if len(others[one, many]) == 1 else many for one, many in wide)
        alone = sum(len(others[kind]) for kind in wide) == 1
        text += f" The {' and '.join(nouns)} {'is' if alone else 'are'} accepted on any other device too."
    if already:
        # An agent asks to widen an entry on such a card too, and applies the answer itself (update_ctem_accepted_risk).
        text += " It is accepted already: accepting again renews it, and adds only what this card asks to add."
    return text


def _without_line(text: object) -> str:
    return "\n".join(x for x in str(text or "").splitlines() if not x.strip().startswith(ACCEPT_COVERS_LEAD)).strip()


def _with_line(ask: Mapping[str, Any], line: str) -> dict[str, Any]:
    """*ask* with *line* in place of the one it had, or with none (pure)."""
    # The card is cut from what it shows, never from Full context: some of that text is kept off it on purpose.
    before = full_context(dict(ask))
    if not line and _without_line(before) == before:
        return dict(ask)
    shown, _ = compose_context(line, _without_line(ask.get("context")), MAX_CONTEXT_CHARS)
    _, whole = compose_context(line, _without_line(before), MAX_CONTEXT_CHARS)
    return with_full_context({**ask, "context": shown}, whole)


def _labels(held: Held) -> dict[tuple[str, str], str]:
    return {m.about: " ".join(str(s.subject_label or s.subject_ref or "").split()) for s, m, _ in held.signals}


async def with_accept_covers(
    db: AsyncSession, correlation_key: object, ask: Any, payload: Any, *, before: Any = None, stored: Any = None
) -> tuple[Any, Any, list[str]]:
    """*ask* and *payload* of a case decision with what accepting covers, and what to tell the writer.

    Only on a card one of whose options accepts the risk: any other loses the line and the data. *before* and
    *stored* are the ask and the payload the card had while it waited: when it covers more than they said, its
    revision goes up, so an answer to the card as it was is refused (#7131).
    """
    if isinstance(payload, Mapping) and OFFER_KEY in payload:
        payload = {k: v for k, v in payload.items() if k != OFFER_KEY}
    found = case_decision_key(correlation_key)
    if found is None or not isinstance(ask, Mapping):
        return ask, payload, []
    options = [o for o in ask.get("options") or [] if isinstance(o, Mapping)]
    if not any(option_accepts(found[0], o.get("key"), o.get("label"), ask=ask) for o in options):
        return (_with_line(ask, "") if options else ask), payload, []
    try:
        async with db.begin_nested():
            case = await db.get(CtemCase, uuid.UUID(found[1]))
            if case is None or case.demo:
                return ask, payload, []
            proven = await proven_devices.of_case(db, case) if case.state != "accepted_risk" else []
            if proven is None:
                raise LookupError(proven_devices.UNREAD)
            offer, held = await offer_of(db, case, proven=proven, now=datetime.now(UTC))
            items = [item_of(raw) for raw in offer["items"]]
            devices = sorted(await distinct_names(db, case.organization_id, [item.devices for item in items]), key=fold)
    except Exception:
        # The decision is filed whatever this read answers; its writer is told the card does not say it.
        logger.warning("CTEM #7282: what accepting case %s covers was not read", found[1], exc_info=True)
        return _with_line(ask, ""), payload, [UNREAD_WARNING]
    about = (items, devices, _labels(held), {(str(s[0]), str(s[1])) for s in offer["on_any_device"]})
    already = bool(offer.get("accepted_already"))
    left = [str(name) for name in offer.get(NOT_COVERED) or []]
    asked = _with_line(ask, covers_text(*about, already=already, left=left))
    earlier = offered_in(stored)
    if earlier is not None and offers_more(offer, earlier):
        asked[REVISION_FIELD] = card_revision(before) + 1
    told = covers_text(*about, already=already, left=left, most=AGENT_NAMES, chars=AGENT_NAMES_CHARS)
    advice = f"The card says it: {told} Correct the case or the card if the person should accept something else."
    if left:
        advice += " Once this is accepted, file the decision again: its card then covers every device left."
    return asked, {**(payload or {}), OFFER_KEY: offer}, [advice]


__all__ = ["UNREAD_WARNING", "covers_text", "with_accept_covers"]
