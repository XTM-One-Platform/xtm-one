# SPDX-License-Identifier: Apache-2.0

"""What the stored routes leave out of each trigger path (#4686)."""

from __future__ import annotations

from app.services.ctem.signals.source_paths import INVENTORY_PASS

#: The providers whose sources need no integration: XTM One's own records (the inventory evaluation).
NO_INTEGRATION_PROVIDERS: frozenset[str] = frozenset({INVENTORY_PASS[0]})


