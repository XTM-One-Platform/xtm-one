# SPDX-License-Identifier: Apache-2.0

"""#5408: the search form of a software name, and the terms of a search (pure)."""

from __future__ import annotations

import pytest

from app.services.inventory.software_store import search_key, search_terms


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (".net_framework", "net framework"),
        (".NET Framework", "net framework"),
        ("microsoft  .NET-Framework", "microsoft net framework"),
        ("com.android/chrome", "com android chrome"),
        ("  ", ""),
        (None, ""),
    ],
)
def test_the_search_key_folds_case_separators_and_whitespace(value: object, expected: str) -> None:
    assert search_key(value) == expected


def test_a_term_is_split_on_whitespace_only() -> None:
    assert search_terms("microsoft .NET Framework") == ["microsoft", "net", "framework"]
    assert search_terms("a_c") == ["a c"]
    assert search_terms(" _ . ") == []
