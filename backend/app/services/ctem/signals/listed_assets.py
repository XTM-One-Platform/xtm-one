# SPDX-License-Identifier: Apache-2.0

"""What was read on an asset listed as exposed, and stays on its signal at a new delivery (#6698)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: The OpenAEV event and the trigger path of a listed asset.
LISTED_EVENT = "asset_created"
#: The evidence keys written on a listed asset's signal once a port or a scan result was read.
PORTS = "ports"
PORTS_WITHOUT_PROTOCOL = "ports_without_protocol"
PORT_SERVICES = "port_services"
SCAN_READS = "port_scan_reads"
SCANS_DUE = "port_scans_due"
SCANS_LOOKED_AT = "port_scans_looked_at"
#: Set when a scan counted open ports on the asset and OpenAEV names none of them.
OPEN_PORT_UNNAMED = "open_port_unnamed"
#: The keys a new delivery of the same asset never carries, so never erases.
CARRIED_KEYS: tuple[str, ...] = (
    PORTS,
    PORTS_WITHOUT_PROTOCOL,
    PORT_SERVICES,
    SCAN_READS,
    SCANS_DUE,
    SCANS_LOOKED_AT,
    OPEN_PORT_UNNAMED,
)


def carry(before: Mapping[str, Any], merged: dict[str, Any]) -> None:
    """Keep on *merged*, a new delivery of a listed asset, what was read on it since the first one."""
    if merged.get("event") != LISTED_EVENT or before.get("event") != LISTED_EVENT:
        return
    for key in CARRIED_KEYS:
        if key in before and key not in merged:
            merged[key] = before[key]
