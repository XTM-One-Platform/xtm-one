# SPDX-License-Identifier: Apache-2.0

"""Where each CTEM trigger path gets its signals, and whether that source is bound (#1189).

The signal sources dialog of the command center (``dev-docs/ctem-signals.md``
section 2bis) lists, per trigger path, the sources that can fire it and whether
each is bound for the caller. Three kinds of source:

- ``listener``: an integration's webhook delivery a row of
  ``ctem_signal_listeners.LISTENERS`` maps to the path. Bound when an
  integration of that provider is connected and visible to the caller.
- ``pass``: a scheduled XTM One pass reading a provider (the attack-surface
  pass of CTEM-26, the evidence health pass of CTEM-28). Bound when the pass
  runs on a connected integration of the provider; ``off`` when the provider is
  connected but the pass is off or names none of its integrations (#1344: the
  evidence health pass runs by default on the single connected OpenCRQ
  integration, ``ctem_evidence_health.resolve_pass``).
- ``pir_playbook``: the OpenCTI PIR playbook (CTEM-05) delivering flagged
  entities through the OpenCTI listener.

A source XTM One provisions in its platform (:data:`PROVISIONED_PAIRS`: the
OpenCTI and OpenAEV listeners, the PIR playbook) is bound only when its objects
exist and the last check passed (#2434): an enabled platform signal source
(``services/ctem_platform_sources.py``) or, until the migration moves it, an
enabled assignment holding a provisioned trigger on that integration. A
connected integration alone never reads connected.

Each provider declares the paths it feeds in its own package
(``app.integrations.signal_sources``, #6760): this module builds the table and names
no source beyond XTM One's own platforms.

A path with no source at all is recorded by agents and the API only: it never
reads connected. No model call; read-only.

An administrator can take one connected source off one path without turning it
off for the others (#1445): ``signal_sources.excluded`` of the organization
profile names, per path, the excluded ``provider:kind`` keys. An excluded source
is not bound on that path (its status and the connected count follow) and the
recording points (:func:`excluded_sources`) record nothing from it there.

A path may hold several sources of one provider and kind (#2436): such a source
carries a ``name`` and its key is ``provider:kind:name``. A source added after
#2436 is off by default (``default_on`` false): it records nothing until an
administrator lists its key in ``signal_sources.included`` for that path, and
:func:`parse_excluded` folds every default-off source not included into the
excluded map, so each recording point keeps reading one map.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.signal_sources import ProviderSignals, signal_sources

if TYPE_CHECKING:
    from app.models.oauth_default import OAuthDefault

logger = logging.getLogger(__name__)

#: The providers the evidence health pass reads (:func:`attack_surface_providers`: the other pass).
EVIDENCE_HEALTH_PROVIDERS: tuple[str, ...] = ("opencrq",)

#: ``webhook``: a generic signed webhook source an administrator creates on one path
#: (``ctem_webhook_sources``, #2506); never in :data:`PATH_SOURCES`, read from its table.
#: ``cases_reader``: the scheduled cases recompute's reader of a provider's open issues (#2583 note of
#: 27 Nov 2026), its own source so the row lists it and its switch stops it.
#: ``sync``: the findings an asset sync of the provider reads with its devices (#3927, Defender
#: vulnerability management), recorded after the sync is saved; on as soon as the provider is connected.
SOURCE_KINDS: tuple[str, ...] = ("listener", "pass", "pir_playbook", "webhook", "cases_reader", "sync")
#: A path's status (#2436, Sam 26 Nov 2026): read from its sources' on/off state, never from the
#: integration connection alone: ``enabled`` (every source used on the path is on), ``partly_enabled``
#: (some are), then ``error``, ``not_set_up``, ``off``, ``not_connected`` and ``agents_api``.
PATH_STATUSES: tuple[str, ...] = (
    "enabled",
    "partly_enabled",
    "error",
    "not_set_up",
    "off",
    "not_connected",
    "agents_api",
)
#: The statuses of a path that records from at least one source.
LIVE_PATH_STATUSES: frozenset[str] = frozenset({"enabled", "partly_enabled"})


class BoundSources(set[tuple[str, str]]):
    """The ``(provider, kind)`` pairs bound for the caller, plus ``off``: the passes whose provider is connected but which do not run."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.off: set[tuple[str, str]] = set()
        #: Per trigger path, the ``(provider, kind)`` an administrator excluded from it (#1445).
        self.excluded: dict[str, set[tuple[str, ...]]] = {}
        #: The sources XTM One provisions whose provider is connected but which feed nothing yet (#2434).
        self.not_set_up: set[tuple[str, str]] = set()
        #: Per provisioned source, the integrations on which it is in error (#2434, UX round 1 on #2442).
        self.error: dict[tuple[str, str], int] = {}
        #: Per provisioned source in error, one entry per integration: its reason, last attempt and fix (#2637).
        self.error_details: dict[tuple[str, str], list[dict[str, Any]]] = {}
        #: The provisioned sources switched off after a refused enable for a missing setting (#2637):
        #: Not configured, never Error.
        self.not_configured: set[tuple[str, str]] = set()
        #: Per provider, the integrations a source of that provider reads (#2736): set by
        #: :func:`provider_integrations`, empty when the caller did not ask for them.
        self.integrations: dict[str, list[dict[str, Any]]] = {}
        #: Per source key, the integration ids an administrator took off that source (#2736).
        self.excluded_integrations: dict[str, set[str]] = {}


#: The integration id that stands for a provider's OAuth default app: the provider-level webhook
#: route delivers on it, with no integration of its own (#2736).
OAUTH_DEFAULT_INTEGRATION = "oauth_default"


def source_key(provider: str, kind: str, name: str = "") -> str:
    """The key of one source in ``signal_sources.excluded``: ``provider:kind``, ``provider:kind:name`` when named."""
    return f"{provider}:{kind}:{name}" if name else f"{provider}:{kind}"


def _key_tuple(key: str) -> tuple[str, ...]:
    return tuple(key.split(":", 2))


@dataclass(frozen=True)
class Source:
    """One way a trigger path is fired; ``event`` is the English line the UI translates.

    ``name`` tells apart two sources of one provider and kind on one path (#2436);
    ``default_on`` false: the source records nothing until an administrator includes it.
    ``measures``: what it reads is a scan of a weakness (#5173), as its provider declares.
    """

    provider: str
    kind: str
    event: str
    name: str = ""
    default_on: bool = True
    measures: bool = False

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

