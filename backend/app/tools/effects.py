# SPDX-License-Identifier: Apache-2.0

"""What a call of a tool does, declared once by the module that defines the tool.

One declaration (``ToolDefinition.effects``) answers every question the platform
asks about a tool before it runs: whether a person is asked first, whether a
read-only binding keeps it, whether the loop may answer a repeat from its cache,
the annotations XTM One's MCP servers send, and the approval gate a fleet
proposes. A tool that declares nothing gets the strictest answer to each.

Standard library only: imported by every provider.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ToolAccess = Literal["read", "write"]
#: The approval gate of a write, least severe first (``fleet_autonomy.GATE_IMPACTS``).
ToolImpact = Literal["low", "high", "destructive"]


@dataclass(frozen=True, slots=True)
class ToolEffects:
    """The effects of a call, its defaults the strictest ones.

    Attributes:
        access: ``read`` runs without asking and in a read-only binding: a
            security guarantee, only for a tool that changes nothing.
        changes: The call changes what a later call may answer: the loop starts
            its repeat counts over, and never keeps the result as data.
        destructive: It may change or remove what exists; ``False`` when it only adds.
        idempotent: Repeating it leaves the same state.
        impact: The approval gate it goes under; ``None``: it is never gated.
        runs_agent: It starts an agent run, which reaches whatever the agent's tools reach.
    """

    access: ToolAccess = "write"
    changes: bool = True
    destructive: bool = True
    idempotent: bool = False
    impact: ToolImpact | None = "high"
    runs_agent: bool = False

    @property
    def only_looks(self) -> bool:
        """Whether the call changes nothing, asked first or not."""
        return self.access == "read" or not (self.changes or self.destructive or self.impact)


class Effects:
    """The effects a tool declares: ``ToolDefinition(..., effects=Effects.READ)``."""

    #: Changes nothing: runs without asking.
    READ = ToolEffects(access="read", changes=False, destructive=False, impact=None)
    #: Changes nothing, and still asks: what it reads is somebody's work, or instructions to follow.
    INSPECTS = ToolEffects(changes=False, destructive=False, impact=None)
    #: Changes nothing but spends: asks, and no gate is proposed for it.
    COMPARES = ToolEffects(changes=False, impact=None)
    #: Makes a new object; what exists stays as it is.
    ADDS = ToolEffects(destructive=False)
    #: Makes a result to read or a new file, in the run alone.
    PRODUCES = ToolEffects(changes=False, destructive=False)
    #: Changes what exists.
    CHANGES = ToolEffects()
    #: Takes a link, a member or an entry away; it can be put back.
    REMOVES = ToolEffects(idempotent=True)
    #: Deletes for good.
    DELETES = ToolEffects(idempotent=True, impact="destructive")
    #: Cannot be taken back: a production asset, a payment, a signature, a mail in a person's name.
    IRREVERSIBLE = ToolEffects(impact="destructive")
    #: Sends in a person's name.
    SENDS = ToolEffects(destructive=False, impact="destructive")
    #: Changes an internal mark or a draft.
    MARKS = ToolEffects(impact="low")
    #: Adds an internal mark or a draft.
    DRAFTS = ToolEffects(destructive=False, impact="low")
    #: Removes an internal mark or a draft.
    UNMARKS = ToolEffects(idempotent=True, impact="low")
    #: Starts an agent run.
    RUNS_AGENT = ToolEffects(runs_agent=True)
    #: Asks and may destroy; what it changes is not said. Also what a tool that declares nothing is taken for.
    ASKS = ToolEffects(changes=False)


def effects_of_method(method: object) -> ToolEffects:
    """The effects of an operation known by its HTTP *method*: a ``GET`` reads, a ``DELETE`` deletes for good.

    Anything else, an unknown method included, changes what exists. An
    operation that does less, or cannot be taken back, is named by its provider.
    """
    verb = str(method or "").upper()
    if verb == "GET":
        return Effects.READ
    return Effects.DELETES if verb == "DELETE" else Effects.CHANGES
