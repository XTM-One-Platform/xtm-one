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

"""The advisories an author dismissed: seen, and kept on purpose (issue #3357).

A video's ``quality.dismissed`` lists ``{kind, scene_id}`` pairs: a ``pace``
or ``demo_*`` advisory the author keeps (a long demo take kept whole, a still
stretch they want). The save stamps each pair with the scene's signature
(:func:`stamp`): its take or media, its trims, its speed, its length and its
narration as they were when it was dismissed. The quality check leaves a
dismissed advisory out (:class:`Dismissed`) while its scene still has that
signature; a scene changed since brings the advisory back if it still applies.

Only advice is dismissible: a ``dense`` or ``overloaded`` finding - one the
audience would see go wrong, which holds the render - is never left out, and
the spec refuses any other kind (``spec.DismissedFinding``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

#: The fields of a scene whose change changes what its advisories measured.
_SIGNED_FIELDS = ("type", "take_id", "clip_id", "file_id", "trim_start", "trim_end", "speed", "duration", "narration")


def scene_signature(scene: Mapping[str, Any] | None) -> str:
    """What *scene* (an authored scene) was, as far as its advisories go: a short hash of its take or media, its
    trims, its speed, its length and its narration."""
    fields = {key: (scene or {}).get(key) for key in _SIGNED_FIELDS}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _scenes(spec: Mapping[str, Any] | None) -> dict[str, Mapping[str, Any]]:
    return {
        str(scene.get("id")): scene
        for scene in (spec or {}).get("scenes") or []
        if isinstance(scene, Mapping) and scene.get("id")
    }


def _dismissed(spec: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    quality = (spec or {}).get("quality")
    entries = quality.get("dismissed") if isinstance(quality, Mapping) else None
    return [entry for entry in entries or [] if isinstance(entry, Mapping)]


def stamp(authored: dict[str, Any], previous: Mapping[str, Any] | None) -> dict[str, Any]:
    """*authored* (a validated authored spec) with each dismissal signed. A dismissal written without a signature
    is a new one: signed with its scene as it is now. One carrying a signature (the stored spec sent back) keeps
    the signature *previous* (the stored spec) holds for the same ``(kind, scene_id)``, so a scene edited in the
    same save brings its advisory back; a signature the author made up is never trusted. Duplicates are folded,
    the first kept."""
    entries = _dismissed(authored)
    if not entries:
        return authored
    kept = {(str(e.get("kind")), str(e.get("scene_id"))): e.get("signature") for e in _dismissed(previous)}
    scenes = _scenes(authored)
    signed: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        key = (str(entry.get("kind")), str(entry.get("scene_id")))
        if key in seen:
            continue
        seen.add(key)
        signature = (kept.get(key) if entry.get("signature") else None) or scene_signature(scenes.get(key[1]))
        signed.append({"kind": key[0], "scene_id": key[1], "signature": signature})
    return {**authored, "quality": {**authored["quality"], "dismissed": signed}}


class Dismissed:
    """The advisories of an authored spec the quality check leaves out."""

    def __init__(self, authored: Mapping[str, Any] | None) -> None:
        scenes = _scenes(authored)
        self._hidden = {
            (str(entry.get("kind")), str(entry.get("scene_id")))
            for entry in _dismissed(authored)
            # Unsigned (never saved through the studio's save) counts as the scene now.
            if entry.get("signature") in (None, scene_signature(scenes.get(str(entry.get("scene_id")))))
        }

    def hides(self, scene_id: str | None, kind: str, severity: str) -> bool:
        """Whether an advisory of *kind* on *scene_id* was dismissed and its scene is unchanged since; never a
        ``dense`` or ``overloaded`` finding."""
        return severity == "advisory" and scene_id is not None and (kind, scene_id) in self._hidden

    def __len__(self) -> int:
        return len(self._hidden)