#: The fleet capabilities (``fleet_capability_slots.CAPABILITIES``) whose tools fire a
#: path, so a fleet without them says why the path is silent (#1434).
PATH_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "code_flaw": ("application_security", "source_code"),
    "credential_leak": ("application_security",),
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
            Source("opencti", "listener", "An account or an email address of your domains is written by a leak source"),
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


def _declared() -> Mapping[str, ProviderSignals]:
    """What each provider declares (``app.integrations.signal_sources``, #6760)."""
    from app.services import integration_tools  # noqa: F401  # imports every provider package, which registers

    return signal_sources()


class _DeclaredView[V](Mapping[str, V]):
    """A read-only table built from the providers' declarations at its first read, and again when one changes.

    Read lazily because a provider package may import a service that imports this module.
    """

    def __init__(self, build: Callable[[Mapping[str, ProviderSignals]], dict[str, V]]) -> None:
        self._build = build
        self._built: tuple[Mapping[str, ProviderSignals], dict[str, V]] | None = None

    def _table(self) -> dict[str, V]:
        declared = _declared()
        built = self._built
        if built is None or built[0] is not declared:
            self._built = built = (declared, self._build(declared))
        return built[1]

    def __getitem__(self, key: str) -> V:
        return self._table()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._table())

    def __len__(self) -> int:
        return len(self._table())


def _in_order(declared: Mapping[str, ProviderSignals]) -> list[str]:
    """The providers, by declared order then key (pure)."""
    return sorted(declared, key=lambda provider: (declared[provider].order, provider))


def _path_table(declared: Mapping[str, ProviderSignals]) -> dict[str, tuple[Source, ...]]:
    """The sources of each path, by declared order then provider key; a provider keeps the order of its own (pure)."""
    rows = {path: list(_OWN_SOURCES.get(path, ())) for path in PATH_DESCRIPTIONS}
    for provider, signals in declared.items():
        for s in signals.sources:
            if s.path not in rows:
                # Never a KeyError: ``Mapping.get`` would swallow it and every path would read empty.
                raise ValueError(f"{provider} declares a signal source on an unknown trigger path: {s.path}")
            source = Source(provider, s.kind, s.event, name=s.name, default_on=s.default_on, measures=s.measures)
            rows[s.path].append((signals.order, source))
    return {
        path: tuple(source for _order, source in sorted(row, key=lambda r: (r[0], r[1].provider)))
        for path, row in rows.items()
    }


#: The sources of each path. Keep in step with ``ctem_signal_listeners.LISTENERS``
#: (``test_ctem_signal_sources.py`` fails on a listener with no source row).
PATH_SOURCES: Mapping[str, tuple[Source, ...]] = _DeclaredView(_path_table)


#: #6306: the evidence events whose ``assets`` are the identifiers of one device, to the provider that writes each.
ONE_DEVICE_EVENTS: Mapping[str, str] = _DeclaredView(
    lambda declared: {event: provider for provider, signals in declared.items() for event in signals.one_device_events}
)

#: #6672: the module that reads what a finding of each provider sits on (``ctem_finding_subject``).
SUBJECT_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.finding_subject for p, signals in declared.items() if signals.finding_subject}
)

#: #6849: the module that reads each provider on the CTEM schedule (``services/ctem/sources/reads``).
SCHEDULED_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.scheduled_read for p, signals in declared.items() if signals.scheduled_read}
)

#: #7208: the module of each provider read inside a background pass, and of each one run after an asset write.
PASS_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.pass_read for p, signals in declared.items() if signals.pass_read}
)
ASSET_WRITE_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.after_asset_writes for p, signals in declared.items() if signals.after_asset_writes}
)
#: #7208: the module that reads each provider's webhook deliveries (``services/ctem/sources/deliveries``).
DELIVERY_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.deliveries for p, signals in declared.items() if signals.deliveries}
)
#: #7208: the module that reads the cryptography of each provider (``ctem_crypto_sync``), in the order the reads start:
#: the highest ``order`` first.
CRYPTO_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {
        p: signals.crypto_read
        for p, signals in sorted(declared.items(), key=lambda row: -row[1].order)
        if signals.crypto_read
    }
)
#: #7208: the module that reads the findings each scanner lists per asset (``ctem_scanner_findings``).
SCANNER_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.scanner_read for p, signals in declared.items() if signals.scanner_read}
)
#: #7208: the module that reads each provider's outside view (``ctem_attack_surface``), and each code host's
#: repositories and findings (``inventory/connectors/code``), by declared order then provider key.
SURFACE_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: declared[p].surface_read for p in _in_order(declared) if declared[p].surface_read}
)
CODE_HOSTS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: declared[p].code_host for p in _in_order(declared) if declared[p].code_host}
)
#: #7208: the module that reads the devices failing a control (``ctem_control_source_members``).
CONTROL_READERS: Mapping[str, str] = _DeclaredView(
    lambda declared: {p: signals.control_members for p, signals in declared.items() if signals.control_members}
)


def attack_surface_providers() -> tuple[str, ...]:
    """The providers the attack-surface pass reads: those declaring a ``pass`` source."""
    return tuple(p for p, signals in _declared().items() if any(s.kind == "pass" for s in signals.sources))


#: #4815: the subject prefix of a coverage gap that names a source as an inventory feed that is missing.
INVENTORY_SOURCE_SUBJECT = "inventory:source:"


#: #5161: product short names an agent writes for a signal provider that hold none of its key's words, as
#: each provider declares them. A vendor or product prefix or suffix around the key
#: (``microsoft_defender_tvm``, ``tenable_io``) is matched by :func:`signal_provider_key` without an alias.
SIGNAL_PROVIDER_ALIASES: Mapping[str, str] = _DeclaredView(
    lambda declared: {alias: provider for provider, signals in declared.items() for alias in signals.aliases}
)

_PROVIDER_SEPARATORS = re.compile(r"[^a-z0-9]+")


