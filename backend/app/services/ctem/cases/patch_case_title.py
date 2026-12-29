# SPDX-License-Identifier: Apache-2.0

"""The title of a CVE patch case follows its CVEs and its devices (#5640).

A patch case opened on one device reads ``Patch <CVE> on <host>``. When a merge
(``case_merge.merge_cases``) or a joining signal widens it to many devices,
or brings a second CVE, that title named one machine and one flaw while the case
held tens: decision gates were filed and declined over the name. Here the title
is recomputed from what the case holds:

- its CVEs: one, two or three listed (``Patch CVE-A and CVE-B``), past that a
  count with the product (``Patch 5 CVEs of Google Chrome``);
- its devices: one keeps its name, more read ``on <N> devices``.

Only a rule-made patch title is rewritten (``Patch CVE-...`` or ``Patch <N> CVEs``):
of a title a person or an agent set (``update_ctem_case`` ``title``), the final device
count alone follows (``ctem_case_title_count``, #6683). A changed title is one ``title``
event, carried onto the case's open decisions (``decision_titles``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from app.services.ctem.assets.case_devices import CaseDevices

logger = logging.getLogger(__name__)

#: Width of ``CtemCase.title``.
TITLE_MAX = 300
#: The most CVEs a title lists by id; past it the title counts them.
LISTED_CVES = 3
#: The event kind of a title set through ``update_ctem_case`` (``ctem_case_audit.CHANGE_KINDS``).
TITLE_EVENT = "title"
#: The longest title an agent or a person may set.
SET_TITLE_MAX = 200

_CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.IGNORECASE)
#: A title this module (or the case opening) wrote: ``Patch CVE-...`` or ``Patch <N> CVEs``.
_RULE_TITLE = re.compile(r"^Patch (?:CVE-\d{4}-\d{4,}\b|\d+ CVEs\b)", re.IGNORECASE)
#: A rule title that counts its devices (#5924): recomputed even when the case holds one host.
_COUNTED = re.compile(r" on \d+ devices?$", re.IGNORECASE)
#: Why the platform wrote a patch title again.
RETITLED = "the CVEs and the devices the case holds"


def is_rule_title(title: object) -> bool:
    """Whether *title* is a patch title a rule wrote, the only kind recomputed (pure)."""
    return isinstance(title, str) and bool(_RULE_TITLE.match(title.strip()))


def _cve_list(cves: list[str]) -> str:
    if len(cves) == 1:
        return cves[0]
    return f"{', '.join(cves[:-1])} and {cves[-1]}"


def patch_case_title(cves: Iterable[str], devices: Iterable[str], product: str | None = None) -> str | None:
    """The title of a patch case holding *cves* on *devices*; ``None`` without a CVE (pure).

    ``Patch CVE-A on host-a``, ``Patch CVE-A and CVE-B on 6 devices``, ``Patch 5 CVEs of
    <product> on 12 devices``; no device read: no ``on`` part.
    """
    ids = list(dict.fromkeys(c.upper() for c in cves if isinstance(c, str) and _CVE.fullmatch(c.strip())))
    if not ids:
        return None
    names = list(dict.fromkeys(" ".join(str(d).split()) for d in devices if d and str(d).strip()))
    if len(ids) <= LISTED_CVES:
        head = f"Patch {_cve_list(sorted(ids))}"
    else:
        label = " ".join(str(product or "").split())
        head = f"Patch {len(ids)} CVEs of {label}" if label else f"Patch {len(ids)} CVEs"
    if len(names) == 1:
        return f"{head} on {names[0]}"[:TITLE_MAX]
    if len(names) > 1:
        return f"{head} on {len(names)} devices"[:TITLE_MAX]
    return head[:TITLE_MAX]


def recomputed_title(case: Any, cves: Iterable[str], devices: Iterable[str]) -> str | None:
    """The new title of *case*, ``None`` when it keeps its own (pure).

    Kept: a case that is not a patch case, a title no rule wrote, no CVE known, a title
    already right, and a one-CVE one-device case (its opening title names them already),
    unless that title counts devices (``on 2 devices`` written over two names of one host, #5924).
    *devices* are one name per device (:meth:`ctem_case_devices.CaseDevices.names`).
    """
    if getattr(case, "remediation_kind", None) != "patch" or not is_rule_title(case.title):
        return None
    ids = list(dict.fromkeys(c.upper() for c in cves if isinstance(c, str)))
    names = list(dict.fromkeys(str(d) for d in devices if d))
    if len(ids) <= 1 and len(names) <= 1 and not _COUNTED.search(str(case.title).strip()):
        return None
    title = patch_case_title(ids, names, getattr(case, "product_label", None))
    return title if title and title != case.title else None


def _case_key_cves(case: Any) -> list[str]:
    from app.services.ctem.risks.case_keys import cve_of_key

    return [c for k in case.keys or [] if (c := cve_of_key(k))]


class DevicesUnreadError(Exception):
    """The devices of a case could not all be read, so a title that counts them is kept."""


async def _case_reads(db: AsyncSession, case: Any, devices: CaseDevices | None = None) -> tuple[list[str], list[str]]:
    """The CVEs the signals and the keys of *case* name, and one name per device of the case.

    The devices are those the case page lists (``asset_count``, #6683): names of one canonical inventory asset
    (``host-a``, ``host-a.corp.example``) are one device (#5924). While they cannot all be read, a title that
    counts devices is kept (:class:`DevicesUnreadError`); one that names a single device is written over the names
    as given, and the next sweep corrects its count.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem.assets.case_devices import case_devices
    from app.services.ctem.scoping.scope_gate import case_cve_ids

    devices = devices if devices is not None else await case_devices(db, case)
    if not devices.countable and _COUNTED.search(str(case.title).strip()):
        raise DevicesUnreadError
    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
    cves = list(_case_key_cves(case))
    for signal in signals:
        cves.extend(case_cve_ids(signal.subject_ref, signal.subject_label, signal.evidence))
    return list(dict.fromkeys(c.upper() for c in cves)), devices.names()


async def retitle_patch_case(
    db: AsyncSession, case: Any, *, now: datetime | None = None, devices: CaseDevices | None = None
) -> bool:
    """Recompute the title of a CVE patch case after a merge or a join; whether it changed.

    One ``title`` event by ``system``. Never raises: a title left as it was is logged, the merge or the join
    stands.
    """
    if getattr(case, "remediation_kind", None) != "patch" or not is_rule_title(getattr(case, "title", None)):
        return False
    try:
        await db.flush()
        async with db.begin_nested():
            cves, names = await (_case_reads(db, case) if devices is None else _case_reads(db, case, devices))
    except DevicesUnreadError:
        logger.info("CTEM case %s: its devices could not all be read, its title is kept", case.id)
        return False
    except Exception:
        logger.warning("CTEM case %s: its title could not be recomputed", case.id, exc_info=True)
        return False
    title = recomputed_title(case, cves, names)
    if title is None:
        return False
    from app.services.ctem.core.system_actor import SYSTEM_ACTOR

    return await set_case_title(db, case, title, actor=SYSTEM_ACTOR, reason=RETITLED, now=now or datetime.now(UTC))


def set_title_error(title: str) -> str | None:
    """Why a title an agent or a person sets is refused, ``None`` when it is accepted (pure)."""
    text = " ".join(title.split())
    if not text:
        return "title is empty"
    if len(text) > SET_TITLE_MAX:
        return f"title is longer than {SET_TITLE_MAX} characters"
    return None


#: #6694: a version a title says: dotted numbers, never a part of a longer word (``macOS 26`` names a line).
_TITLE_VERSION = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+)+)(?![\w.]*\w)", re.IGNORECASE)
#: Words before a product that make the version the one devices run, or a bound, not the one to install.
_NOT_THE_TARGET = re.compile(
    r"\b(?:on|from|running|runs|run|below|before|under|older than|earlier than|prior to)\s+$", re.IGNORECASE
)
#: Words after a version that say the same (``macOS 26.5.2 to the latest``, ``26.7.1 and earlier``).
_NOT_THE_TARGET_AFTER = re.compile(
    r"^\s*(?:to\b|->|(?:and|or)\s+(?:earlier|older|below|lower|before|prior)\b)", re.IGNORECASE
)


def _version_after(title: str, product: str, fixes: Iterable[str]) -> str | None:
    """The version *title* names right after *product* as the one to install, ``None`` in doubt (pure).

    A system's release name may come before its version (``macOS Tahoe 26.7.1``): one or two capitalised words, read as
    one only when the version is on the release line of one of the *fixes*. ``macOS Server 5.12`` is another product.
    """
    from app.services.ctem.assets.version_verdict import system_line
    from app.services.inventory import systems

    family = systems.bare(product)
    names = systems.names_of(family) if family else ()
    words = "|".join(re.escape(n) for n in sorted({product, *names}, key=len, reverse=True))
    release = r"(?P<release>(?-i:(?:[A-Z][a-z]+\s+){0,2}))" if family else "(?P<release>)"
    found = re.search(rf"(?<!\w)(?:{words})\s+{release}", title, re.IGNORECASE)
    if found is None or _NOT_THE_TARGET.search(title[: found.start()]):
        return None
    version = _TITLE_VERSION.match(title, found.end())
    if version is None or _NOT_THE_TARGET_AFTER.match(title[version.end() :]):
        return None
    if found["release"] and system_line(version[1]) not in {system_line(fix) for fix in fixes}:
        return None
    return version[1]


def title_version_gap(case: Any) -> dict[str, Any] | None:
    """``{product, named, fixes}`` when the title names another version than the fix of its product (pure, #6694).

    The title is never refused nor rewritten: the case read, the answer of ``update_ctem_case`` and the page say it.
    *product* is a name a person reads (``macOS`` for a case stored under ``mac_os``). *fixes* holds one version per
    release line, empty when the case holds no fix for the product. In doubt, ``None``: a title with several
    versions, a version that begins a known fix (``26.7`` for ``26.7.3``), one the devices run.
    """
    from app.services.ctem.assets import fixed_version as fixed_versions
    from app.services.ctem.assets import product_fixes
    from app.services.inventory import systems

    title = " ".join(str(getattr(case, "title", None) or "").split())
    if getattr(case, "remediation_kind", None) != "patch" or len(_TITLE_VERSION.findall(title)) != 1:
        return None
    stored = product_fixes.product_fixes(getattr(case, "fixed_versions", None))
    label = " ".join(str(getattr(case, "product_label", None) or "").split())
    one_fix = str(getattr(case, "fixed_version", None) or "").strip()
    for product in sorted({*stored, label} - {""}, key=lambda p: (-len(p), p != label, p)):
        named = _version_after(title, product, [f for own in stored.values() for f in own])
        if named is None:
            continue
        family = systems.bare(product)
        same = [p for p in stored if p.casefold() == product.casefold() or (family and systems.bare(p) == family)]
        fixes = list(dict.fromkeys(f for p in same for f in stored[p]))
        if one_fix and one_fix not in fixes and (product == label or len(stored) <= 1):
            fixes.append(one_fix)
        if any(f == named or f.startswith(f"{named}.") or named.startswith(f"{f}.") for f in fixes):
            return None
        if any(fixed_versions.compare_versions(named, f) == 0 for f in fixes):
            return None
        return {"product": systems.bare(product) or product, "named": named, "fixes": fixes}
    return None


def title_version_note(case: Any) -> str | None:
    """What :func:`title_version_gap` tells the agent, with the field that records a missing fix (pure, #6694)."""
    gap = title_version_gap(case)
    if gap is None:
        return None
    if gap["fixes"]:
        fixes = " or ".join(gap["fixes"])
        return f"The title names {gap['named']}; the {gap['product']} fix recorded on this case is {fixes}."
    return (
        f"The title names {gap['named']}; no fix of {gap['product']} is recorded on this case. "
        "Record it with cves=[{cve, basis, product, fixed_version}]."
    )


async def set_case_title(db: AsyncSession, case: Any, title: str, *, actor: str, reason: str | None, now: Any) -> bool:
    """Set *title* on *case*: one ``title`` event (old to new, the reason), open decisions follow.

    Whether it changed; the caller checked :func:`set_title_error` and commits.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem.cases.decision_titles import refresh_open_decisions

    text = " ".join(title.split())
    old = case.title or ""
    if text == old:
        return False
    db.add(
        CtemCaseEvent(
            case_id=case.id,
            actor=actor,
            kind=TITLE_EVENT,
            from_value=old[:TITLE_MAX],
            to_value=text[:TITLE_MAX],
            reason=(reason or "").strip()[:2000] or None,
            at=now,
        )
    )
    case.title = text
    await refresh_open_decisions(db, case.id, old, text, now=now)
    return True
