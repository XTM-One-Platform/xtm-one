# SPDX-License-Identifier: Apache-2.0

"""#4013 / #4016: an attack surface signal names the providers that saw its host, never the pass's joined key."""

from __future__ import annotations

from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.surface import attack_surface as surface


def test_a_host_one_provider_saw_names_that_provider_alone() -> None:
    source, keys = surface.signal_source(["censys"], "shodan+censys")
    assert source == "censys"
    assert keys == {ctem_signals.SOURCE_KEY_EVIDENCE: "censys:pass"}


def test_a_host_both_providers_saw_names_both_and_counts_under_each() -> None:
    source, keys = surface.signal_source(["shodan", "censys", "shodan"], "shodan+censys")
    assert source == "shodan+censys"
    assert ctem_signals.provider_keys(source) == ["shodan", "censys"]
    assert keys[ctem_signals.SOURCE_KEY_EVIDENCE] == "shodan:pass"
    assert keys[ctem_signals.SOURCES_EVIDENCE] == ["shodan:pass", "censys:pass"]


def test_a_host_no_provider_is_named_for_falls_back_to_the_pass_providers() -> None:
    source, keys = surface.signal_source([], "shodan")
    assert source == "shodan"
    assert keys == {ctem_signals.SOURCE_KEY_EVIDENCE: "shodan:pass"}
