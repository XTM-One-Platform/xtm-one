# SPDX-License-Identifier: Apache-2.0

"""Settling a name that several assets have."""

from __future__ import annotations

from collections.abc import Iterable, Mapping


def settle_ambiguous(
    names: Iterable[str],
    resolved: Mapping[str, tuple[str, str]],
    ambiguous: Mapping[str, list[tuple[str, str]]],
) -> dict[str, tuple[str, str]]:
    """The ambiguous names of one issue (#6306) or one case (#6596), settled on an asset it names itself (pure).

    A device's directory id two inventory records hold (two unreconciled records of one laptop) is
    ambiguous to the matcher; when exactly one of its candidates is an asset *names* already names
    with certainty, the id is that asset's, so it folds as its alias. Any other ambiguous name stays
    unresolved: never guessed. The one rule of the fold and of the host count
    (:func:`~app.services.ctem.assets.signal_assets.affected_hosts`).
    """
    listed = [str(n or "").strip() for n in names]
    own = {resolved[n][0]: resolved[n] for n in listed if n in resolved}
    out: dict[str, tuple[str, str]] = {}
    for name in listed:
        if name in resolved or name not in ambiguous:
            continue
        hits = {asset_id for asset_id, _ in ambiguous[name] if asset_id in own}
        if len(hits) == 1:
            out[name] = own[next(iter(hits))]
    return out
