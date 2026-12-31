# SPDX-License-Identifier: Apache-2.0

"""The devices the checks of a case proved exposed, for the acceptance of its risk (#7465).

A case led by its checks may be opened by a signal about one server, then proven on three. The devices and what the
checks say of each are read off the asset table of the case (``case_asset_table.device_rows``), so the page, the close
and the acceptance agree: the newest conclusive check of a device decides, and a later pass takes it off this list.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.assets import case_check_evidence as evidence
from app.services.ctem.assets import object_references
from app.services.ctem.cases import case_asset_table
from app.services.ctem.core import folded_text
from app.services.ctem.risks import case_keys
from app.services.ctem.scoping import pending_events
from app.services.ctem.scoping.acceptance_cover import Proven

#: What an answer is refused with when the devices could not be read.
UNREAD = (
    "the devices of the case could not be read, so nothing says which ones a check proved exposed: answer again in a "
    "moment"
)
#: The scopes of a check whose names are devices, never groups.
_DEVICE_SCOPES = (None, "", "case_assets")


def _exposed(check: Mapping[str, Any] | None) -> bool:
    return bool(check) and check["result"] == evidence.FAILED and not check["test"]  # type: ignore[index]


def _references(validations: Any) -> dict[str, set[str]]:
    """Per inventory asset, the object references its sources give a signal about it (pure)."""
    out: dict[str, set[str]] = {}
    for entry in validations:
        for asset in entry.get("assets") or ():
            if not isinstance(asset, Mapping) or not asset.get("asset_id"):
                continue
            for source in asset.get("source_ids") or ():
                ref = f"{source.get('source') or ''} {object_references.ASSET} {source.get('external_id') or ''}"
                if object_references.object_reference(folded_text.fold(ref)) is not None:
                    out.setdefault(str(asset["asset_id"]), set()).add(folded_text.fold(ref))
    return out


def _named_alone(validations: Any) -> dict[str, str]:
    """The devices the proving checks name that the inventory does not hold: folded name to name (pure)."""
    out: dict[str, str] = {}
    for entry in validations:
        if not evidence.proves_exposure(entry) or entry.get("scope") not in _DEVICE_SCOPES:
            continue
        said = [v.get("asset") for v in entry.get("running_versions") or () if isinstance(v, Mapping)]
        said += [*(entry.get("unresolved") or ()), *(entry.get(evidence.CHECKED_ASSETS) or ())]
        for name in said:
            if key := folded_text.fold(name):
                out.setdefault(key, " ".join(str(name).split()))
    return out


def _keys(kind: str, subjects: Iterable[str]) -> tuple[str, ...]:
    """The case keys of a signal about each of *subjects*, as ``fix_resolution.fix_of`` writes them (pure)."""
    return tuple(pending_events.bounded_key(f"{kind}:asset/{case_keys.norm(subject)}") for subject in subjects)


async def of_case(db: AsyncSession, case: Any) -> list[Proven] | None:
    """The devices of *case* whose newest conclusive check proved the exposure; ``None`` when they cannot be read."""
    kind = str(case.remediation_kind or "")
    validations = [v for v in case.validations or () if isinstance(v, Mapping)]
    if case.demo or kind not in evidence.CHECK_KINDS or not any(map(evidence.proves_exposure, validations)):
        return []
    devices = await case_asset_table.device_rows(db, case)
    if devices is None:
        return None
    references, known = _references(validations), {name for device in devices for name in device.names}
    out: list[Proven] = []
    for device in devices:
        if not _exposed(device.row.get("check")):
            continue
        own = folded_text.fold(device.name)
        named = [own, *sorted(device.names - {own})]
        names = [n for n in named if object_references.object_reference(n) is None] or named
        given = tuple(sorted({*references.get(str(device.asset_id), ()), *(set(named) - set(names))}))
        out.append(
            Proven(
                name=device.name,
                names=tuple(names),
                asset_id=device.asset_id,
                references=given,
                keys=_keys(kind, (*names, *given)),
            )
        )
    alone = {key: name for key, name in _named_alone(validations).items() if key not in known}
    for key, name in alone.items():
        # Only a check that names the device speaks for it: a count of the whole case proves no device of its own.
        check = evidence.check_of(
            validations, {"name": name}, kind=kind, total=sys.maxsize, case_names=[*known, *alone]
        )
        if _exposed(check):
            out.append(Proven(name=name, names=(key,), keys=_keys(kind, (key,))))
    return out


__all__ = ["UNREAD", "of_case"]
