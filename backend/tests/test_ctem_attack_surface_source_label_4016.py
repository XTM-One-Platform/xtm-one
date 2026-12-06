# SPDX-License-Identifier: Apache-2.0

"""#4016: an attack surface signal names the providers that saw its host, by their product names."""

from __future__ import annotations

from app.services import ctem_attack_surface as surface
from app.services import ctem_signals


def test_a_host_one_provider_saw_names_that_provider_alone() -> None:
    source, keys = surface.signal_source(["censys"], "shodan+censys")
    assert source == "censys"
    assert keys == {ctem_signals.SOURCE_KEY_EVIDENCE: "censys:pass"}


def test_a_host_both_providers_saw_names_both_and_counts_under_each() -> None:
    source, keys = surface.signal_source(["shodan", "censys", "shodan"], "shodan+censys")
    assert source == "shodan+censys"
    assert keys[ctem_signals.SOURCE_KEY_EVIDENCE] == "shodan:pass"
    assert keys[ctem_signals.SOURCES_EVIDENCE] == ["shodan:pass", "censys:pass"]


def test_a_host_no_provider_is_named_for_falls_back_to_the_pass_providers() -> None:
    source, keys = surface.signal_source([], "shodan")
    assert source == "shodan"
    assert keys == {ctem_signals.SOURCE_KEY_EVIDENCE: "shodan:pass"}


def test_a_joined_key_reads_as_each_provider_name() -> None:
    """Signals stored with the pass's joined key read right without a migration or a re-raise."""
    assert ctem_signals.provider_name("shodan+censys") == "Shodan, Censys"
    assert ctem_signals.provider_name("shodan") == "Shodan"
    assert ctem_signals.provider_name("gti") == "Google Threat Intelligence"
    assert ctem_signals.provider_keys("shodan+censys") == ["shodan", "censys"]


def test_an_unknown_machine_key_is_title_cased_never_raw() -> None:
    assert ctem_signals.provider_name("attack_surface") == "Attack Surface"
    assert ctem_signals.provider_name("acme+shodan") == "Acme, Shodan"
    assert ctem_signals.provider_name("red team notes") == "red team notes"
    assert ctem_signals.provider_name("") == ""
