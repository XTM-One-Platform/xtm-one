# SPDX-License-Identifier: Apache-2.0

"""The sources whose signals fire a CTEM trigger path (#6760).

A provider declares here, when its package is imported, each trigger path it feeds: the
kind of source, the line the Signal sources page shows, whether it is on by default and
whether it measures weaknesses. ``app.services.ctem.signals.signal_sources`` builds the table of
the paths from these declarations and names no source.

Light on purpose (no service import), so any provider package can declare.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

#: What a finding of a provider opens there (#7485): the address its reader or its delivery sends with the finding
#: (``exposure_finding_page.ADDRESS_KEYS``), the page of the device it is on (the ``portal_route`` of the source
#: catalog), or nothing.
SENT_PAGE, DEVICE_PAGE, NO_PAGE = "sent", "device", "none"


@dataclass(frozen=True)
class SignalSource:
    """One way a provider fires one trigger path."""

    #: The trigger path (a key of ``source_paths.PATH_DESCRIPTIONS``).
    path: str
    #: How the signal arrives (``signal_sources.SOURCE_KINDS``). A ``pass`` declared here is the
    #: attack-surface pass, which reads the provider.
    kind: str
    #: What fires it, in English: a catalog key of the UI.
    event: str
    #: Tells apart two sources of one provider and kind on one path (#2436).
    name: str = ""
    #: False: records nothing until an administrator includes it (every source added since #2436).
    default_on: bool = True
    #: False: what it reads is no scan of a weakness, so it never counts as a measuring source (#5173).
    measures: bool = True
    #: What its page says it produces (a key of ``produced_items.ITEMS``), when the word of its path is not the
    #: right one (#7468). The sources of a provider on one path declare the same. Display only.
    produces: str = ""
    #: The kind its findings are stored under, when the kind of its path is not the right one (#7468).
    finding_kind: str = ""


@dataclass(frozen=True)
class ProviderSignals:
    """Everything one provider declares."""

    sources: tuple[SignalSource, ...]
    #: Product short names holding none of the provider key's words (``mde`` for ``defender``).
    aliases: tuple[str, ...] = ()
    #: The provider's place in the list of a path, lowest first; then by provider key.
    order: int = 1000
    #: The evidence events (``evidence.event``) whose ``assets`` are the identifiers of one device (#6306).
    one_device_events: tuple[str, ...] = ()
    #: The evidence events about one device whose signal is keyed on the id the source gives that device (#7484): the
    #: inventory holds the same id as the source record of the device.
    device_keyed_events: tuple[str, ...] = ()
    #: The module reading what a finding sits on when the evidence also holds the source's own ids (#6672): its
    #: ``read_subject(evidence)`` answers a ``finding_subject.FindingSubject``. Imported at the first read.
    finding_subject: str = ""
    #: The module reading the provider on the CTEM schedule (#6849): its ``READING`` is a
    #: ``services.ctem.sources.contract.SourceReading``, or its ``SCHEDULE`` a
    #: ``services.ctem.sources.schedule.ScheduledRead`` (#7208). Imported at the first pass.
    scheduled_read: str = ""
    #: The module read inside a background pass, to the deadline of the pass (#7208): its
    #: ``scheduled_pass(db, deadline=...)`` resumes at the next cycle where the deadline cut it.
    pass_read: str = ""
    #: The module run after each write of inventory assets, whatever their source (#7208): its
    #: ``evaluate(db, organization_id)`` never raises and leaves the commit to the caller.
    after_asset_writes: str = ""
    #: The module that reads the provider's webhook deliveries (#7208): its ``DELIVERIES`` is a
    #: ``services.ctem.signals.deliveries.SourceDeliveries``. Imported at the first delivery.
    deliveries: str = ""
    #: The module reading the cryptography the provider inventories, once a day (#7208): its
    #: ``read_crypto(token)`` answers a ``services.ctem.surface.crypto_sync.CryptoRead`` and never raises.
    crypto_read: str = ""
    #: The module reading the findings the provider lists per asset it scans (#7208): its ``FINDINGS`` is a
    #: ``services.ctem.sources.scanner_findings.ScannerReading``. Imported at the first sync.
    scanner_read: str = ""
    #: The module reading the provider's outside view for the attack-surface pass (#7208): its ``READER(credential)``
    #: is a ``services.ctem.surface.attack_surface.SurfaceReader``. Imported at the first pass.
    surface_read: str = ""
    #: The module reading the provider's repositories and their findings (#7208): its ``HOST`` is a
    #: ``services.inventory.connectors.code.CodeHost``. Imported at the first read.
    code_host: str = ""
    #: The module reading the devices that fail a control (#7208): its ``CONTROL`` is a
    #: ``services.source_control_reads.ControlReading``. Imported at the first control case that asks.
    control_members: str = ""
    #: The module that proves the activity of the provider's endpoint sensors (#7319): its ``ACTIVITY`` is a
    #: ``services.sensor_activity.ActivityReading``. Without one, a check-in is the sensor's activity.
    sensor_activity: str = ""
    #: What one of its findings opens (#7485): :data:`SENT_PAGE`, :data:`DEVICE_PAGE` or :data:`NO_PAGE`.
    finding_page: str = ""


#: Replaced, never changed in place: a reader keeps what it built while this object is the same.
_PROVIDERS: Mapping[str, ProviderSignals] = {}


def register_signal_sources(
    provider: str,
    *sources: SignalSource,
    aliases: tuple[str, ...] = (),
    order: int = 1000,
    one_device_events: tuple[str, ...] = (),
    device_keyed_events: tuple[str, ...] = (),
    finding_subject: str = "",
    scheduled_read: str = "",
    pass_read: str = "",
    after_asset_writes: str = "",
    deliveries: str = "",
    crypto_read: str = "",
    scanner_read: str = "",
    surface_read: str = "",
    code_host: str = "",
    control_members: str = "",
    sensor_activity: str = "",
    finding_page: str = "",
) -> None:
    """Declare the *sources* of *provider*. Idempotent (last wins)."""
    global _PROVIDERS
    signals = ProviderSignals(
        sources,
        aliases,
        order,
        one_device_events,
        device_keyed_events,
        finding_subject,
        scheduled_read,
        pass_read,
        after_asset_writes,
        deliveries,
        crypto_read,
        scanner_read,
        surface_read,
        code_host,
        control_members,
        sensor_activity,
        finding_page,
    )
    _PROVIDERS = {**_PROVIDERS, provider: signals}


def signal_sources() -> Mapping[str, ProviderSignals]:
    """Every declaration by provider; a new object after each registration."""
    return _PROVIDERS


def declared_finding_kind(provider: str, path: str) -> str:
    """The kind *provider* declares for its findings on *path* (#7468); empty: the kind of the path."""
    declared = _PROVIDERS.get((provider or "").strip().lower())
    if declared is None:
        return ""
    return next((s.finding_kind for s in declared.sources if s.path == path and s.finding_kind), "")


def attack_surface_sources() -> tuple[SignalSource, ...]:
    """The three paths the attack-surface pass feeds from any provider it reads."""
    return (
        SignalSource("new_exposure", "pass", "The attack-surface pass sees a declared asset answer on a new port"),
        SignalSource("stale_asset", "pass", "The attack-surface pass sees a name resolve to nothing or a host unseen"),
        SignalSource("surface_drift", "pass", "The attack-surface pass sees an undeclared host or a new port"),
    )
