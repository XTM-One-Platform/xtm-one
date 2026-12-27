# SPDX-License-Identifier: Apache-2.0

"""What one Aikido finding sits on, read from its evidence (#6672, pure).

An Aikido finding names it by up to four values, all written to ``evidence.assets``
(``ctem_signal_listeners._AIKIDO_ASSET_KEYS``): the code repository's name and Aikido's id for it, the
container image's name and Aikido's id for it. Once the repository id is resolved, the bare name the
delivery carried stays beside the ``owner/name`` too (``ctem_aikido_repo_names``).
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import pairwise
from typing import Any

from app.services.ctem_finding_subject import FindingSubject, fold, has_owner, last_segment

#: The signal provider, and the ``source`` of an inventory row keyed by an Aikido id.
SOURCE = "aikido"
#: The evidence keys naming the code repository; the second is the one a container image is linked to (#6136).
_REPOSITORY_KEYS = ("code_repo_name", "linked_code_repo_name")
_IMAGE_KEY = "container_repo_name"
_REPOSITORY_ID_KEY = "code_repo_id"
#: The evidence keys naming ids as ``<id key>:<id>``: ``source_entry`` (#6580, one text) and
#: ``unresolved_source_ids`` (#5579, a list).
_ENTRY_KEYS = ("source_entry", "unresolved_source_ids")


def read_subject(evidence: Mapping[str, Any]) -> FindingSubject:
    """What the finding sits on.

    The ids are the ones the evidence labels, and the all-digit values of ``evidence.assets``: a signal
    recorded before #6580 labels none. A value equal to a name of the finding is that name, never an id
    (a repository may be called ``2048``).
    """
    named = [n for n in dict.fromkeys(fold(evidence.get(k)) for k in _REPOSITORY_KEYS) if n]
    bare = frozenset(last_segment(n) for n in named if has_owner(n))
    image = fold(evidence.get(_IMAGE_KEY))
    names = {*named, *bare, image}
    raw = evidence.get("assets")
    assets = [fold(v) for v in ([raw] if isinstance(raw, str) else raw if isinstance(raw, list) else [])]
    ids = {a for a in assets if a.isdigit()}
    repository_ids: set[str] = set()
    for key in _ENTRY_KEYS:
        value = evidence.get(key)
        for entry in value.split() if isinstance(value, str) else value if isinstance(value, list) else []:
            kind, _, entry_id = str(entry).partition(":")
            ids.add(fold(entry_id))
            if kind == _REPOSITORY_ID_KEY:
                repository_ids.add(fold(entry_id))
    if not repository_ids:
        # The listener writes each id right after its name.
        repository_ids = {after for name, after in pairwise(assets) if name in {*named, *bare} and after in ids}
    known_ids = frozenset(ids - names - {""})
    return FindingSubject(
        source=SOURCE,
        repositories=tuple(n for n in named if n not in bare),
        bare_names=bare,
        image=image,
        ids=known_ids,
        repository_ids=known_ids & repository_ids,
        digits_are_ids=True,
    )
