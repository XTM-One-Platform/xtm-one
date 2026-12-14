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

A healthcheck in ``WARNING`` or ``OK``, or one that cannot be read, leaves the card
as written. The read is :func:`scenario_errors`, as the item's user, and never fails
the work item write.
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


def apply_errors(ask: Mapping[str, Any], types: list[str]) -> dict[str, Any]:
    """*ask* with the healthcheck line first and its recommendation off the whole scope (pure, idempotent).

    The healthcheck line is re-written on every call: an existing one is removed first, so a re-completed
    card is unchanged and a healthcheck that recovered leaves no stale line (#5302 review). No failing type:
    *ask* as given, without that line. A recommendation that does not run the whole scope stays (the agent
    already chose a sample, a custom set or no run). One that does moves onto the first sample option, else
    onto the first option that runs nothing and is no cleanup (a completion, a manual validation); with
    neither, the recommendation stays and the line says what the run gives.
    """
    from app.services.ctem_validation_scenario import _MAX_CONTEXT_CHARS, _keeps_sentence
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(ask)
    whole = full_context(out)
    rest = _without_healthcheck_line(whole)
    if not types:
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
    return lead_full_context(out, healthcheck_line(types), rest, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)


def _without_healthcheck_line(context: str) -> str:
    """*context* without the lines a previous :func:`apply_errors` wrote (pure)."""
    lines = str(context or "").splitlines()
    return "\n".join(line for line in lines if not line.strip().startswith(HEALTHCHECK_LEAD)).strip()


async def scenario_errors(db: AsyncSession, user_id: object, scenario_id: object) -> list[str]:
    """The healthcheck types in ``ERROR`` of OpenAEV scenario *scenario_id*, read as *user_id*.

    Never raises: no user, no OpenAEV access or an unreadable answer is an empty list, so the card is
    written as the agent wrote it.
    """
    if not user_id or not scenario_id:
        return []
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds

    try:
        # release False: the work item write's transaction stays open under this read.
        cred = await _user_creds(db, str(user_id), "openaev", release=False)
        if cred is None:
            return []
        base_url, headers = cred
        resp, err = await _api(
            base_url, headers, "get", f"/api/scenarios/{scenario_id}/healthchecks", "scenario healthchecks"
        )
        if err or resp is None or not resp.content:
            return []
        return failing_types(resp.json())
    except Exception:  # the card is written whatever OpenAEV answers
        logger.info("CTEM validation: healthcheck of scenario %s unreadable", scenario_id, exc_info=True)
        return []
