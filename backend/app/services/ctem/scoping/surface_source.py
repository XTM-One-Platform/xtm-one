# SPDX-License-Identifier: Apache-2.0

"""The attack surface pass as a source: the label of its signals and the providers it reads."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from app.services.ctem.signals.signal_sources import SURFACE_READERS

#: The source label of a pass signal.
SOURCE = "attack_surface"
#: The trigger paths a pass records a host exposure on.
EXPOSURE_PATHS: frozenset[str] = frozenset({"surface_drift", "new_exposure"})


#: The providers the pass can read today, by integration provider name: those declaring a ``surface_read``.
SUPPORTED_PROVIDERS: Collection[str] = SURFACE_READERS


def is_passive(signal: Any) -> bool:
    """Whether *signal* is a passive third-party sighting (a lookup, never a probe of ours)."""
    evidence = getattr(signal, "evidence", None)
    evidence = evidence if isinstance(evidence, dict) else {}
    if evidence.get("passive") is True:
        return True
    if str(evidence.get("finding_observation") or "").strip().upper() == "PASSIVE":
        return True
    if getattr(signal, "trigger_path", "") not in EXPOSURE_PATHS:
        return False
    if evidence.get("source") == SOURCE:
        return True
    providers = [p for p in str(getattr(signal, "source_provider", "") or "").lower().split("+") if p]
    return bool(providers) and all(p in SUPPORTED_PROVIDERS for p in providers)
