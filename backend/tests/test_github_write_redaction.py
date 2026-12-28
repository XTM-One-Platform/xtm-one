"""GitHub write tools keep IP addresses, take secrets out and say so (#5433).

One policy (:mod:`app.integrations.providers.github.write_redaction`) on every write
path: issue create and update, comments, pull request create and update, reviews.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.integrations.providers.github import build_tools
from app.integrations.providers.github.write_redaction import SECRET_TYPES, redact_fields

_SAFE_REQUEST = "app.integrations.providers.github._common.safe_request"

IPV4 = "198.51.100.7"
IPV6 = "2001:db8:85a3::8a2e:370:7334"
AWS = "AKIAIOSFODNN7EXAMPLE"
TEXT = f"Host {IPV4} and {IPV6} reachable on port 3389 at vpn.example.com:443, key {AWS}"


def _tool(name: str):
    executor = MagicMock()
    executor.register = MagicMock()
    build_tools("fake-token", executor)
    return {c[0][0]: c[0][1] for c in executor.register.call_args_list}[name]


class _GitHub:
    """Answers every write with a stored object and records what was sent."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def __call__(self, client, method, url, provider, action, **kwargs):
        if "/contents/" in url:
            return httpx.Response(404, json={}), "not found"
        if method in ("post", "patch"):
            self.sent.append(kwargs.get("json") or {})
            return httpx.Response(
                201,
                json={
                    "number": 9,
                    "state": "open",
                    "html_url": "https://github.com/o/r/issues/9",
                    "head": {"ref": "b", "sha": "abc"},
                },
            ), None
        return httpx.Response(200, json={"body": "", "state": "open", "html_url": "h", "updated_at": "t"}), None


