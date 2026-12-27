# SPDX-License-Identifier: Apache-2.0

"""The contract of a lookup of the names a platform holds (``platform_names_sink``)."""

from __future__ import annotations

#: Names one lookup reads: past it, the caller's names keep the form they were written in.
MAX_NAMES = 300
