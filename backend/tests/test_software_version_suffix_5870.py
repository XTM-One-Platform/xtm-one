# SPDX-License-Identifier: Apache-2.0
"""#5870: a trailing ``version <x.y.z>`` in a product name is a version, never a product word.

Intune reports some Windows apps as ``Ollama version 0.40.21``: one record per version, and a
per-product read (``find_assets_running(product="Ollama")``) missed them. The match fold drops the
version with its word, the sync stores the product without it, and the store rebuild merges the
records already split.
"""

from __future__ import annotations

import types
import uuid
from typing import Any

import pytest

from app.services import software_names as names
from app.services.ctem.assets.inventory_rows import keys_match, product_match_key
from app.services.inventory import software_store
from app.services.inventory.connectors.microsoft import intune_software


@pytest.mark.parametrize(
    ("product", "folded"),
    [
        ("Ollama version 0.40.21", "ollama"),
        ("Ollama Version 0.40.22", "ollama"),
        ("Ollama - version 0.40.21", "ollama"),
        ("Contoso Agent ver 2.1.0", "contoso agent"),
        ("Contoso Agent version v2.1", "contoso agent"),
        ("Contoso Agent version 2.1 (x64)", "contoso agent"),
        ("Oracle VirtualBox 7.2.6", "oracle virtualbox"),
    ],
    ids=["version", "version-capital", "dash", "ver", "v-prefix", "arch-group", "bare-version"],
)
def test_a_version_introduced_by_its_word_folds_away(product: str, folded: str) -> None:
    assert product_match_key(product) == folded


@pytest.mark.parametrize(
    "product",
    ["Windows 11", "Version Control Tool", "Python 3", "Ollama version", "Product Version Manager"],
    ids=["windows-11", "version-first", "python-3", "word-without-number", "word-inside"],
)
def test_a_name_without_a_trailing_version_is_kept(product: str) -> None:
    assert product_match_key(product) == " ".join(product.split()).casefold()


def test_the_version_word_alone_is_never_emptied() -> None:
    # A bare dotted version drops as before (#2748); its word is kept when nothing is left before it.
    assert product_match_key("Version 1.2") == "version"


def test_the_split_records_match_the_product_label() -> None:
    assert keys_match("ollama", "ollama", "ollama version 0.40.21")
    assert keys_match("ollama", "", "ollama version 0.40.22")
    assert not keys_match("ollama", "ollama", "ollama desktop version 0.40.21")


@pytest.mark.parametrize(
    ("product", "short", "version"),
    [
        ("Ollama version 0.40.21", "Ollama", "0.40.21"),
        ("Contoso Agent ver. 2.1", "Contoso Agent", "2.1"),
        ("Ollama", "Ollama", ""),
        ("Version Control Tool", "Version Control Tool", ""),
        ("Version 1.2", "Version 1.2", ""),
        ("Windows 11", "Windows 11", ""),
    ],
    ids=["version", "ver-dot", "bare", "version-first", "version-alone", "integer"],
)
def test_the_suffix_reads_as_a_version(product: str, short: str, version: str) -> None:
    assert names.without_version_suffix(product) == short
    assert names.version_suffix(product) == version


def test_normalize_keeps_the_reported_name_as_raw() -> None:
    assert names.normalize_software("Ollama", "Ollama version 0.40.21") == {
        "vendor": "Ollama",
        "product": "Ollama",
        "raw_vendor": "",
        "raw_product": "Ollama version 0.40.21",
    }
    # Idempotent: the stored pair normalizes to itself.
    assert names.normalize_software("Ollama", "Ollama")["raw_product"] == ""


def test_an_intune_sync_stores_one_product_with_its_versions() -> None:
    apps = [
        {"displayName": "Ollama version 0.40.21", "publisher": "Ollama", "version": "0.40.21"},
        {"displayName": "Ollama version 0.40.22", "publisher": "Ollama", "version": ""},
        {"displayName": "Ollama", "publisher": "Ollama", "version": "0.40.20"},
    ]
    stored = sorted(intune_software(apps), key=lambda e: e["version"])
    assert [(e["product"], e["version"]) for e in stored] == [
        ("Ollama", "0.40.20"),
        ("Ollama", "0.40.21"),
        ("Ollama", "0.40.22"),
    ]
    assert stored[1]["raw_product"] == "Ollama version 0.40.21"
    assert "raw_product" not in stored[0]


def _record(vendor: str, product: str, created: int) -> Any:
    from datetime import datetime

    return types.SimpleNamespace(
        id=uuid.UUID(int=created),
        vendor=vendor,
        product=product,
        vendor_key=" ".join(vendor.split()).casefold(),
        product_key=" ".join(product.split()).casefold(),
        ecosystem="",
        origin="synced",
        cpe_override=None,
        created_at=datetime(2026, 12, created),
    )


def test_the_rebuild_merges_the_split_records_into_the_product() -> None:
    bare = _record("Ollama", "Ollama", 1)
    split = [_record("Ollama", "Ollama version 0.40.21", 2), _record("Ollama", "Ollama version 0.40.22", 3)]
    other = _record("Ollama", "Ollama Desktop", 4)
    stored, twins = software_store.fold_stored_records([bare, *split, other], {})
    assert stored[("ollama", "ollama", "")] is bare
    assert sorted((t.product, k.product) for t, k in twins) == [
        ("Ollama version 0.40.21", "Ollama"),
        ("Ollama version 0.40.22", "Ollama"),
    ]
    assert stored[("ollama", "ollama desktop", "")] is other
