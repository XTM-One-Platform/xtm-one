"""The connectivity-loss email of the XTM Hub registration, without a database.

What the message says and never says, where its button leads, whether it can
be sent at all (mode, kill switch, SMTP), and the kill switch's default.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from app.core import config
from app.core.config import settings
from app.services import xtm_hub_connectivity_email as connectivity

_WHEN = datetime(2026, 7, 14, 9, 30, tzinfo=UTC)
_HUB = "https://hub.example.com"


def test_the_kill_switch_is_on_unless_the_operator_turns_it_off(monkeypatch):
    monkeypatch.delenv("XTM_HUB_CONNECTIVITY_EMAIL_ENABLED", raising=False)
    assert config.Settings().xtm_hub_connectivity_email_enabled is True
    monkeypatch.setenv("XTM_HUB_CONNECTIVITY_EMAIL_ENABLED", "false")
    assert config.Settings().xtm_hub_connectivity_email_enabled is False


def test_the_email_says_when_the_last_check_succeeded_and_which_hub(monkeypatch):
    monkeypatch.setattr(connectivity, "is_feature_enabled", lambda _flag: False)

    subject, html, text = connectivity.build_email(_WHEN, _HUB)

    assert subject == "XTM One lost its connection to the XTM Hub"
    for body in (html, text):
        assert "2026-07-14 09:30 UTC" in body
        assert _HUB in body


def test_the_email_carries_no_token_and_no_address(monkeypatch):
    monkeypatch.setattr(connectivity, "is_feature_enabled", lambda _flag: False)

    _, html, text = connectivity.build_email(_WHEN, _HUB)

    for body in (html, text):
        assert "token" not in body.lower()
        assert re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", body) is None


@pytest.mark.parametrize(
    ("flag_on", "page"),
    [(True, "/filigran-experience#xtm-hub"), (False, "/settings/platform#xtm-hub")],
)
def test_the_button_leads_to_the_page_that_shows_the_registration(monkeypatch, flag_on, page):
    monkeypatch.setattr(connectivity, "is_feature_enabled", lambda flag: flag == "FILIGRAN_EXPERIENCE" and flag_on)

    _, html, text = connectivity.build_email(_WHEN, _HUB)

    assert f'href="{connectivity._link()}"' in html
    assert connectivity._link().endswith(page)
    assert connectivity._link() in text


@pytest.mark.parametrize(
    ("mode", "enabled", "smtp", "wanted"),
    [
        ("xtm_one", True, "smtp.acme.test", True),
        ("xtm_one", False, "smtp.acme.test", False),
        ("xtm_one", True, "", False),
        ("copilot", True, "smtp.acme.test", False),
        ("dev", True, "smtp.acme.test", False),
    ],
)
def test_the_email_is_wanted_in_xtm_one_mode_with_the_switch_on_and_smtp_configured(
    monkeypatch, mode, enabled, smtp, wanted
):
    monkeypatch.setattr(settings, "platform_mode", mode)
    monkeypatch.setattr(settings, "xtm_hub_connectivity_email_enabled", enabled)
    monkeypatch.setattr(settings, "smtp_hostname", smtp)

    assert connectivity.email_wanted() is wanted
