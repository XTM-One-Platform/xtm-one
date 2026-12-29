# SPDX-License-Identifier: Apache-2.0

"""What the evidence of a signal says of the versions that run, and whether somebody read them."""

from __future__ import annotations

import re
from typing import Any

#: #4876: the ``version_basis`` values that say the running version was deduced, never read from the host.
INFERRED_VERSION_BASES: frozenset[str] = frozenset({"inferred", "unverified", "deduced", "assumed"})


def version_inferred(evidence: Any) -> bool:
    """Whether *evidence* says its running version was inferred, not read (pure, #4876).

    ``version_basis`` in :data:`INFERRED_VERSION_BASES`, or ``version_verified`` false. Free text
    (a title saying "version inferred") is never read: the recorder sets the field.
    """
    if not isinstance(evidence, dict):
        return False
    basis = str(evidence.get("version_basis") or "").strip().lower()
    if basis in INFERRED_VERSION_BASES:
        return True
    return evidence.get("version_verified") is False


#: #6622: the ``version_basis`` values that say the running version was read (:func:`_plain_words`); any other one
#: counts as not read. ``read`` is what the evidence contract implies; the last ones are the bases a hop answers.
READ_VERSION_BASES: frozenset[str] = frozenset(
    {"read", "verified", "confirmed", "observed", "measured", "exact", "range", "below fix", "release named"}
)
#: #6622: the words a value opens with when it says that no version was read (``unknown``, ``not read``, ``N/A``).
_NOT_READ = re.compile(
    r"(?:unknown|unread|unverified|undetermined|unavailable|unspecified|not|no|none|null|n ?a|tbd|pending|missing"
    r"|inferred|deduced|assumed|estimated|guess(?:ed)?)\b"
)


def _plain_words(value: Any) -> str:
    """*value* in lower case, its separators read as spaces: ``not_read`` is ``not read``, ``N/A`` is ``n a`` (pure)."""
    return " ".join(re.sub(r"[\W_]+", " ", str(value or "").lower()).split())


def states_version(value: Any) -> bool:
    """Whether *value* (one or a list) states a version somebody read, never a placeholder (pure, #6622).

    A version holds a digit and does not open by saying it is unknown (``unknown (fix 7.1.0)``).
    """
    values = value if isinstance(value, list) else [value]
    return any(
        isinstance(v, (str, int, float))
        and not isinstance(v, bool)
        and any(c.isdigit() for c in str(v))
        and not _NOT_READ.match(_plain_words(v))
        for v in values
    )


def has_version_fact(evidence: Any) -> bool:
    """Whether *evidence* states a version fact of the reached assets (pure, #5986).

    A ``running_version`` or ``installed_version``, a ``fixes`` entry with ``running_versions``, or a
    ``version_basis`` that says the version was read (:data:`READ_VERSION_BASES`).
    A ``fixed_version`` alone says what fixes the CVE, never what runs.

    #6622: a placeholder (``unknown``, ``not read``, ``N/A``) is no version (:func:`states_version`), and a
    ``version_basis`` saying the version was not read is believed over the version beside it.
    """
    if not isinstance(evidence, dict):
        return False
    basis = _plain_words(evidence.get("version_basis"))
    if _NOT_READ.match(basis):
        return False
    if any(states_version(evidence.get(key)) for key in ("running_version", "installed_version")):
        return True
    fixes = evidence.get("fixes")
    if isinstance(fixes, list) and any(
        isinstance(f, dict) and states_version(f.get("running_versions")) for f in fixes
    ):
        return True
    return basis in READ_VERSION_BASES


def evidence_running_versions(evidence: Any) -> list[str]:
    """The versions *evidence* says run on the reached assets (pure, #6558), each once, as written.

    ``running_version`` and ``installed_version`` (a value or a list each) and the ``running_versions`` of each
    ``fixes`` entry. They choose the installed row a hop cites, never prove its version.
    """
    if not isinstance(evidence, dict):
        return []
    fixes = evidence.get("fixes")
    values = [evidence.get("running_version"), evidence.get("installed_version")]
    values += [f.get("running_versions") for f in (fixes if isinstance(fixes, list) else []) if isinstance(f, dict)]
    flat = [v for value in values for v in (value if isinstance(value, list) else [value])]
    return list(dict.fromkeys(str(v).strip() for v in flat if isinstance(v, (str, int, float)) and str(v).strip()))
