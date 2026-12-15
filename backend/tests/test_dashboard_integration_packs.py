"""Dashboards an integration ships: checked when read, bound to the integration they are created from.

A shipped file (``app/data/integration_dashboards/<provider>.json``) reads its
provider's read tools through no integration of its own; creating it names
the integration in every ``integration`` source and writes an ordinary
dashboard through ``save_dashboard``. The catalog says which providers ship one.
"""

from __future__ import annotations

import copy
import json
import uuid
from types import SimpleNamespace

import pytest
from app.services import dashboard_integration_packs as packs
from app.services.integration_tools import PROVIDER_TOOLS
from app.services.tool_classification import definition_tool_type
from app.tools.base import CallableToolExecutor


def _document(provider: str = "abliteration") -> dict:
    return json.loads((packs.DASHBOARD_DIR / f"{provider}.json").read_text(encoding="utf-8"))


def test_every_shipped_file_is_read():
    files = sorted(p.stem for p in packs.DASHBOARD_DIR.glob("*.json"))
    assert files and sorted(packs.shipped_dashboards()) == files


@pytest.mark.parametrize("provider", sorted(p.stem for p in packs.DASHBOARD_DIR.glob("*.json")))
def test_a_shipped_dashboard_reads_only_its_provider_s_read_tools(provider):
    """A tool renamed or removed from the provider would leave a panel saying "integration unavailable"."""
    from app.api.v1.integration_catalog import (PROVIDER_CATALOG,
                                                build_dummy_token)

    assert provider in PROVIDER_CATALOG, "a shipped dashboard is named after a catalog provider"
    builder = PROVIDER_TOOLS[provider]
    definitions = {d.name: d for d in builder(build_dummy_token(provider), CallableToolExecutor())}
    for tool in packs.shipped_summary(provider)["tools"]:
        assert tool in definitions, f"{provider} has no tool {tool}"
        assert definition_tool_type(definitions[tool]) == "read", f"{tool} may change something"


def test_binding_names_the_integration_in_every_integration_source():
    integration_id = uuid.uuid4()
    bound = packs.bind(packs.shipped_dashboard("abliteration"), integration_id)
    sources = [s for s in bound["dataSources"].values() if s["type"] == "integration"]
    assert sources and {s["options"]["integration_id"] for s in sources} == {str(integration_id)}
    # The shipped template itself stays unbound.
    assert all(
        "integration_id" not in s["options"] for s in packs.shipped_dashboard("abliteration")["dataSources"].values()
    )


def test_a_source_of_one_installation_is_refused():
    document = _document()
    document["dataSources"]["run"] = {"type": "assignment", "options": {"assignment_id": str(uuid.uuid4())}}
    with pytest.raises(packs.IntegrationDashboardError, match="'run' is of type 'assignment'"):
        packs.check_shipped(document)


def test_a_shipped_dashboard_names_no_integration():
    document = _document()
    next(iter(document["dataSources"].values()))["options"]["integration_id"] = str(uuid.uuid4())
    with pytest.raises(packs.IntegrationDashboardError, match="names an integration"):
        packs.check_shipped(document)


def test_a_dashboard_reading_no_integration_is_refused():
    document = copy.deepcopy(_document())
    document["dataSources"] = {}
    document["visualizations"] = {}
    for layout in document["layout"]["layoutDefinitions"].values():
        layout["structure"] = []
    with pytest.raises(packs.IntegrationDashboardError, match="at least one source"):
        packs.check_shipped(document)


def test_the_catalog_says_which_providers_ship_one():
    summary = packs.shipped_summary("abliteration")
    assert summary["title"] and summary["visualization_count"] > 0
    assert packs.shipped_summary("openrouter") is None


async def test_creating_it_writes_an_ordinary_dashboard_bound_to_the_integration(monkeypatch):
    from app.services import custom_dashboards

    written: dict = {}

    async def _save(db, *, user_id, spec_payload, source, summary):
        written.update(user_id=user_id, spec=spec_payload, source=source, summary=summary)
        return SimpleNamespace(tags=[])

    monkeypatch.setattr(custom_dashboards, "save_dashboard", _save)
    integration = SimpleNamespace(id=uuid.uuid4(), provider="abliteration", name="Abliteration prod")
    user_id = uuid.uuid4()
    dashboard = await packs.create_from_integration(None, user_id=user_id, integration=integration)
    assert written["user_id"] == user_id and written["source"] == "manual"
    assert written["spec"]["title"].endswith("- Abliteration prod")
    assert {s["options"]["integration_id"] for s in written["spec"]["dataSources"].values()} == {str(integration.id)}
    assert dashboard.tags == ["integration", "integration:abliteration"]


async def test_an_integration_shipping_nothing_is_refused():
    integration = SimpleNamespace(id=uuid.uuid4(), provider="openrouter", name="OR")
    with pytest.raises(packs.IntegrationDashboardError):
        await packs.create_from_integration(None, user_id=uuid.uuid4(), integration=integration)
