# SPDX-License-Identifier: Apache-2.0

"""The patch state of each member of a case."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import case_assets, case_flaw, inventory_rows, primary_assets, product_keys, running_reads
from app.services.ctem.assets import case_gate_products as ctem_case_gate_products


def member_states(
    label: str,
    fixed: str | list[str] | None,
    rows: Iterable[Mapping[str, Any]],
    flaw: Any = None,
    *,
    affected: bool = False,
) -> dict[str, ctem_case_gate_products.State]:
    """Per asset name key, the state of the product the gate names *label*, as ``patch_product_states`` (pure).

    #6757: with no fix known, the state ``defers`` to the member's other products, unless the gate proved the product
    at an *affected* version: it then carries ``affected_no_fix``.
    """
    matching = [r for r in rows if inventory_rows.row_matches(label, r)]
    packaged = {
        ctem_case_gate_products._key(r.get("name"))
        for r in case_flaw.newest_readings(matching)
        if ctem_case_gate_products.is_distribution_build(r.get("version"))
    }
    states = inventory_rows.patch_product_states(label, fixed, matching, flaw or case_flaw.NO_FLAW)
    for name, state in states.items():
        seen = state["seen"]
        if name in packaged:
            seen["status"], seen["status_reason"] = "not_comparable", ctem_case_gate_products.DISTRIBUTION_BUILD
        elif not seen.get("status"):
            seen["status"], seen["status_reason"] = "not_comparable", ctem_case_gate_products.FIX_NOT_KNOWN_FOR_PRODUCT
            seen["affected_no_fix" if affected else "defers"] = True
    return states


async def read_on_members(
    db: AsyncSession,
    case: Any,
    gate: ctem_case_gate_products.GateProducts,
    *,
    names: Iterable[str],
    products: Iterable[tuple[str, str | list[str]]],
    plan: Iterable[str],
    seen: Iterable[str],
    pinned: Mapping[str, str] | None = None,
    flaw: Any = None,
) -> list[tuple[str, str | list[str] | None, dict[str, ctem_case_gate_products.State]]]:
    """``(label, fix, states)`` of each product of *gate* on the members *names* of *case*.

    *products* is the case's fix map, *plan* the labels it was read under and *seen* the ids of the member assets
    that read found a product on. *pinned* are the members a device id decided, by name, each with its asset (#6688).
    *flaw* is what the sources state on the case (``case_flaw.CaseFlaw``).
    Raises when the inventory cannot be read.
    """
    members = list(dict.fromkeys(ctem_case_gate_products._key(n) for n in names if ctem_case_gate_products._key(n)))
    if not gate.labels or not members:
        return []
    found = await case_assets.lookup_names(db, case.organization_id, members)
    if found is None:
        raise RuntimeError("the inventory names of the case's members could not be read")
    # A member is read under the name its asset has today; the answer keeps the name the case knows it by.
    held: dict[str, Mapping[str, Any]] = {
        name: hit for name in members if (hit := found[0].get(name[:300])) is not None
    }
    if pinned:
        named = await ctem_case_gate_products._asset_names(db, case.organization_id, pinned.values())
        held.update({n: {"asset_id": a, "name": named[a]} for n, a in pinned.items() if n in members and a in named})
    if not held:
        return []
    # Two names of the case may be one asset: both get what is read on it.
    member_of: dict[str, list[str]] = {}
    for name, hit in held.items():
        member_of.setdefault(str(hit["asset_id"]), []).append(name)
    asset_names = sorted({ctem_case_gate_products._key(hit["name"]) for hit in held.values()})
    already, covered, pairs = set(seen), list(plan), list(products)
    #: Asset id -> the gate's labels the inventory lists on it.
    found_on: dict[str, set[str]] = {}
    out: list[tuple[str, str | list[str] | None, dict[str, ctem_case_gate_products.State]]] = []
    # #7547: a longer name is another product unless a source names it: the fix of the shorter one is not its own.
    sources, mapped = [*gate.named, *covered], [product for product, _fix in pairs]
    spoken = primary_assets.NamedProducts([*covered, *mapped])
    others = {
        label
        for label in gate.labels
        if (label in gate.others and label not in spoken)
        or ctem_case_gate_products.is_another_product(label, mapped, sources)
    }
    # An operating system is read on the assets' OS build, never as an installed product.
    installed = [label for label in sorted(gate.labels) if not product_keys.os_family_of(label)]
    async with db.begin_nested():
        read = await running_reads.asset_rows(db, case.organization_id, installed, names=asset_names, case_id=case.id)
    for label in installed:
        rows = read[label]
        for row in rows:
            if inventory_rows.row_matches(label, row):
                found_on.setdefault(str(row.get("asset_id")), set()).add(label)
        kept = [
            {**row, "name": name}
            for row in rows
            if not (
                str(row.get("asset_id")) in already and any(inventory_rows.row_matches(known, row) for known in covered)
            )
            for name in member_of.get(str(row.get("asset_id")), ())
        ]
        below = gate.labels[label]
        fixed = None if label in others else ctem_case_gate_products.fix_of(label, below, pairs, named=sources)
        affected = label in gate.affected and label not in others
        if states := await asyncio.to_thread(member_states, label, fixed, kept, flaw, affected=affected):
            out.append((label, fixed, states))
    # #6757: the products that have a fix first, so one that only defers never dates nor decides before them.
    out.sort(key=lambda read_one: read_one[1] is None)
    already |= {str(state["seen"]["asset_id"]) for _label, _fixed, states in out for state in states.values()}
    lost: dict[str, dict[str, datetime | None]] = {}
    for name, hit in held.items():
        asset = str(hit["asset_id"])
        # A hop cites the asset by its inventory name, which may not be the name the case knows it by.
        cited = {**gate.cited.get(ctem_case_gate_products._key(hit["name"]), {}), **gate.cited.get(name, {})}
        # An OS family stays on the device's record whatever is patched: a product read on the member answers it. So it
        # does for a product that is not the case's.
        labels = {
            label: at
            for label, at in cited.items()
            if label not in found_on.get(asset, ())
            and not (
                asset in already
                and (label in others or product_keys.os_family_of(label) or primary_assets.is_family_word(label))
            )
        }
        if labels:
            lost[name] = labels
    if not lost:
        return out
    ids = [str(held[name]["asset_id"]) for name in lost]
    async with db.begin_nested():
        read_at = await ctem_case_gate_products.software_read_at(db, case.organization_id, ids)
        listed = await ctem_case_gate_products._listed_on_records(db, case.organization_id, ids)
    for name, labels in lost.items():
        asset_id = str(held[name]["asset_id"])
        read = read_at.get(asset_id)
        for label, decided in labels.items():
            gone = read is not None and decided is not None and read > decided
            if not gone or ctem_case_gate_products._key(label) in listed.get(asset_id, ()):
                out.append(
                    (label, None, {name: ctem_case_gate_products.disagreement(asset_id, str(held[name]["name"]))})
                )
                break
    return out
