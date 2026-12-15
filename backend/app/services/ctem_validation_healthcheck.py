# SPDX-License-Identifier: Apache-2.0
"""The validation card of a case reads its scenario's OpenAEV healthcheck (#5302, ``dev-docs/ctem-cases.md``).

A broad case's validation card recommends the default scope, the scenario's whole
target groups (#3030, ``ctem_validation_scopes``). When OpenAEV reports a scenario
healthcheck in ``ERROR`` (no security system collector, no agent or executor...),
a run on the whole fleet comes back with results nobody can score. The card then:

- leads its context with one plain sentence naming the failed checks and saying
  that results would come back unscored (:func:`healthcheck_line`);
- moves a recommendation that runs the whole scope onto the sample option, else
  onto an option that runs nothing (a completion, a manual validation), never the
  cleanup (:func:`apply_errors`).

A healthcheck in ``WARNING`` or ``OK`` leaves the card as written. A healthcheck that
cannot be read (no user, no OpenAEV access, an HTTP error, an empty answer, an
exception) is never taken for a healthy one (#5507): the card leads with
:data:`UNREAD_LEAD`, shows the precondition the filing agent recorded on the payload,
and moves a whole-scope recommendation the same way as an error. The read is
:func:`scenario_errors`, as the item's user, scoped to the OpenAEV tenant the agent's
tools use; it logs a warning naming why it could not read, and never fails the work
item write.

When the platform's own read fails, a healthcheck the filing agent read and recorded on
the item (``payload.healthcheck``, :func:`recorded_healthcheck`, #5552) leads the card
instead: an error as above, warnings listed without moving the recommendation, an OK
healthcheck nothing. Only when nothing is recorded does the unread line stay, with the
reason the platform could not read it. A recommendation the platform moved is said on
the card.

A company-managed item has no owning user (#5643): the work item service passes the person
the filing run acts for, else the decision's recipient, as the reader. When no reader at all
resolves (:data:`NO_READER`), the platform could not perform its own read: the unread line
stays with that reason, and the recommendation stays the agent's. The move is kept for an
error (read or recorded) and for a read OpenAEV refused or answered badly.
"""

from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The first words of the card line of a scenario whose healthcheck reports an error.
HEALTHCHECK_LEAD = "Scenario healthcheck error:"
#: The first words of the card line of a scenario whose healthcheck could not be read (#5507).
UNREAD_LEAD = "Scenario healthcheck not read:"
#: The card line of a scenario whose healthcheck could not be read (#5507).
UNREAD_LINE = f"{UNREAD_LEAD} check the security collector before launching."
#: The first words of the card line carrying the precondition the filing agent recorded (#5507).
PRECONDITION_LEAD = "Precondition recorded by the agent:"
#: The first words of the card line listing the warnings of a healthcheck the agent recorded (#5552).
WARNING_LEAD = "Scenario healthcheck warnings:"
#: The first words of the card line saying the platform moved the recommendation (#5552).
MOVED_LEAD = "Recommendation moved by the platform:"
#: The room of that precondition on the card.
_MAX_PRECONDITION_CHARS = 240
#: The room of the reason the platform could not read the healthcheck (#5552).
_MAX_REASON_CHARS = 160
#: The lines the platform writes from the healthcheck, removed before each re-write.
_LEADS = (HEALTHCHECK_LEAD, UNREAD_LEAD, PRECONDITION_LEAD, WARNING_LEAD, MOVED_LEAD)
#: The status of an OpenAEV healthcheck that makes results unscored.
ERROR_STATUS = "ERROR"
#: The statuses of an OpenAEV healthcheck that warn without making results unscored.
_WARNING_STATUSES = frozenset({"WARNING", "WARN"})
#: Why the healthcheck was not read when no identity resolves to read it with (#5643): the platform's
#: own gap, never evidence about the scenario, so it never moves the recommendation.
NO_READER = "no user to read it as"
#: How long a healthcheck the agent recorded on the item stands in for the platform's read (#5552).
RECORDED_FRESHNESS = timedelta(hours=24)
#: The move line a previous completion wrote: the option it moved from and to.
_MOVED = re.compile(rf"^{re.escape(MOVED_LEAD)} from (\S+) to (\S+)\b")
#: Why the last :func:`scenario_errors` of this task could not read the healthcheck (#5552).
_LAST_UNREAD_REASON: contextvars.ContextVar[str] = contextvars.ContextVar("ctem_healthcheck_unread", default="")
#: The plain names of the OpenAEV healthcheck types a person reads (``HealthCheck.Type``); any other type
#: is written in words from its value.
_TYPE_NAMES = {
    "security_system_collector": "security system collector",
    "agent_or_executor": "agent or executor",
    "smtp": "mail sending (SMTP)",
    "imap": "mail reading (IMAP)",
    "asset_groups": "asset groups",
    "scope_definition": "scope definition",
    "injector_contract": "injector contract",
    "credential_reference": "credential reference",
}
#: An option that runs on the whole scope: the default scope, the scenario's targets, every endpoint.
_WHOLE = re.compile(r"\b(?:default|whole|every|entire|fleet|full)\b|\bscenario'?s?\s+(?:own\s+)?targets?\b", re.I)
#: An option bounded to the case's own assets (#3030): never the whole fleet.
_CASE_ASSETS = re.compile(r"\bcase'?s?\s+(?:own\s+)?assets?\b", re.I)
#: An option that runs on a sample of the scope.
_SAMPLE = re.compile(r"\bsample[sd]?\b", re.I)


