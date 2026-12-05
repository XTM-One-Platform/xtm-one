# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The event stream the runner relays to XTM One.

One event per stdout line, ``XTM-TRAINER-EVENT `` followed by a JSON object
carrying ``v`` (the protocol version) and ``type``. Every other line is log
output: the runner keeps a tail of it for the job page. The runner reads the
same prefix (``apps/runner/src/capabilities/training.rs``) and the backend the
same types (``backend/app/services/evaluation/training/events.py``): a change
here is a change of all three.
"""

from __future__ import annotations

import json
import math
import sys
import threading
from typing import Any, TextIO

EVENT_PREFIX = "XTM-TRAINER-EVENT "
PROTOCOL_VERSION = 1

#: Every event type the trainer emits.
EVENT_TYPES = frozenset(
    {
        "started",  # the run began: version, method, base model
        "phase",  # loading_model, preparing_data, training, saving
        "metric",  # one trainer log: train or eval values at a step
        "gpu",  # one sample of every visible GPU
        "artifact",  # the saved adapter
        "answer",  # one held-out entry answered, by the fine-tuned model or its base
        "finished",  # completed, cancelled or failed
    }
)

_lock = threading.Lock()


def _clean(value: Any) -> Any:
    """JSON-safe: NaN and infinities become null, tensors their Python value."""
    if hasattr(value, "item") and callable(value.item):
        try:
            value = value.item()
        except (TypeError, ValueError):
            return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def format_event(event_type: str, **fields: Any) -> str:
    """The line for one event, without the trailing newline."""
    if event_type not in EVENT_TYPES:
        raise ValueError(f"unknown event type {event_type!r}")
    body = {"v": PROTOCOL_VERSION, "type": event_type, **_clean(fields)}
    return EVENT_PREFIX + json.dumps(body, separators=(",", ":"), sort_keys=True)


def emit(event_type: str, stream: TextIO | None = None, **fields: Any) -> None:
    """Write one event and flush: the runner streams it as it comes."""
    line = format_event(event_type, **fields)
    out = stream or sys.stdout
    with _lock:
        out.write(line + "\n")
        out.flush()


def parse_event(line: str) -> dict[str, Any] | None:
    """The event a line carries, or ``None`` for a log line or a malformed one."""
    if not line.startswith(EVENT_PREFIX):
        return None
    try:
        body = json.loads(line[len(EVENT_PREFIX) :])
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("type") not in EVENT_TYPES:
        return None
    return body
