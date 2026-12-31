# SPDX-License-Identifier: Apache-2.0

"""The sources each trigger path reads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.integrations.signal_sources import ProviderSignals
from app.services.ctem.core.declared_signals import DeclaredView

#: The providers the evidence health pass reads (:func:`attack_surface_providers`: the other pass).
EVIDENCE_HEALTH_PROVIDERS: tuple[str, ...] = ("opencrq",)


def source_key(provider: str, kind: str, name: str = "") -> str:
    """The key of one source in ``signal_sources.excluded``: ``provider:kind``, ``provider:kind:name`` when named."""
    return f"{provider}:{kind}:{name}" if name else f"{provider}:{kind}"


def key_tuple(key: str) -> tuple[str, ...]:
    return tuple(key.split(":", 2))


@dataclass(frozen=True)
class Source:
    """One way a trigger path is fired; ``event`` is the English line the UI translates.

    ``name`` tells apart two sources of one provider and kind on one path (#2436);
    ``default_on`` false: the source records nothing until an administrator includes it.
    ``measures``: what it reads is a scan of a weakness (#5173), as its provider declares.
    ``produces``: what its page says it produces, when the word of its path is not the right one (#7468).
    """

    provider: str
    kind: str
    event: str
    name: str = ""
    default_on: bool = True
    measures: bool = False
    produces: str = ""

    @property
    def key(self) -> str:
        return source_key(self.provider, self.kind, self.name)


#: One plain sentence per path: what fires it, as the dialog says it.
PATH_DESCRIPTIONS: dict[str, str] = {
    "new_vulnerability": "A new or updated vulnerability that may affect what you run",
    "relevant_threat": "A threat actor, campaign or malware relevant to your sector or stack",
    "code_flaw": "A flaw in your code or dependencies, before it reaches production",
    "proven_exploitable": "A simulation proved an attack path to a critical asset",
    "new_exposure": "Something you own answers on the internet when it should not",
    "stale_asset": "An asset that no longer resolves or has not been seen for days",
    "surface_drift": "A host or port on your attack surface that nobody declared",
    "mitigation_regression": "A security control that used to block an attack no longer does",
    "control_decay": "Evidence that a control works is older than its re-test delay",
    "credential_leak": "A secret or an account of yours found in a leak",
    "third_party_event": "A report or incident naming a supplier or sub-processor you track",
    "blind_spot": "An asset that supports a risk scenario with no evidence at all",
}


#: The inventory evaluation of path 6 (#2642): XTM One's own records, on wherever XTM One runs.
INVENTORY_PASS: tuple[str, str] = ("xtm_one", "pass")


#: What XTM One and its own platforms feed, per path, each with its place among the providers'
#: (``ProviderSignals.order``). Every other provider declares its sources in its own package.
_OWN_SOURCES: dict[str, tuple[tuple[int, Source], ...]] = {
    "new_vulnerability": (
        (0, Source("opencti", "listener", "A vulnerability is created or updated, or linked to one of your assets")),
        (0, Source("opencti", "pir_playbook", "The PIR playbook flags a vulnerability in one of your PIRs")),
        (0, Source("opencti", "cases_reader", "The cases recompute reads a vulnerability on your inventory software")),
    ),
    "relevant_threat": (
        (0, Source("opencti", "listener", "An intrusion set, threat actor, campaign or malware is created or updated")),
        (0, Source("opencti", "pir_playbook", "The PIR playbook flags a threat in one of your PIRs")),
        (
            0,
            Source(
                "opencti",
                "listener",
                "An indicator is sighted in your data",
                name="indicator_sighting",
                default_on=False,
            ),
        ),
    ),
    "proven_exploitable": (
        (0, Source("openaev", "listener", "A finished simulation reached a high or very high criticality asset")),
        (0, Source("openaev", "cases_reader", "The cases recompute reads a CVE finding on one of your assets")),
    ),
    "new_exposure": (
        (0, Source("openaev", "listener", "A reachability assertion failed: a target that should not answer answers")),
        (
            0,
            Source(
                "openaev",
                "listener",
                "A finding is created on one of your assets",
                name="finding_created",
                default_on=False,
            ),
        ),
    ),
    "stale_asset": (
        (0, Source("openaev", "listener", "An asset turned stale in OpenAEV")),
        # #2642: the inventory as it stands, daily and at the resync of a purge (ctem_inventory_staleness).
        (
            155,
            Source(
                *INVENTORY_PASS, "The inventory evaluation finds an asset unseen past the threshold or no longer synced"
            ),
        ),
    ),
    "surface_drift": (
        (
            155,
            Source(
                "openaev",
                "listener",
                "An OpenAEV scan finds a new asset",
                name="asset_created",
                default_on=False,
            ),
        ),
    ),
    "mitigation_regression": ((0, Source("openaev", "listener", "A scenario's score degraded")),),
    "control_decay": tuple(
        (0, Source(p, "pass", "The evidence health pass finds evidence past its re-test delay"))
        for p in EVIDENCE_HEALTH_PROVIDERS
    ),
    "credential_leak": (
        (
            15,
            Source(
                "opencti",
                "listener",
                "An account or an email address of your domains is written by a leak source",
                produces="leaked_account",
            ),
        ),
    ),
    "third_party_event": (
        (0, Source("opencti", "listener", "A report or incident names one of your tracked organizations")),
    ),
    "blind_spot": (
        *(
            (0, Source(p, "pass", "The evidence health pass finds a supporting asset with no evidence"))
            for p in EVIDENCE_HEALTH_PROVIDERS
        ),
        # #3927 slice 4b: the daily inventory evaluation (ctem_sensor_coverage) finds a device no EDR sensor
        # reports. New after #2436 and mirrors no default-on source: off until an administrator includes it.
        (
            0,
            Source(
                *INVENTORY_PASS, "The inventory evaluation finds a device that no EDR sensor reports", default_on=False
            ),
        ),
    ),
}


def _path_table(declared: Mapping[str, ProviderSignals]) -> dict[str, tuple[Source, ...]]:
    """The sources of each path, by declared order then provider key; a provider keeps the order of its own (pure)."""
    rows = {path: list(_OWN_SOURCES.get(path, ())) for path in PATH_DESCRIPTIONS}
    for provider, signals in declared.items():
        for s in signals.sources:
            if s.path not in rows:
                # Never a KeyError: ``Mapping.get`` would swallow it and every path would read empty.
                raise ValueError(f"{provider} declares a signal source on an unknown trigger path: {s.path}")
            source = Source(
                provider,
                s.kind,
                s.event,
                name=s.name,
                default_on=s.default_on,
                measures=s.measures,
                produces=s.produces,
            )
            rows[s.path].append((signals.order, source))
    return {
        path: tuple(source for _order, source in sorted(row, key=lambda r: (r[0], r[1].provider)))
        for path, row in rows.items()
    }


#: The sources of each path. Keep in step with ``signal_listeners.LISTENERS``
#: (``test_ctem_signal_sources.py`` fails on a listener with no source row).
PATH_SOURCES: Mapping[str, tuple[Source, ...]] = DeclaredView(_path_table)


#: #7208: the module that reads each provider's webhook deliveries (``services/ctem/signals/deliveries``).
DELIVERY_READERS: Mapping[str, str] = DeclaredView(
    lambda declared: {p: signals.deliveries for p, signals in declared.items() if signals.deliveries}
)
