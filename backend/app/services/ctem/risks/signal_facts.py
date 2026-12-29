# SPDX-License-Identifier: Apache-2.0

"""The scores and facts a signal carries itself."""

from __future__ import annotations

from typing import Any


def float_or_none(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


#: #4362: the advisory severity words a signal's evidence may carry, as the case reads them.
_SEVERITY_WORDS: dict[str, str] = {
    "low": "low",
    "medium": "medium",
    "moderate": "medium",
    "high": "high",
    "critical": "critical",
}


def decision_opencrq_scores(decision: Any) -> dict[str, Any]:
    """#5323: the CVSS and EPSS the scope gate read from OpenCRQ for a signal, as case member fields (pure).

    Read from the ``cvss_min`` / ``epss_min`` checks of the recorded decision whose ``source`` is
    ``opencrq`` (``ctem_scope_gate_store.with_opencrq_scores``, #2966): the gate already took them in
    its order (evidence, then OpenCTI, then OpenCRQ), so the case never reads OpenCRQ a second time.
    A check of another source is left out (the case reads the evidence and OpenCTI itself); a field
    no check holds is left out (#2225: unknown, never 0).
    """
    record = decision if isinstance(decision, dict) else {}
    checks = record.get("policy_checks")
    out: dict[str, Any] = {}
    for check in checks if isinstance(checks, list) else []:
        if not isinstance(check, dict) or check.get("source") != "opencrq":
            continue
        value = float_or_none(check.get("value"))
        if value is None:
            continue
        if check.get("rule") == "cvss_min" and 0 < value <= 10:
            out.update(cvss=value, cvss_source="opencrq")
        elif check.get("rule") == "epss_min" and 0 <= value <= 1:
            out.update(epss=value, epss_source="opencrq")
    return out


def signal_own_facts(evidence: Any, decision: Any = None) -> dict[str, Any]:
    """#4362: what a signal's own evidence says of its vulnerability, as case member fields (pure).

    ``cvss`` and ``epss`` from the evidence score keys (``signal_facts.CVSS_EVIDENCE_KEYS`` /
    ``EPSS_EVIDENCE_KEYS``), ``advisory_severity`` from ``severity`` when it is an advisory word
    (``moderate`` read as medium), ``dependency_scope`` from ``scope``; a field it does not hold is left out.
    #5323: a score the evidence does not hold is taken from the OpenCRQ scores the gate recorded in
    *decision* (:func:`decision_opencrq_scores`); OpenCTI's score still replaces both at enrichment.
    #5760: then from the scores of the CVE case the signal joined (``decision.case_scores``).
    """

    if not isinstance(evidence, dict):
        evidence = {}
    out: dict[str, Any] = {}
    cvss = evidence_score(evidence, CVSS_EVIDENCE_KEYS)
    if cvss is not None and 0 < cvss <= 10:
        out["cvss"] = cvss
        # #4442: the advisory's own score, with the version the listener recorded when it did.
        out["cvss_source"] = "advisory"
        version = str(evidence.get("cvss_version") or "").strip()
        if version in ("3", "4"):
            out["cvss_version"] = version
    epss = evidence_score(evidence, EPSS_EVIDENCE_KEYS)
    if epss is not None and 0 <= epss <= 1:
        out["epss"] = epss
        out["epss_source"] = "advisory"
    # The evidence's own score wins over OpenCRQ, as in the gate.
    held = {name for name in ("cvss", "epss") if name in out}
    out.update(
        {key: value for key, value in decision_opencrq_scores(decision).items() if key.split("_")[0] not in held}
    )
    # #5760: a signal that joined a CVE case reads the scores the case already held for that CVE.
    joined = (decision if isinstance(decision, dict) else {}).get("case_scores")
    if isinstance(joined, dict):
        for name, low, high in (("cvss", 0.0, 10.0), ("epss", 0.0, 1.0)):
            value = float_or_none(joined.get(name))
            if name not in out and value is not None and low <= value <= high and (name == "epss" or value > 0):
                out[name] = value
                out[f"{name}_source"] = str(joined.get(f"{name}_source") or "case")
    severity = _SEVERITY_WORDS.get(str(evidence.get("severity") or "").strip().lower())
    if severity:
        out["advisory_severity"] = severity
    scope = str(evidence.get("scope") or "").strip().lower()
    if scope in ("runtime", "development"):
        out["dependency_scope"] = scope
    return out


def as_float(value: object) -> float | None:
    try:
        return None if value is None or value == "" else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


#: #2631: the evidence keys a score is read from, in order: the gate's own, the OpenCTI listener's
#: (``x_opencti_`` prefix removed), the GitHub advisory listener's.
CVSS_EVIDENCE_KEYS: tuple[str, ...] = ("cvss", "cvss_base_score", "cvss_score")


EPSS_EVIDENCE_KEYS: tuple[str, ...] = ("epss", "epss_score")


def score_of(evidence: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    """The first number *evidence* holds under *keys* (a ``{"score": x}`` object read too)."""
    for key in keys:
        value = evidence.get(key)
        if isinstance(value, dict):
            value = value.get("score")
        if isinstance(value, bool):
            continue
        number = as_float(value)
        if number is not None:
            return number
    return None


def evidence_score(evidence: Any, keys: tuple[str, ...]) -> float | None:
    """#4362: the first number a signal's *evidence* holds under *keys*, ``None`` when none (pure)."""
    return score_of(evidence, keys) if isinstance(evidence, dict) else None
