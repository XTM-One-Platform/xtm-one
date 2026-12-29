# SPDX-License-Identifier: Apache-2.0

"""The case says when its title names another version than the recorded fix, and stays silent in doubt (#6694)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import patch_case_title as titles

LINES = {"macOS": ["26.7.3", "27.2.1"]}


def _case(title: str, fixes: Any = None, **over: Any) -> SimpleNamespace:
    base = {
        "title": title,
        "remediation_kind": "patch",
        "product_label": "macOS",
        "fixed_versions": LINES if fixes is None else fixes,
        "fixed_version": None,
    }
    return SimpleNamespace(**{**base, **over})


@pytest.mark.parametrize(
    "title",
    [
        "Upgrade 3 devices to macOS 26.7.1",
        "Upgrade 3 devices to macOS Tahoe 26.7.1",
        "Upgrade to Mac OS X v26.7.1.",
        "Patch CVE-2026-1234: macOS 26.7.1 on 3 devices",
    ],
)
def test_a_title_naming_another_version_is_kept_and_both_values_are_stated(title: str) -> None:
    case = _case(title)
    assert titles.set_title_error(title) is None
    assert titles.title_version_gap(case) == {"product": "macOS", "named": "26.7.1", "fixes": ["26.7.3", "27.2.1"]}
    assert titles.title_version_note(case) == (
        "The title names 26.7.1; the macOS fix recorded on this case is 26.7.3 or 27.2.1."
    )
    assert case.title == title


def test_without_a_recorded_fix_the_answer_names_the_field_that_records_it() -> None:
    case = _case("Upgrade 3 devices to macOS 26.7.1", {})
    assert titles.title_version_gap(case) == {"product": "macOS", "named": "26.7.1", "fixes": []}
    note = titles.title_version_note(case) or ""
    assert "no fix of macOS is recorded" in note and "fixed_version" in note


@pytest.mark.parametrize(
    "title",
    [
        "Upgrade 3 devices to macOS 26.7.3",
        "Upgrade 3 devices to macOS 27.2.1",
        "Patch CVE-2026-1234 on 3 devices",
        "Upgrade 3 devices to macOS 26",
        "Upgrade 3 devices to macOS 26.7",
        "Upgrade macOS 26.5.2 to the latest version",
        "Upgrade macOS 26.5.2 to 26.7.1",
        "Patch 3 devices running macOS 26.5.2",
        "Patch 3 devices on macOS 26.5.2",
        "Patch macOS 26.7.1 and earlier",
        "Patch devices older than macOS 26.7.1",
        "Upgrade macOS Server 5.12",
        "Upgrade Safari 18.4.1 on 3 devices",
        "Patch macOS on 10.0.0.1",
        "",
    ],
)
def test_nothing_is_said_when_the_title_agrees_or_in_doubt(title: str) -> None:
    assert titles.title_version_gap(_case(title)) is None
    assert titles.title_version_note(_case(title)) is None


def test_the_fix_is_the_one_of_the_product_the_title_names() -> None:
    fixes = {"Google Chrome": "150.0.2", "Microsoft Edge": "151.0.4"}
    label = "Google Chrome, Microsoft Edge"
    case = _case("Upgrade to Google Chrome 151.0.4", fixes, product_label=label)
    assert titles.title_version_gap(case) == {"product": "Google Chrome", "named": "151.0.4", "fixes": ["150.0.2"]}
    assert titles.title_version_note(case) == (
        "The title names 151.0.4; the Google Chrome fix recorded on this case is 150.0.2."
    )
    assert titles.title_version_gap(_case("Upgrade to Google Chrome 150.0.2", fixes, product_label=label)) is None


@pytest.mark.parametrize("label", ["macOS", "mac_os", None])
def test_the_product_reads_macos_whatever_name_the_case_stores(label: str | None) -> None:
    case = _case("Upgrade 3 devices to macOS 26.7.1", {"mac_os": ["26.7.3"]}, product_label=label)
    assert titles.title_version_gap(case) == {"product": "macOS", "named": "26.7.1", "fixes": ["26.7.3"]}


def test_a_fix_stored_under_another_letter_case_is_the_fix_of_the_product() -> None:
    fixes = {"google chrome": "150.0.2"}
    gap = titles.title_version_gap(_case("Upgrade to Google Chrome 150.0.1", fixes, product_label="Google Chrome"))
    assert gap == {"product": "Google Chrome", "named": "150.0.1", "fixes": ["150.0.2"]}
    agrees = _case("Upgrade to Google Chrome 150.0.2", fixes, product_label="Google Chrome")
    assert titles.title_version_gap(agrees) is None


def test_the_one_fix_kept_beside_the_label_is_read() -> None:
    chrome = {"product_label": "Google Chrome", "fixed_version": "150.0.2"}
    assert titles.title_version_gap(_case("Upgrade to Google Chrome 150.0.2", {}, **chrome)) is None
    gap = titles.title_version_gap(_case("Upgrade to Google Chrome 150.0.1", {}, **chrome))
    assert gap is not None and gap["fixes"] == ["150.0.2"]
    other_kind = {**chrome, "remediation_kind": "upgrade"}
    assert titles.title_version_gap(_case("Upgrade to Google Chrome 150.0.1", {}, **other_kind)) is None
