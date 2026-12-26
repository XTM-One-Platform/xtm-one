# SPDX-License-Identifier: Apache-2.0

"""#6672: the values of one Aikido finding are one subject, never four hosts (pure).

An Aikido finding names what it sits on by up to four values, all written to ``evidence.assets``
(``ctem_signal_listeners._AIKIDO_ASSET_KEYS``): the code repository's name and Aikido's id for it, the
container image's name and Aikido's id for it. Once the repository id is resolved, the bare name the
delivery carried stays beside the ``owner/name`` too (``ctem_aikido_repo_names``). Only the names can be
in an inventory; the values left over were listed on the case as hosts the inventory lacks.

:func:`subject_of` tells the values apart and :func:`split_unmatched` is the one rule both the scope gate
(when it decides) and the case reads (on a stored decision) apply to the values no inventory row carries:

- an Aikido id, and the bare name of a repository named ``owner/name`` on the same signal: never listed. An
  all-digit value that is no name of the finding is such an id even when the evidence no longer holds it: a
  later sighting, or a finding folded into the signal, replaces the evidence, never the stored decision;
- the image, once the finding's own repository is in the inventory: not listed as missing, answered apart,
  because it may still ship the old package (a patch case does not close on its repository alone);
- everything else is listed: an unknown repository is a real gap, whatever else of the finding matched.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

#: The signal provider, and the ``source`` of an inventory row keyed by an Aikido id.
PROVIDER = "aikido"
#: The evidence keys naming the code repository; the second is the one a container image is linked to (#6136).
_REPOSITORY_KEYS = ("code_repo_name", "linked_code_repo_name")
_IMAGE_KEY = "container_repo_name"
_REPOSITORY_ID_KEY = "code_repo_id"
#: The evidence keys naming ids as ``<id key>:<id>``: ``source_entry`` (#6580, one text) and
#: ``unresolved_source_ids`` (#5579, a list).
_ENTRY_KEYS = ("source_entry", "unresolved_source_ids")


def _key(value: object) -> str:
    """A name or id folded as the scope gate folds it (``ctem_scope_gate.stable_key``, no URL here)."""
    return str(value or "").strip().lower().rstrip(".")


def _last_segment(name: str) -> str:
    return name.strip("/").rsplit("/", 1)[-1]


def _has_owner(name: str) -> bool:
    return "/" in name.strip("/")


def _loose(name: str) -> str:
    """A repository name as #6136 compares bare names: case, ``-``, ``_``, ``.`` and spaces dropped."""
    return re.sub(r"[\s_\-.]+", "", name.strip().lower())


@dataclass(frozen=True)
class AikidoSubject:
    """What one Aikido finding sits on, each value folded by :func:`_key`."""

    #: The code repositories it names, in full; a bare name only when no ``owner/name`` stands for it.
    repositories: tuple[str, ...] = ()
    #: The bare names an ``owner/name`` of the same finding stands for.
    bare_names: frozenset[str] = frozenset()
    #: The container image.
    image: str = ""
    #: Aikido's own ids of the repository and the image: they name nothing outside Aikido.
    ids: frozenset[str] = frozenset()
    #: Those of :attr:`ids` known to be the code repository's.
    repository_ids: frozenset[str] = frozenset()


def subject_of(source_provider: object, evidence: object) -> AikidoSubject | None:
    """What the finding of an Aikido signal sits on (pure); ``None`` for a signal of any other source.

    The ids are the ones the evidence labels, and the all-digit values of ``evidence.assets``: a signal
    recorded before #6580 labels none. A value equal to a name of the finding is that name, never an id
    (a repository may be called ``2048``).
    """
    if _key(source_provider) != PROVIDER:
        return None
    facts: Mapping[str, Any] = evidence if isinstance(evidence, Mapping) else {}
    named = [n for n in dict.fromkeys(_key(facts.get(k)) for k in _REPOSITORY_KEYS) if n]
    bare = frozenset(_last_segment(n) for n in named if _has_owner(n))
    image = _key(facts.get(_IMAGE_KEY))
    names = {*named, *bare, image}
    raw = facts.get("assets")
    assets = [_key(v) for v in ([raw] if isinstance(raw, str) else raw if isinstance(raw, list) else [])]
    ids = {a for a in assets if a.isdigit()}
    repository_ids: set[str] = set()
    for key in _ENTRY_KEYS:
        value = facts.get(key)
        for entry in value.split() if isinstance(value, str) else value if isinstance(value, list) else []:
            kind, _, entry_id = str(entry).partition(":")
            ids.add(_key(entry_id))
            if kind == _REPOSITORY_ID_KEY:
                repository_ids.add(_key(entry_id))
    if not repository_ids:
        # The listener writes each id right after its name.
        repository_ids = {after for name, after in pairwise(assets) if name in {*named, *bare} and after in ids}
    known_ids = frozenset(ids - names - {""})
    return AikidoSubject(
        repositories=tuple(n for n in named if n not in bare),
        bare_names=bare,
        image=image,
        ids=known_ids,
        repository_ids=known_ids & repository_ids,
    )


def _repository_known(
    subject: AikidoSubject, missing: Collection[str], looked_up: Collection[str], matched: Iterable[str]
) -> bool:
    """Whether the inventory holds the finding's own repository, by its name.

    An ``owner/name`` that was looked up and is not missing is held. A bare name is held when it is not
    missing and a matched asset is the ``owner/name`` it is the last segment of (#6136). Any other asset the
    signal matched (its package, another finding's row) says nothing about the repository.
    """
    held = [_key(m) for m in matched]
    for name in subject.repositories:
        if name in missing:
            continue
        if _has_owner(name):
            if name in looked_up or name in held:
                return True
        elif any(_has_owner(m) and _loose(_last_segment(m)) == _loose(name) for m in held):
            return True
    return False


def split_unmatched(
    subject: AikidoSubject,
    unmatched: Iterable[str],
    *,
    looked_up: Iterable[str],
    matched: Iterable[str],
    repository_held: bool = False,
) -> tuple[list[str], list[str]]:
    """The *unmatched* values of the finding as ``(not in the inventory, images not read)`` (pure).

    *looked_up* are the keys the gate looked for, *matched* the names of the assets it found;
    *repository_held* says it found the finding's repository another way than by its ``owner/name`` (a row
    keyed by the Aikido id, a repository row typed under the bare name).
    """
    values = list(unmatched)
    missing = {_key(v) for v in values}
    known = repository_held or _repository_known(subject, missing, {_key(k) for k in looked_up}, matched)
    listed: list[str] = []
    images: list[str] = []
    for value in values:
        key = _key(value)
        if subject.image and key == subject.image and key not in subject.repositories:
            (images if known else listed).append(value)
        elif key in subject.ids or key in subject.bare_names or (key.isdigit() and key not in subject.repositories):
            continue
        elif not (repository_held and key in subject.repositories):
            listed.append(value)
    return listed, images


__all__ = ["PROVIDER", "AikidoSubject", "split_unmatched", "subject_of"]
