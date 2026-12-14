"""#5173 slice 4: the open findings per provider key, and the providers a Sources filter left out of a zero."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

from app.services import exposure_distribution as distribution
from app.services import exposure_findings as findings

ORG = uuid.UUID("00000000-0000-0000-0000-000000005173")


class _Db:
    """Answers each count in turn, then the open findings grouped by stored provider."""

    def __init__(self, counts: list[int], grouped: list[tuple[str, int]]) -> None:
        self.counts = counts
        self.grouped = grouped

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        yield

    async def execute(self, _stmt: Any) -> Any:
        if self.counts:
            value = self.counts.pop(0)
            return SimpleNamespace(scalar=lambda: value)
        rows = self.grouped
        return SimpleNamespace(all=lambda: rows)


async def test_open_by_provider_folds_vendor_spellings_under_one_key() -> None:
    db = _Db([], [("opencti", 3), ("microsoft_defender", 4), ("defender", 2), ("GitHub", 5), ("", 9)])
    got = await findings.open_by_provider(db, ORG)  # type: ignore[arg-type]
    assert got == {"defender": 6, "github": 5, "opencti": 3}


async def test_a_zero_by_sources_names_the_providers_left_out_with_their_counts() -> None:
    # layer 14 open; the Sources filter (opencti) leaves 3; nothing else removes any.
    db = _Db([14, 3, 3, 3, 3, 3, 3], [("opencti", 3), ("github", 7), ("microsoft_defender_tvm", 4)])
    zero = await distribution.explain_zero(db, ORG, {"finding_providers": ["OpenCTI"]})
    assert zero["removed_by"] == {"provider": 11}
    assert zero["biggest"] == "provider"
    assert zero["removed_providers"] == {"github": 7, "defender": 4}


async def test_a_zero_by_another_filter_carries_no_provider_list() -> None:
    db = _Db([12, 12, 0], [])
    zero = await distribution.explain_zero(db, ORG, {"finding_kinds": ["vulnerability"]})
    assert zero == {"layer_open": 12, "removed_by": {"kind": 12}, "biggest": "kind"}