def signal_provider_key(name: str | None) -> str:
    """#5161: the :data:`PATH_SOURCES` provider key a provider name stands for, ``""`` when none (pure).

    The name is lower-cased and split on any separator; the key is the exact name, an alias of
    :data:`SIGNAL_PROVIDER_ALIASES`, or the longest run of its words that spells a key, with or without
    the separator (``microsoft_defender_tvm`` and ``ms-defender`` give ``defender``, ``sentinel_one``
    gives ``sentinelone``). A name holding no key's words gives ``""``.
    """
    words = [w for w in _PROVIDER_SEPARATORS.split(str(name or "").lower()) if w]
    if not words:
        return ""
    providers = {s.provider for sources in PATH_SOURCES.values() for s in sources}
    for size in range(len(words), 0, -1):
        for start in range(len(words) - size + 1):
            run = words[start : start + size]
            for candidate in ("_".join(run), "".join(run)):
                key = candidate if candidate in providers else SIGNAL_PROVIDER_ALIASES.get(candidate, "")
                if key in providers:
                    return key
    return ""


def signal_provider_named_as_inventory_gap(trigger_path: str, subject_ref: str | None) -> str:
    """#4815: the provider a ``blind_spot`` names as a missing inventory source when it is a signal source.

    A provider listed in :data:`PATH_SOURCES` feeds signals; "seen by that source, absent from the
    inventory" is not a coverage gap (owner ruling on #4815). The name in the subject is read through
    :func:`signal_provider_key`, so a vendor or product form of the key matches too (#5161).
    ``""`` for any other signal (pure).
    """
    if trigger_path != "blind_spot":
        return ""
    ref = str(subject_ref or "").strip().lower()
    if not ref.startswith(INVENTORY_SOURCE_SUBJECT):
        return ""
    return signal_provider_key(ref[len(INVENTORY_SOURCE_SUBJECT) :].split(":", 1)[0])


#: The paths a PIR playbook feeds (#2436), with the OpenCTI entity types its playbook delivers.
PIR_PATHS: dict[str, tuple[str, ...]] = {
    "new_vulnerability": ("Vulnerability",),
    "relevant_threat": ("Intrusion-Set", "Threat-Actor-Group", "Threat-Actor-Individual", "Campaign", "Malware"),
}

#: How each path's playbook reaches its entities (#2583 point 3): a threat is flagged in a PIR
#: itself; a vulnerability never is, so it arrives when a new relationship links it to a flagged
#: entity (``provision.pir_relation`` ``linked``, OpenCTI's ``create_rel``).
PIR_PATH_RELATIONS: dict[str, str] = {"new_vulnerability": "linked", "relevant_threat": "flagged"}

#: The OpenCTI ``pir_type`` values a path takes by default (#2436). OpenCTI offers threat PIRs today;
#: a vulnerability PIR type is matched by name as soon as OpenCTI offers one.
PIR_PATH_TYPES: dict[str, tuple[str, ...]] = {
    "new_vulnerability": ("VULNERABILITY",),
    "relevant_threat": ("THREAT_LANDSCAPE", "THREAT_ORIGIN", "THREAT_CUSTOM"),
}


def _of_path_type(path: str, pir_type: str) -> bool:
    wanted = PIR_PATH_TYPES.get(path, ())
    value = (pir_type or "").upper()
    return value in wanted or (path == "new_vulnerability" and "VULNERAB" in value)


def pir_selection(path: str, enabled: dict[str, str], chosen: dict[str, list[str]] | None) -> dict[str, Any]:
    """The PIRs the PIR playbook of *path* listens to (#2436). Pure.

    *enabled* maps each enabled PIR id to its OpenCTI ``pir_type``; *chosen* is
    ``signal_sources.pirs``. A path the administrator set takes its list (a PIR
    no longer enabled drops out; an empty list provisions nothing). Otherwise the
    PIRs of the path's type; when none is of that type, every enabled PIR, as
    before #2436, so no path goes silent on the upgrade. ``available`` lists the
    PIRs of the path's type, empty when OpenCTI offers none (the UI says so).
    """
    available = sorted(pid for pid, kind in enabled.items() if _of_path_type(path, kind))
    if chosen is not None and path in chosen:
        return {
            "pir_ids": [pid for pid in chosen[path] if pid in enabled],
            "available": available,
            "default": False,
        }
    return {"pir_ids": available or sorted(enabled), "available": available, "default": True}


def path_status(sources: list[dict[str, Any]]) -> str:
    """``agents_api`` with no source; ``error`` when a source is in error; ``enabled`` when every source
    used on the path (not taken off it) of a connected provider is on, ``partly_enabled`` when some are;
    ``not_set_up`` when a source of a connected provider is not set up; ``off`` when one is off; else
    ``not_connected``. One status per path, the one its sources say (UX round 1 on #2442, B1); never
    the integration connection alone (#2436, Sam 26 Nov 2026)."""
    if not sources:
        return "agents_api"
    if any(s.get("error_count") for s in sources):
        return "error"
    if any(s.get("bound") for s in sources):
        # The sources used here of a connected provider: a source taken off the path is a choice, and a
        # source of a provider with no integration here is a possible one, neither makes the path partial.
        used = [s for s in sources if not s.get("excluded") and (s.get("bound") or s.get("off") or s.get("not_set_up"))]
        return "enabled" if all(s.get("bound") for s in used) else "partly_enabled"
    if any(s.get("not_set_up") for s in sources):
        return "not_set_up"
    return "off" if any(s.get("off") for s in sources) else "not_connected"


