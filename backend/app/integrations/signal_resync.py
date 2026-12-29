# SPDX-License-Identifier: Apache-2.0

"""The sources whose signals a CTEM resync can replay (#6760).

A provider declares its route here when its package is imported: the line the purge
dialog shows, its default window and the module that reads it, or, when nothing lists
its signals, why. The resync (``app.services.ctem.scheduling.signal_resync``) draws the dialog,
checks the credentials and reads the routes from these declarations and names no source.

Light on purpose (no service import): the reading module is named, and only imported
when the route is checked or read. It holds two coroutines:

- ``resync_signals(sessions, *, actor_id, windows, now=None, note=None)``: replay the open
  findings through the live recording point; the route's counts
  (``ctem_signal_resync.route_counts``).
- ``check_signals(sessions, actor_id)``: one ``"ok"`` or problem per integration the
  administrator may read, ``[]`` without one.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SignalResync:
    """One source's resync route, keyed by its provider."""

    #: The route's line in the purge dialog (a catalog key of the UI).
    label: str
    #: The module reading the route; empty when nothing lists the source's signals.
    module: str = ""
    #: The default window in days, ``None`` for no age limit.
    default_days: int | None = None
    #: Without a module: the dialog's short line, and the full reason the job reports.
    note: str = ""
    unlisted: str = ""


_ROUTES: dict[str, SignalResync] = {}


def register_signal_resync(provider: str, route: SignalResync) -> None:
    """Declare *provider*'s resync *route*. Idempotent (last wins)."""
    _ROUTES[provider] = route


def signal_resyncs() -> dict[str, SignalResync]:
    """Every declared route by provider, sorted: the order of the dialog and of the job."""
    return dict(sorted(_ROUTES.items()))
