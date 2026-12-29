# SPDX-License-Identifier: Apache-2.0

"""#5629: every written form of a provider is stored and read under its integration's key and name.

An agent, a listener or an older build writes Defender as ``microsoft_defender_tvm``, ``ms-defender``,
``mde``, ``mdatp`` or "Microsoft Defender Vulnerability Management"; the configured source is the
integration Microsoft Defender XDR (key ``defender``). A signal is stored under that key, its dedupe key
keeps the written form (a source seen again under its old spelling is not counted twice), and every
reader names it "Microsoft Defender XDR". Pure.
"""

from __future__ import annotations

import pytest

from app.services.ctem.signals import signals as ctem_signals
from app.services.ctem.signals import version_card

DEFENDER_FORMS = [
    "defender",
    "microsoft_defender_tvm",
    "ms-defender",
    "mde",
    "mdatp",
    "Microsoft Defender Vulnerability Management",
    "microsoft defender vulnerability management",
    "microsoft_defender_xdr",
]


@pytest.mark.parametrize("form", DEFENDER_FORMS)
def test_every_defender_form_reads_the_integration(form: str) -> None:
    assert ctem_signals.canonical_provider(form) == "defender"
    assert ctem_signals.provider_name(form) == "Microsoft Defender XDR"
    assert version_card.reader_provider_name(form) == "Microsoft Defender XDR"


@pytest.mark.parametrize(
    ("written", "stored"),
    [
        ("manual", "manual"),
        ("Acme Scanner", "acme scanner"),
        ("opencti", "opencti"),
        ("opencti_feed", "opencti_feed"),
        ("shodan+censys", "shodan+censys"),
        ("shodan+microsoft_defender_tvm", "shodan+defender"),
        ("tenable_io", "tenable"),
        ("", ""),
    ],
)
def test_a_string_naming_no_integration_is_kept(written: str, stored: str) -> None:
    assert ctem_signals.canonical_provider(written) == stored


def test_an_unknown_provider_reads_as_written() -> None:
    assert ctem_signals.provider_name("acme_scanner") == "acme_scanner"
    assert ctem_signals.provider_name("shodan+microsoft_defender_tvm") == "Shodan, Microsoft Defender XDR"


def test_a_signal_is_stored_under_the_key_and_deduped_under_the_written_form() -> None:
    inp = ctem_signals.SignalInput(
        trigger_path="new_vulnerability",
        source_provider="microsoft_defender_tvm",
        subject_kind="vulnerability",
        subject_ref="CVE-2023-38180",
        source_external_id="lapt-fili-7618:CVE-2023-38180",
    )
    clean = ctem_signals.normalize(inp)
    assert clean.source_provider == "defender"
    assert clean.dedupe_key == "new_vulnerability:microsoft_defender_tvm:lapt-fili-7618:CVE-2023-38180"
