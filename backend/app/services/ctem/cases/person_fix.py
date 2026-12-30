# SPDX-License-Identifier: Apache-2.0

"""The fixed version a person records on a case no source names the fix of (#7345).

It is written where a source's fix is written (``fixed_version``, and ``fixed_versions`` on a patch case), so every
reading compares the devices with it. The ``fixed_version`` event keeps who recorded it and where they read it: a
version a source names later takes the case's fix as it always did, and the person's stays shown beside it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import OPEN_STATES, CtemCaseEvent
from app.services.ctem.assets import fixed_version, version_verdict
from app.services.ctem.assets.product_fixes import product_fixes
from app.services.ctem.cases import case_topics, decision_recheck, mapped_cves
from app.services.ctem.cases import cases as rules
from app.services.ctem.risks import case_events
from app.services.ctem.scoping import pending_events

#: The history kind: from the fix held before, to the version recorded, reason where the person read it, evidence
#: the product.
KIND = "fixed_version"

#: The remediation kinds whose devices are compared with a version.
FIXABLE_KINDS: tuple[str, ...] = ("patch", "upgrade", "manual")

#: Why a person cannot record a fixed version now (:func:`refusal`), as the case page words it.
NOT_BY_VERSION = "not_by_version"
CLOSED = "closed"
NAMED_BY_SOURCE = "named_by_source"

#: Why the version given is refused: it is no version, or the case holds as many fixes as it can.
INVALID_VERSION = "invalid_version"
LIMIT = "limit"

_REFUSALS: dict[str, str] = {
    NOT_BY_VERSION: "no version closes this case: it has no fixed version to record",
    CLOSED: "the case is closed: reopen it before recording a fixed version",
    NAMED_BY_SOURCE: "a source already names the fixed version of this case",
}


class FixRefused(rules.CaseRuleError):
    """A fixed version the case does not take: ``code`` for the page to word it, ``fix`` the version a source names."""

    def __init__(self, code: str, message: str, *, fix: str | None = None) -> None:
        super().__init__(message)
        self.code, self.fix = code, fix


def refused_detail(exc: rules.CaseRuleError) -> str | dict[str, Any]:
    """The ``detail`` of the 422 a refused case update answers: ``{code, message, fix}`` for a fixed version (pure)."""
    if isinstance(exc, FixRefused):
        return {"code": exc.code, "message": str(exc), "fix": exc.fix}
    return str(exc)


def person_fix(events: Iterable[Any]) -> dict[str, Any] | None:
    """The newest fixed version a person recorded, ``{version, product, source, by, at}`` (pure)."""
    rows = [e for e in events if e.kind == KIND and e.at is not None and e.to_value]
    if not rows:
        return None
    row = max(rows, key=lambda e: e.at)
    return {
        "version": row.to_value,
        "product": row.evidence,
        "source": row.reason,
        "by": row.actor,
        "at": row.at.isoformat(),
    }


def refusal(case: Any, mine: Mapping[str, Any] | None) -> str | None:
    """Why no fixed version can be recorded on *case*, ``None`` when one can (pure).

    A patch case keeps one fix per product and release line, so a missing one can always be recorded.
    """
    if getattr(case, "remediation_kind", None) not in FIXABLE_KINDS:
        return NOT_BY_VERSION
    if case.state not in OPEN_STATES:
        return CLOSED
    if case.remediation_kind == "patch":
        return None
    held = str(case.fixed_version or "").strip()
    if case.fixed_versions or (held and held != (mine or {}).get("version")):
        return NAMED_BY_SOURCE
    return None


def _fixes_of(fixes: Any, product: str | None) -> list[str]:
    return [f for p, own in product_fixes(fixes).items() if mapped_cves.one_product(p, product) for f in own]


def view(case: Any, events: Iterable[Any], issues: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """``{refusal, person, named_by_sources}`` of a case read (pure).

    ``named_by_sources``: the versions the case or the *issues* this viewer sees name for the same product, other than
    the person's. An issue names no product, so on a case of several products the case's own map alone answers.
    """
    mine = person_fix(events)
    named: list[str] = []
    if mine is not None:
        products = product_fixes(case.fixed_versions)
        named = _fixes_of(case.fixed_versions, mine["product"])
        if len(products) <= 1:
            named += [str(case.fixed_version or ""), *(str(i.get("fixed_version") or "") for i in issues)]
        named = [
            v
            for v in dict.fromkeys(v.strip() for v in named)
            if v and v != mine["version"] and not fixed_version.same_version(v, mine["version"])
        ]
    return {"refusal": refusal(case, mine), "person": mine, "named_by_sources": named}


def _without(fixes: Mapping[str, Any], mine: Mapping[str, Any] | None) -> dict[str, Any]:
    """*fixes* without the version the person recorded before, so a correction replaces it (pure)."""
    if mine is None:
        return dict(fixes)
    out: dict[str, Any] = {}
    for product, value in fixes.items():
        own = fixed_version.fixes_of_product(value)
        if mapped_cves.one_product(product, mine["product"]):
            own = [f for f in own if f != mine["version"]]
        if own:
            out[product] = own[0] if len(own) == 1 else own
    return out


async def record(
    db: AsyncSession,
    case: Any,
    *,
    version: str,
    product: str | None,
    source: str | None,
    actor: str,
    now: datetime,
    events: pending_events.PendingEvents | None = None,
) -> None:
    """Record the fixed *version* a person read in *source*; :class:`cases.CaseRuleError` before any write when refused.

    A person fills in what no source names: a version a source gave is never replaced. Recording again corrects the
    person's own. The open decisions filed for the version held before are flagged, as on any retarget.
    """
    version, read_in = version.strip(), (source or "").strip()
    rows = await db.execute(select(CtemCaseEvent).where(CtemCaseEvent.case_id == case.id, CtemCaseEvent.kind == KIND))
    mine = person_fix(rows.scalars())
    if (why := refusal(case, mine)) is not None:
        raise FixRefused(why, _REFUSALS[why], fix=case.fixed_version if why == NAMED_BY_SOURCE else None)
    if fixed_version.parse_version(version) is None:
        raise FixRefused(INVALID_VERSION, f"{version!r} is not a version the devices can be compared with")
    if not read_in:
        raise rules.CaseRuleError("say where the fixed version comes from")
    label = " ".join((product or case.product_label or "").split())[:80]
    if not label:
        raise rules.CaseRuleError("name the product this version fixes")
    before = case.fixed_version
    if case.remediation_kind == "patch":
        fixes = _without(case.fixed_versions or {}, mine)
        single = None if mine and before == mine["version"] else before
        own = _fixes_of(fixes, label)
        if not fixes and single and mapped_cves.one_product(label, case.product_label):
            own = [single]  # with no map, the case's one fix is its own product's
        if named := version_verdict.fix_for_line(version, own):
            said = f"a source already names the fix of this release line of {label}: {named}"
            raise FixRefused(NAMED_BY_SOURCE, said, fix=named)
        draft = SimpleNamespace(
            remediation_kind="patch", fixed_versions=fixes, fixed_version=single, product_label=case.product_label
        )
        mapping = {"product": label, "fixed_version": version}
        draft.fixed_versions, draft.fixed_version = mapped_cves.with_fixes(draft, [mapping])
        if refused := mapped_cves.refused_fixes(draft, [mapping]):
            raise FixRefused(LIMIT, refused[0]["reason"])
        case.fixed_versions, case.fixed_version = draft.fixed_versions, draft.fixed_version
    else:
        case.fixed_version = version
    case.product_label = case.product_label or label
    db.add(
        case_events.case_event(
            case.id,
            actor,
            KIND,
            now,
            from_value=mine["version"] if mine else (before or None),
            to_value=version,
            reason=read_in,
            evidence=label,
        )
    )
    if case.fixed_version and case.fixed_version != before:
        flagged = await decision_recheck.flag_open_decisions(db, case, old=before, new=case.fixed_version, now=now)
        case_topics.queue_retargeted(events, case, old=before, new=case.fixed_version, flagged=flagged)