async def _nothing(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def _quiet_side_reads():
    with (
        patch("app.integrations.providers.github.issues.mark_self_action", new=_nothing, create=True),
        patch("app.integrations.providers.github.pulls.mark_self_action", new=_nothing, create=True),
    ):
        yield


def _kept_ips_and_redacted_key(written: str) -> None:
    assert IPV4 in written and IPV6 in written
    assert "vpn.example.com:443" in written and "port 3389" in written
    assert AWS not in written and "[AWS_KEY]" in written
    assert "[IP_ADDRESS]" not in written


def test_the_policy_redacts_secrets_only():
    assert "IP_ADDRESS" not in SECRET_TYPES and "EMAIL" not in SECRET_TYPES
    assert {"PRIVATE_KEY", "JWT_TOKEN", "AWS_KEY", "API_KEY", "PASSWORD"} == SECRET_TYPES
    out, note = redact_fields({"title": "t", "body": TEXT}, "a test")
    assert out["title"] == "t"
    _kept_ips_and_redacted_key(out["body"])
    assert note == "1 value redacted before writing (AWS_KEY: 1): body line 1"


def test_nothing_redacted_means_no_note():
    out, note = redact_fields({"body": f"Host {IPV4}, mail ops@example.com", "title": ""}, "a test")
    assert out == {"body": f"Host {IPV4}, mail ops@example.com", "title": ""}
    assert note == ""


def test_the_ip_types_can_still_be_asked_for():
    _, note = redact_fields({"body": TEXT}, "a test", SECRET_TYPES | {"IP_ADDRESS"})
    assert note == (
        "3 values redacted before writing (AWS_KEY: 1, IP_ADDRESS: 2): body line 1; body line 1; body line 1"
    )


def test_the_note_names_field_line_and_key_never_the_value(caplog: pytest.LogCaptureFixture) -> None:
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\nMIIdef\n-----END RSA PRIVATE KEY-----"
    body = f"Intro\n{pem}\n\nhide_secret: true\nShort secret: Horizon3\nclient_secret='sunflower42'"
    with caplog.at_level(logging.WARNING, logger="app.integrations.providers.github.write_redaction"):
        out, note = redact_fields({"title": "password=moonlight7", "body": body}, "a test")
    assert out["title"] == "password=[PASSWORD]"
    assert out["body"] == (
        "Intro\n[PRIVATE_KEY]\n\nhide_secret: true\nShort secret: [PASSWORD]\nclient_secret='[PASSWORD]'"
    )
    located = (
        "title line 1, after the key `password`; body line 2; "
        "body line 8, after the key `secret`; body line 9, after the key `secret`"
    )
    assert note == f"4 values redacted before writing (PASSWORD: 3, PRIVATE_KEY: 1): {located}"
    logged = caplog.records[-1].getMessage()
    assert located in logged
    for value in ("moonlight7", "Horizon3", "sunflower42", "MIIabc", "MIIdef"):
        assert value not in note and value not in logged


def test_the_note_names_a_quoted_key_without_its_quotes_nor_the_value() -> None:
    body = (
        '{\n  "user": "bob",\n  "client_secret": "sunflower42",\n  "enabled": true\n}\naccess_token=Bearer moonlight7'
    )
    out, note = redact_fields({"body": body}, "a test")
    assert out["body"] == body.replace("sunflower42", "[PASSWORD]").replace("moonlight7", "[PASSWORD]")
    assert note == (
        "2 values redacted before writing (PASSWORD: 2): "
        "body line 3, after the key `secret`; body line 6, after the key `access_token`"
    )


def test_a_note_locates_twenty_values_and_counts_the_rest() -> None:
    _, note = redact_fields({"title": "secret=abcd1", "body": "secret=abcd1\n" * 25}, "a test")
    assert note.startswith("26 values redacted before writing (PASSWORD: 26): title line 1, ")
    assert "body line 19, after the key `secret`; and 6 more" in note
    assert "body line 20" not in note


@pytest.mark.asyncio
async def test_create_github_issue_keeps_both_ips_and_names_the_redacted_key():
    gh = _GitHub()
    with patch(_SAFE_REQUEST, new=gh):
        out = await _tool("create_github_issue")(repo="o/r", title=f"fix(x): host {IPV4}", body=TEXT)
    assert gh.sent[-1]["title"] == f"fix(x): host {IPV4}"
    _kept_ips_and_redacted_key(gh.sent[-1]["body"])
    assert out.startswith("Issue #9 created")
    assert "1 value redacted before writing (AWS_KEY: 1)" in out


@pytest.mark.asyncio
async def test_update_github_issue_applies_the_same_policy():
    gh = _GitHub()
    with patch(_SAFE_REQUEST, new=gh):
        out = await _tool("update_github_issue")(repo="o/r", number=9, body=TEXT)
    _kept_ips_and_redacted_key(gh.sent[-1]["body"])
    assert "1 value redacted before writing (AWS_KEY: 1)" in out


@pytest.mark.asyncio
async def test_add_github_comment_applies_the_same_policy():
    gh = _GitHub()
    with patch(_SAFE_REQUEST, new=gh):
        out = await _tool("add_github_comment")(repo="o/r", issue_number=9, body=TEXT)
    _kept_ips_and_redacted_key(gh.sent[-1]["body"])
    assert out.startswith("Comment added")
    assert "1 value redacted before writing (AWS_KEY: 1)" in out


@pytest.mark.asyncio
async def test_a_clean_comment_answers_as_before():
    gh = _GitHub()
    with patch(_SAFE_REQUEST, new=gh):
        out = await _tool("add_github_comment")(repo="o/r", issue_number=9, body=f"Host {IPV4}")
    assert gh.sent[-1]["body"] == f"Host {IPV4}"
    assert out == "Comment added: https://github.com/o/r/issues/9"


@pytest.mark.asyncio
async def test_update_github_pr_applies_the_same_policy():
    gh = _GitHub()
    with patch(_SAFE_REQUEST, new=gh):
        out = await _tool("update_github_pr")(repo="o/r", number=9, body=TEXT)
    _kept_ips_and_redacted_key(gh.sent[-1]["body"])
    assert "1 value redacted before writing (AWS_KEY: 1)" in out
