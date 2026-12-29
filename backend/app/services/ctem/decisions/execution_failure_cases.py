# SPDX-License-Identifier: Apache-2.0

"""The cases an execution failure is about."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

#: The payload key of an execution-failure item listing every case it hits (#5558).
CASE_IDS_KEY = "case_ids"


def uuid_text(value: object) -> str | None:
    try:
        return str(uuid.UUID(str(value).strip())) if value else None
    except (TypeError, ValueError, AttributeError):
        return None


def key_parts(correlation_key: object) -> tuple[str, str] | None:
    """(injector id, scope) of an execution-failure key, the scope empty in the former shape, else ``None``."""
    from app.agents.openaev_detection_desk import EXECUTION_FAILURE_PREFIX

    key = str(correlation_key or "").strip()
    if not key.startswith(EXECUTION_FAILURE_PREFIX):
        return None
    injector, _, scope = key[len(EXECUTION_FAILURE_PREFIX) :].partition(":")
    return (injector.strip(), scope.strip()) if injector.strip() else None


def payload_cases(payload: object) -> list[str]:
    """Every case a payload names: ``case_id``, ``ctem_case_id``, then the ``case_ids`` list, in order (#5558)."""
    if not isinstance(payload, Mapping):
        return []
    listed = payload.get(CASE_IDS_KEY)
    values = [payload.get("case_id"), payload.get("ctem_case_id"), *(listed if isinstance(listed, list) else [])]
    return list(dict.fromkeys(c for c in (uuid_text(v) for v in values) if c))


def failure_cases(correlation_key: object, payload: object) -> list[str]:
    """Every case an execution-failure item hits (#5558), the first one first, else ``[]``. Pure.

    One fault of one injector on one asset fails the validation of every case run on
    that asset: its payload lists them in ``case_ids`` next to ``case_id``.
    """
    return payload_cases(payload) if key_parts(correlation_key) is not None else []
