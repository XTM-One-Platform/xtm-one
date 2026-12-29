"""#2877: the Exposed layer counts the device inventory's evidence as well as OpenAEV findings.

Before, Exposed joined OpenAEV CVE findings only: no finding meant 0 exposed
and every exploitable vulnerability "not exposed", even on reachable
workstations the inventory shows running the vulnerable software.
"""

from __future__ import annotations

from typing import Any

from app.integrations.providers.opencti import posture_reads as octi_posture
from app.services.ctem.reporting import metrics_collector as collector
from app.services.ctem.reporting.funnel import LIVE, build_funnel
from app.services.inventory.exposed_products import proven_unreachable

_SPLIT = {"total": 28, "reachable": 28, "unreachable": 0, "unknown": 0, "endpoints": 28}
_STACK = [
    {"label": "Google Chrome", "product": "chrome", "vendor": "google", "cpe": ""},
    {"label": "Oracle Java", "product": "java", "vendor": "oracle", "cpe": ""},
]
_ROWS: tuple[list[Any], list[Any]] = ([{"name": "ws-01", "category": "endpoint"}], [])
_INPUTS = {"funnel_inputs": {"known": 4000, "exploitable": 30}}


def _wire(monkeypatch, *, by_cve, software_ids, counts=None):
    sent: list[list[tuple[str, list[str], dict | None]]] = []

    async def fake_aev(_base, _headers, _client):
        return by_cve

    async def fake_ids(_client, _base, _headers, _stack, _labels, _user):
        return software_ids

    async def fake_counts(_client, _base, _headers, specs, _user):
        sent.append(specs)
        return {key: (counts or {}).get(key, 0) for key, _t, _f in specs}

    monkeypatch.setattr(collector, "_aev_cve_assets", fake_aev)
    monkeypatch.setattr(collector, "_inventory_software_ids", fake_ids)
    monkeypatch.setattr(octi_posture, "_octi_multi_counts", fake_counts)
    return sent


async def _join(present, *, labels, aev=True):
    creds = {"opencti": ("https://octi", {}), "openaev": ("https://aev", {}) if aev else None}
    return await collector._exposed_join(
        creds, {"prioritization": dict(_INPUTS)}, present, _ROWS, None, "u1", stack=_STACK, inventory_labels=labels
    )


async def test_inventory_alone_makes_exposed_live_without_any_openaev_finding(monkeypatch):
    sent = _wire(monkeypatch, by_cve={}, software_ids=["sw-chrome", "sw-java"], counts={"exposed": 9, "observed": 9})
    out = await _join({"opencti", "openaev"}, labels=["Google Chrome", "Oracle Java"])
    assert out == {"exposed": 9, "observed": 9, "findings": 0, "inventory": 9}
    # One source: no per-source count is sent, the union is that source.
    assert [key for key, _t, _f in sent[0]] == ["exposed", "observed"]
    # The inventory filter rides on the layer's own filter: the software ids through a "has" relation.
    group = dict((key, f) for key, _t, f in sent[0])["exposed"]
    assert group["filters"][0]["key"] == ["regardingOf"]
    assert {"key": "id", "values": ["sw-chrome", "sw-java"]} in group["filters"][0]["values"]


async def test_the_union_counts_both_sources_and_keeps_each_split(monkeypatch):
    by_cve = {"CVE-2021-44228": [{"name": "srv-01"}]}
    sent = _wire(
        monkeypatch,
        by_cve=by_cve,
        software_ids=["sw-chrome"],
        counts={"exposed": 12, "observed": 12, "findings": 3, "inventory": 10},
    )
    out = await _join({"opencti", "openaev"}, labels=["Google Chrome"])
    assert out == {"exposed": 12, "observed": 12, "findings": 3, "inventory": 10}
    assert [key for key, _t, _f in sent[0]] == ["exposed", "observed", "findings", "inventory"]
    union = dict((key, f) for key, _t, f in sent[0])["exposed"]
    assert union["filterGroups"][0]["mode"] == "or" and len(union["filterGroups"][0]["filters"]) == 2


async def test_without_openaev_the_inventory_still_answers(monkeypatch):
    _wire(monkeypatch, by_cve=None, software_ids=["sw-java"], counts={"exposed": 4, "observed": 4, "inventory": 4})
    out = await _join({"opencti"}, labels=["Oracle Java"], aev=False)
    assert out is not None and out["exposed"] == 4 and out["inventory"] == 4


async def test_no_finding_read_and_no_inventory_evidence_is_never_a_zero(monkeypatch):
    _wire(monkeypatch, by_cve=None, software_ids=[])
    assert await _join({"opencti"}, labels=[], aev=False) is None


async def test_openaev_connected_but_unread_stays_not_available(monkeypatch):
    """A partial read could drop an exposed CVE: the join answers nothing rather than a low count."""
    _wire(monkeypatch, by_cve=None, software_ids=["sw-java"])
    assert await _join({"opencti", "openaev"}, labels=["Oracle Java"]) is None


def test_the_exposed_layer_carries_its_sources():
    funnel = build_funnel(
        known=4000,
        exploitable_known=30,
        reachability=_SPLIT,
        exposed=12,
        observed=12,
        exposed_sources={"findings": 3, "inventory": 10},
    )
    exposed = next(layer for layer in funnel["layers"] if layer["key"] == "exposed")
    assert exposed["state"] == LIVE and exposed["count"] == 12
    assert exposed["sources"] == {"findings": 3, "inventory": 10}
    assert funnel["needs_action"] == 12


def test_a_layer_without_sources_keeps_the_field_empty():
    funnel = build_funnel(known=4000, exploitable_known=30, reachability=_SPLIT, exposed=5, observed=5)
    exposed = next(layer for layer in funnel["layers"] if layer["key"] == "exposed")
    assert exposed["sources"] is None


def test_an_asset_proven_unreachable_brings_no_inventory_evidence():
    assert proven_unreachable("srv-db", {"internet_facing": {"value": "no"}}, []) is True
    assert proven_unreachable("ws-01", {"category": {"value": "endpoint"}}, []) is False
    # Unknown reachability stays in (rule 1).
    assert proven_unreachable("srv-x", {}, []) is False


def test_the_exposed_filter_is_the_union_under_the_layer_filter():
    layer = {"mode": "or", "filters": [{"key": ["x_opencti_cisa_kev"], "values": ["true"]}], "filterGroups": []}
    single = collector._exposed_filter(layer, ["CVE-1"], [])
    assert single == {"mode": "and", "filters": [{"key": ["name"], "values": ["CVE-1"]}], "filterGroups": [layer]}
    group = collector._exposed_filter(layer, ["CVE-1", "CVE-2"], ["sw-1"])
    assert group["mode"] == "and"
    either, kept = group["filterGroups"]
    assert either["mode"] == "or" and kept == layer
    assert either["filters"][0] == {"key": ["name"], "values": ["CVE-1", "CVE-2"]}
    assert collector._exposed_filter(layer, [], []) is None
