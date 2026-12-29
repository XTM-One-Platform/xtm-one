# SPDX-License-Identifier: Apache-2.0

"""A language word that opens a product name is part of it; a distribution's package prefix is not (#6810)."""

from __future__ import annotations

import pytest

from app.services.ctem.assets import primary_assets as pa


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("Java Runtime", "Microsoft Edge WebView2 Runtime"),
        ("Java Platform", "Trellix Platform"),
        ("Java SE", "Adobe Photoshop SE"),
        ("go-git", "Git for Windows"),
        ("go-redis", "Redis"),
        ("Dart SDK", "Windows SDK"),
        ("Flutter SDK", "Windows SDK"),
        ("Erlang OTP", "OTP"),
    ],
)
def test_a_language_word_is_part_of_the_product_name(ref: str, label: str) -> None:
    assert not pa.names_product(ref, label)


@pytest.mark.parametrize(
    ("ref", "label"),
    [
        ("python3-requests", "requests"),
        ("python-docker", "Docker"),
        ("node-redis", "Redis"),
        ("golang-net", "net"),
        ("ruby-rack", "rack"),
        ("perl-json", "json"),
    ],
)
def test_a_distribution_prefix_is_dropped(ref: str, label: str) -> None:
    assert pa.names_product(ref, label)


@pytest.mark.parametrize(("ref", "label"), [("git", "go-git"), ("redis", "go-redis"), ("jwt", "java-jwt")])
def test_a_package_that_opens_with_a_language_word_is_another_product(ref: str, label: str) -> None:
    assert pa.label_names(ref, label) is False


def test_a_distribution_package_keeps_the_name_it_packages() -> None:
    assert pa.label_names("requests", "python3-requests") is None
