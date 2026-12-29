# SPDX-License-Identifier: Apache-2.0
"""#5411: a trailing ``for <platform>`` is a qualifier of a product name, spaced or in an underscore key."""

from __future__ import annotations

import pytest

from app.services.ctem.assets.inventory_rows import keys_match, product_match_key


@pytest.mark.parametrize(
    ("product", "folded"),
    [
        ("Google Chrome for Linux", "google chrome"),
        ("litellm_for_mac", "litellm"),
        ("litellm_for_linux", "litellm"),
        ("chrome_for_mac", "chrome"),
        ("Microsoft Excel for Windows", "microsoft excel"),
        ("Chrome for macOS (x64)", "chrome"),
    ],
)
def test_a_trailing_platform_suffix_is_dropped(product: str, folded: str) -> None:
    assert product_match_key(product) == folded


@pytest.mark.parametrize(
    "product",
    [
        "Teams for Work Client",
        "Mozilla Thunderbird ESR",
        "for linux",
        "Windows Defender",
        "macforlinux",
    ],
)
def test_a_name_without_a_trailing_platform_suffix_is_kept(product: str) -> None:
    assert product_match_key(product) == " ".join(product.split()).casefold()


def test_the_three_forms_of_one_product_match_its_label() -> None:
    assert keys_match("litellm", "litellm", "litellm_for_mac")
    assert keys_match("litellm", "litellm", "litellm_for_linux")
    assert keys_match("google chrome", "google", "chrome_for_mac")
    assert keys_match("chrome", "google", "google chrome for linux")
    assert keys_match("google chrome", "google", "google chrome for linux")


def test_an_edition_stays_another_product() -> None:
    assert not keys_match("mozilla thunderbird", "mozilla", "mozilla thunderbird esr")
    assert not keys_match("teams", "microsoft", "teams for work client")
