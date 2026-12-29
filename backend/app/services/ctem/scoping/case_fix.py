# SPDX-License-Identifier: Apache-2.0

"""The fix of a case."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: Which fix a signal's trigger path asks for when its subject names no product to upgrade.
PATH_REMEDIATION: dict[str, str] = {
    "new_vulnerability": "patch",
    "relevant_threat": "manual",
    "code_flaw": "patch",
    "proven_exploitable": "patch",
    "new_exposure": "close_exposure",
    "stale_asset": "decommission",
    "surface_drift": "close_exposure",
    "mitigation_regression": "restore_control",
    "control_decay": "restore_control",
    "credential_leak": "rotate_credential",
    "third_party_event": "supplier_action",
    "blind_spot": "restore_coverage",
}


@dataclass
class CaseFix:
    """The fix a signal asks for: one case per key."""

    key: str
    kind: str
    title: str
    #: The version that fixes it, when the signal names one (an upgrade case keys and titles on it).
    fixed_version: str | None = None
    #: ``{platform: version}`` when the source names the fix of each platform (#1572); on a CVE case
    #: ``{product: version}`` (#2883), or ``{product: [version, ...]}`` when the product is fixed on
    #: several release lines (#3954).
    fixed_versions: dict[str, Any] = field(default_factory=dict)
    #: Other spellings of the same key an open case may already hold (#2558): the signal joins it.
    aliases: tuple[str, ...] = ()
    #: The ``upgrade:<repository>/<package>@`` (or ``upgrade:-/<package>@``) prefix of a dependency upgrade
    #: (#3197): an open upgrade case of the same prefix is joined whatever fixed version it names.
    family: str = ""
    #: Keys the case also holds once the signal opens or joins it (#5572): a single-CVE device signal naming a
    #: plain fix adds the fix key, so a second CVE of that fix on the device joins the same case.
    extra_keys: tuple[str, ...] = ()


#: Longest fix name a device patch case keys and titles on (#5558): a longer text is an advisory, not a name.
_FIX_NAME_MAX = 120


#: A sentence break, a link or a CVE id in a fix value marks an advisory paragraph, never a fix name (#5558).
_ADVISORY_TEXT = re.compile(r"[.!?;:]\s|https?://|\bCVE-\d{4}-\d+", re.IGNORECASE)


def plain_fix(value: object) -> str:
    """*value* on one line when it is a plain, short fix name (a KB id, a version, an update), else ``""`` (#5558, pure)."""
    if not isinstance(value, str) or "\n" in value.strip():
        return ""
    text = " ".join(value.split())
    if not text or len(text) > _FIX_NAME_MAX or text.casefold() == "unknown" or _ADVISORY_TEXT.search(text):
        return ""
    return text
