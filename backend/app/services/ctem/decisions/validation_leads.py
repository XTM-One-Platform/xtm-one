# SPDX-License-Identifier: Apache-2.0

"""The leads that mark a validation decision."""

from __future__ import annotations

#: The line every completed card carries, first in its context.
LINE_LEAD = "OpenCRQ measurement:"


#: #6849: the payload key of a gate filed for one launch on another validation platform (``ctem.validation.retest``).
LAUNCH_KEY = "validation_launch"


#: The first words of the card of a scenario that is not playable.
NOT_PLAYABLE_LEAD = "Scenario not playable:"


#: The first words of the card of a scenario that is playable in part (#4817).
PARTIAL_LEAD = "Partial scenario:"
