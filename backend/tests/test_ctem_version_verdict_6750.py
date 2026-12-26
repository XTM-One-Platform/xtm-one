# SPDX-License-Identifier: Apache-2.0

"""#6750: how one version stands on a flaw, read from numbers and stated ranges alone."""

import pytest

from app.services import ctem_version_verdict as versions


@pytest.mark.parametrize(
    ("version", "fixes", "gate", "case"),
    [
        # Between two patch numbers of one line, as near to one as to the other: the lower fix is no proof.
        ("6.0.1.0", ["6.0.2", "6.0", "5.5.2", "5.0.5"], versions.BELOW, versions.BELOW),
        ("6.0.0", ["6.0.2", "6.0", "5.5.2", "5.0.5"], versions.BELOW, versions.BELOW),
        ("7.7.1.62043", ["7.7.1.62043 without CU-500", "7.7.1.62043"], versions.BELOW, versions.BELOW),
        # Between two builds of one line: the fixes of two products, and the version does not say which it is.
        ("4.8.4900.0", ["4.8.4813.0", "4.8.9366.0"], versions.UNKNOWN, versions.UNKNOWN),
    ],
)
def test_a_version_between_two_fixes_of_its_line(version: str, fixes: list[str], gate: str, case: str) -> None:
    said = versions.verdict(version, fixes)
    assert said.status == versions.UNKNOWN
    assert versions.gate_reading(said, version, fixes) == gate
    assert versions.case_reading(said, version, fixes) == case
