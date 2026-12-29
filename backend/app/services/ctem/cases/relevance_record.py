# SPDX-License-Identifier: Apache-2.0

"""Recording the relevance of a case and explaining it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.services.ctem.cases import case_cves
from app.services.ctem.cases import cases as rules
from app.services.ctem.cases import cve_mappings as ctem_cve_mappings
from app.services.ctem.core import clock

#: The figures a relevance record holds: the relevance score and bar, and the PIR score and bar when
#: the analyst read a PIR. Never parsed from the note: the analyst's finalize output is the source.
_RELEVANCE_FIGURES: tuple[str, ...] = ("score", "bar", "pir_score", "pir_bar")


def _figure(value: Any, name: str) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise rules.CaseRuleError(f"relevance.{name} must be a number from 0 to 100")
    return int(value) if float(value).is_integer() else float(value)


#: The rules that make a threat relevant (#5355): its score reaches the bar, a PIR scores it at or
#: above the PIR bar, or it is exploited in the wild with our exposure proven (the floor of #3948).
RELEVANCE_RULES: tuple[str, ...] = ("score_bar", "pir_bar", "exploited_exposed")


#: The longest one-line reason a recorded factor keeps (#5355): the panel shows one line per factor.
_FACTOR_REASON_MAX = 300


_SCORER_FIELDS: tuple[str, ...] = ("agent_id", "agent_name", "run_id")


def _factors(value: Any) -> list[dict[str, Any]]:
    """The analyst's factors of a relevance record (#5355), checked against the fixed set and weights.

    One entry per factor of ``CTEM_RELEVANCE_WEIGHTS``, named once, ``score`` an integer from 0 to
    100, ``applicable`` a boolean (true when left out), ``reason`` one line. The ``weight`` is the
    platform's own: a weight given that is not the fixed one is refused, never stored.
    """
    from app.agents.builtin_agents import CTEM_RELEVANCE_WEIGHTS

    if not isinstance(value, list) or not value:
        raise rules.CaseRuleError("relevance.factors must be a list of the scored factors")
    factors: list[dict[str, Any]] = []
    for factor in value:
        if not isinstance(factor, dict):
            raise rules.CaseRuleError("relevance.factors entries must be objects with name, score and reason")
        name = factor.get("name")
        if name not in CTEM_RELEVANCE_WEIGHTS or any(f["name"] == name for f in factors):
            raise rules.CaseRuleError(
                f"relevance.factors names each of {', '.join(CTEM_RELEVANCE_WEIGHTS)} at most once"
            )
        score = factor.get("score")
        if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 100:
            raise rules.CaseRuleError(f"relevance.factors {name} score must be an integer from 0 to 100")
        weight = CTEM_RELEVANCE_WEIGHTS[name]
        given = factor.get("weight")
        if given is not None and given != weight:
            raise rules.CaseRuleError(f"relevance.factors {name} weight is {weight}, the fixed weight")
        applicable = factor.get("applicable", True)
        if not isinstance(applicable, bool):
            raise rules.CaseRuleError(f"relevance.factors {name} applicable must be true or false")
        reason = factor.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise rules.CaseRuleError(f"relevance.factors {name} reason must be one line of text")
        line = " ".join((reason or "").split())[:_FACTOR_REASON_MAX]
        factors.append({"name": name, "score": score, "weight": weight, "applicable": applicable, "reason": line})
    return factors


def _scorer(value: Any) -> dict[str, Any]:
    """Who scored the threat (#5355): the analyst agent, its run and when, each a short string."""
    if not isinstance(value, dict):
        raise rules.CaseRuleError("relevance.scorer must be an object with agent_id, agent_name, run_id and at")
    scorer: dict[str, Any] = {}
    for name in _SCORER_FIELDS:
        field = value.get(name)
        if field is not None and (not isinstance(field, str) or len(field) > 200):
            raise rules.CaseRuleError(f"relevance.scorer.{name} must be a string")
        scorer[name] = (field.strip() or None) if isinstance(field, str) else None
    at = value.get("at")
    if at is not None:
        try:
            at = clock.as_utc(datetime.fromisoformat(str(at))).astimezone(UTC).isoformat()
        except (TypeError, ValueError) as exc:
            raise rules.CaseRuleError("relevance.scorer.at must be an ISO-8601 time") from exc
    scorer["at"] = at
    if scorer["agent_id"] is None and scorer["agent_name"] is None:
        raise rules.CaseRuleError("relevance.scorer names the agent that scored the threat")
    return scorer


def _name_match_cves(value: Any) -> list[dict[str, Any]]:
    """The CVEs a source linked to the threat by a name match alone (#5355), with the link's confidence."""
    if not isinstance(value, list):
        raise rules.CaseRuleError("relevance.name_match_cves must be a list of {cve, confidence}")
    links: list[dict[str, Any]] = []
    for link in value:
        cve = link.get("cve") if isinstance(link, dict) else None
        if not isinstance(cve, str) or not case_cves.CVE_ID_WHOLE.match(cve.strip().upper()):
            raise rules.CaseRuleError("relevance.name_match_cves entries name a CVE id")
        confidence = link.get("confidence")
        if isinstance(confidence, bool) or not isinstance(confidence, int) or not 0 <= confidence <= 100:
            raise rules.CaseRuleError(f"relevance.name_match_cves {cve} confidence must be an integer from 0 to 100")
        links.append({"cve": cve.strip().upper(), "confidence": confidence})
    return links


def _rule(value: Any, record: dict[str, Any]) -> str:
    """The rule that qualified the threat (#5355), checked against the recorded figures."""
    if value not in RELEVANCE_RULES:
        raise rules.CaseRuleError(f"relevance.rule must be one of {', '.join(RELEVANCE_RULES)}")
    if value == "score_bar" and record["score"] < record["bar"]:
        raise rules.CaseRuleError("relevance.rule score_bar needs the score at or above the bar")
    if value == "pir_bar" and (
        record["pir_score"] is None or record["pir_bar"] is None or record["pir_score"] < record["pir_bar"]
    ):
        raise rules.CaseRuleError("relevance.rule pir_bar needs pir_score at or above pir_bar")
    return str(value)


#: The most signals, or branches, one relevance record names (#6580).
RELEVANCE_COVERAGE_MAX = 200


def _coverage(value: Any, name: str) -> list[Any]:
    if not isinstance(value, list) or len(value) > RELEVANCE_COVERAGE_MAX:
        raise rules.CaseRuleError(f"relevance.{name} must be a list of at most {RELEVANCE_COVERAGE_MAX} entries")
    return value


def _branch_name(value: Any, where: str) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > 200:
        raise rules.CaseRuleError(f"relevance.{where} must be a branch name")
    return text


def _counted_signals(value: Any) -> list[dict[str, Any]]:
    """The case signals a score counts (#6580): ``[{id, branch}]``, ``branch`` null when it is not known."""
    counted: list[dict[str, Any]] = []
    for entry in _coverage(value, "signals"):
        given = entry if isinstance(entry, dict) else {"id": entry}
        try:
            signal_id = str(uuid.UUID(str(given.get("id"))))
        except ValueError as exc:
            raise rules.CaseRuleError("relevance.signals entries need the id of a signal of the case") from exc
        branch = given.get("branch")
        counted.append({"id": signal_id, "branch": _branch_name(branch, "signals.branch") if branch else None})
    return counted


def relevance_record(relevance: Any) -> dict[str, Any]:
    """The relevance record a scoping verdict stores (#5329, #5355), checked.

    ``{score, bar, relevant, pir_score, pir_bar}`` always, and when the analyst's answer carries them
    (#5355): ``factors`` (``[{name, score, weight, applicable, reason}]``, the fixed set and weights),
    ``rule`` (``score_bar``, ``pir_bar`` or ``exploited_exposed``, consistent with the figures),
    ``scorer`` (``{agent_id, agent_name, run_id, at}``, the analyst run that scored it), ``pir_id``
    (the decisive PIR) and ``name_match_cves`` (``[{cve, confidence}]``, the CVEs a source linked to
    the threat by a name match alone), ``mapped_cves`` (``[{cve, basis, source}]``, the CVEs the case's
    advisory id maps to, #6263), ``below_bar_settled`` (#6415: the finalize step's flag on a threat not
    relevant, true when no unread fact can lift the score to the bar; the close guard of
    ``ctem_cases.not_relevant_close_refusal`` reads it), ``signals`` (``[{id, branch}]``, the case signals the
    score counts) and ``branches`` (the repository branches it covers), read to settle a close held for joined
    signals (#6580, ``ctem_held_close``). *relevance* is the Threat Relevance Analyst's answer for the
    case's threat, after its finalize step (``ctem_relevance_score``): ``score`` and ``bar``
    required, ``relevant`` a boolean when given, the PIR figures when the analyst read a PIR.
    Raises :class:`ctem_cases.CaseRuleError`.
    """
    if not isinstance(relevance, dict):
        raise rules.CaseRuleError("relevance must be an object with score and bar")
    record: dict[str, Any] = {name: _figure(relevance.get(name), name) for name in _RELEVANCE_FIGURES}
    if record["score"] is None or record["bar"] is None:
        raise rules.CaseRuleError("relevance needs score and bar, as the Threat Relevance Analyst returned them")
    relevant = relevance.get("relevant")
    if relevant is not None and not isinstance(relevant, bool):
        raise rules.CaseRuleError("relevance.relevant must be true or false")
    record["relevant"] = relevant
    settled = relevance.get("below_bar_settled")
    if settled is not None:
        if not isinstance(settled, bool):
            raise rules.CaseRuleError("relevance.below_bar_settled must be true or false")
        record["below_bar_settled"] = settled
    if relevance.get("factors") is not None:
        record["factors"] = _factors(relevance["factors"])
    if relevance.get("rule") is not None:
        record["rule"] = _rule(relevance["rule"], record)
    if relevance.get("scorer") is not None:
        record["scorer"] = _scorer(relevance["scorer"])
    pir_id = relevance.get("pir_id")
    if pir_id is not None:
        if not isinstance(pir_id, str) or not pir_id.strip() or len(pir_id) > 100:
            raise rules.CaseRuleError("relevance.pir_id must be the OpenCTI id of the PIR read")
        record["pir_id"] = pir_id.strip()
    if relevance.get("name_match_cves") is not None:
        record["name_match_cves"] = _name_match_cves(relevance["name_match_cves"])
    if relevance.get("mapped_cves"):
        # #6263: the CVEs the analyst mapped the case's advisory id to, recorded on the case as well.
        record["mapped_cves"] = ctem_cve_mappings.cve_mappings(relevance["mapped_cves"], "relevance.mapped_cves")
    if relevance.get("signals"):
        record["signals"] = _counted_signals(relevance["signals"])
    if relevance.get("branches"):
        record["branches"] = [_branch_name(b, "branches") for b in _coverage(relevance["branches"], "branches")]
    return record


def relevance_explained(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """What the relevance panel shows of a stored record (#5355), ``None`` without a record.

    The recorded figures and fields as stored, plus what the platform derives from them: the
    ``rule`` the figures satisfy when none was recorded (score at the bar first, then the PIR), the
    exact ``weighted_sum`` of the factors (one decimal; over the fixed weights of the applicable
    factors, a factor of the set left out scoring 0, as ``ctem_relevance_score`` sums them), its
    ``rounding`` (``half_up``) and whether the recorded score is that sum rounded (``sum_matches``),
    and the ``decisive`` factor: ``pir`` under the PIR rule, else the applicable factor that adds the
    most to the sum. A record without factors serves them ``None``: the panel says they were not
    recorded. Pure.
    """
    from app.agents.builtin_agents import CTEM_RELEVANCE_WEIGHTS

    if not record:
        return None
    score, bar = record.get("score"), record.get("bar")
    pir_score, pir_bar = record.get("pir_score"), record.get("pir_bar")
    rule = record.get("rule")
    if rule not in RELEVANCE_RULES:
        rule = None
        if isinstance(score, (int, float)) and isinstance(bar, (int, float)) and score >= bar:
            rule = "score_bar"
        elif isinstance(pir_score, (int, float)) and isinstance(pir_bar, (int, float)) and pir_score >= pir_bar:
            rule = "pir_bar"
    raw = record.get("factors")
    factors = [f for f in raw if isinstance(f, dict)] if isinstance(raw, list) and raw else None
    weighted_sum: float | None = None
    rounded: int | None = None
    decisive: str | None = None
    if factors:
        applicable = [f for f in factors if f.get("applicable", True)]
        left_out = {f.get("name") for f in factors if not f.get("applicable", True)}
        total = sum(weight for name, weight in CTEM_RELEVANCE_WEIGHTS.items() if name not in left_out)
        weighted = sum(int(f["score"]) * int(f["weight"]) for f in applicable)
        if total > 0:
            weighted_sum = round(weighted / total, 1)
            # Half up in integers, exactly as ctem_relevance_score rounds it.
            rounded = (2 * weighted + total) // (2 * total)
        if rule == "pir_bar" and any(f.get("name") == "pir" for f in factors):
            decisive = "pir"
        elif applicable:
            decisive = max(applicable, key=lambda f: int(f["score"]) * int(f["weight"]))["name"]
    matches = rounded is not None and score is not None and rounded == score
    return {
        "relevant": record.get("relevant"),
        "pir_score": pir_score,
        "pir_bar": pir_bar,
        "rule": rule,
        "rule_recorded": record.get("rule") in RELEVANCE_RULES,
        "factors": factors,
        "weighted_sum": weighted_sum,
        "rounding": "half_up" if weighted_sum is not None else None,
        "sum_matches": matches,
        "decisive": decisive,
        "scorer": record.get("scorer") if isinstance(record.get("scorer"), dict) else None,
        "pir_id": record.get("pir_id"),
        "pir": None,
        "name_match_cves": record.get("name_match_cves") or [],
    }
