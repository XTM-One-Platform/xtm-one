"""The CTEM-gated built-in groups in the Copilot modes (#6123).

Copilot runs no CTEM loop: no function of ``ctem``, ``signals`` or ``inventory``
is ever wired there (``offers_ctem_tools``, ``offers_inventory_tile``). So no
surface offers those groups in that mode, while the registry keeps them, an
agent already carrying one stays valid, and XTM One mode is unchanged.
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services import builtin_tool_release_notice as notice
from app.services.builtin_tool_catalog import (
    build_builtin_tool_catalog,
    withheld_ctem_groups,
    withhold_ctem_tools,
)
from app.services.builtin_tool_groups import BUILTIN_TOOL_GROUPS, builtin_tool_groups_payload
from app.services.builtin_tools import agent_builder
from app.services.builtin_tools.ctem import CTEM_GROUP, SIGNALS_GROUP, offers_ctem_tools
from app.services.builtin_tools.inventory_tile import INVENTORY_GROUP, offers_inventory_tile

CTEM_GATED = {CTEM_GROUP, SIGNALS_GROUP, INVENTORY_GROUP}


@pytest.fixture
def copilot(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "copilot")


@pytest.fixture
def xtm_one(monkeypatch):
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")


def test_the_registry_gates_exactly_the_groups_the_runtime_never_wires_in_copilot():
    assert {group.id for group in BUILTIN_TOOL_GROUPS if group.gate == "ctem"} == CTEM_GATED


def test_copilot_withholds_the_ctem_gated_groups_from_the_offered_catalog(copilot):
    from app.api.v1.settings import _offered_builtin_tool_catalog

    assert withheld_ctem_groups() == CTEM_GATED
    offered = _offered_builtin_tool_catalog()
    assert not CTEM_GATED & set(offered)
    payload = {entry["id"]: entry for entry in builtin_tool_groups_payload(offered)}
    for group_id in CTEM_GATED:
        assert payload[group_id]["offered"] is False
        assert payload[group_id]["functions"] == []
    # The runtime agrees: none of them is wired in this mode.
    every = list(CTEM_GATED)
    assert not offers_ctem_tools(every, CTEM_GROUP)
    assert not offers_ctem_tools(every, SIGNALS_GROUP)
    assert not offers_inventory_tile(every)


def test_xtm_one_mode_still_offers_the_three_groups(xtm_one):
    from app.api.v1.settings import _offered_builtin_tool_catalog

    assert withheld_ctem_groups() == frozenset()
    offered = _offered_builtin_tool_catalog()
    assert set(offered) >= CTEM_GATED
    payload = {entry["id"]: entry for entry in builtin_tool_groups_payload(offered)}
    for group_id in CTEM_GATED:
        assert payload[group_id]["offered"] is True
        assert payload[group_id]["function_count"] > 0


def test_withholding_leaves_every_other_group_untouched(copilot):
    catalog = build_builtin_tool_catalog(include_disabled=True)
    before = {key: list(value) for key, value in catalog.items() if key not in CTEM_GATED}
    after = withhold_ctem_tools(catalog)
    assert after == before


def test_the_agent_builder_stops_advertising_them_in_copilot_but_still_accepts_them(copilot):
    advertised = set(agent_builder._advertised_builtin_tool_ids())
    assert not CTEM_GATED & advertised
    # Validation reads the registry: an agent already carrying one still saves.
    assert set(agent_builder._VALID_BUILTIN_TOOL_IDS) >= CTEM_GATED


def test_the_agent_builder_advertises_them_in_xtm_one_mode(xtm_one):
    assert set(agent_builder._advertised_builtin_tool_ids()) >= CTEM_GATED


def test_the_release_notice_skips_a_group_copilot_does_not_offer(copilot):
    added = {"platform": ["request_integration_sign_in"], INVENTORY_GROUP: ["get_asset"], CTEM_GROUP: ["x"]}
    assert notice.offered_new_functions(added) == {"platform": ["request_integration_sign_in"]}


def test_the_release_notice_keeps_every_group_in_xtm_one_mode(xtm_one):
    added = {"platform": ["request_integration_sign_in"], INVENTORY_GROUP: ["get_asset"]}
    assert notice.offered_new_functions(added) == added
