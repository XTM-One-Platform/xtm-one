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

"""Application warning and error notices in a recording (issue #3390, slice 3).

A recording that shows the application's own warning or error notice (a
``DashboardNotice`` of variant ``error`` or ``warning`` in XTM One, which
carries ``data-notice-variant`` on its root) films a problem the audience was
never meant to see. Two guards:

- a browser profile's ``hide_app_notices`` option hides those notices in every
  take it records (:func:`with_notices_hidden`, a ``hide`` stylesheet present
  from each document's start);
- each step of a take logs the notices it left visible (``notices``,
  :data:`NOTICES_JS`), and the save check and the scene preview refuse a scene
  that shows one (:func:`notice_stretches`, the ``app_notice`` finding).
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

#: The notice variants a recording never shows.
NOTICE_VARIANTS = ("error", "warning")
#: Their stable selectors (the ``data-notice-variant`` attribute of the notice's root).
NOTICE_SELECTORS = tuple(f'[data-notice-variant="{variant}"]' for variant in NOTICE_VARIANTS)
#: The browser profile option that hides them in every take (``browser_options``).
HIDE_OPTION = "hide_app_notices"
#: Notices kept on one step's event.
MOST_NOTICES = 6

#: The visible notices of the page once a step played: ``[{variant, x, y, w, h}]`` in CSS pixels of the window.
NOTICES_JS = (
    "() => { const sel = "
    + json.dumps(", ".join(NOTICE_SELECTORS))
    + "; const found = []; for (const el of document.querySelectorAll(sel)) {"
    " const r = el.getBoundingClientRect(); const s = getComputedStyle(el);"
    " if (!(r.width > 0 && r.height > 0) || s.visibility === 'hidden' || s.display === 'none') continue;"
    " if (r.bottom <= 0 || r.top >= window.innerHeight) continue;"
    " found.push({ variant: el.getAttribute('data-notice-variant'), x: Math.round(r.x), y: Math.round(r.y),"
    " w: Math.round(r.width), h: Math.round(r.height) }); if (found.length >= "
    + str(MOST_NOTICES)
    + ") break; } return found; }"
)


def hides_notices(options: Mapping[str, Any] | None) -> bool:
    """Whether a browser profile's options ask its takes to hide the application's notices."""
    return str((options or {}).get(HIDE_OPTION) or "").strip().lower() in ("true", "1", "yes", "on")


def with_notices_hidden(script: Any) -> Any:
    """*script* (a ``TakeScript``) with :data:`NOTICE_SELECTORS` added to its ``hide`` selectors, once each."""
    hide = list(dict.fromkeys([*script.hide, *NOTICE_SELECTORS]))
    return script if hide == list(script.hide) else script.model_copy(update={"hide": hide})


def notices_record(read: Any) -> list[dict] | None:
    """A step's ``notices`` from :data:`NOTICES_JS` (*read*); ``None`` when it is no such answer or lists none."""
    if not isinstance(read, list):
        return None
    kept = []
    for item in read[:MOST_NOTICES]:
        if not isinstance(item, dict) or item.get("variant") not in NOTICE_VARIANTS:
            continue
        box = {key: item.get(key) for key in ("x", "y", "w", "h")}
        if all(isinstance(value, int | float) for value in box.values()):
            kept.append({"variant": item["variant"], **{key: round(float(v), 1) for key, v in box.items()}})
    return kept or None


def notice_stretches(events: Sequence[dict] | None, duration: float | None = None) -> list[dict]:
    """The stretches of a take showing an application notice: ``{step, t, variant, box}``, one per step that left
    one visible, from the moment it played (``ta``, else ``t0``) to the next step's start (else *duration*, else
    its own end)."""
    steps = [event for event in events or [] if isinstance(event, dict)]
    found: list[dict] = []
    for index, event in enumerate(steps):
        notices = event.get("notices")
        if not isinstance(notices, list) or not notices:
            continue
        start = next((float(event[key]) for key in ("ta", "t0") if isinstance(event.get(key), int | float)), None)
        if start is None:
            continue
        later = next(
            (float(e["t0"]) for e in steps[index + 1 :] if isinstance(e.get("t0"), int | float)),
            None,
        )
        end = later if later is not None else (float(duration) if duration else float(event.get("t1") or start))
        first = notices[0]
        found.append(
            {
                "step": event.get("step"),
                "t": [round(start, 3), round(max(end, start), 3)],
                "variant": first.get("variant"),
                "box": [first.get("x"), first.get("y"), first.get("w"), first.get("h")],
            }
        )
    return found


def notice_words(found: Sequence[dict], offset: float = 0.0) -> str:
    """``step 4 at 2.1-5.0 s of the scene: a warning notice at (24, 80) 1200x56``, each, ``; `` joined."""
    said = []
    for item in found:
        x, y, w, h = (round(float(v)) if isinstance(v, int | float) else "?" for v in item["box"])
        said.append(
            f"step {item['step']} at {item['t'][0] - offset:.1f}-{item['t'][1] - offset:.1f} s of the scene: "
            f"a{'n' if item['variant'] == 'error' else ''} {item['variant']} notice at ({x}, {y}) {w}x{h}"
        )
    return "; ".join(said)
