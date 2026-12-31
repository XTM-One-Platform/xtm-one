# SPDX-License-Identifier: Apache-2.0

"""What each provider package declares about its signals (#6760), read lazily."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping

from app.integrations.signal_sources import ProviderSignals, signal_sources


def declared_signals() -> Mapping[str, ProviderSignals]:
    """What each provider declares (``app.integrations.signal_sources``, #6760)."""
    from app.services import integration_tools  # noqa: F401  # imports every provider package, which registers

    return signal_sources()


class DeclaredView[V](Mapping[str, V]):
    """A read-only table built from the providers' declarations at its first read, and again when one changes.

    Read lazily because a provider package may import a service that imports this module.
    """

    def __init__(self, build: Callable[[Mapping[str, ProviderSignals]], dict[str, V]]) -> None:
        self._build = build
        self._built: tuple[Mapping[str, ProviderSignals], dict[str, V]] | None = None

    def _table(self) -> dict[str, V]:
        declared = declared_signals()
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


#: #6306: the evidence events whose ``assets`` are the identifiers of one device, to the provider that writes each.
ONE_DEVICE_EVENTS: Mapping[str, str] = DeclaredView(
    lambda declared: {event: provider for provider, signals in declared.items() for event in signals.one_device_events}
)


#: #7484: per provider, the evidence events whose signal is keyed on the id it gives the device.
DEVICE_KEYED_EVENTS: Mapping[str, tuple[str, ...]] = DeclaredView(
    lambda declared: {p: signals.device_keyed_events for p, signals in declared.items() if signals.device_keyed_events}
)


#: #6672: the module that reads what a finding of each provider sits on (``ctem_finding_subject``).
SUBJECT_READERS: Mapping[str, str] = DeclaredView(
    lambda declared: {p: signals.finding_subject for p, signals in declared.items() if signals.finding_subject}
)
