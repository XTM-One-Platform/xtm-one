# SPDX-License-Identifier: Apache-2.0

"""What a product's tools may do around its autonomous runs, declared by the product (#6761).

A product can hold runs an agent drives on its own: one agent, the orchestrator, authors the
run, and the specialists it consults only advise. Which tools change the product, which act on
one run and which author the library a run draws from are facts of the product, so its provider
declares them in a :class:`RunPolicy`. The gates (``services/builtin_tools/filtering.py``) read
every policy registered in :func:`run_policies` and name no product and no tool.

A policy is read by tool NAME, never from the definition alone: a renamed instance
(``<name>__<slug>``) or a definition that lost its metadata is still withheld.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LibraryTool:
    """The tool that authors a product's reusable library, which belongs to no run.

    It is the one write an agent that advises on a run keeps, narrowed to what its part allows.
    """

    #: The tool; its ``action`` argument names what a call does.
    name: str
    #: Every action that changes the library: a consulted agent is offered none of them.
    write_actions: frozenset[str]
    #: What the agent that authors originals for a run is not offered.
    withheld_from_author: frozenset[str]
    #: What the orchestrator of a run is not offered.
    withheld_from_orchestrator: frozenset[str]
    #: What a consulted agent reads in place of the tool's description.
    consult_description: str
    #: What the orchestrator reads in place of the tool's description.
    orchestrator_description: str


@dataclass(frozen=True, slots=True)
class RunPolicy:
    """The part each tool of one product holds around the product's autonomous runs."""

    #: Whether the tool of this base name can change the product.
    is_write: Callable[[str], bool]
    #: The tools that take the id of one run, reads included: useless outside a run.
    run_scoped: frozenset[str]
    library: LibraryTool


def run_policies() -> tuple[RunPolicy, ...]:
    """The policy of every product that holds autonomous runs: a new one is registered here."""
    from app.integrations.providers.openaev.run_policy import RUN_POLICY

    return (RUN_POLICY,)