def path_sources(path: str, bound: set[tuple[str, str]] | None) -> list[dict[str, Any]]:
    """The sources of *path* with their ``bound`` flag (``(provider, kind)`` in *bound*), ``off`` flag (in ``bound.off``)
    and ``excluded`` flag (in ``bound.excluded[path]``: an excluded source is never bound on the path, #1445)."""
    known = bound or set()
    off = getattr(bound, "off", None) or set()
    excluded = (getattr(bound, "excluded", None) or {}).get(path, set())
    not_set_up = getattr(bound, "not_set_up", None) or set()
    errors = getattr(bound, "error", None) or {}
    details = getattr(bound, "error_details", None) or {}
    not_configured = getattr(bound, "not_configured", None) or set()
    integrations = getattr(bound, "integrations", None) or {}
    excluded_integrations = getattr(bound, "excluded_integrations", None) or {}
    from app.services.ctem_signal_listeners import webhook_events

    out: list[dict[str, Any]] = []
    for s in PATH_SOURCES.get(path, ()):
        pair = (s.provider, s.kind)
        own = _key_tuple(s.key)
        events = webhook_events(s.provider, path, s.name) if s.kind == "listener" else []
        out.append(
            {
                "provider": s.provider,
                "kind": s.kind,
                # #2436: the key the profile names it by, its stable name and whether it is on by default.
                "key": s.key,
                "name": s.name,
                "default_on": s.default_on,
                "event": s.event,
                "bound": pair in known and own not in excluded,
                "off": pair not in known and pair in off,
                # A source XTM One provisions, its provider connected, switched on nowhere yet (#2434).
                "not_set_up": pair not in known and pair in not_set_up,
                # The integrations on which this provisioned source is in error (#2434).
                "error_count": int(errors.get(pair, 0)),
                # Per integration in error: its reason, last attempt and fix (#2637).
                "errors": list(details.get(pair, [])),
                # Switched off after a refused enable for a missing setting: Not configured, never Error (#2637).
                "not_configured": pair not in known and pair in not_set_up and pair in not_configured,
                "excluded": own in excluded,
                # Bound before the exclusion: an excluded source of a connected provider still reads connected.
                "available": pair in known,
                # The paths this source also feeds (a pass is organization-wide: one switch feeds them all).
                "also_feeds": [
                    other
                    for other, sources in PATH_SOURCES.items()
                    if other != path and any(o.key == s.key for o in sources)
                ],
                # #2736: each integration this source reads, by name, with its own state and switch.
                "integrations": [
                    {
                        **{k: v for k, v in i.items() if k not in ("webhooks", "read_gaps")},
                        "used": i["id"] not in excluded_integrations.get(s.key, set()),
                        # #6860: the webhooks XTM One made that do not send this source's events, and what its
                        # findings read could not read for it.
                        "incomplete_webhooks": incomplete_webhooks(i.get("webhooks") or [], events),
                        "managed_webhooks": len(i.get("webhooks") or []),
                        "read_gaps": (i.get("read_gaps") or {}).get(s.name, []) if s.name else [],
                    }
                    for i in integrations.get(s.provider, [])
                ],
                # #6860: the webhook events this source reads, and every one its provider's sources read together.
                "webhook_events": events,
                "provider_webhook_events": webhook_events(s.provider) if events else [],
            }
        )
    return out


def incomplete_webhooks(webhooks: list[dict[str, Any]], events: list[str]) -> list[dict[str, Any]]:
    """#6860: the *webhooks* that do not send every one of *events*, each with what it leaves out (pure)."""
    out = []
    for hook in webhooks:
        sent = set(hook["events"])
        if "*" not in sent and (missing := [e for e in events if e not in sent]):
            out.append({"hook_id": hook["hook_id"], "target": hook["target"], "missing": missing})
    return out


def managed_webhooks(integration: Any) -> list[dict[str, Any]]:
    """#6860: the webhooks XTM One made for *integration* itself (never an assignment's), as recorded at creation."""
    from app.core.security import decrypt_json

    try:
        extra = decrypt_json(integration.extra_config_enc) if integration.extra_config_enc else None
    except Exception:  # an unread configuration never stops the Sources page
        logger.debug("CTEM signal sources: managed webhooks not read", exc_info=True)
        return []
    return [
        {
            "hook_id": hook.get("hook_id"),
            "target": str(hook.get("repo") or ""),
            "events": [str(e) for e in hook.get("events") or []],
        }
        for hook in (extra.get("managed_webhooks") if isinstance(extra, dict) else None) or []
        if isinstance(hook, dict) and hook.get("target", "integration") == "integration"
    ]


def parse_excluded(profile: Any) -> dict[str, set[tuple[str, ...]]]:
    """The sources that record nothing per path: ``{path: {(provider, kind) or (provider, kind, name)}}``.

    ``signal_sources.excluded`` of a parsed profile, plus every default-off source (#2436)
    its ``signal_sources.included`` does not name for that path.
    """
    settings = getattr(profile, "signal_sources", None)
    raw = getattr(settings, "excluded", None) or {}
    included = getattr(settings, "included", None) or {}
    out: dict[str, set[tuple[str, ...]]] = {}
    for path, keys in raw.items():
        tuples = {_key_tuple(k) for k in keys if ":" in k}
        if tuples:
            out[path] = tuples
    for path, sources in PATH_SOURCES.items():
        on = set(included.get(path) or ())
        off = {_key_tuple(s.key) for s in sources if not s.default_on and s.key not in on}
        if off:
            out.setdefault(path, set()).update(off)
    return out


async def excluded_sources(db: AsyncSession, organization_id: Any) -> dict[str, set[tuple[str, ...]]]:
    """The sources excluded per path in the organization's current profile; ``{}`` on any read failure.

    Read by every system recording point (listeners, PIR playbook, the scheduled
    passes) before it records: an excluded source records nothing on that path.
    """
    from app.services.organization import profile as org_context

    try:
        routed = await routed_maps(db, organization_id)
        if routed is not None:
            return routed[0]
        version = await org_context.current_version(db, organization_id)
        return parse_excluded(await org_context.settings_profile(db, version))
    except Exception:  # a profile that cannot be read never stops a signal; a default-off source stays off
        return parse_excluded(None)


async def _default_apps(db: AsyncSession, providers: Sequence[str]) -> Sequence[OAuthDefault]:
    """The OAuth default apps of *providers* the provider-level webhook route delivers for."""
    from app.integrations.webhook_adapter import webhook_adapter
    from app.models.oauth_default import OAuthDefault

    served = [p for p in providers if webhook_adapter(p).shared_address]
    return (await db.execute(select(OAuthDefault).where(OAuthDefault.provider.in_(served)))).scalars().all()


async def connected_integration_ids(db: AsyncSession, providers: tuple[str, ...]) -> dict[str, set[str]]:
    """The platform's connected integration ids per provider, lower-case, OAuth default apps included."""
    out = {p: {str(i).lower() for i in v} for p, v in (await platform_connected_ids(db, providers)).items()}
    for default in await _default_apps(db, providers):
        out.setdefault(default.provider, set()).add(OAUTH_DEFAULT_INTEGRATION)
    return out


