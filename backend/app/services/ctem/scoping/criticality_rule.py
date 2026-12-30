# SPDX-License-Identifier: Apache-2.0

"""Whether the criticality of a signal puts it in scope (#7389): the one rule of the scope gate and the funnel.

Two levels can put a signal in scope: the asset's own, typed or declared on it (else given by its asset groups), and
the one of the primary assets it supports. The exposure policy holds a minimum for each and says how they combine:

- ``either``: an asset at or above its minimum, or a primary asset at or above its own;
- ``asset_first``: the asset's own level decides alone, up and down; the primary asset decides when it is unknown;
- ``both``: one asset at or above its minimum that supports a primary asset at or above its own.

An empty primary minimum asks nothing of its own: the primary asset is then held to the asset minimum, and ``both``
does not check it. An organization with no primary asset is decided on the asset minimum alone, whatever the
combination. A level read from an owned domain or a risk scenario is held to the asset minimum and passes by itself.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

#: The scope scale (the primary-asset criticality of the profile), lowest first.
CRITICALITY_ORDER: tuple[str, ...] = ("low", "medium", "high", "critical")

EITHER, ASSET_FIRST, BOTH = "either", "asset_first", "both"

#: What let a signal in (``decided_by``).
BY_ASSET, BY_PRIMARY_ASSET, BY_BOTH, BY_CONTEXT = "asset", "primary_asset", "both", "context"


def rank(level: str | None) -> int:
    return CRITICALITY_ORDER.index(level) if level in CRITICALITY_ORDER else -1


def highest(levels: Iterable[str]) -> str:
    """The highest level among *levels*, ``""`` when none is on the scale."""
    best = max(levels, key=rank, default="")
    return best if rank(best) >= 0 else ""


@dataclass(frozen=True)
class AssetLevels:
    """The two levels of one asset, ``""`` when unknown."""

    own: str = ""
    primary: str = ""


@dataclass(frozen=True)
class CriticalityPolicy:
    """The minimums of a policy and how they combine."""

    asset_minimum: str
    primary_minimum: str
    combination: str
    #: Whether the organization has a primary asset: without one the primary side is not applied.
    primary_configured: bool

    @classmethod
    def of(cls, profile: Any) -> CriticalityPolicy:
        policy = profile.prioritization_policy
        return cls(
            asset_minimum=policy.scope_min_criticality,
            primary_minimum=policy.min_primary_asset_criticality,
            combination=policy.criticality_combination,
            primary_configured=bool(profile.primary_assets),
        )

    @property
    def primary_threshold(self) -> str:
        """The level a primary asset must reach to let a signal in."""
        return self.primary_minimum or self.asset_minimum


@dataclass(frozen=True)
class CriticalityVerdict:
    """The outcome of the rule, and the figures it rests on."""

    passed: bool
    #: The level that let the signal in, the highest one when several did; ``""`` when none did.
    level: str
    #: :data:`BY_ASSET`, :data:`BY_PRIMARY_ASSET`, :data:`BY_BOTH` or :data:`BY_CONTEXT`; ``""`` when it did not pass.
    decided_by: str
    #: The minimum *level* was held to.
    threshold: str
    #: Whether a primary asset at *level* let the signal in.
    by_primary: bool
    #: The highest level of each side, ``""`` when none is known.
    own: str
    primary: str
    #: Whether some asset meets each minimum, on its own.
    own_met: bool
    primary_met: bool


def _sides(policy: CriticalityPolicy, row: AssetLevels) -> tuple[str, ...]:
    """The levels of *row* that let it in, by side: ``BY_ASSET``, ``BY_PRIMARY_ASSET``, both or none."""
    own = rank(row.own) >= rank(policy.asset_minimum)
    if not policy.primary_configured:
        return (BY_ASSET,) if own else ()
    primary = rank(row.primary) >= rank(policy.primary_threshold)
    if policy.combination == BOTH:
        if not policy.primary_minimum:
            return (BY_ASSET,) if own else ()
        return (BY_ASSET, BY_PRIMARY_ASSET) if own and primary else ()
    if policy.combination == ASSET_FIRST and rank(row.own) >= 0:
        return (BY_ASSET,) if own else ()
    return tuple(side for side, met in ((BY_ASSET, own), (BY_PRIMARY_ASSET, primary)) if met)


def judge(
    policy: CriticalityPolicy, rows: Sequence[AssetLevels], *, named: str = "", context: str = ""
) -> CriticalityVerdict:
    """The rule on the assets of a signal, one of which must pass.

    *named*: the level of the primary assets the signal names that none of its assets supports; under ``asset_first``
    it counts only when no asset has a known level. *context*: the level of an owned domain or a risk scenario.
    """
    found: list[tuple[str, str]] = []
    if named and not (policy.combination == ASSET_FIRST and any(rank(r.own) >= 0 for r in rows)):
        rows = [*rows, AssetLevels(primary=named)]
    for row in rows:
        for side in _sides(policy, row):
            found.append((side, row.own if side == BY_ASSET else row.primary))
    if rank(context) >= rank(policy.asset_minimum):
        found.append((BY_CONTEXT, context))
    level = highest(level for _, level in found)
    sides = {side for side, _ in found}
    if {BY_ASSET, BY_PRIMARY_ASSET} <= sides:
        decided_by = BY_BOTH
    else:
        decided_by = next((side for side in (BY_ASSET, BY_PRIMARY_ASSET, BY_CONTEXT) if side in sides), "")
    own, primary = highest(r.own for r in rows), highest([named, *(r.primary for r in rows)])
    held_to_own = any(side != BY_PRIMARY_ASSET and found_level == level for side, found_level in found)
    return CriticalityVerdict(
        passed=bool(found),
        level=level,
        decided_by=decided_by,
        threshold=policy.primary_threshold if found and not held_to_own else policy.asset_minimum,
        by_primary=(BY_PRIMARY_ASSET, level) in found,
        own=own,
        primary=primary,
        own_met=rank(own) >= rank(policy.asset_minimum),
        primary_met=rank(primary) >= rank(policy.primary_threshold),
    )


def explain(policy: CriticalityPolicy, verdict: CriticalityVerdict) -> str:
    """The English line agents read of a signal *verdict* keeps out: what each side lacks."""

    def side(name: str, level: str, minimum: str, unknown: str) -> str:
        if not level:
            return unknown
        met = rank(level) >= rank(minimum)
        return f"{name} {level}, {'at or above' if met else 'below'} {minimum}"

    parts = [
        side("asset criticality", verdict.own, policy.asset_minimum, "asset criticality unknown"),
    ]
    if policy.combination == ASSET_FIRST and verdict.own and policy.primary_configured:
        parts.append("the asset's own level decides before its primary asset")
    elif policy.primary_configured and (policy.combination != BOTH or policy.primary_minimum):
        parts.append(
            side("primary asset criticality", verdict.primary, policy.primary_threshold, "no primary asset linked")
        )
    if policy.combination == BOTH and verdict.own_met and verdict.primary_met:
        parts.append("no single asset meets both minimums")
    return "; ".join(parts)


__all__ = [
    "ASSET_FIRST",
    "BOTH",
    "BY_ASSET",
    "BY_BOTH",
    "BY_CONTEXT",
    "BY_PRIMARY_ASSET",
    "CRITICALITY_ORDER",
    "EITHER",
    "AssetLevels",
    "CriticalityPolicy",
    "CriticalityVerdict",
    "explain",
    "highest",
    "judge",
    "rank",
]
