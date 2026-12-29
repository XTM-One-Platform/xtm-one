# SPDX-License-Identifier: Apache-2.0

"""A related signal about the same finding as the one a test decides (#7007)."""

from __future__ import annotations

from app.services.ctem.scoping import scope_gate as gate


def echo(
    facts: gate.SignalFacts, signal_id: str = "s2", *, lens: str = "inside", verdict: str = ""
) -> gate.RelatedSignal:
    """Another signal about the finding of *facts*, seen through *lens*: it names what *facts* names."""
    assert facts.subject_kind != gate.DEVICE_KIND or gate.marks_of(facts).named, "the signal names no finding to share"
    return gate.RelatedSignal(
        id=signal_id,
        lens=lens,
        source_provider=facts.source_provider,
        verdict=verdict,
        trigger_path=facts.trigger_path,
        subject_label=facts.subject_label,
        source_external_id=facts.source_external_id,
        evidence=dict(facts.evidence),
    )
