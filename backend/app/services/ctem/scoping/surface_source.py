# SPDX-License-Identifier: Apache-2.0

"""The attack surface pass as a source: the label of its signals and the providers it reads."""

from __future__ import annotations

from collections.abc import Collection

from app.services.ctem.signals.signal_sources import SURFACE_READERS

#: The source label of a pass signal.
SOURCE = "attack_surface"


#: The providers the pass can read today, by integration provider name: those declaring a ``surface_read``.
SUPPORTED_PROVIDERS: Collection[str] = SURFACE_READERS