def failing_types(rows: object) -> list[str]:
    """The healthcheck types OpenAEV reports in ``ERROR``, once each, in order (pure)."""
    out: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or str(row.get("status") or "").upper() != ERROR_STATUS:
            continue
        kind = str(row.get("type") or "unknown").strip().lower() or "unknown"
        if kind not in out:
            out.append(kind)
    return out


def _type_words(kind: str) -> str:
    return _TYPE_NAMES.get(kind, kind.replace("_", " "))


def healthcheck_line(types: Iterable[str]) -> str:
    """The one sentence a card leads with when the scenario healthcheck fails (pure)."""
    names = ", ".join(_type_words(t) for t in types) or "unknown"
    return f"{HEALTHCHECK_LEAD} the {names} check failed in OpenAEV, so the results of a run would come back unscored."


def recorded_precondition(payload: object) -> str:
    """The precondition the filing agent recorded on the item's payload, in one line, or ``""`` (pure, #5507).

    Reads ``precondition`` (a text or a list of texts), else ``preconditions``.
    """
    if not isinstance(payload, Mapping):
        return ""
    value = payload.get("precondition") or payload.get("preconditions")
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(v).strip() for v in value if str(v or "").strip())
    text = " ".join(str(value or "").split())
    if len(text) > _MAX_PRECONDITION_CHARS:
        text = text[: _MAX_PRECONDITION_CHARS - 3].rstrip() + "..."
    return text


def unread_lines(payload: object = None, reason: str = "") -> str:
    """The lines a card leads with when the scenario healthcheck could not be read (pure, #5507).

    *reason* is why the platform could not read it (#5552), said after the line so a decider and
    an operator can act.
    """
    why = " ".join(str(reason or "").split())
    if len(why) > _MAX_REASON_CHARS:
        why = why[: _MAX_REASON_CHARS - 3].rstrip() + "..."
    line = f"{UNREAD_LINE} The platform could not read it: {why}." if why else UNREAD_LINE
    precondition = recorded_precondition(payload)
    return f"{line}\n{PRECONDITION_LEAD} {precondition}" if precondition else line


def warning_types(rows: object) -> list[str]:
    """The healthcheck types OpenAEV reports in ``WARNING``, once each, in order (pure, #5552)."""
    out: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or str(row.get("status") or "").upper() not in _WARNING_STATUSES:
            continue
        kind = str(row.get("type") or "unknown").strip().lower() or "unknown"
        if kind not in out:
            out.append(kind)
    return out


def warning_line(types: Iterable[str]) -> str:
    """The line a card carries for the warnings of a healthcheck the agent recorded (pure, #5552)."""
    names = ", ".join(_type_words(t) for t in types) or "unknown"
    return f"{WARNING_LEAD} the {names} check reports a warning in OpenAEV (read by the agent); results stay scored."


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def recorded_healthcheck(payload: object, *, now: datetime | None = None) -> tuple[list[str], list[str]] | None:
    """The ``(error types, warning types)`` of the healthcheck the filing agent recorded on *payload* (pure, #5552).

    ``payload.healthcheck`` is the rows ``manage_openaev_scenario`` (action ``healthcheck``) answered,
    either as the list itself or as ``{"read_at": ISO 8601, "rows": [...]}`` (``checks`` is read too).
    A record older than :data:`RECORDED_FRESHNESS` is stale and ignored; one without ``read_at`` is
    taken as read in the run that wrote the item. ``None`` when nothing usable is recorded.
    """
    if not isinstance(payload, Mapping):
        return None
    value = payload.get("healthcheck")
    rows: object = value
    if isinstance(value, Mapping):
        read_at = _parse_time(value.get("read_at"))
        if read_at is not None and (now or datetime.now(UTC)) - read_at > RECORDED_FRESHNESS:
            return None
        rows = value.get("rows") if value.get("rows") is not None else value.get("checks")
    if not isinstance(rows, list):
        return None
    return failing_types(rows), warning_types(rows)