async def routed_maps(
    db: AsyncSession, organization_id: Any
) -> tuple[dict[str, set[tuple[str, ...]]], dict[str, set[str]]] | None:
    """The exclusion maps answered by the organization's routes and added sources (#4686 slice 2b-ii).

    ``None`` while the organization holds no route and no added source (the upgrade repair
    ``ctem-signal-routes-upgrade`` has not written them yet): the profile's lists stay in force until
    then. Once it holds rows, a source feeds a path only when routed there, and an integration feeds
    only when added, not paused and named by a route (:func:`ctem_signal_routes.maps_from_routes`).
    Until the old Paths panel is deleted (#4686 slice 3), what it switches off in the profile
    (``signal_sources.excluded``, ``excluded_integrations``) stays off too: the maps are the union, so
    no switch records more than before. *organization_id* ``None`` reads the primary organization.
    Raises on a read failure: the caller keeps its own fallback.
    """
    from app.services import ctem_added_sources as added
    from app.services import ctem_signal_route_store as store
    from app.services.ctem_signal_routes import maps_from_routes

    if organization_id is None:
        from app.services.organizations import get_primary

        primary = await get_primary(db)
        if primary is None:
            return None
        organization_id = primary.id
    routes = await store.load_routes(db, organization_id)
    sources = await added.load_sources(db, organization_id)
    if not routes and not sources:
        return None
    providers = tuple(sorted({s.provider for row in PATH_SOURCES.values() for s in row}))
    connected = await connected_integration_ids(db, providers)
    flags = {(ref.provider, ref.integration_id): paused for ref, paused in sources.items()}
    excluded, taken_off = maps_from_routes(routes, flags, connected)
    from app.services.organization import profile as org_context

    version = await org_context.current_version(db, organization_id)
    profile = await org_context.settings_profile(db, version)
    settings = getattr(profile, "signal_sources", None)
    for path, keys in (getattr(settings, "excluded", None) or {}).items():
        tuples = {_key_tuple(k) for k in keys if ":" in k}
        if tuples:
            excluded.setdefault(path, set()).update(tuples)
    for key, ids in parse_excluded_integrations(profile).items():
        taken_off.setdefault(key, set()).update(str(i).lower() for i in ids)
    return excluded, taken_off


async def excluded_for(db: AsyncSession, organization_id: Any, profile: Any) -> dict[str, set[tuple[str, ...]]]:
    """The path map of a pass handed its *profile*: the routes once written (:func:`routed_maps`), else the profile's.

    A routes read failure falls back to the profile's lists, so a pass never stops on it.
    """
    try:
        routed = await routed_maps(db, organization_id)
    except Exception:
        logger.warning("CTEM signal sources: routes not read, the profile's exclusions apply", exc_info=True)
        routed = None
    return routed[0] if routed is not None else parse_excluded(profile)


#: Seconds a read exclusion map is trusted by the recorders (#2583 point 7): a source switched off
#: stops recording within this delay, and an excluded delivery is dropped with no database session.
EXCLUSIONS_TTL_SECONDS = 30.0
_exclusions_cache: tuple[float, Any, dict[str, set[tuple[str, ...]]]] | None = None


def cached_exclusions() -> tuple[Any, dict[str, set[tuple[str, ...]]]] | None:
    """The primary organization's id and its exclusion map as last read, while fresh; else ``None``."""
    import time

    cached = _exclusions_cache
    if cached is None or time.monotonic() - cached[0] > EXCLUSIONS_TTL_SECONDS:
        return None
    return cached[1], cached[2]


def remember_exclusions(organization_id: Any, excluded: dict[str, set[tuple[str, ...]]]) -> None:
    """Keep the exclusion map just read for :data:`EXCLUSIONS_TTL_SECONDS`."""
    import time

    global _exclusions_cache
    _exclusions_cache = (time.monotonic(), organization_id, excluded)


def forget_exclusions() -> None:
    """Drop the cached exclusion maps: the next delivery reads the profile again."""
    global _exclusions_cache, _integration_exclusions_cache
    _exclusions_cache = None
    _integration_exclusions_cache = None


def parse_excluded_integrations(profile: Any) -> dict[str, set[str]]:
    """Per source key, the integration ids taken off it: ``signal_sources.excluded_integrations`` (#2736)."""
    settings = getattr(profile, "signal_sources", None)
    raw = getattr(settings, "excluded_integrations", None) or {}
    return {key: set(ids) for key, ids in raw.items() if ids}


async def excluded_integrations(db: AsyncSession, organization_id: Any) -> dict[str, set[str]]:
    """The integrations taken off each source in the organization's current profile; ``{}`` on a read failure."""
    from app.services.organization import profile as org_context

    try:
        routed = await routed_maps(db, organization_id)
        if routed is not None:
            return routed[1]
        version = await org_context.current_version(db, organization_id)
        return parse_excluded_integrations(await org_context.settings_profile(db, version))
    except Exception:  # a profile that cannot be read never stops a signal: every integration is used
        return {}


_integration_exclusions_cache: tuple[float, Any, dict[str, set[str]]] | None = None


def cached_integration_exclusions() -> tuple[Any, dict[str, set[str]]] | None:
    """The primary organization's id and its integration exclusions as last read, while fresh; else ``None``."""
    import time

    cached = _integration_exclusions_cache
    if cached is None or time.monotonic() - cached[0] > EXCLUSIONS_TTL_SECONDS:
        return None
    return cached[1], cached[2]


def remember_integration_exclusions(organization_id: Any, excluded: dict[str, set[str]]) -> None:
    """Keep the integration exclusions just read for :data:`EXCLUSIONS_TTL_SECONDS`."""
    import time

    global _integration_exclusions_cache
    _integration_exclusions_cache = (time.monotonic(), organization_id, excluded)


def integration_excluded(
    excluded: dict[str, set[str]], provider: str, kind: str, name: str, integration_id: str | None
) -> bool:
    """Whether the delivery of *integration_id* records nothing for the source ``provider:kind[:name]`` (#2736)."""
    if not integration_id:
        return False
    return str(integration_id).lower() in excluded.get(source_key(provider, kind, name), set())


#: Seconds between two writes of one integration's last delivery: a catch-up storm writes it once a minute.
DELIVERY_WRITE_SECONDS = 60.0
_delivery_written: dict[tuple[str, str], float] = {}


