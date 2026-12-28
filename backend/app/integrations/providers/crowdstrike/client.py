# SPDX-License-Identifier: Apache-2.0

"""The paths of the Falcon API that more than one reader asks: the agent tools, the inventory source, the findings (#7208)."""

from __future__ import annotations

#: The details of the hosts whose ids are given.
DEVICES = "/devices/entities/devices/v2"
HOST_GROUPS = "/devices/combined/host-groups/v1"
SPOTLIGHT = "/spotlight/combined/vulnerabilities/v1"
