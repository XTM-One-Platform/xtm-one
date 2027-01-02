# SPDX-License-Identifier: Apache-2.0

"""The flaws a finding names, by the ids of their advisories (#7583, pure).

A dependency finding is about one advisory of one package, and its case may be keyed on the package alone. A source
names the advisory by its CVE, its GitHub id or an id of its own, and one finding may give several of these for one flaw.
"""

from __future__ import annotations

import re
from typing import Any

from app.services.ctem.risks import case_keys

_GHSA_ID = re.compile(r"\bGHSA(?:-[0-9a-z]{4}){3}\b", re.IGNORECASE)

#: An advisory id in the source's own numbering: words joined by ``-`` or ``:``, one of them with a digit.
_OWN_ID = re.compile(r"(?=.*[0-9])[A-Z][A-Z0-9]*(?:[-:][A-Z0-9_.]+)+")

#: The evidence keys a source names an advisory id in.
_ADVISORY_KEYS: tuple[str, ...] = ("ghsa_id", "cve", "cve_id", "cves")

#: The evidence keys a source may write an id of its own in.
_OWN_KEYS: tuple[str, ...] = ("advisory_id", "cve_id")

#: The subject kind of a finding on a package of a code repository.
CODE_KIND = "code"


def _evidence(signal: Any) -> dict[str, Any]:
    held = getattr(signal, "evidence", None)
    return held if isinstance(held, dict) else {}


def _ghsa_ids(signal: Any) -> set[str]:
    evidence = _evidence(signal)
    values: list[object] = [getattr(signal, "subject_ref", None), getattr(signal, "subject_label", None)]
    for name in (*_ADVISORY_KEYS, "advisory_id"):
        raw = evidence.get(name)
        values.extend(raw if isinstance(raw, list) else [raw])
    return {m.group(0).upper() for v in values if isinstance(v, str) for m in _GHSA_ID.finditer(v)}


def advisory_ids(signal: Any) -> set[str]:
    """Every GHSA and CVE id *signal* names, upper case (#6580)."""
    return _ghsa_ids(signal) | {str(cve).upper() for cve in case_keys.signal_cves(signal)}


def own_ids(signal: Any) -> set[str]:
    """The advisory ids *signal* gives in the numbering of its source, upper case: neither a CVE, a GHSA id nor a CWE."""
    evidence = _evidence(signal)
    named = {str(evidence.get(key) or "").strip().upper() for key in _OWN_KEYS}
    return {n for n in named if _OWN_ID.fullmatch(n) and not n.startswith(("CVE-", "GHSA-", "CWE-"))}


def flaw_ids(signal: Any) -> frozenset[str]:
    """Every advisory id *signal* names, whoever numbers it."""
    return frozenset(advisory_ids(signal) | own_ids(signal))


def flaws_of(signal: Any) -> tuple[frozenset[str], ...]:
    """The flaws a finding on a package names, each as the ids it goes by; empty for any other signal.

    One id of each numbering at most is one flaw under several ids. Past that nothing says which ids go together, so
    each is a flaw of its own.
    """
    if str(getattr(signal, "subject_kind", None) or "") != CODE_KIND:
        return ()
    numberings = (set(case_keys.signal_cves(signal)), _ghsa_ids(signal), own_ids(signal))
    ids = frozenset().union(*numberings)
    if not ids:
        return ()
    if all(len(named) <= 1 for named in numberings):
        return (ids,)
    return tuple(frozenset({one}) for one in sorted(ids))


__all__ = ["CODE_KIND", "advisory_ids", "flaw_ids", "flaws_of", "own_ids"]
