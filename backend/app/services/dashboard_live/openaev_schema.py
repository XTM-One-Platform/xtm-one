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

"""What the source editor asks OpenAEV (``dashboard_platform_schema``), as its own widget editor does.

Its engine's base entities, their properties (``/api/engine/schemas``) as
filter keys and attributes, and the values of a key searched where its own
editor searches them. What the person typed travels as a URL parameter.
"""

from __future__ import annotations

from urllib.parse import quote

from . import LiveError, text
from ._http import request_json
from ._schema import MAX_ITEMS, option, options

#: The engine entities its widget editor offers (``FilterFieldBaseEntity``).
AEV_ENTITIES = ("expectation-inject", "finding", "asset", "vulnerable-endpoint", "inject", "scenario", "simulation")
#: Where each filter key's values are searched (``useSearchOptions``): ``(path, extra query parameters)``.
AEV_VALUE_ENDPOINTS: dict[str, tuple[str, dict[str, str]]] = {
    "base_simulation_side": ("simulations", {}),
    "base_scenario_side": ("scenarios", {}),
    "base_tags_side": ("tags", {}),
    "base_assets_side": ("endpoints", {"inputFilterOption": "ALL_INJECTS"}),
    "base_endpoint_side": ("endpoints", {"inputFilterOption": "ALL_INJECTS"}),
    "base_asset_groups_side": ("asset_groups", {"inputFilterOption": "ALL_INJECTS"}),
    "base_teams_side": ("teams", {"inputFilterOption": "ALL_INJECTS"}),
    "base_security_platforms_side": ("security_platforms", {}),
    "base_attack_patterns_side": ("attack_patterns", {}),
    "base_security_domains_side": ("domains", {}),
}


def _aev_prefix(client) -> str:
    return (
        f"{client.base_url}/api/tenants/{quote(client.tenant_id, safe='')}"
        if client.tenant_id
        else f"{client.base_url}/api"
    )


async def _aev_properties(client, entities: list[str]) -> list[dict]:
    params = [("classNames", e) for e in entities if e in AEV_ENTITIES]
    answer = await request_json(
        "GET",
        f"{_aev_prefix(client)}/engine/schemas",
        client.headers,
        params=params or None,  # type: ignore[arg-type]
        what="OpenAEV",
    )
    out = []
    for item in answer if isinstance(answer, list) else []:
        if not isinstance(item, dict) or not text(item.get("schema_property_name"), 100):
            continue
        values = [text(v, 100) for v in item.get("schema_property_values") or [] if text(v, 100)][:100]
        overrides = [text(o, 40) for o in item.get("schema_property_override_operators") or [] if text(o, 40)][:20]
        out.append(
            {
                "key": text(item["schema_property_name"], 100),
                "label": text(item.get("schema_property_label"), 120) or text(item["schema_property_name"], 100),
                "type": text(item.get("schema_property_type"), 40),
                "entity": text(item.get("schema_property_entity"), 60),
                "multiple": bool(item.get("schema_property_type_array")),
                "values": values,
                # Values searched in OpenAEV (``useSearchOptions``), and the operators it imposes on the key.
                "dynamic": bool(item.get("schema_property_has_dynamic_value")),
                "operators": overrides,
            }
        )
        if len(out) >= MAX_ITEMS:
            break
    return sorted(out, key=lambda p: (p["entity"], p["key"]))


#: The OpenAEV entities an entity input picks - a dashboard parameter's - and where they are searched.
AEV_PICKED_ENTITIES: dict[str, str] = {"simulation": "base_simulation_side", "scenario": "base_scenario_side"}


async def read(client, kind: str, params: dict) -> list[dict]:
    if kind == "entities":
        # A simulation or a scenario, as an OpenAEV dashboard parameter offers them (``/<type>s/options``).
        types = [t for t in params.get("types") or [] if t in AEV_PICKED_ENTITIES]
        if len(types) != 1:
            raise LiveError("unsupported")
        params = {**params, "key": AEV_PICKED_ENTITIES[types[0]]}
        kind = "labels" if params.get("ids") else "values"
    if kind == "entity_types":
        return [{"value": e, "label": e} for e in AEV_ENTITIES]
    if kind in ("filter_keys", "attributes"):
        return await _aev_properties(client, params.get("types") or [])
    key = params["key"]
    if key == "base_entity":
        return [{"value": e, "label": e} for e in AEV_ENTITIES]
    if key not in AEV_VALUE_ENDPOINTS:
        raise LiveError("unsupported")
    path, extra = AEV_VALUE_ENDPOINTS[key]
    url = f"{_aev_prefix(client)}/{path}/options"
    if kind == "values":
        answer = await request_json(
            "GET", url, client.headers, params={**extra, "searchText": params.get("search") or ""}, what="OpenAEV"
        )
    else:
        answer = await request_json("POST", url, client.headers, json_body=params["ids"], what="OpenAEV")
    return options(
        option(o.get("id"), o.get("label")) for o in (answer if isinstance(answer, list) else []) if isinstance(o, dict)
    )
