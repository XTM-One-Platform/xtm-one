# SPDX-License-Identifier: Apache-2.0

"""The scores and facts a signal carries itself."""

from __future__ import annotations

from typing import Any

from app.services.ctem.core import evidence_scores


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


#: The sources of a gate check the case reads itself, or that are no score.
_CASE_READS_ITSELF: frozenset[str] = frozenset({"evidence", "opencti", "severity"})


def decision_opencrq_scores(decision: Any) -> dict[str, Any]:
    """#5323: the CVSS and EPSS the scope gate read from OpenCRQ, or from the integration an administrator chose
    for signal scoring (#7563), as case member fields (pure).

    Read from the ``cvss_min`` / ``epss_min`` checks of the recorded decision, each with its ``source``
    (``scope_gate_store.with_opencrq_scores``, #2966, ``with_enrichment_scores``; ``public`` on a score kept from
    before #7563): the gate already took them in its order, so the case never reads them again. A check on the
    evidence, on OpenCTI or on a severity is left out (the case reads the evidence and OpenCTI itself); a field
    no check holds is left out (#2225: unknown, never 0).
    """
    record = decision if isinstance(decision, dict) else {}
    checks = record.get("policy_checks")
    out: dict[str, Any] = {}
    for check in checks if isinstance(checks, list) else []:
        source = check.get("source") if isinstance(check, dict) else None
        if not source or source in _CASE_READS_ITSELF:
            continue
        value = float_or_none(check.get("value"))
        if value is None:
            continue
        if check.get("rule") == "cvss_min" and 0 < value <= 10:
            out.update(cvss=value, cvss_source=source)
        elif check.get("rule") == "epss_min" and 0 <= value <= 1:
            out.update(epss=value, epss_source=source)
    return out


def signal_own_facts(evidence: Any, decision: Any = None) -> dict[str, Any]:
    """#4362: what a signal's own evidence says of its vulnerability, as case member fields (pure).

    ``cvss`` and ``epss`` from the evidence score keys (``evidence_scores.CVSS_KEYS`` /
    ``EPSS_KEYS``), ``advisory_severity`` from ``severity`` when it is an advisory word
    (``moderate`` read as medium), ``dependency_scope`` from ``scope``; a field it does not hold is left out.
    #5323: a score the evidence does not hold is taken from the OpenCRQ scores the gate recorded in
    *decision* (:func:`decision_opencrq_scores`); OpenCTI's score still replaces both at enrichment.
    #5760: then from the scores of the CVE case the signal joined (``decision.case_scores``).
    """

    if not isinstance(evidence, dict):
        evidence = {}
    out: dict[str, Any] = {}
    cvss = evidence_scores.score(evidence, evidence_scores.CVSS_KEYS)
    if cvss is not None and 0 < cvss <= 10:
        out["cvss"] = cvss
        # #4442: the advisory's own score, with the version the listener recorded when it did.
        out["cvss_source"] = "advisory"
        version = str(evidence.get("cvss_version") or "").strip()
        if version in ("3", "4"):
            out["cvss_version"] = version
    epss = evidence_scores.score(evidence, evidence_scores.EPSS_KEYS)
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
