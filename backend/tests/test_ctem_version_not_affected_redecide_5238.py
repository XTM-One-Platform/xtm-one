# SPDX-License-Identifier: Apache-2.0

"""#5238 review: a ``version_not_affected`` discard stays eligible for a re-decision.

The proof holds only for the inventory read when the signal was decided. A re-sighting and
the parked recheck after a profile change decide it again, like a ``to_validate`` signal; a
discard for any other reason (a person's dismissal included) is still left alone.
"""

from __future__ import annotations

import inspect

import pytest

from app.models.ctem_signal import PARKED_WHERE, CtemSignal
from app.services.ctem.cases import signal_admission
from app.services.ctem.scoping import scope_gate as gate
from app.services.ctem.scoping import scope_gate_store as store


def _row(state: str, reason_code: str | None) -> CtemSignal:
    return CtemSignal(state=state, decision={"reason_code": reason_code} if reason_code else {})


def test_version_not_affected_discard_is_recognised() -> None:
    assert store.version_not_affected(_row("discarded", gate.VERSION_NOT_AFFECTED_CODE))
    assert not store.version_not_affected(_row("discarded", store.DISMISSED_CODE))
    assert not store.version_not_affected(_row("to_validate", gate.VERSION_NOT_AFFECTED_CODE))


@pytest.mark.parametrize(
    ("state", "reason_code", "expected"),
    [
        ("discarded", gate.VERSION_NOT_AFFECTED_CODE, True),
        ("to_validate", "version_not_verified", True),
        ("watchlist", None, True),
        ("discarded", store.DISMISSED_CODE, False),
        ("discarded", "repository_not_imported", False),
        ("confirmed", None, False),
    ],
)
def test_re_sighting_decides_a_version_not_affected_discard_again(
    state: str, reason_code: str | None, expected: bool
) -> None:
    assert store.re_decided_on_sighting(_row(state, reason_code)) is expected


def test_evaluate_after_record_uses_the_re_sighting_rule() -> None:
    source = inspect.getsource(signal_admission.evaluate_after_record)
    assert "re_decided_on_sighting(row)" in source


def test_recheck_parked_selects_version_not_affected_discards() -> None:
    assert f"'{gate.VERSION_NOT_AFFECTED_CODE}'" in PARKED_WHERE
    assert "state = 'to_validate'" in PARKED_WHERE
    assert "PARKED_WHERE" in inspect.getsource(store.parked_owed)
