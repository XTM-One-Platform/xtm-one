# SPDX-License-Identifier: Apache-2.0

"""A listener of a source."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Listener:
    """One event that is a change in exposure."""

    provider: str
    #: The delivery's event key (``create``, ``issue_open_created``...); ``*`` matches any.
    event_keys: tuple[str, ...]
    #: The object type the event is about (OpenCTI STIX type); empty matches any.
    object_types: tuple[str, ...]
    trigger_path: str
    lens: str
    subject_kind: str
    #: The ``name`` of the source this row feeds when its provider has several on the path (#2436).
    source: str = ""
