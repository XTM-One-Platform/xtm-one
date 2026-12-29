# SPDX-License-Identifier: Apache-2.0

"""The events of cases kept until the commit."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.models.ctem_case import CtemCase
from app.services.ctem.risks import case_events

#: Longest group name a roll-up title carries: the title keeps its never_measured tail.
GROUP_MAX = 150


@dataclass
class PendingEvents:
    """Platform events to raise after the caller's commit, in order.

    ``verticals`` names the verticals whose case membership changed (a case
    opened, a signal joined one): their cached viewer views are dropped after
    the commit, so the case shows on the board and its page at once instead of
    after the view TTL.
    """

    items: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)
    verticals: set[str] = field(default_factory=set)
    #: Live frames for the web app (``ctem_case_update``, CTEM-03-UI #892): ids and states only.
    frames: list[dict[str, str]] = field(default_factory=list)

    def add(self, name: str, data: dict[str, Any], event_id: str) -> None:
        self.items.append((name, data, event_id))

    def frame(self, case: CtemCase, event_kind: str, at: datetime) -> None:
        if getattr(case, "demo", False) and not getattr(case, "demo_live", False):
            # A frame goes to every active user's channel; a demo case (#3475) is read by administrators
            # alone. A copy gone live (#3528) refreshes its page as in production, on their channels only.
            return
        from app.services.ctem.core.loop_stream import ADMINS_ONLY, case_frame

        frame = case_frame(str(case.id), case.state, event_kind, at.isoformat())
        if getattr(case, "demo", False):
            frame[ADMINS_ONLY] = "1"
        self.frames.append(frame)


def bounded_key(key: str) -> str:
    """*key* within :data:`COLUMN_MAX`; a longer one keeps its head and a digest of the whole, so two keys stay apart."""
    if len(key) <= case_events.COLUMN_MAX:
        return key
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    return f"{key[: case_events.COLUMN_MAX - len(digest) - 1]}#{digest}"


def case_data(case: CtemCase) -> dict[str, Any]:
    """The payload of a case event: the case id and its routing, nothing else (#933).

    Severity, SLA, owner, risk scenarios, the signal and the validation stay on
    the case, read with ``get_ctem_case`` under the run's own view. The event
    reaches only subscribers whose run-as user sees the case
    (``platform_events.can_read_object``). A resolved case also carries its
    ``resolution_kind`` (#3979), so a subscriber filters on how it closed.
    """
    data: dict[str, Any] = {
        "case_id": str(case.id),
        "vertical": case.vertical,
        "state": case.state,
        "trigger_path": case.trigger_path,
        "object_type": "ctem_case",
        "object_id": str(case.id),
        "participant_agent_ids": [],
    }
    if case.state == "resolved":
        data["resolution_kind"] = getattr(case, "resolution_kind", None)
    return data


def event_id_of(name: str, case: CtemCase, marker: str) -> str:
    digest = hashlib.sha256(f"{name}\n{case.id}\n{marker}".encode()).hexdigest()[:32]
    return f"ctem-case-{digest}"
