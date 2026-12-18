# SPDX-License-Identifier: Apache-2.0

"""What an OpenCTI draft holds, as a fingerprint an approval card discloses (#6073).

A person who answers "validate" on a draft approval card approved the content the
card showed, not a draft id. The card carries the fingerprint of the draft as it
stood when the card was written (``draft fingerprint <hex>`` in its context, read
from ``get_opencti_draft_info`` with ``with_content``); the answer keeps that
context, and ``apply_opencti_draft`` refuses a gated draft whose content no longer
matches it. Pure functions: no I/O.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

#: The token a card's context carries, and the pattern that reads it back.
FINGERPRINT_LABEL = "draft fingerprint"
_TOKEN_RE = re.compile(r"draft fingerprint[:\s`]*([0-9a-f]{16})\b", re.IGNORECASE)

#: OpenCTI container types (a report, a grouping, a case...): each is named on the card.
_CONTAINER_TYPES = frozenset({"report", "grouping", "note", "opinion", "observed-data"})
_CONTAINER_PREFIXES = ("case-", "feedback", "task")
#: The object type a hunt or detection rule is staged as.
RULE_TYPE = "indicator"


def is_container(entity_type: object) -> bool:
    """Whether *entity_type* is an OpenCTI container type."""
    kind = str(entity_type or "").strip().lower()
    return kind in _CONTAINER_TYPES or kind.startswith(_CONTAINER_PREFIXES)


@dataclass(frozen=True)
class DraftContent:
    """The summary of a draft's content: counts by type, containers, rules."""

    by_type: dict[str, int] = field(default_factory=dict)
    containers: tuple[tuple[str, str, str], ...] = ()  # (id, type, name), sorted by id
    rules: int = 0
    relationships: int = 0

    @property
    def objects(self) -> int:
        return sum(self.by_type.values()) + self.relationships

    @property
    def digest(self) -> str:
        """16 hex characters over the counts by type, the container ids, the rule and relationship counts."""
        canon = json.dumps(
            {
                "by_type": dict(sorted(self.by_type.items())),
                "containers": [c[0] for c in self.containers],
                "rules": self.rules,
                "relationships": self.relationships,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]

    def lines(self) -> list[str]:
        """The summary a card's context names: counts, every container, the fingerprint."""
        counts = ", ".join(f"{t} {n}" for t, n in sorted(self.by_type.items())) or "no entity"
        out = [
            f"Content: {self.objects} object(s): {counts}; relationships {self.relationships}; rules {self.rules}.",
        ]
        if self.containers:
            named = "; ".join(f"{kind} '{name or cid}' ({cid})" for cid, kind, name in self.containers)
            out.append(f"Containers ({len(self.containers)}): {named}.")
        else:
            out.append("Containers: none.")
        out.append(f"{FINGERPRINT_LABEL.capitalize()} {self.digest}")
        return out


def summarize(
    entities: Iterable[Mapping[str, object]], relationships: Iterable[Mapping[str, object]] = ()
) -> DraftContent:
    """The :class:`DraftContent` of a draft's entity and relationship nodes (``id``, ``entity_type``, name)."""
    by_type: Counter[str] = Counter()
    containers: dict[str, tuple[str, str, str]] = {}
    for node in entities:
        kind = str(node.get("entity_type") or "unknown")
        by_type[kind] += 1
        oid = str(node.get("id") or "")
        if oid and is_container(kind):
            representative = node.get("representative")
            main = representative.get("main") if isinstance(representative, Mapping) else None
            name = str(node.get("name") or main or "")
            containers[oid] = (oid, kind, name)
    rules = sum(n for kind, n in by_type.items() if kind.lower() == RULE_TYPE)
    return DraftContent(
        by_type=dict(by_type),
        containers=tuple(sorted(containers.values())),
        rules=rules,
        relationships=sum(1 for _ in relationships),
    )


#: TLP markings at or below TLP:GREEN (#6167): any other TLP marking is above it.
_TLP_AT_MOST_GREEN = frozenset({"TLP:CLEAR", "TLP:WHITE", "TLP:GREEN"})


def _above_green(node: Mapping[str, object]) -> str | None:
    """The first TLP marking of *node* above TLP:GREEN, or ``None``."""
    markings = node.get("objectMarking")
    if not isinstance(markings, (list, tuple)):
        return None
    for marking in markings:
        if not isinstance(marking, Mapping):
            continue
        kind = str(marking.get("definition_type") or "").strip().upper()
        name = str(marking.get("definition") or "").strip().upper()
        if (kind == "TLP" or name.startswith("TLP:")) and name not in _TLP_AT_MOST_GREEN:
            return name or "TLP"
    return None


def derived_gate(
    entities: Iterable[Mapping[str, object]],
    relationships: Iterable[Mapping[str, object]],
    low: str,
    high: str,
) -> tuple[str, str]:
    """The draft validation gate a draft's content calls for, and why (#6167).

    *high* when an object or a relationship carries a TLP marking above
    TLP:GREEN, or the draft holds a detection, an indicator pattern or a hunt
    rule (staged as ``indicator``); *low* otherwise. Read from the draft, never
    from the agent's claim.
    """
    rules = 0
    for node in entities:
        marked = _above_green(node)
        if marked:
            kind = str(node.get("entity_type") or "object")
            return high, f"{kind} `{node.get('id') or ''}` is marked {marked}, above TLP:GREEN"
        if str(node.get("entity_type") or "").strip().lower() == RULE_TYPE:
            rules += 1
    for node in relationships:
        marked = _above_green(node)
        if marked:
            return high, f"relationship `{node.get('id') or ''}` is marked {marked}, above TLP:GREEN"
    if rules:
        return high, f"the draft holds {rules} detection or hunt rule(s) (indicator)"
    return low, "nothing marked above TLP:GREEN, no detection, no hunt rule"


def disclosed(text: object) -> str | None:
    """The fingerprint a card's context (or an answer's) names, or ``None``."""
    found = _TOKEN_RE.search(str(text or ""))
    return found.group(1).lower() if found else None


def mismatch(expected: str | None, current: DraftContent) -> str | None:
    """Why *current* is not what the card disclosed, or ``None`` when it is (#6073)."""
    if not expected:
        return f"the approval card named no {FINGERPRINT_LABEL}, so its answer does not say what it covers"
    if expected.lower() != current.digest:
        return f"the card disclosed {FINGERPRINT_LABEL} {expected.lower()}, the draft is now {current.digest}"
    return None
