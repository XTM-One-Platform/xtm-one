# SPDX-License-Identifier: Apache-2.0

"""The titles of the sensor coverage cases."""

from __future__ import annotations

import re
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.ctem_case import CtemCase
from app.services.ctem.cases import coverage_case, title_author
from app.services.ctem.core.system_actor import SYSTEM_ACTOR
from app.services.ctem.scoping import coverage_causes

if TYPE_CHECKING:
    from app.services.ctem.assets.case_devices import CaseDevices

#: #6682: why the platform rewrote a coverage title.
COVERAGE_RETITLED = "the devices the open members name"


#: #6682: the count that ends a coverage title.
_COUNTED_TITLE = re.compile(r" on (\d{1,9}) [a-z]+$")


def mixed_coverage_title(count: int) -> str:
    """``Restore coverage on <N> devices``: the title of a roll-up whose open members have several causes (#6682, pure)."""
    count = max(int(count), 1)
    return f"Restore coverage on {count} {'device' if count == 1 else 'devices'}"


def is_coverage_title(title: object, cause: tuple[str, str]) -> bool:
    """Whether the platform wrote *title* on a coverage roll-up keyed on *cause* (#6682, pure).

    The words of a cause (:func:`coverage_cause_title`) or of several (:func:`mixed_coverage_title`), with any
    count. Any other title was set by someone and is never replaced.
    """
    text_ = str(title or "")
    counted = _COUNTED_TITLE.search(text_)
    if counted is None:
        return False
    count = int(counted[1])
    return text_ == mixed_coverage_title(count) or any(
        text_ == coverage_causes.coverage_cause_title(provider, state, count)
        for provider in {cause[0], *coverage_causes.COVERAGE_SOURCE_NAMES}
        for state in {cause[1], *coverage_causes.COVERAGE_CAUSES}
    )


async def retitle_coverage_cause(
    db: AsyncSession,
    case: CtemCase,
    *,
    now: datetime,
    devices: CaseDevices | None = None,
    rolled_up: bool = False,
) -> None:
    """Bring the title of a coverage roll-up to the devices of its open members (#5587, #6497, #6682).

    The number is the ``open_asset_count`` of the case page (:mod:`app.services.ctem.assets.case_devices`). The words name
    the cause the open members share, none when they have several. Kept as it is: the title of any other case, a
    title someone set (its final device count follows apart, #6683), and any title while the devices cannot all be
    read (its count would go up and back). One ``title`` event per change, and the open decisions follow.

    *rolled_up*: the case has just become the roll-up of its cause, so its title still names one device. It is
    replaced unless someone set it, on the names as given when the inventory cannot be read; the next pass
    corrects the count.
    """
    keyed = coverage_case.cause_of_key(case.keys or [])
    if keyed is None:
        return
    if not is_coverage_title(case.title, keyed) and (not rolled_up or await title_author.title_set_by_someone(db, case)):
        return
    if devices is None:
        from app.services.ctem.assets.case_devices import case_devices

        devices = await case_devices(db, case)
    if not devices.countable and not rolled_up:
        return
    count = devices.open_count()
    if not count:
        return
    causes = {coverage_causes.coverage_cause(signal) for _issue, signal in devices.open_signals()}
    shared = next(iter(causes)) if len(causes) == 1 else None
    title = coverage_causes.coverage_cause_title(*shared, count) if shared is not None else mixed_coverage_title(count)
    from app.services.ctem.cases.patch_case_title import set_case_title

    await set_case_title(db, case, title, actor=SYSTEM_ACTOR, reason=COVERAGE_RETITLED, now=now)
