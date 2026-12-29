# SPDX-License-Identifier: Apache-2.0

"""#4566: an OpenAEV signal links to the object it is about, never to the OpenAEV home."""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.openaev import deliveries as openaev
from app.services.ctem.signals import signal_listeners as listeners

BASE = "https://aev.example"


def _delivery(event: str, resource_type: str, resource_id: str, platform_url: str = BASE + "/") -> dict[str, Any]:
    return {
        "_openaev_event": {
            "event_type": event,
            "resource_type": resource_type,
            "resource_id": resource_id,
            "message": f"[{resource_type.lower()}] x created ({resource_id})",
            "platform_url": platform_url,
        }
    }


@pytest.mark.parametrize(
    ("kind", "resource_id", "expected"),
    [
        ("finding", "2ac96785", f"{BASE}/admin/findings/2ac96785"),
        ("FINDING", "f-1", f"{BASE}/admin/findings/f-1"),
        ("asset", "a-1", f"{BASE}/admin/assets/a-1"),
        ("scenario", "s-1", f"{BASE}/admin/scenarios/s-1"),
        ("simulation", "sim-1", f"{BASE}/admin/simulations/sim-1"),
    ],
)
def test_the_object_page_is_built_from_the_type_and_id(kind: str, resource_id: str, expected: str) -> None:
    assert openaev.openaev_object_url(BASE + "/", kind, resource_id) == expected


@pytest.mark.parametrize(
    ("base", "kind", "resource_id"),
    [
        (BASE, "payload", "p-1"),  # no detail route: no link, never the home
        (BASE, "", "x"),
        (BASE, "finding", ""),
        ("", "finding", "f-1"),
        ("javascript:alert(1)", "finding", "f-1"),
    ],
)
def test_no_page_means_no_link(base: str, kind: str, resource_id: str) -> None:
    assert openaev.openaev_object_url(base, kind, resource_id) == ""


def test_a_link_that_already_names_an_object_is_kept() -> None:
    url = f"{BASE}/admin/simulations/sim-1"
    assert openaev.openaev_object_url(url, "simulation", "sim-1") == url


def test_a_live_finding_delivery_links_to_the_finding() -> None:
    found = listeners.match("openaev", "finding_created", _delivery("finding_created", "FINDING", "f-9"))
    assert found is not None
    _, fields = found
    assert fields["evidence"]["platform_url"] == f"{BASE}/admin/findings/f-9"