def last_unread_reason() -> str:
    """Why the last :func:`scenario_errors` of this task could not read the healthcheck, or ``""`` (#5552)."""
    return _LAST_UNREAD_REASON.get()


def _text(option: Mapping[str, Any]) -> str:
    return f"{option.get('label') or ''} {option.get('effect') or ''}"


def runs_whole_scope(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs the scenario on its whole scope, never on a sample (pure)."""
    from app.services.ctem_validation_scenario import _runs

    text = _text(option)
    return _runs(option) and not _SAMPLE.search(text) and not _CASE_ASSETS.search(text) and bool(_WHOLE.search(text))


def runs_sample(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs the scenario on a sample (pure)."""
    from app.services.ctem_validation_scenario import _runs

    return _runs(option) and bool(_SAMPLE.search(_text(option)))


def _runs_nothing(option: Mapping[str, Any]) -> bool:
    from app.services.ctem_validation_scenario import _intent, _runs

    return not _runs(option) and _intent(option) in {"complete", "manual"}


def apply_errors(
    ask: Mapping[str, Any],
    types: list[str] | None,
    *,
    payload: object = None,
    reason: str = "",
    warnings: list[str] | None = None,
    move: bool = True,
) -> dict[str, Any]:
    """*ask* with the healthcheck line first and its recommendation off the whole scope (pure, idempotent).

    The healthcheck line is re-written on every call: an existing one is removed first, so a re-completed
    card is unchanged and a healthcheck that recovered leaves no stale line (#5302 review). No failing type:
    *ask* as given, without that line. *types* ``None`` is a healthcheck that could not be read (#5507):
    the card leads with :data:`UNREAD_LINE` and the precondition recorded on *payload*, and the
    recommendation moves as for an error, since nothing says the run would be scored. A recommendation that does not run the whole scope stays (the agent
    already chose a sample, a custom set or no run). One that does moves onto the first sample option, else
    onto the first option that runs nothing and is no cleanup (a completion, a manual validation); with
    neither, the recommendation stays and the line says what the run gives.

    *reason* says why an unread healthcheck could not be read (#5552). *warnings* (no failing type) are
    the warnings of a healthcheck the agent recorded: listed first, the recommendation unchanged. A
    recommendation the platform moved is said in a :data:`MOVED_LEAD` line, kept while it holds.

    *move* False (#5643: an unread healthcheck whose cause is the platform's, :data:`NO_READER`) writes
    the lines and leaves the recommendation as written.
    """
    from app.services.ctem_validation_scenario import (_MAX_CONTEXT_CHARS,
                                                       _keeps_sentence)
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(ask)
    whole = full_context(out)
    rest = _without_healthcheck_line(whole)
    if types is not None and not types:
        if warnings:
            return lead_full_context(out, warning_line(warnings), rest, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)
        if rest == whole:
            return out
        head, _, tail = rest.partition("\n")
        return lead_full_context(out, head, tail, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)
    moved = _previous_move(whole, str(out.get("recommendation") or ""))
    options = [o for o in (out.get("options") or []) if isinstance(o, Mapping)]
    recommended = str(out.get("recommendation") or "")
    chosen = next((o for o in options if str(o.get("key")) == recommended), None)
    if move and chosen is not None and runs_whole_scope(chosen):
        better = next((o for o in options if runs_sample(o)), None) or next(
            (o for o in options if _runs_nothing(o)), None
        )
        if better is not None:
            out["recommendation"] = str(better.get("key"))
            moved = (recommended, str(better.get("key")))
    head = unread_lines(payload, reason) if types is None else healthcheck_line(types)
    if moved is not None:
        head = f"{head}\n{MOVED_LEAD} from {moved[0]} to {moved[1]}, because nothing says a run on the whole scope would be scored."
    return lead_full_context(out, head, rest, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)


def _previous_move(context: str, recommendation: str) -> tuple[str, str] | None:
    """The move a previous completion wrote, while the card still recommends its target (pure)."""
    for line in str(context or "").splitlines():
        found = _MOVED.match(line.strip())
        if found and found.group(2).rstrip(",.") == recommendation:
            return found.group(1), recommendation
    return None


def _without_healthcheck_line(context: str) -> str:
    """*context* without the lines a previous :func:`apply_errors` wrote (pure)."""
    lines = str(context or "").splitlines()
    return "\n".join(line for line in lines if not line.strip().startswith(_LEADS)).strip()


def _unread(scenario_id: object, why: str) -> None:
    _LAST_UNREAD_REASON.set(why)
    logger.warning("CTEM validation: healthcheck of scenario %s not read: %s", scenario_id, why)


async def scenario_errors(db: AsyncSession, user_id: object, scenario_id: object) -> list[str] | None:
    """The healthcheck types in ``ERROR`` of OpenAEV scenario *scenario_id*, read as *user_id*.

    A tri-state (#5507): the failing types, ``[]`` for a healthy scenario, ``None`` when the healthcheck
    could not be read (no user, no OpenAEV access, an HTTP error, an empty answer, an exception), with a
    warning naming why. Never raises.
    """
    _LAST_UNREAD_REASON.set("")
    if not user_id or not scenario_id:
        _unread(scenario_id, NO_READER if not user_id else "no scenario id")
        return None
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds

    try:
        # release False: the work item write's transaction stays open under this read.
        cred = await _user_creds(db, str(user_id), "openaev", release=False)
        if cred is None:
            _unread(scenario_id, "no OpenAEV credentials for the item's user")
            return None
        base_url, headers = cred
        await _scope_like_the_tools(db, str(user_id), base_url, headers)
        resp, err = await _api(
            base_url, headers, "get", f"/api/scenarios/{scenario_id}/healthchecks", "scenario healthchecks"
        )
        if err or resp is None:
            _unread(scenario_id, f"HTTP error: {err or 'no response'}")
            return None
        if not resp.content:
            _unread(scenario_id, "empty answer")
            return None
        return failing_types(resp.json())
    except Exception as exc:  # the card is written whatever OpenAEV answers
        _LAST_UNREAD_REASON.set(f"exception {type(exc).__name__}")
        logger.warning("CTEM validation: healthcheck of scenario %s not read: exception", scenario_id, exc_info=True)
        return None


async def _scope_like_the_tools(db: AsyncSession, user_id: str, base_url: str, headers: Any) -> None:
    """Scope *headers* to the OpenAEV tenant the agent's tools use (#5552).

    The agent's ``manage_openaev_scenario`` routes ``/api/scenarios/...`` to the tenant twin of the
    integration's Tenant field, else of the tenant chosen from the caller's memberships
    (``PlatformCapabilities``). The collector headers carried no resolver, so the platform read the
    legacy unscoped path: on a multi-tenant OpenAEV the scenario of another tenant than the default
    one answered an error there while the agent's read succeeded. Never raises: unscoped stays the
    fallback.
    """
    if getattr(headers, "tenant_scope", None) is not None:
        return
    try:
        from app.integrations.providers.openaev._common import \
            PlatformCapabilities

        tenant = await _configured_tenant(db, user_id)
        headers.tenant_scope = PlatformCapabilities(base_url, headers, configured_tenant_id=tenant)
    except Exception:  # unscoped is the read of #5302
        logger.info("CTEM validation: healthcheck read left unscoped", exc_info=True)


async def _configured_tenant(db: AsyncSession, user_id: str) -> str:
    """The Tenant field of the OpenAEV integration :func:`_user_creds` picks for *user_id*, or ``""``."""
    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration
    from app.services.integration_tools import _get_extra_config_value
    from sqlalchemy import case, select

    found = await db.execute(
        select(Integration.id)
        .where(
            Integration.provider == "openaev",
            # access_restricted: honoured - a restricted row serves its grantees only.
            Integration.is_company_managed.is_(True),
            await integration_visible_filter(db, user_id),
        )
        .order_by(case((Integration.auth_type == "platform_managed", 0), else_=1), Integration.created_at)
        .limit(1)
    )
    integration_id = found.scalars().first()
    if integration_id is None:
        return ""
    return str(await _get_extra_config_value(db, str(integration_id), "tenant_id") or "").strip()