async def note_delivery(provider: str, integration_id: str | None, *, session_factory: Any = None) -> bool:
    """Stamp now as the last verified delivery of *integration_id* for *provider* (#2736); never raises.

    Written at most once per :data:`DELIVERY_WRITE_SECONDS` per integration and pod, so a storm
    of deliveries costs one upsert a minute. ``True`` when the row was written.
    """
    import time

    if not integration_id:
        return False
    key = (provider, str(integration_id).lower())
    now = time.monotonic()
    last = _delivery_written.get(key)
    if last is not None and now - last < DELIVERY_WRITE_SECONDS:
        return False
    _delivery_written[key] = now
    from datetime import UTC, datetime

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.core.database import async_session
    from app.models.ctem_integration_delivery import CtemIntegrationDelivery

    stamp = datetime.now(UTC)
    statement = pg_insert(CtemIntegrationDelivery).values(
        provider=key[0], integration_id=key[1], last_delivery_at=stamp
    )
    statement = statement.on_conflict_do_update(
        index_elements=["provider", "integration_id"], set_={"last_delivery_at": stamp}
    )
    try:
        async with (session_factory or async_session)() as db:
            await db.execute(statement)
            await db.commit()
    except Exception:
        logger.warning("CTEM signal sources: last delivery of %s %s not stored", provider, key[1], exc_info=True)
        _delivery_written.pop(key, None)
        return False
    return True


def forget_deliveries() -> None:
    """Drop the per-pod write throttle of :func:`note_delivery` (tests)."""
    _delivery_written.clear()


async def last_deliveries(db: AsyncSession, providers: Any) -> dict[tuple[str, str], str]:
    """``(provider, integration_id)`` to the ISO time of its last verified delivery (#2736)."""
    from app.models.ctem_integration_delivery import CtemIntegrationDelivery

    rows = (
        await db.execute(
            select(
                CtemIntegrationDelivery.provider,
                CtemIntegrationDelivery.integration_id,
                CtemIntegrationDelivery.last_delivery_at,
            ).where(CtemIntegrationDelivery.provider.in_(list(providers)))
        )
    ).all()
    return {(provider, integration_id): at.isoformat() for provider, integration_id, at in rows}


async def _added_integration_ids(db: AsyncSession, organization_id: Any) -> list[uuid.UUID]:
    """The integrations the organization added as signal sources (#6998); none on a read failure.

    Every CTEM right already reads their name and state (``ctem_added_sources.list_sources``), so the status of a
    path counts them for a reader who cannot open them.
    """
    from app.services import ctem_added_sources as added

    providers = {s.provider for sources in PATH_SOURCES.values() for s in sources}
    out: list[uuid.UUID] = []
    try:
        for ref in await added.load_sources(db, organization_id):
            if ref.provider in providers and ref.integration_id and ref.integration_id != OAUTH_DEFAULT_INTEGRATION:
                out.append(uuid.UUID(ref.integration_id))
    except Exception:
        logger.warning("CTEM signal sources: added sources not read, the caller's integrations apply", exc_info=True)
        return []
    return out


async def provider_integrations(db: AsyncSession, user_id: Any) -> dict[str, list[dict[str, Any]]]:
    """Per provider of a signal source, the integrations its sources read: the caller's, and the added ones (#2736).

    One entry each: ``id``, ``name``, ``status`` (the integration's), ``webhook_secret_set`` (a
    delivery is trusted with a signal only when signed with it) and ``last_delivery_at`` (the ISO
    time of its last verified delivery, :func:`note_delivery`; ``None`` before any). A provider
    the provider-level webhook route serves also lists its configured OAuth default app under
    :data:`OAUTH_DEFAULT_INTEGRATION`: that route delivers on it. #6860: ``webhooks``
    (:func:`managed_webhooks`) and ``read_gaps`` (the last findings read's), read per source by :func:`path_sources`.
    #6998: an added integration the caller cannot open names no organization and no repository: its webhooks read
    under its own name and its read gaps are left out.
    """
    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration
    from app.services.exposure_findings import last_runs
    from app.services.organizations import get_primary
    from app.services.trigger_provisioning import webhook_secret_state

    providers = sorted({s.provider for sources in PATH_SOURCES.values() for s in sources})
    primary = await get_primary(db)
    added = await _added_integration_ids(db, primary.id) if primary is not None else []
    visible = await integration_visible_filter(db, user_id)
    rows = (
        await db.execute(
            select(Integration, visible.label("visible"))
            .where(Integration.provider.in_(providers), or_(visible, Integration.id.in_(added)))
            .order_by(Integration.created_at)
        )
    ).all()
    delivered = await last_deliveries(db, providers)
    runs = await last_runs(db)
    out: dict[str, list[dict[str, Any]]] = {}
    for integration, own in rows:
        state = await webhook_secret_state(integration)
        webhooks = managed_webhooks(integration)
        out.setdefault(integration.provider, []).append(
            {
                "id": str(integration.id),
                "name": integration.name,
                "status": integration.status,
                "webhook_secret_set": state.startswith("set"),
                "last_delivery_at": delivered.get((integration.provider, str(integration.id).lower())),
                "webhooks": webhooks if own else [{**w, "target": integration.name} for w in webhooks],
                "read_gaps": ((runs.get(str(integration.id).lower()) or {}).get("gaps") or {}) if own else {},
            }
        )
    for default in await _default_apps(db, providers):
        state = await webhook_secret_state(default)
        out.setdefault(default.provider, []).append(
            {
                "id": OAUTH_DEFAULT_INTEGRATION,
                "name": "OAuth default app",
                "status": "connected",
                "webhook_secret_set": state.startswith("set"),
                "last_delivery_at": delivered.get((default.provider, OAUTH_DEFAULT_INTEGRATION)),
            }
        )
    return out


def is_excluded(excluded: dict[str, set[tuple[str, ...]]], path: str, provider: str, kind: str, name: str = "") -> bool:
    """Whether ``provider:kind`` (``provider:kind:name`` for a named source, #2436) is excluded from *path*."""
    return _key_tuple(source_key(provider, kind, name)) in excluded.get(path, set())


def reader_excluded(excluded: dict[str, set[tuple[str, ...]]], path: str, provider: str) -> bool:
    """Whether the cases recompute's reader of *provider* records nothing on *path*.

    Off when its own ``provider:cases_reader`` source is excluded, or when the path is off for the
    provider: every other source of that provider on the path excluded ("Not used here").
    """
    if is_excluded(excluded, path, provider, "cases_reader"):
        return True
    others = [s for s in PATH_SOURCES.get(path, ()) if s.provider == provider and s.kind != "cases_reader"]
    return bool(others) and all(is_excluded(excluded, path, s.provider, s.kind, s.name) for s in others)


