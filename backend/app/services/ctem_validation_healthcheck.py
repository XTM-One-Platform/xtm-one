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
:func:`scenario_errors`, as the item's user; it logs a warning naming why it could not
read, and never fails the work item write.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping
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
#: The room of that precondition on the card.
_MAX_PRECONDITION_CHARS = 240
#: The lines the platform writes from the healthcheck, removed before each re-write.
_LEADS = (HEALTHCHECK_LEAD, UNREAD_LEAD, PRECONDITION_LEAD)
#: The status of an OpenAEV healthcheck that makes results unscored.
ERROR_STATUS = "ERROR"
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


def unread_lines(payload: object = None) -> str:
    """The lines a card leads with when the scenario healthcheck could not be read (pure, #5507)."""
    precondition = recorded_precondition(payload)
    return f"{UNREAD_LINE}\n{PRECONDITION_LEAD} {precondition}" if precondition else UNREAD_LINE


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


def apply_errors(ask: Mapping[str, Any], types: list[str] | None, *, payload: object = None) -> dict[str, Any]:
    """*ask* with the healthcheck line first and its recommendation off the whole scope (pure, idempotent).

    The healthcheck line is re-written on every call: an existing one is removed first, so a re-completed
    card is unchanged and a healthcheck that recovered leaves no stale line (#5302 review). No failing type:
    *ask* as given, without that line. *types* ``None`` is a healthcheck that could not be read (#5507):
    the card leads with :data:`UNREAD_LINE` and the precondition recorded on *payload*, and the
    recommendation moves as for an error, since nothing says the run would be scored. A recommendation that does not run the whole scope stays (the agent
    already chose a sample, a custom set or no run). One that does moves onto the first sample option, else
    onto the first option that runs nothing and is no cleanup (a completion, a manual validation); with
    neither, the recommendation stays and the line says what the run gives.
    """
    from app.services.ctem_validation_scenario import _MAX_CONTEXT_CHARS, _keeps_sentence
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(ask)
    whole = full_context(out)
    rest = _without_healthcheck_line(whole)
    if types is not None and not types:
        if rest == whole:
            return out
        head, _, tail = rest.partition("\n")
        return lead_full_context(out, head, tail, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)
    options = [o for o in (out.get("options") or []) if isinstance(o, Mapping)]
    recommended = str(out.get("recommendation") or "")
    chosen = next((o for o in options if str(o.get("key")) == recommended), None)
    if chosen is not None and runs_whole_scope(chosen):
        better = next((o for o in options if runs_sample(o)), None) or next(
            (o for o in options if _runs_nothing(o)), None
        )
        if better is not None:
            out["recommendation"] = str(better.get("key"))
    head = unread_lines(payload) if types is None else healthcheck_line(types)
    return lead_full_context(out, head, rest, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)


def _without_healthcheck_line(context: str) -> str:
    """*context* without the lines a previous :func:`apply_errors` wrote (pure)."""
    lines = str(context or "").splitlines()
    return "\n".join(line for line in lines if not line.strip().startswith(_LEADS)).strip()


def _unread(scenario_id: object, why: str) -> None:
    logger.warning("CTEM validation: healthcheck of scenario %s not read: %s", scenario_id, why)


async def scenario_errors(db: AsyncSession, user_id: object, scenario_id: object) -> list[str] | None:
    """The healthcheck types in ``ERROR`` of OpenAEV scenario *scenario_id*, read as *user_id*.

    A tri-state (#5507): the failing types, ``[]`` for a healthy scenario, ``None`` when the healthcheck
    could not be read (no user, no OpenAEV access, an HTTP error, an empty answer, an exception), with a
    warning naming why. Never raises.
    """
    if not user_id or not scenario_id:
        _unread(scenario_id, "no user to read it as" if not user_id else "no scenario id")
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
    except Exception:  # the card is written whatever OpenAEV answers
        logger.warning("CTEM validation: healthcheck of scenario %s not read: exception", scenario_id, exc_info=True)
        return None
