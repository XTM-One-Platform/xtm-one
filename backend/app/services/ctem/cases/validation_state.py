# SPDX-License-Identifier: Apache-2.0

"""The validation window of a case."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


#: The object type of a caseless window event: readers holding a CTEM right hear it.
SIMULATION_OBJECT = "openaev_simulation"


#: Off in the unit suite (tests/conftest.py), whose OpenAEV fakes record every request; the tests of
#: this module turn it back on.
ACTIVE = True


def window_key(simulation_id: str) -> str:
    return f"ctem:validation-window:{simulation_id}"


async def read_window(simulation_id: str) -> dict[str, Any] | None:
    """The window declared for *simulation_id*, ``None`` when none is kept. Never raises."""
    if not ACTIVE or not simulation_id:
        return None
    try:
        from app.core.redis import redis_client

        raw = await (await redis_client()).get(window_key(simulation_id))
    except Exception:
        logger.warning("CTEM validation window of %s not read", simulation_id, exc_info=True)
        return None
    try:
        window = json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None
    return window if isinstance(window, dict) else None


def finish_data(window: Mapping[str, Any], finished_at: datetime) -> dict[str, Any]:
    """The window fields ``ctem_case.validation_finished`` carries, so a listener closes what it opened."""
    return {
        "simulation_id": window.get("simulation_id"),
        "scenario_id": window.get("scenario_id"),
        "assets": list(window.get("assets") or []),
        "started_at": window.get("started_at"),
        "finished_at": finished_at.isoformat(),
    }


def caseless_data(window: Mapping[str, Any]) -> dict[str, Any]:
    """The payload routing of a caseless window event (no case: CTEM readers hear it)."""
    return {
        "case_id": None,
        "vertical": "cyber",
        "object_type": SIMULATION_OBJECT,
        "object_id": str(window.get("simulation_id") or ""),
        "participant_agent_ids": [],
    }
