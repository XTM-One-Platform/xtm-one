# SPDX-License-Identifier: Apache-2.0

"""#6672: the values of one finding are one subject, never several hosts (pure).

A source may name what a finding sits on by several values of ``evidence.assets``: the name of a code
repository and the source's own id for it, a container image and its id. Only the names can be in an
inventory; the values left over were listed on the case as hosts the inventory lacks.

Such a source declares the module that reads its evidence (``app.integrations.signal_sources``,
``finding_subject``, #6760). :func:`subject_of` tells the values apart with it, and :func:`split_unmatched` is
the one rule both the scope gate (when it decides) and the case reads (on a stored decision) apply to the
values no inventory row carries:

- an id of the source, and the bare name of a repository named ``owner/name`` on the same signal: never listed.
  When the source's ids are numbers (``digits_are_ids``), an all-digit value that is no name of the finding is
  such an id even when the evidence no longer holds it: a later sighting, or a finding folded into the signal,
  replaces the evidence, never the stored decision;
- the image, once the finding's own repository is in the inventory: not listed as missing, answered apart,
  because it may still ship the old package (a patch case does not close on its repository alone);
- everything else is listed: an unknown repository is a real gap, whatever else of the finding matched.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any, cast

from app.services.ctem.core.declared_signals import SUBJECT_READERS


def fold(value: object) -> str:
    """A name or id folded as the scope gate folds it (``ctem_scope_gate.stable_key``, no URL here)."""
    return str(value or "").strip().lower().rstrip(".")


def last_segment(name: str) -> str:
    return name.strip("/").rsplit("/", 1)[-1]


def has_owner(name: str) -> bool:
    return "/" in name.strip("/")


def _loose(name: str) -> str:
    """A repository name as #6136 compares bare names: case, ``-``, ``_``, ``.`` and spaces dropped."""
    return re.sub(r"[\s_\-.]+", "", name.strip().lower())


@dataclass(frozen=True)
class FindingSubject:
    """What one finding sits on, each value folded by :func:`fold`."""

    #: The provider, and the ``source`` of an inventory row keyed by one of its ids.
    source: str
    #: The code repositories it names, in full; a bare name only when no ``owner/name`` stands for it.
    repositories: tuple[str, ...] = ()
    #: The bare names an ``owner/name`` of the same finding stands for.
    bare_names: frozenset[str] = frozenset()
    #: The container image.
    image: str = ""
    #: The source's own ids of the repository and the image: they name nothing outside it.
    ids: frozenset[str] = frozenset()
    #: Those of :attr:`ids` known to be the code repository's.
    repository_ids: frozenset[str] = frozenset()
    #: The source's ids are numbers: an all-digit value that is no name of the finding is one.
    digits_are_ids: bool = False


@cache
def _reader(module: str) -> Callable[[Mapping[str, Any]], FindingSubject]:
    return cast("Callable[[Mapping[str, Any]], FindingSubject]", importlib.import_module(module).read_subject)


def subject_of(source_provider: object, evidence: object) -> FindingSubject | None:
    """What the finding of a signal sits on (pure); ``None`` for a source that declares no reader."""
    module = SUBJECT_READERS.get(fold(source_provider))
    if not module:
        return None
    return _reader(module)(evidence if isinstance(evidence, Mapping) else {})


def _repository_known(
    subject: FindingSubject, missing: Collection[str], looked_up: Collection[str], matched: Iterable[str]
) -> bool:
    """Whether the inventory holds the finding's own repository, by its name.

    An ``owner/name`` that was looked up and is not missing is held. A bare name is held when it is not
    missing and a matched asset is the ``owner/name`` it is the last segment of (#6136). Any other asset the
    signal matched (its package, another finding's row) says nothing about the repository.
    """
    held = [fold(m) for m in matched]
    for name in subject.repositories:
        if name in missing:
            continue
        if has_owner(name):
            if name in looked_up or name in held:
                return True
        elif any(has_owner(m) and _loose(last_segment(m)) == _loose(name) for m in held):
            return True
    return False


def split_unmatched(
    subject: FindingSubject,
    unmatched: Iterable[str],
    *,
    looked_up: Iterable[str],
    matched: Iterable[str],
    repository_held: bool = False,
) -> tuple[list[str], list[str]]:
    """The *unmatched* values of the finding as ``(not in the inventory, images not read)`` (pure).

    *looked_up* are the keys the gate looked for, *matched* the names of the assets it found;
    *repository_held* says it found the finding's repository another way than by its ``owner/name`` (a row
    keyed by the source's id, a repository row typed under the bare name).
    """
    values = list(unmatched)
    missing = {fold(v) for v in values}
    known = repository_held or _repository_known(subject, missing, {fold(k) for k in looked_up}, matched)
    listed: list[str] = []
    images: list[str] = []
    for value in values:
        key = fold(value)
        if subject.image and key == subject.image and key not in subject.repositories:
            (images if known else listed).append(value)
        elif (
            key in subject.ids
            or key in subject.bare_names
            or (subject.digits_are_ids and key.isdigit() and key not in subject.repositories)
        ):
            continue
        elif not (repository_held and key in subject.repositories):
            listed.append(value)
    return listed, images


__all__ = ["FindingSubject", "fold", "has_owner", "last_segment", "split_unmatched", "subject_of"]