def reader_pairs(connected: Any) -> set[tuple[str, str]]:
    """The ``(provider, "cases_reader")`` sources bound for the connected *providers*.

    The cases recompute reads a connected provider's open issues with nothing to set up in its
    platform, so its reader is on as soon as the provider is connected; only an exclusion on a
    path turns it off there ("Not used here"). It never reads Not set up (UX round 1 on #2592, B1).
    """
    readers = {s.provider for row in PATH_SOURCES.values() for s in row if s.kind == "cases_reader"}
    return {(provider, "cases_reader") for provider in connected if provider in readers}


def sync_pairs(connected: Any) -> set[tuple[str, str]]:
    """The ``(provider, "sync")`` sources bound for the connected *providers* (#3927).

    An asset sync's findings need nothing set up in the provider: the source is on once the
    provider is connected, and only an exclusion on a path turns it off there.
    """
    syncs = {s.provider for row in PATH_SOURCES.values() for s in row if s.kind == "sync"}
    return {(provider, "sync") for provider in connected if provider in syncs}


def _connected_ids(rows: list[tuple[Any, str]]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for integration_id, provider in rows:
        out.setdefault(provider, set()).add(str(integration_id))
    return out


async def platform_connected_ids(db: AsyncSession, providers: tuple[str, ...]) -> dict[str, set[str]]:
    """The connected integration ids of the platform per provider, whoever can see them.

    A scheduled pass is organization-wide: it runs on an administrator's
    integration for every reader, so its status is read on the platform's
    connected integrations, never on the caller's visible ones (#1344, UX round 2).
    """
    from app.models.integration import Integration

    rows = (
        await db.execute(
            select(Integration.id, Integration.provider).where(
                Integration.provider.in_(providers), Integration.status == "connected"
            )
        )
    ).all()
    return _connected_ids([(r[0], r[1]) for r in rows])


async def bound_sources(db: AsyncSession, user_id: Any) -> BoundSources:
    """The ``(provider, kind)`` pairs bound for the caller, and the passes ``off`` (module docstring).

    Listeners are read on the integrations visible to the caller and the ones the
    organization added as signal sources (#6998); the passes on the platform's
    connected integrations (:func:`platform_connected_ids`), so every role reads
    the same status for an organization-wide pass.
    """
    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration
    from app.services import ctem_evidence_health as evidence_health
    from app.services.organization import profile as org_context
    from app.services.organizations import get_primary

    providers = {s.provider for sources in PATH_SOURCES.values() for s in sources}
    primary = await get_primary(db)
    added = await _added_integration_ids(db, primary.id) if primary is not None else []
    rows = (
        await db.execute(
            select(Integration.id, Integration.provider).where(
                Integration.provider.in_(providers),
                Integration.status == "connected",
                or_(await integration_visible_filter(db, user_id), Integration.id.in_(added)),
            )
        )
    ).all()
    connected = _connected_ids([(r[0], r[1]) for r in rows])
    bound = BoundSources((p, "listener") for p in connected)
    bound.update(reader_pairs(connected))
    bound.update(sync_pairs(connected))
    # #2642: the inventory evaluation reads XTM One's own records: no integration, always on.
    bound.add(INVENTORY_PASS)

    if primary is not None:
        attack_surface = attack_surface_providers()
        platform = await platform_connected_ids(db, attack_surface + EVIDENCE_HEALTH_PROVIDERS)
        version = await org_context.current_version(db, primary.id)
        profile = await org_context.settings_profile(db, version)
        bound.excluded = parse_excluded(profile)
        bound.excluded_integrations = parse_excluded_integrations(profile)
        # Once the organization holds routes, they say what records (#4686 slice 2b-ii): the path page reads the
        # same maps as the recorders and the Sources tab, so a source with no route on a path, or taken off it,
        # is never read there as feeding it (B2 of UX round 2 on #4760). A read failure keeps the profile's.
        try:
            routed = await routed_maps(db, primary.id)
        except Exception:
            logger.warning("CTEM signal sources: routes not read, the profile's exclusions apply", exc_info=True)
            routed = None
        if routed is not None:
            bound.excluded, bound.excluded_integrations = routed
        surface = profile.attack_surface
        ids = {i for i in [surface.integration, *surface.integrations] if i}
        for provider in attack_surface:
            if surface.enabled and ids & platform.get(provider, set()):
                bound.add((provider, "pass"))
            elif platform.get(provider):
                bound.off.add((provider, "pass"))
        # The tick's rule, on the platform's connected integrations (the pass is organization-wide).
        state, picked = evidence_health.resolve_pass(
            profile.evidence_health, await evidence_health.connected_integration_ids(db)
        )
        # #2739: a run-as user who cannot read the integration is the pass's error, with its reason.
        refusal = (
            await evidence_health.run_as_refusal(db, profile.evidence_health, picked)
            if state == evidence_health.PASS_ON
            else None
        )
        for provider in EVIDENCE_HEALTH_PROVIDERS:
            if refusal and picked in platform.get(provider, set()):
                from app.services.ctem_platform_sources import error_detail

                bound.error[(provider, "pass")] = 1
                bound.error_details[(provider, "pass")] = [error_detail(picked, refusal, None, enabled=True)]
            elif state == evidence_health.PASS_ON and picked in platform.get(provider, set()):
                bound.add((provider, "pass"))
            elif state != evidence_health.PASS_NONE and platform.get(provider):
                bound.off.add((provider, "pass"))

    # A source XTM One provisions in its platform reads connected only when its objects
    # exist and the last check passed (#2434): a connected integration alone feeds nothing.
    for pair in PROVISIONED_PAIRS:
        bound.discard(pair)
    turned_off: set[tuple[str, str]] = set()
    provisioned = await provisioned_pairs(
        db,
        connected,
        errors=bound.error,
        turned_off=turned_off,
        details=bound.error_details,
        not_configured=bound.not_configured,
    )
    bound.update(provisioned)
    # A source an administrator switched off reads Off, as its switch does (#2436, Sam 26 Nov 2026).
    bound.off |= {pair for pair in turned_off if pair not in bound and pair not in bound.error}
    # A connected provider whose provisioned source was never set up and is in no error: Not set up, never Not connected.
    bound.not_set_up = {
        pair
        for pair in PROVISIONED_PAIRS
        if connected.get(pair[0]) and pair not in bound and pair not in bound.error and pair not in bound.off
    }
    return bound


#: #5173: the paths whose sources measure a weakness a control_decay case asks for (a scanner's findings).
MEASURING_PATHS: tuple[str, ...] = ("code_flaw", "new_vulnerability")


def measuring_source_keys(connected: Any, excluded: dict[str, set[tuple[str, ...]]] | None = None) -> list[str]:
    """#5173: the scanner sources of :data:`MEASURING_PATHS` that feed, ``provider:kind[:name]`` sorted (pure).

    A source counts when its provider is *connected* (a listener or a sync needs nothing else) and it is
    not excluded from the path; a default-off source counts only once routed or included, which *excluded*
    says (:func:`parse_excluded` lists every default-off source). A source that says it ``measures`` nothing
    is no scanner: threat intelligence, simulations, and what a provider declares so.
    """
    excluded = excluded or {}
    keys: set[str] = set()
    for path in MEASURING_PATHS:
        for s in PATH_SOURCES.get(path, ()):
            if not s.measures or s.kind not in {"listener", "sync"} or s.provider not in connected:
                continue
            if _key_tuple(s.key) in excluded.get(path, set()):
                continue
            keys.add(s.key)
    return sorted(keys)


async def measuring_sources(db: AsyncSession) -> list[str]:
    """#5173: the connected scanner sources of the platform (:func:`measuring_source_keys`), whoever reads.

    The routes answer the exclusions once the organization holds them, else the profile's lists; an
    OAuth default app counts as a connected provider when the provider-level webhook route serves it.
    """
    from app.services.organization import profile as org_context

    providers = tuple(sorted({s.provider for p in MEASURING_PATHS for s in PATH_SOURCES.get(p, ())}))
    connected = set(await platform_connected_ids(db, providers))
    connected |= {default.provider for default in await _default_apps(db, providers)}
    if not connected:
        return []
    routed = await routed_maps(db, None)
    if routed is not None:
        excluded = routed[0]
    else:
        version = await org_context.current_version(db)
        profile = await org_context.settings_profile(db, version)
        excluded = parse_excluded(profile)
    return measuring_source_keys(connected, excluded)


#: The ``(provider, kind)`` sources XTM One must provision in the source platform before they deliver.
PROVISIONED_PAIRS: tuple[tuple[str, str], ...] = (
    ("opencti", "listener"),
    ("opencti", "pir_playbook"),
    ("openaev", "listener"),
)


def provisioned_pair(provider: str, state: Any) -> tuple[str, str] | None:
    """The source a provisioning *state* feeds when it is provisioned and its last check passed, else ``None``."""
    from app.services.ctem_platform_sources import is_connected

    if not is_connected(state):
        return None
    if provider == "opencti":
        return ("opencti", "pir_playbook" if state.get("playbook_id") else "listener")
    if provider == "openaev":
        return ("openaev", "listener")
    return None


async def provisioned_pairs(
    db: AsyncSession,
    connected: dict[str, set[str]],
    *,
    errors: dict[tuple[str, str], int] | None = None,
    turned_off: set[tuple[str, str]] | None = None,
    details: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
    not_configured: set[tuple[str, str]] | None = None,
) -> set[tuple[str, str]]:
    """The provisioned sources on the caller's connected integrations: platform sources, then the
    assignments that still hold a provisioned trigger until the migration moves them (#2434).

    *errors*, when given, receives per source the number of its integrations whose platform source
    reads ``error`` (``ctem_platform_sources.status_of``: enabled and not provisioned, or a refused enable).
    *turned_off*, when given, receives the sources whose platform source exists switched off. An
    integration with a platform source row is read from that row alone: an assignment trigger left on
    it never makes a source switched off read on (#2436, Sam 26 Nov 2026).

    *details*, when given, receives per source in error one entry per integration: its reason, reason
    code, last attempt and fix (``ctem_platform_sources.error_detail``, #2637). A source switched off
    after a refused enable for a missing setting (``CONFIGURATION_CODES``) is never an error: it goes
    to *not_configured* when given, and reads Not configured (#2637)."""
    from app.models.assignment import Assignment
    from app.models.ctem_signal_source import CtemSignalSource
    from app.services.ctem_platform_sources import error_detail, is_connected, status_of
    from app.services.openaev_trigger_provisioning import STATE_KEY as OPENAEV_STATE_KEY
    from app.services.opencti_trigger_provisioning import STATE_KEY as OPENCTI_STATE_KEY

    out: set[tuple[str, str]] = set()
    if not ({provider for provider, _ in PROVISIONED_PAIRS} & set(connected)):
        return out
    rows = (
        await db.execute(
            select(
                CtemSignalSource.provider,
                CtemSignalSource.kind,
                CtemSignalSource.integration_id,
                CtemSignalSource.state,
                CtemSignalSource.enabled,
            )
        )
    ).all()
    owned: set[tuple[str, str, str]] = set()
    for provider, kind, integration_id, state, enabled in rows:
        if str(integration_id) not in connected.get(provider, set()):
            continue
        owned.add((provider, kind, str(integration_id)))
        status, reason = status_of(SimpleNamespace(enabled=enabled, state=state))
        if enabled and is_connected(state):
            out.add((provider, kind))
        elif status == "not_configured":
            # Switched off for a missing setting: Not configured, never Error (#2637).
            if not_configured is not None:
                not_configured.add((provider, kind))
        elif status == "error":
            if errors is not None:
                errors[(provider, kind)] = errors.get((provider, kind), 0) + 1
            if details is not None:
                details.setdefault((provider, kind), []).append(
                    error_detail(str(integration_id), reason, state, enabled=bool(enabled))
                )
        elif not enabled and turned_off is not None:
            turned_off.add((provider, kind))
    configs = (
        await db.execute(
            select(Assignment.trigger_config).where(
                Assignment.trigger_type == "integration_event", Assignment.enabled.is_(True)
            )
        )
    ).scalars()
    keys = {"opencti": OPENCTI_STATE_KEY, "openaev": OPENAEV_STATE_KEY}
    for config in configs:
        if not isinstance(config, dict):
            continue
        provider = config.get("provider")
        if provider not in keys:
            continue
        state = config.get(keys[provider])
        pair = provisioned_pair(provider, state)
        integration_id = str((state or {}).get("integration_id") or "")
        if pair and integration_id in connected.get(provider, set()) and (*pair, integration_id) not in owned:
            out.add(pair)
    return out
