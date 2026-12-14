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

"""#5222: a seeded persona that names a tool of a domain tile holds that tile.

The tools of the three tiles by domain (``signals``, ``inventory``, ``ctem``) are
offered only to an agent that holds the tile, or, for the signal and case tools,
to the seeded CTEM agents the slug lists name. A seeded persona citing one of
them while its agent holds neither would send the model to a tool it never has.
"""

from __future__ import annotations

import re
from typing import Any

from app.agents.builtin_agents import BUILTIN_AGENTS, CTEM_FLEET_TILES
from app.agents.seed import SEED_DATA_DIR
from app.services.builtin_tools.ctem_cases import CTEM_CASE_AGENT_SLUGS
from app.services.builtin_tools.ctem_signals import CTEM_SIGNAL_AGENT_SLUGS

_TOOL_CITATION = re.compile(r"`([a-z][a-z0-9_]{2,})`")


def _tile_tools() -> dict[str, set[str]]:
    from app.services.builtin_tool_catalog import build_builtin_tool_catalog

    catalog = build_builtin_tool_catalog(include_disabled=True)
    return {tile: {d["name"] for d in catalog.get(tile, [])} for tile in CTEM_FLEET_TILES}


def _persona_text(agent: dict[str, Any]) -> str:
    persona = agent.get("persona") or ""
    path = SEED_DATA_DIR / "agent_persona" / f"{persona}.md"
    return path.read_text(encoding="utf-8") if "\n" not in persona and path.is_file() else persona


def _offered_by_slug(tile: str, slug: str) -> bool:
    if tile == "signals":
        return slug in CTEM_SIGNAL_AGENT_SLUGS
    if tile == "ctem":
        return slug in CTEM_CASE_AGENT_SLUGS
    return False


def test_the_three_tiles_share_no_tool() -> None:
    tiles = _tile_tools()
    seen: dict[str, str] = {}
    twice = []
    for tile, names in tiles.items():
        assert names, f"tile {tile} offers no tool"
        for name in names:
            if name in seen:
                twice.append(f"{name}: {seen[name]} and {tile}")
            seen[name] = tile
    assert twice == []


def test_every_seeded_persona_naming_a_tile_tool_holds_its_tile() -> None:
    tiles = _tile_tools()
    owner = {name: tile for tile, names in tiles.items() for name in names}
    missing: list[str] = []
    for agent in BUILTIN_AGENTS:
        slug = agent["slug"]
        held = set(agent.get("builtin_tool_ids") or [])
        allowed = agent.get("builtin_allowed_tools") or {}
        denied = set(agent.get("tool_deny_list") or [])
        for name in sorted(set(_TOOL_CITATION.findall(_persona_text(agent)))):
            tile = owner.get(name)
            if tile is None:
                continue
            if name in denied:
                missing.append(f"{slug}: {name} denied")
            elif tile in held:
                scoped = allowed.get(tile)
                if scoped is not None and name not in scoped:
                    missing.append(f"{slug}: {name} outside its {tile} allow list")
            elif not _offered_by_slug(tile, slug):
                missing.append(f"{slug}: {name} needs the {tile} tile")
    assert missing == [], "\n".join(missing)
