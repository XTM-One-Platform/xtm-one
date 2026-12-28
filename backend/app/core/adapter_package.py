# SPDX-License-Identifier: Apache-2.0

"""A package of adapters: one module per owner, named by the owner's key.

A generic layer that serves several vendors must name none (architecture
invariant 18). It declares what it needs as a frozen dataclass whose fields all
have a neutral default, and reads each vendor's answer from a package where the
module ``<key>.py`` exports ``ADAPTER``, an instance of that dataclass. Adding a
vendor adds a module and edits no generic code: there is no table to keep.

The key often comes from a request (a provider in a webhook URL), so it is
matched against the modules the package holds and is never part of an import
path on its own.
"""

from __future__ import annotations

import importlib
import pkgutil


class AdapterPackage[AdapterT]:
    """The adapters of *package*, each an instance of *kind*, imported on first use."""

    def __init__(self, package: str, kind: type[AdapterT]) -> None:
        self._package = package
        self._kind = kind
        self._keys: tuple[str, ...] | None = None
        self._loaded: dict[str, AdapterT] = {}

    def keys(self) -> tuple[str, ...]:
        """The key of every owner that has an adapter, sorted."""
        if self._keys is None:
            path = importlib.import_module(self._package).__path__
            self._keys = tuple(sorted(module.name for module in pkgutil.iter_modules(path)))
        return self._keys

    def get(self, key: str | None) -> AdapterT | None:
        """The adapter of *key*, ``None`` when it has none."""
        if key is None or key not in self.keys():
            return None
        if key not in self._loaded:
            adapter = getattr(importlib.import_module(f"{self._package}.{key}"), "ADAPTER", None)
            if not isinstance(adapter, self._kind):
                raise TypeError(f"{self._package}.{key} must export ADAPTER, a {self._kind.__name__}")
            self._loaded[key] = adapter
        return self._loaded[key]

    def items(self) -> tuple[tuple[str, AdapterT], ...]:
        """Every owner's key with its adapter, sorted by key."""
        return tuple((key, adapter) for key in self.keys() if (adapter := self.get(key)) is not None)
