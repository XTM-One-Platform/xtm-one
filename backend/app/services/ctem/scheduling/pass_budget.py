# SPDX-License-Identifier: Apache-2.0

"""How long a pass may run."""

from __future__ import annotations

#: Seconds one pass may work before it stops at its next row and commits.
PASS_BUDGET_SECONDS = 20.0


#: Past its budget, how long a pass is given to commit before it is cancelled.
PASS_GRACE_SECONDS = 10.0
