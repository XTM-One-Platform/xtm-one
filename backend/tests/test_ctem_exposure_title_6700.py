# SPDX-License-Identifier: Apache-2.0

"""#6700: the title of a new-asset case says what was read on it, never an exposure nobody observed (pure)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.reporting.cases_view import surface_change
from app.services.ctem.scoping import exposure_title as titles
from app.services.ctem.scoping.fix_resolution import fix_of

ASSET_ID = "0d2c6f1e-7a55-4a39-9c7e-1b7f3f0c2a11"
LABEL = "New internet-facing host app.example.com (203.0.113.7) seen by OpenAEV nmap, 2026-12-08"
NEW = "Check new host app.example.com: no open port seen yet"


def _signal(evidence: dict[str, Any], **over: Any) -> Any:
    fields = {
        "id": "s-1",
        "trigger_path": "surface_drift",
        "lens": "outside",
        "subject_kind": "asset",
        "subject_ref": "app.example.com",
        "subject_label": "app.example.com: a host neither declared nor seen by an earlier pass",
        "source_provider": "shodan",
        "source_external_id": None,
        "evidence": evidence,
        "decision": {},
    }
    return SimpleNamespace(**{**fields, **over})


def _listed(category: str = "HOST", **evidence: Any) -> Any:
    facts = {
        "event": "asset_created",
        "asset_category": category,
        "internet_facing": True,
        "hostnames": ["app.example.com"],
        "display_label": True,
    }
    return _signal(
        {**facts, **evidence},
        subject_ref=f"openaev asset {ASSET_ID}",
        subject_label=LABEL,
        source_provider="openaev",
        source_external_id=ASSET_ID,
    )


def _host(ports: list[str], **evidence: Any) -> Any:
    return _signal({"source": "attack_surface", "baseline": "absent", "ports": ports, **evidence})


def _unknown() -> Any:
    return _signal({"event": "runzero_unknown_asset"}, source_provider="runzero", subject_label="app.example.com")


def _check(**over: Any) -> dict[str, Any]:
    return {"result": "failed", "conclusive": True, "source_mode": "active", **over}


@pytest.mark.parametrize(
    ("signal", "title"),
    [
        (_listed(), NEW),
        (_listed("WEB_APPLICATION"), "Check new web application app.example.com: no open port seen yet"),
        (_listed(hostnames=[]), "Check a new host: no open port seen yet"),
        (_listed(ports=["443/tcp"]), "Close the exposure of app.example.com: 443/tcp open"),
        (_listed(open_port_unnamed=True), "Close the exposure of app.example.com"),
        (_host([]), NEW),
        (_unknown(), "Check unknown asset app.example.com: only runZero knows it"),
        # A host a source saw answering, a new port and a TLS change keep the general title.
        (
            _host(["443/tcp"]),
            "Close the exposure of app.example.com: a host neither declared nor seen by an earlier pass",
        ),
        (
            _host(["443/tcp"], new_port="443/tcp"),
            "Close the exposure of app.example.com: a host neither declared nor seen by an earlier pass",
        ),
    ],
)
def test_a_case_opens_on_what_the_signal_records(signal: Any, title: str) -> None:
    fix = fix_of(signal)
    assert (fix.kind, fix.title) == ("close_exposure", title)
    assert ASSET_ID not in fix.title


@pytest.mark.parametrize(
    ("validations", "title"),
    [
        ([], NEW),
        ([_check(open_ports=["8443/tcp"])], "Close the exposure of app.example.com: 8443/tcp open"),
        ([_check()], "Close the exposure of app.example.com"),
        ([_check(source_mode=None, open_ports=["8443/tcp"])], "Close the exposure of app.example.com"),
        (
            # A conclusive passive check proves the exposure, as the page says; its port is still not said open.
            [_check(source_mode="passive", open_ports=["8443/tcp"], evidence_type="exposure")],
            "Close the exposure of app.example.com",
        ),
        (
            [_check(source_mode="passive", conclusive=False, evidence_type="exposure")],
            "Check new host app.example.com: exposure reported, not confirmed by an active check",
        ),
        # A failed detection test says a control missed, never that the asset is exposed.
        ([_check(evidence_type="validation")], NEW),
        (
            [_check(conclusive=False)],
            "Check new host app.example.com: exposure reported, not confirmed by an active check",
        ),
        ([_check(result="passed")], NEW),
    ],
)
def test_the_title_follows_the_checks_of_the_case(validations: list[Any], title: str) -> None:
    signal = _host([])
    subject = titles.subject_of(signal)
    assert subject is not None
    assert titles.title_of(subject, titles.reading_of(signal, validations=validations)) == title


def test_a_port_only_a_passive_source_reported_is_never_titled_open() -> None:
    signal, later = _host([]), _signal({"ports": ["443/tcp"], "new_port": "443/tcp"}, id="s-2")
    subject = titles.subject_of(signal)
    assert subject is not None
    passive = titles.title_of(subject, titles.reading_of(signal, members=[signal, later]))
    assert passive == "Check new host app.example.com: 443/tcp reported, not confirmed by an active check"
    # Once an active check read it, it is said open, once.
    read = titles.reading_of(signal, members=[signal, later], validations=[_check(open_ports=["443/tcp"])])
    assert titles.title_of(subject, read) == "Close the exposure of app.example.com: 443/tcp open"


def test_many_ports_are_counted() -> None:
    subject = titles.Subject("new host", "h")
    ports = ("22/tcp", "80/tcp", "443/tcp", "8080/tcp", "8443/tcp")
    assert (
        titles.title_of(subject, titles.Reading(open_ports=ports))
        == "Close the exposure of h: 22/tcp, 80/tcp, 443/tcp and 2 more open"
    )


def test_the_titles_written_before_are_recognised_from_the_signal() -> None:
    signal = _listed(openaev_message="[asset] app created")
    known = titles.platform_titles(signal, titles.reading_of(signal))
    assert {f"Close the exposure of {LABEL}", "Close the exposure of [asset] app created", NEW} <= known
    assert "Close the exposure of app.example.com before Friday" not in known
    # The label once the port was appended to it: the case was opened before.
    signal.subject_label = f"{LABEL}, open on 443/tcp"
    assert f"Close the exposure of {LABEL}" in titles.platform_titles(signal, titles.reading_of(signal))
    # A host a source saw answering keeps its general title.
    answering = _host(["443/tcp"])
    assert f"Close the exposure of {answering.subject_label}" not in titles.platform_titles(
        answering, titles.reading_of(answering)
    )


@pytest.mark.parametrize(
    ("path", "evidence", "change"),
    [
        ("surface_drift", {"event": "asset_created", "internet_facing": True}, "internet_facing_asset"),
        ("surface_drift", {"event": "asset_created", "internet_facing": "true"}, "internet_facing_asset"),
        ("surface_drift", {"event": "asset_created", "internet_facing": "false"}, "public_address_asset"),
        ("surface_drift", {"event": "asset_created", "internet_facing": False}, "public_address_asset"),
        ("surface_drift", {"event": "asset_created"}, None),
        ("surface_drift", {"event": "runzero_unknown_asset"}, "unknown_asset"),
        ("surface_drift", {"baseline": "absent"}, "new_host"),
        ("surface_drift", {"new_port": "443/tcp"}, "new_port"),
        ("surface_drift", {"crypto_change": "kex", "baseline": "absent"}, "tls_change"),
        ("surface_drift", {}, None),
        ("new_exposure", {"new_port": "443/tcp"}, None),
    ],
)
def test_the_page_is_told_what_changed(path: str, evidence: dict[str, Any], change: str | None) -> None:
    assert surface_change(path, evidence) == change


def test_every_change_served_has_its_sentence_on_the_page_in_every_language() -> None:
    root = Path(__file__).resolve().parents[2] / "frontend" / "src"
    source = (root / "pages/xtm-one/ctem/CaseAttentionNow.tsx").read_text(encoding="utf-8")
    block = source.split("const MISCONFIGURATION_WHY = {", 1)[1].split("} as const", 1)[0]
    sentences = dict(re.findall(r'^\s+(\w+): "([^"]+)",$', block, re.MULTILINE))
    served = {"internet_facing_asset", "public_address_asset", "unknown_asset", "new_host", "new_port", "tls_change"}
    assert served <= set(sentences)
    for language in ("en", "fr", "es", "ja"):
        catalog = json.loads((root / f"i18n/lang/{language}.json").read_text(encoding="utf-8"))
        assert not [s for s in sentences.values() if not catalog.get(s)], language
