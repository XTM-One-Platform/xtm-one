# SPDX-License-Identifier: Apache-2.0
"""inventory_version_counts: same results as matches_case, linear on a large inventory."""

from __future__ import annotations

import random
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as cv
from app.services.ctem.assets import inventory_rows


def _brute(rows, labels):
    out = {}
    for label in dict.fromkeys(labels):
        on = {}
        for vendor, product, version, ids in rows:
            if not inventory_rows.matches_case(label, vendor, product):
                continue
            text = str(version or "").strip()
            if text and text != inventory_rows.UNKNOWN:
                on.setdefault(text, set()).update(str(a) for a in ids)
        if on:
            out[label] = {v: len(i) for v, i in on.items()}
    return out


def test_same_results_as_matches_case():
    rng = random.Random(1)  # noqa: S311 - seeded test data, not crypto
    vendors = ["Google LLC", "Microsoft Corporation", "Mozilla", "Apple Inc.", "", "Oracle, Inc", "google"]
    products = [
        "Chrome",
        "Google Chrome",
        "Google LLC Google Chrome",
        "Windows",
        "Microsoft Windows",
        "Firefox",
        "Mozilla Firefox",
        "VirtualBox",
        "Oracle VirtualBox",
        "chrome",
        "Microsoft Edge WebView2",
    ]
    rows = [
        (
            rng.choice(vendors),
            rng.choice(products),
            rng.choice(["1.0", "2.0", "unknown", ""]),
            [str(rng.randint(1, 40))],
        )
        for _ in range(2000)
    ]
    labels = [
        "Google Chrome",
        "Firefox",
        "Mozilla Firefox",
        "Chrome",
        "Oracle VirtualBox",
        "Microsoft Edge",
        "google chrome",
    ]
    assert cv.inventory_version_counts(rows, {}, labels) == _brute(rows, labels)


def _calls_made(count: Callable[[list[Any], list[str]], dict[str, Any]], size: int) -> int:
    """The function calls, Python and C, *count* makes on *size* labels and ten rows of each.

    A number of calls, never a duration: a slow runner makes the same ones. A first run fills the
    ``lru_cache`` of the name helpers, so the number does not depend on the tests run before.
    """
    rows = [(f"Vendor{i % size} Inc", f"Product {i % size}", f"{i // size}.0", [str(i)]) for i in range(10 * size)]
    labels = [f"Vendor{i} Product {i}" for i in range(size)]
    expected = {label: {f"{n}.0": 1 for n in range(10)} for label in labels}
    assert count(rows, labels) == expected
    calls = 0

    def on_event(_frame: Any, event: str, _arg: Any) -> None:
        nonlocal calls
        if event in ("call", "c_call"):
            calls += 1

    previous = sys.getprofile()
    sys.setprofile(on_event)
    try:
        count(rows, labels)
    finally:
        sys.setprofile(previous)
    return calls


def test_linear_on_a_large_inventory():
    """Twice the rows and twice the labels cost twice the calls; a labels x rows scan costs four times (#2072)."""

    def indexed(rows: list[Any], labels: list[str]) -> dict[str, Any]:
        return cv.inventory_version_counts(rows, {}, labels)

    assert _calls_made(indexed, 400) < 2.5 * _calls_made(indexed, 200)


def test_the_call_count_sees_a_labels_by_rows_scan():
    """The control of the test above: the scan it guards against is over its bound."""
    assert _calls_made(_brute, 40) > 3.5 * _calls_made(_brute, 20)


@pytest.mark.asyncio
async def test_a_cached_answer_skips_the_inventory_read() -> None:
    """The cases list reuses the organization's answer for 120 s instead of re-reading the store (#2072)."""
    org = uuid.uuid4()
    cv._INVENTORY_CACHE[(org, ("Google Chrome",))] = (
        time.monotonic(),
        ({"Google Chrome": {"1.0": 2}}, {"Google Chrome": {"1.0": 2, "7.2.20": 1}}),
    )

    class _NoDb:
        def begin_nested(self) -> Any:
            raise AssertionError("the cached answer must not read the store")

    try:
        answer = await cv.inventory_versions(_NoDb(), org, ["Google Chrome"])  # type: ignore[arg-type]
        packages = await cv.inventory_versions(_NoDb(), org, ["Google Chrome"], language_packages=True)  # type: ignore[arg-type]
    finally:
        cv._INVENTORY_CACHE.pop((org, ("Google Chrome",)), None)
    assert answer == {"Google Chrome": {"1.0": 2}}
    # Both answers of one read are cached together (#2375).
    assert packages == {"Google Chrome": {"1.0": 2, "7.2.20": 1}}
