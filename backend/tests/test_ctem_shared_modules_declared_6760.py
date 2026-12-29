# SPDX-License-Identifier: Apache-2.0

"""#6760: the shared CTEM modules treat a source by what it declares, never by its name.

An invented source, declared like a provider package does, gets the treatment the shipped
one has: its own ids are no host, its finding on one device lists no other host, its forks
are left out, its unknown asset is titled with its name, its data context is read. The same
values from a source that declares nothing keep the general rule.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from datetime import date
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from app.integrations import data_context as contexts
from app.integrations import signal_sources as registry
from app.integrations.signal_sources import register_signal_sources
from app.services.ctem.assets.finding_subject import FindingSubject, split_unmatched, subject_of
from app.services.ctem.assets.settled_devices import named_devices
from app.services.ctem.cases import data_context_loop as loop
from app.services.ctem.core.declared_signals import ONE_DEVICE_EVENTS, SUBJECT_READERS
from app.services.ctem.reporting.cases_view import surface_change
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping.exposure_title import opening_title
from app.services.ctem.signals import signal_sources as sources
from app.services.inventory.connectors import code
from app.services.organization import profile as oc

TODAY = date(2026, 12, 27)


def _read_subject(evidence: Mapping[str, Any]) -> FindingSubject:
    return FindingSubject(
        source="zeta",
        repositories=(str(evidence["repo"]).lower(),),
        ids=frozenset({"zt-77"}),
        repository_ids=frozenset({"zt-77"}),
    )


@pytest.fixture
def invented(monkeypatch: pytest.MonkeyPatch) -> None:
    """``zeta``, which declares everything, on the registries as the shipped providers left them."""
    sources.attack_surface_providers()  # every provider package is imported
    monkeypatch.setattr(registry, "_PROVIDERS", registry._PROVIDERS)
    module = ModuleType("tests_zeta_provider")
    module.read_subject = _read_subject  # type: ignore[attr-defined]

    async def open_data_context(_db: Any, integration: Any, token: str) -> Any:
        return SimpleNamespace(name=f"zeta over {integration.id} with {token}")

    module.open_data_context = open_data_context  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, module.__name__, module)
    register_signal_sources("zeta", one_device_events=("zeta_device_flaw",), finding_subject=module.__name__)
    monkeypatch.setattr(contexts, "_OPENERS", {**contexts._OPENERS, "zeta": module.__name__})


def _facts(provider: str, **over: Any) -> gate.SignalFacts:
    fields: dict[str, Any] = {
        "trigger_path": "code_flaw",
        "lens": "inside",
        "subject_kind": "software",
        "subject_ref": "left-pad",
        "source_provider": provider,
        "evidence": {},
    }
    return gate.SignalFacts(**{**fields, **over})


def _profile(*assets: dict[str, str]) -> oc.OrganizationProfile:
    return oc.parse_profile({"assets_exposure": [{"criticality": "high", **asset} for asset in assets]})


# ── What the shipped sources declare ──────────────────────────────────


def test_the_shipped_declarations_are_the_ones_the_modules_held() -> None:
    assert dict(ONE_DEVICE_EVENTS) == {"defender_device_vulnerability": "defender"}
    assert list(SUBJECT_READERS) == ["aikido"]
    assert list(contexts.data_context_openers()) == ["purview"]
    assert code.LEFT_OUT_DISCARDS_SIGNALS == code.ADVISORY_FORK_HOSTS == {"github"}


def test_the_aikido_reader_tells_the_ids_from_the_names() -> None:
    evidence = {
        "code_repo_name": "Acme/Portal",
        "container_repo_name": "portal-image",
        "source_entry": "code_repo_id:42 issue_id:9",
        "assets": ["Acme/Portal", "42", "portal-image", "57"],
    }
    assert subject_of("Aikido", evidence) == FindingSubject(
        source="aikido",
        repositories=("acme/portal",),
        bare_names=frozenset({"portal"}),
        image="portal-image",
        ids=frozenset({"42", "9", "57"}),
        repository_ids=frozenset({"42"}),
        digits_are_ids=True,
    )
    assert subject_of("github", evidence) is None and subject_of(None, evidence) is None
    empty = subject_of("aikido", None)
    assert empty is not None and empty.ids == frozenset()


# ── An invented source ────────────────────────────────────────────────


def test_an_invented_source_own_ids_are_no_host(invented: None) -> None:
    evidence = {"repo": "Acme/Portal", "assets": ["Acme/Portal", "zt-77", "ws-9"]}
    profile = _profile(
        {"name": "Portal", "external_id": "zt-77", "source": "zeta"},
        {"name": "Another", "external_id": "zt-77", "source": "eta"},
    )
    found = gate.resolve(profile, _facts("zeta", evidence=evidence))
    assert [a.name for a in found.assets] == ["Portal"]
    assert found.unmatched_assets == ["ws-9"]
    # A source that declares nothing keeps the general rule: every value may name an asset.
    general = gate.resolve(profile, _facts("eta", evidence=evidence))
    assert {a.name for a in general.assets} == {"Portal", "Another"}


def test_a_number_is_an_id_only_for_a_source_whose_ids_are_numbers() -> None:
    def left(*, digits: bool) -> list[str]:
        subject = FindingSubject(source="zeta", digits_are_ids=digits)
        return split_unmatched(subject, ["1234", "ws-9"], looked_up=(), matched=())[0]

    assert left(digits=True) == ["ws-9"]
    assert left(digits=False) == ["1234", "ws-9"]


@pytest.mark.parametrize(("event", "one"), [("zeta_device_flaw", True), ("eta_device_flaw", False)])
def test_an_event_declared_about_one_device_lists_no_other_host(invented: None, event: str, one: bool) -> None:
    evidence = {"event": event, "assets": ["ws-1", "ws-1-directory-name"]}
    found = gate.resolve(_profile({"name": "ws-1"}), _facts("eta", evidence=evidence))
    assert found.unmatched_assets == ([] if one else ["ws-1-directory-name"])
    assert named_devices("software", "left-pad", evidence).one is one


def test_an_invented_code_host_leaves_its_forks_out(monkeypatch: pytest.MonkeyPatch) -> None:
    fork = _facts("zeta", evidence={gate.REPOSITORY_FORK: True}, repositories_left_out=("fork",))
    advisory = _facts("zeta", evidence={"repository": "acme/portal-ghsa-4f2x-9q7m-p3hc"})

    def codes() -> list[Any]:
        return [gate.decide(_profile(), facts, today=TODAY).record["reason_code"] for facts in (fork, advisory)]

    assert codes() == ["subject_unresolved", "subject_unresolved"]
    monkeypatch.setattr(code, "LEFT_OUT_DISCARDS_SIGNALS", frozenset({"zeta"}))
    monkeypatch.setattr(code, "ADVISORY_FORK_HOSTS", frozenset({"zeta"}))
    assert codes() == ["repository_not_imported", gate.ADVISORY_FORK]
    assert "left out by the zeta asset sync" in gate.decide(_profile(), fork, today=TODAY).record["reason"]


def test_an_unknown_asset_is_titled_with_the_source_that_knows_it() -> None:
    def title(provider: str | None) -> str | None:
        signal = SimpleNamespace(
            trigger_path="surface_drift",
            lens="outside",
            subject_kind="asset",
            subject_ref="app.example.com",
            subject_label="app.example.com",
            source_provider=provider,
            source_external_id=None,
            evidence={"event": f"{provider}_unknown_asset"},
            decision={},
        )
        return opening_title(signal)

    assert title("runzero") == "Check unknown asset app.example.com: only runZero knows it"
    assert title("zeta") == "Check unknown asset app.example.com: only zeta knows it"
    assert title(None) == "Check unknown asset app.example.com: only one source knows it"
    assert surface_change("surface_drift", {"event": "zeta_unknown_asset"}) == "unknown_asset"


async def test_an_invented_data_context_is_read_with_the_token_of_the_caller(
    invented: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.v1 import helpers
    from app.services import integration_tools

    rows = [SimpleNamespace(id=n, provider="zeta") for n in ("i-1", "i-2")]
    asked: list[tuple[str, str, str | None]] = []

    async def visible(_db: Any, _user_id: str) -> Any:
        from sqlalchemy import true

        return true()

    async def token(_db: Any, integration_id: str, provider: str, user_id: str | None = None) -> str | None:
        asked.append((integration_id, provider, user_id))
        return None if integration_id == "i-2" else "t-1"

    class _Db:
        async def execute(self, _statement: Any) -> Any:
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: rows))

    monkeypatch.setattr(helpers, "integration_visible_filter", visible)
    monkeypatch.setattr(integration_tools, "_get_token", token)
    found = await loop.providers_for(_Db(), "u-1")  # type: ignore[arg-type]
    # The second integration gives the caller no token: it is not read.
    assert [p.name for p in found] == ["zeta over i-1 with t-1"]
    assert asked == [("i-1", "zeta", "u-1"), ("i-2", "zeta", "u-1")]
