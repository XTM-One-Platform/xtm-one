# SPDX-License-Identifier: Apache-2.0

"""The title of a CVE patch case follows its CVEs and its devices (#5640).

A patch case opened on one device reads ``Patch <CVE> on <host>``. When a merge
(``ctem_cases_store.merge_cases``) or a joining signal widens it to many devices,
or brings a second CVE, that title named one machine and one flaw while the case
held tens: decision gates were filed and declined over the name. Here the title
is recomputed from what the case holds:

- its CVEs: one, two or three listed (``Patch CVE-A and CVE-B``), past that a
  count with the product (``Patch 5 CVEs of Google Chrome``);
- its devices: one keeps its name, more read ``on <N> devices``.

Only a rule-made patch title is rewritten (``Patch CVE-...`` or ``Patch <N> CVEs``):
a title a person or an agent set (``update_ctem_case`` ``title``) is kept. A changed
title is carried onto the case's open decisions (``ctem_decision_retitle``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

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
_COUNTED = re.compile(r" on \d+ devices$", re.IGNORECASE)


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
    *devices* are one name per distinct host (:func:`ctem_case_owner.case_hosts`).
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
    from app.services.ctem_case_loop import cve_of_key

    return [c for k in case.keys or [] if (c := cve_of_key(k))]


async def _case_reads(db: AsyncSession, case: Any) -> tuple[list[str], list[str]]:
    """The CVEs and one name per distinct host the signals of *case* name, with its key CVEs.

    #5924: names of one canonical inventory asset (``host-a``, ``host-a.corp.example``) are one device.
    """
    from app.models.ctem_signal import CtemSignal
    from app.services.ctem_case_owner import case_hosts, case_signal_asset_names
    from app.services.ctem_scope_gate import case_cve_ids

    signals = (await db.execute(select(CtemSignal).where(CtemSignal.case_id == case.id))).scalars().all()
    cves = list(_case_key_cves(case))
    devices: list[str] = []
    for signal in signals:
        cves.extend(case_cve_ids(signal.subject_ref, signal.subject_label, signal.evidence))
        devices.extend(case_signal_asset_names(signal))
    hosts = await case_hosts(db, getattr(case, "organization_id", None), list(dict.fromkeys(devices)))
    return list(dict.fromkeys(c.upper() for c in cves)), hosts


async def retitle_patch_case(db: AsyncSession, case: Any) -> bool:
    """Recompute the title of a CVE patch case after a merge or a join; whether it changed.

    Never raises: a title left as it was is logged, the merge or the join stands.
    """
    if getattr(case, "remediation_kind", None) != "patch" or not is_rule_title(getattr(case, "title", None)):
        return False
    try:
        await db.flush()
        async with db.begin_nested():
            cves, devices = await _case_reads(db, case)
    except Exception:
        logger.warning("CTEM case %s: its title could not be recomputed", case.id, exc_info=True)
        return False
    title = recomputed_title(case, cves, devices)
    if title is None:
        return False
    old = case.title or ""
    case.title = title
    from app.services.ctem_decision_retitle import refresh_open_decisions

    await refresh_open_decisions(db, case.id, old, title)
    return True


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


def _version_after(title: str, product: str) -> str | None:
    """The version *title* names right after *product* as the one to install, ``None`` in doubt (pure)."""
    from app.services import ctem_fixed_version as fixed_versions

    names = fixed_versions.MACOS_NAMES if fixed_versions.names_macos_alone(product) else ()
    release = "|".join(re.escape(r) for r in fixed_versions.MACOS_RELEASES) if names else ""
    words = "|".join(re.escape(n) for n in sorted({product, *names}, key=len, reverse=True))
    found = re.search(rf"(?<!\w)(?:{words})\s+{f'(?:(?:{release})\\s+)?' if release else ''}", title, re.IGNORECASE)
    if found is None or _NOT_THE_TARGET.search(title[: found.start()]):
        return None
    version = _TITLE_VERSION.match(title, found.end())
    return version[1] if version and not _NOT_THE_TARGET_AFTER.match(title[version.end() :]) else None


def title_version_gap(case: Any) -> dict[str, Any] | None:
    """``{product, named, fixes}`` when the title names another version than the fix of its product (pure, #6694).

    The title is never refused nor rewritten: the case read, the answer of ``update_ctem_case`` and the page say it.
    *fixes* holds one version per release line, empty when the case holds no fix for the product. In doubt, ``None``:
    a title with several versions, a version that begins a known fix (``26.7`` for ``26.7.3``), one the devices run.
    """
    from app.services import ctem_fixed_version as fixed_versions

    title = " ".join(str(getattr(case, "title", None) or "").split())
    if getattr(case, "remediation_kind", None) != "patch" or len(_TITLE_VERSION.findall(title)) != 1:
        return None
    stored = fixed_versions.product_fixes(getattr(case, "fixed_versions", None))
    label = " ".join(str(getattr(case, "product_label", None) or "").split())
    one_fix = str(getattr(case, "fixed_version", None) or "").strip()
    macos = fixed_versions.names_macos_alone
    for product in sorted({*stored, label} - {""}, key=len, reverse=True):
        named = _version_after(title, product)
        if named is None:
            continue
        fixes = [f for p, own in stored.items() if p == product or (macos(p) and macos(product)) for f in own]
        if one_fix and one_fix not in fixes and (product == label or len(stored) <= 1):
            fixes.append(one_fix)
        if any(f == named or f.startswith(f"{named}.") or named.startswith(f"{f}.") for f in fixes):
            return None
        if any(fixed_versions.compare_versions(named, f) == 0 for f in fixes):
            return None
        return {"product": product, "named": named, "fixes": fixes}
    return None


def title_version_note(case: Any) -> str | None:
    """What :func:`title_version_gap` tells the agent, with the field that records a missing fix (pure, #6694)."""
    gap = title_version_gap(case)
    if gap is None:
        return None
    if gap["fixes"]:
        return f"The title names {gap['named']}; the fix recorded on this case is {' or '.join(gap['fixes'])}."
    return (
        f"The title names {gap['named']}; no fix of {gap['product']} is recorded on this case. "
        "Record it with cves=[{cve, basis, product, fixed_version}]."
    )


async def set_case_title(db: AsyncSession, case: Any, title: str, *, actor: str, reason: str | None, now: Any) -> bool:
    """Set *title* on *case*: one ``title`` event (old to new, the reason), open decisions follow.

    Whether it changed; the caller checked :func:`set_title_error` and commits.
    """
    from app.models.ctem_case import CtemCaseEvent
    from app.services.ctem_decision_retitle import refresh_open_decisions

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
