# SPDX-License-Identifier: Apache-2.0

"""#6661: the rules of the products the scope gate verified, and of what an inventory read answers (pure)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_gate_products as gate_products
from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import member_states
from app.services.ctem.cases import case_unaffected_close as close
from app.services.ctem.cases import not_relevant_hold

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
VERDICT_AT = NOW - timedelta(days=3)
#: The upstream fixes of one kernel CVE, one per maintained line.
FIXES = ["5.10.250", "5.15.200", "6.1.163", "6.6.124", "6.12.70", "6.18.10"]


def _hop(asset: str, software: str = "kernel", **kw: Any) -> dict[str, Any]:
    return {"asset": asset, "software": software, "version_verified": True, "version_basis": "below_fix", **kw}


def _decision(*hops: dict[str, Any], at: datetime = NOW) -> dict[str, Any]:
    return {"decided_at": at.isoformat(), "reconcile": {"primary_assets": list(hops)}}


def _row(name: str, vendor: str, version: str, product: str = "kernel") -> dict[str, Any]:
    return {
        "name": name,
        "display": name,
        "asset_id": f"id-{name}",
        "vendor": vendor,
        "product": product,
        "version": version,
        "sources": ["scanner"],
        "platform": "Linux",
        "last_seen": NOW,
        "raw_product": "",
    }


def test_only_version_verified_hops_name_a_product() -> None:
    found = gate_products.verified_products(
        [
            _decision(_hop("srv-1"), _hop("srv-2", "openssl", version_verified=False), at=NOW - timedelta(days=1)),
            _decision(_hop("SRV-1")),
            {"scope": {"sources": [{"chain": [_hop("srv-3", "glibc", version_basis="in_range")]}]}},
            None,
        ]
    )
    assert found.labels == {"kernel": True, "glibc": False}
    assert found.cited == {"srv-1": {"kernel": NOW}, "srv-3": {"glibc": None}}


@pytest.mark.parametrize(
    ("vendor", "version"),
    [
        ("red_hat", "0:5.14.0-427.85.1.el9_4"),
        ("Red Hat", "0:6.12.0-55.el10"),
        ("canonical", "5.15.0-130.140"),
        ("", "5.15.0-1080-azure"),
        ("", "6.1.115-126.197.amzn2023"),
    ],
)
def test_a_distribution_build_is_not_comparable(vendor: str, version: str) -> None:
    state = member_states.member_states("kernel", FIXES, [_row("srv-1", vendor, version)])["srv-1"]["seen"]
    assert (state["status"], state["status_reason"]) == ("not_comparable", gate_products.DISTRIBUTION_BUILD)


def test_an_upstream_build_is_compared_with_the_fix_of_its_line() -> None:
    rows = [_row("srv-1", "linux", "6.6.100"), _row("srv-2", "linux", "6.6.124"), _row("srv-3", "linux", "6.7.1")]
    states = member_states.member_states("kernel", FIXES, rows)
    assert {n: s["seen"]["status"] for n, s in states.items()} == {
        "srv-1": "below_fixed",
        "srv-2": "fixed",
        "srv-3": "not_comparable",
    }


def test_a_product_with_no_fix_known_to_apply_is_not_comparable() -> None:
    products: list[tuple[str, str | list[str]]] = [("Linux", FIXES), ("Google Chrome", "157.0")]
    assert gate_products.fix_of("kernel", True, products[:1]) == FIXES
    assert gate_products.fix_of("kernel", False, products[:1]) is None
    assert gate_products.fix_of("kernel", True, products) is None
    assert gate_products.fix_of("Google Chrome", False, products) == "157.0"
    seen = member_states.member_states("kernel", None, [_row("srv-1", "linux", "6.6.124")])["srv-1"]["seen"]
    assert (seen["status"], seen["status_reason"]) == ("not_comparable", gate_products.FIX_NOT_KNOWN_FOR_PRODUCT)


def test_no_member_is_set_apart_when_the_gate_record_is_unread() -> None:
    row = {"name": "srv-1", "asset_id": "a1", "in_inventory": True, "product_read": False}
    answer = {"version_source": "inventory", "assets": [row], versions.GATE_NOT_READ: True}
    versions.set_apart_unaffected(answer)
    assert row["affected"] is True and "apart_reason" not in row
    assert versions.GATE_NOT_READ not in answer


def _event(kind: str, at: datetime, **kw: Any) -> SimpleNamespace:
    base = {"from_value": None, "to_value": None, "reason": None, "evidence": None, "work_item_id": None}
    return SimpleNamespace(**{**base, "kind": kind, "at": at, **kw})


def _asked(hosts: str, **kw: Any) -> SimpleNamespace:
    values = {"at": VERDICT_AT, "to_value": "open", "reason": "the build", "evidence": hosts, **kw}
    return _event("evidence_request", **values)


NOTE = _event("note", VERDICT_AT, reason="Verdict scoping: unproven.")
READ: dict[str, datetime | None] = {"srv-1": NOW, "srv-2": NOW - timedelta(days=5)}


@pytest.mark.parametrize(
    ("rows", "answered"),
    [
        pytest.param([_asked("srv-1")], True, id="a-member-read-since"),
        pytest.param([_asked("srv-1, laptop-9")], False, id="another-host"),
        pytest.param([_asked("srv-2")], False, id="a-member-read-before"),
        pytest.param([_asked("srv-1 and all developer laptops")], False, id="words-that-are-no-host"),
        pytest.param([], False, id="no-host-on-record"),
        pytest.param([_asked("srv-1", at=VERDICT_AT - timedelta(days=1))], False, id="asked-before-the-verdict"),
        pytest.param(
            [_asked("srv-1"), _event("gate", NOW, from_value="ctem.validation", to_value="waited")],
            False,
            id="a-decision-waits",
        ),
        pytest.param(
            [
                _asked("srv-1"),
                _event("gate", VERDICT_AT, from_value="ctem.validation", to_value="waited"),
                _event("gate", NOW, from_value="ctem.validation", to_value="cancelled"),
            ],
            False,
            id="a-decision-ended-unanswered",
        ),
        pytest.param(
            [
                _asked("srv-1"),
                _event("gate", VERDICT_AT, from_value="ctem.validation", to_value="waited"),
                _event("gate", NOW, from_value="ctem.validation", to_value="answered"),
            ],
            True,
            id="a-decision-answered",
        ),
        pytest.param(
            [
                _asked("srv-1"),
                _event(
                    "exposure_read",
                    VERDICT_AT,
                    evidence='{"sources": [], "unreadable": [{"name": "edr", "reason": "no build for some laptops"}]}',
                ),
            ],
            False,
            id="a-source-unreadable",
        ),
    ],
)
def test_the_question_of_an_unsettled_scoping_is_answered_only_when_its_hosts_are_members_read_since(
    rows: list[Any], answered: bool
) -> None:
    assert close.question_answered([NOTE, *rows], VERDICT_AT, READ) is answered


def test_a_check_that_failed_again_is_dated_by_its_last_proof() -> None:
    check = {
        "provider": "scan",
        "ref": "r1",
        "result": "failed",
        "evidence_type": "exposure",
        "at": NOW.isoformat(),
        "observed_at": (NOW - timedelta(hours=1)).isoformat(),
    }
    first = _event("validation", VERDICT_AT, to_value="failed", evidence="scan:r1")
    (hold,) = not_relevant_hold.holds_of(SimpleNamespace(validations=[check]), [first], now=NOW)
    assert (hold.fact, hold.since, hold.proven_at) == (not_relevant_hold.CHECK_FACT, VERDICT_AT, NOW)
