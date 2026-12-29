# SPDX-License-Identifier: Apache-2.0

"""The findings that share one fix."""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.risks import case_events, case_keys
from app.services.ctem.scoping import case_fix, pending_events

#: The remediation kind of a signal whose evidence says the subject's cryptography is quantum-vulnerable (#3824).
MIGRATE_CRYPTOGRAPHY = "migrate_cryptography"


#: The evidence flag that asks for it: a certificate, a TLS endpoint or a key on an algorithm a quantum computer breaks.
QUANTUM_VULNERABLE_FACT = "quantum_vulnerable"


def quantum_vulnerable(evidence: Any) -> bool:
    """Whether a signal's evidence flags quantum-vulnerable cryptography (#3824, pure).

    Only a JSON ``true`` (or the strings ``true`` / ``yes``) counts: a missing, false or unknown flag
    keeps the signal on its trigger path's own fix.
    """
    if not isinstance(evidence, dict):
        return False
    flag = evidence.get(QUANTUM_VULNERABLE_FACT)
    if isinstance(flag, bool):
        return flag
    return isinstance(flag, str) and flag.strip().lower() in ("true", "yes")


#: #4557: the OpenAEV finding types one remediation groups across hosts (a named weakness): one case per family.
FAMILY_FINDING_TYPES: frozenset[str] = frozenset({"vulnerability", "weakness"})


#: #4557: the TLS post-quantum readiness ids the ``tls-pqc`` injector reports as a weakness value.
_PQC_FINDING = re.compile(r"^TLS-PQC-[A-Z0-9-]+$", re.IGNORECASE)


#: #4557: a TLS-PQC id anywhere in a finding value (``... [TLS-PQC-CLASSICAL-KEY-EXCHANGE]``).
_PQC_FINDING_IN_VALUE = re.compile(r"(?<![A-Z0-9-])TLS-PQC-[A-Z0-9]+(?:-[A-Z0-9]+)*", re.IGNORECASE)


#: #4557: the weakness tag a finding value ends with (``host:443: ... floor [key below transition floor]``).
_FINDING_TAG = re.compile(r"\[([^\[\]]+)\]\s*$")


#: #4557: the words a known TLS-PQC id is titled with; any other id is titled from its own words.
_PQC_FINDING_TITLES: dict[str, str] = {"TLS-PQC-CLASSICAL-KEY-EXCHANGE": "Classical-only TLS key exchange"}


_FAMILY_LABEL_MAX = 120


def finding_family_of_value(value: str) -> str:
    """#4557: the weakness a finding value names, never its host, port or certificate (pure).

    A TLS-PQC id anywhere in the value (upper-cased), else the trailing bracketed tag
    (``[key below transition floor]``), else the value itself: the ``tls-pqc`` injector writes
    ``<host>:<port>: certificate '<name>' ... [<tag>]``, so the tag is what every host shares.
    """
    text = (value or "").strip()
    found = _PQC_FINDING_IN_VALUE.search(text)
    if found:
        return found.group(0).upper()
    tag = _FINDING_TAG.search(text)
    if tag and tag.group(1).strip():
        return f"[{tag.group(1).strip()}]"
    return text[:200]


def finding_family(evidence: Any) -> str:
    """#4557: the weakness an OpenAEV finding names (its tag or TLS-PQC id), ``""`` for any other signal (pure).

    Only a ``vulnerability`` / ``weakness`` finding has a family: a CVE keeps its patch case, a note,
    a passive or an orphan finding never reaches a case (``ctem_scope_gate.finding_class``). The
    family is read from the value by :func:`finding_family_of_value`, so two hosts or two
    certificates with the same weakness share it.
    """
    if not isinstance(evidence, dict) or str(evidence.get("resource_type") or "").strip().lower() != "finding":
        return ""
    if str(evidence.get("finding_type") or "").strip().lower() not in FAMILY_FINDING_TYPES:
        return ""
    return finding_family_of_value(str(evidence.get("finding_value") or ""))


def finding_family_label(family: str) -> str:
    """#4557: the words a case title names a weakness family with (pure).

    A known TLS-PQC id by its words (``Classical-only TLS key exchange``), another TLS-PQC id from
    its own words, any other value without its brackets and with a capital first letter.
    """
    text = family.strip()
    if _PQC_FINDING.match(text):
        known = _PQC_FINDING_TITLES.get(text.upper())
        if known:
            return known
        return "TLS " + text[len("TLS-PQC-") :].replace("-", " ").lower()
    text = text.strip("[]() ").strip() or family.strip()
    return (text[:1].upper() + text[1:])[:_FAMILY_LABEL_MAX]


def finding_family_title(label: str, hosts: int, host: str = "") -> str:
    """#4557: ``<weakness> on <host>`` for one host, ``<weakness> on <N> hosts`` for more (pure)."""
    if hosts <= 1 and host:
        return f"{label} on {host}"[: case_events.COLUMN_MAX]
    count = max(int(hosts), 1)
    return f"{label} on {count} {'host' if count == 1 else 'hosts'}"[: case_events.COLUMN_MAX]


def finding_family_fix(signal: Any) -> case_fix.CaseFix | None:
    """#4557: the remediation of an OpenAEV weakness finding, keyed on its family, never on its host (pure).

    ``<kind>:finding/<family>`` (``migrate_cryptography:tls/<id>`` for a TLS-PQC id): every host the
    weakness is found on joins one case, under the key's lock, so a burst of one family opens one case.
    ``None`` for any other signal.
    """
    if str(getattr(signal, "source_provider", "") or "") != "openaev":
        return None
    evidence = getattr(signal, "evidence", None)
    family = finding_family(evidence)
    if not family:
        return None
    host = (getattr(signal, "subject_label", None) or getattr(signal, "subject_ref", None) or "").strip()
    label = finding_family_label(family)
    if _PQC_FINDING.match(family):
        key = f"{MIGRATE_CRYPTOGRAPHY}:tls/{case_keys.norm(family)}"
        kind = MIGRATE_CRYPTOGRAPHY
    else:
        kind = case_fix.PATH_REMEDIATION.get(getattr(signal, "trigger_path", ""), "manual")
        key = f"{kind}:finding/{case_keys.norm(family)}"
    return case_fix.CaseFix(key=pending_events.bounded_key(key), kind=kind, title=finding_family_title(label, 1, host))
