# SPDX-License-Identifier: Apache-2.0

"""The assets a signal names, and the distinct devices they are."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.services.ctem.core.folded_text import fold

#: The scope sources of a decision that name an asset of the inventory.
ASSET_SOURCES: tuple[str, ...] = ("asset", "asset_group")


#: Most asset names one signal, or a product's installs, give a case.
MAX_ASSETS = 1000


def _scope_names(signal: Any, kinds: tuple[str, ...]) -> list[str]:
    decision = getattr(signal, "decision", None)
    scope = decision.get("scope") if isinstance(decision, Mapping) else None
    sources = scope.get("sources") if isinstance(scope, Mapping) else None
    return [str(s.get("name") or "") for s in sources or () if isinstance(s, Mapping) and s.get("from") in kinds]


def _every_asset_name(signal: Any) -> list[str]:
    """:func:`asset_names` before its bound (pure)."""
    from app.services.ctem.assets.object_references import object_reference
    from app.services.ctem.assets.primary_assets import decision_assets
    from app.services.ctem.assets.subject_assets import subject_assets

    kind, ref = getattr(signal, "subject_kind", None), getattr(signal, "subject_ref", None)
    decision = getattr(signal, "decision", None)
    names = list(subject_assets(kind, ref, decision, getattr(signal, "evidence", None)))
    if kind == "asset" and object_reference(ref):
        names.extend(decision_assets(decision))
    names.extend(n for n in _scope_names(signal, ASSET_SOURCES) if not object_reference(n))
    return list(dict.fromkeys(k for k in map(fold, names) if k))


def asset_names(signal: Any) -> list[str]:
    """The asset names a signal names: its subject when it is an asset, then its scope's asset sources (pure).

    A subject that is an OpenAEV reference is the host it stands for (#6699): the assets the gate decision
    matched, else the one its evidence names.
    """
    return _every_asset_name(signal)[:MAX_ASSETS]


def case_signal_asset_names(signal: Any) -> list[str]:
    """The affected asset names a signal gives its case, as the case page reads them (pure, #5145).

    :func:`asset_names`, then the inventory assets the gate decision matched
    (:func:`~app.services.ctem.assets.primary_assets.decision_assets`: ``reconcile.assets`` and the proven chain
    hops), lower-cased. A Defender signal names its host there only: without them a case of one
    desktop was routed on every install of its product.
    """
    from app.services.ctem.assets.primary_assets import decision_assets

    decision = getattr(signal, "decision", None)
    matched = decision_assets(decision if isinstance(decision, dict) else {})
    names = [*asset_names(signal), *(fold(n) for n in matched)]
    return list(dict.fromkeys(n for n in names if n))[:MAX_ASSETS]


def case_signal_assets_cut(signal: Any) -> bool:
    """Whether a signal reaches more assets than :func:`case_signal_asset_names` lists (pure, #6705).

    Past :data:`MAX_ASSETS`, or when its gate decision kept only the first of its proven links
    (:func:`~app.services.ctem.assets.primary_assets.decision_assets_cut`): such a list never proves a case fixed.
    """
    from app.services.ctem.assets.primary_assets import decision_assets, decision_assets_cut

    decision = getattr(signal, "decision", None)
    if decision_assets_cut(decision):
        return True
    matched = {fold(n) for n in decision_assets(decision)}
    return len({*_every_asset_name(signal), *matched}) > MAX_ASSETS


@dataclass(frozen=True)
class Host:
    """One device a case affects (#6596): the names it is given, the first one first.

    *asset* is the one inventory asset its names are certain of, ``None`` for an ambiguous or an unknown
    name; *candidates* are every asset its names match.
    """

    names: tuple[str, ...]
    asset: Any = None
    candidates: tuple[Any, ...] = ()


@dataclass(frozen=True)
class AffectedHosts:
    """The distinct hosts a case affects (#5924): the unit of its title and of both sides of the owner ratio.

    *unreconciled* are the names that match several canonical assets.
    """

    hosts: tuple[Host, ...] = ()
    unreconciled: tuple[str, ...] = field(default_factory=tuple)

    @property
    def count(self) -> int:
        """How many distinct hosts the affected names name."""
        return len(self.hosts)


def affected_hosts(
    names: Sequence[str], assets_of_name: Mapping[str, Iterable[Any]], unknown: Collection[str] = ()
) -> AffectedHosts:
    """The distinct hosts of the affected *names* (pure, #5924, #6596).

    *assets_of_name* maps a name to the canonical inventory assets it matches. Names are one host only on
    a certain match: they match the same single asset (``host-a`` and ``host-a.corp.example``), or an
    ambiguous name has exactly one candidate the case names on its own
    (:func:`~app.services.ctem.assets.ambiguous_names.settle_ambiguous`, the rule of the case page's fold). Any other
    ambiguous name is a host of its own: it never joins two assets, nor another ambiguous name. *unknown* are
    the names of a device whose id the inventory does not hold: an ambiguous one stays a host of its own (#6688).
    """
    from app.services.ctem.assets.ambiguous_names import settle_ambiguous

    ordered = list(dict.fromkeys(n for n in names if n))
    found = {n: tuple(dict.fromkeys(assets_of_name.get(n, ()))) for n in ordered}
    certain = {n: (a[0], "") for n, a in found.items() if len(a) == 1}
    several = {n: [(asset, "") for asset in a] for n, a in found.items() if len(a) > 1}
    open_to = {n: hits for n, hits in several.items() if n not in unknown}
    certain.update(settle_ambiguous(ordered, certain, open_to))
    members: dict[tuple[str, Any], list[str]] = {}
    for name in ordered:
        key = ("asset", certain[name][0]) if name in certain else ("name", fold(name))
        members.setdefault(key, []).append(name)
    hosts = tuple(
        Host(
            tuple(group),
            value if kind == "asset" else None,
            tuple(dict.fromkeys(a for n in group for a in found[n])),
        )
        for (kind, value), group in members.items()
    )
    return AffectedHosts(hosts, tuple(several))
