# SPDX-License-Identifier: Apache-2.0
"""#5284: an Aikido finding reads as what it is, never as its numeric issue id.

The label of an Aikido issue signal comes from the fields Aikido's issue export and webhook send (``rule``,
``cve_id``, ``affected_package``, ``installed_version``, ``affected_file``, ``start_line``, the place it sits on,
``type``); :func:`exposure_findings.main_value` never returns a key built from the source's id.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services import exposure_findings as ef
from app.services.ctem.signals import signal_listeners as listeners


def _issue(**body: Any) -> dict[str, Any]:
    return {
        "event_type": "issue.open.created",
        "payload": {"id": 1418672846, "code_repo_name": "filigran/portal", **body},
    }


def _label(**body: Any) -> str:
    matched = listeners.match("aikido", "issue_open_created", _issue(**body))
    assert matched is not None
    return str(matched[1]["label"])


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (
            {
                "type": "open_source",
                "cve_id": "cve-2024-4068",
                "affected_package": "braces",
                "installed_version": "3.0.2",
            },
            "CVE-2024-4068 braces 3.0.2 (open source)",
        ),
        (
            {"type": "sast", "rule": "SQL injection", "affected_file": "app/db.py", "start_line": 42},
            "SQL injection in app/db.py:42 (sast)",
        ),
        (
            {"type": "iac", "rule": "S3 bucket is public", "affected_file": "infra/main.tf"},
            "S3 bucket is public in infra/main.tf (iac)",
        ),
        (
            {
                "type": "leaked_secret",
                "rule": "AWS access key",
                "affected_file": ".env",
                "start_line": 3,
                "secret": "AKIA-X",
            },
            "AWS access key in .env:3 (leaked secret)",
        ),
        (
            {
                "type": "docker_container",
                "cve_id": "CVE-2023-0286",
                "affected_package": "openssl",
                "installed_version": "1.1.1",
                "container_repo_name": "filigran/api",
            },
            "CVE-2023-0286 openssl 1.1.1 in filigran/api (docker container)",
        ),
    ],
)
def test_each_aikido_issue_type_reads_as_what_it_is(body: dict[str, Any], expected: str) -> None:
    label = _label(**body)
    assert label == expected
    assert "1418672846" not in label


def test_a_leaked_secret_label_never_carries_the_secret() -> None:
    matched = listeners.match(
        "aikido", "issue_open_created", _issue(type="leaked_secret", affected_file=".env", secret="AKIA-NEVER")
    )
    assert matched is not None
    assert "AKIA-NEVER" not in json.dumps(matched[1])


def test_the_issue_id_stays_the_dedupe_key_and_the_row_title_is_the_label() -> None:
    matched = listeners.match("aikido", "issue_open_created", _issue(type="sast", rule="XSS", affected_file="a.js"))
    assert matched is not None
    fields = matched[1]
    assert fields["external_id"] == "1418672846"
    row = ef.from_signal_fields(fields, asset_key="filigran/portal", trigger_path="code_flaw")
    assert row is not None
    assert row.external_id == "1418672846"
    assert row.title == "XSS in a.js (sast)"
    assert row.stored_main_value() == "XSS in a.js (sast)"


def test_an_issue_naming_nothing_keeps_its_subject_label() -> None:
    assert _label(type="open_source") == "filigran/portal"


def _dict(**kw: Any) -> dict[str, Any]:
    return {
        "asset_key": "filigran/portal",
        "finding_key": "",
        "kind": "code_flaw",
        "title": "",
        "identity_keys": [],
    } | kw


def test_a_source_id_key_is_never_the_main_value() -> None:
    assert ef.main_value(_dict(finding_key="id:1418672846")) == "filigran/portal"
    assert ef.main_value(_dict(finding_key="id:1418672846", asset_key="")) == ""
    assert ef.main_value(_dict(finding_key="id:1", title="XSS in a.js (sast)")) == "XSS in a.js (sast)"
