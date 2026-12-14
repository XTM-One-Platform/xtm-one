"""The XTM Hub origin the SPA document may connect to (``services/xtm_hub_connect_origins.py``).

It comes from ``XTM_HUB_DEFAULT_URL`` alone, behind the ``FILIGRAN_EXPERIENCE``
flag and XTM One mode. The header the catch-all builds from it is pinned in
``test_spa_catchall_api_404.py``.
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services.xtm_hub_connect_origins import xtm_hub_connect_origins

_DEFAULT = "https://hub.default.example.com"


@pytest.fixture(autouse=True)
def flag_on(monkeypatch):
    """Flag on, XTM One mode, a known default Hub."""
    monkeypatch.setattr(settings, "enabled_features", "FILIGRAN_EXPERIENCE")
    monkeypatch.setattr(settings, "platform_mode", "xtm_one")
    monkeypatch.setattr(settings, "xtm_hub_default_url", _DEFAULT)


def test_the_default_hub_is_named():
    assert xtm_hub_connect_origins() == (_DEFAULT,)


def test_the_origin_is_the_bare_scheme_host_and_port_of_the_default_hub(monkeypatch):
    monkeypatch.setattr(settings, "xtm_hub_default_url", "https://hub.default.example.com:8443/some/path/")
    assert xtm_hub_connect_origins() == ("https://hub.default.example.com:8443",)


@pytest.mark.parametrize("default", ["not a url", "ftp://hub.example.com", "https://[::1]:3000", ""])
def test_a_default_hub_that_is_not_a_web_origin_names_nothing(monkeypatch, default):
    monkeypatch.setattr(settings, "xtm_hub_default_url", default)
    assert xtm_hub_connect_origins() == ()


@pytest.mark.parametrize("platform_mode", ["copilot", "dev"])
def test_a_copilot_like_platform_names_nothing(monkeypatch, platform_mode):
    monkeypatch.setattr(settings, "platform_mode", platform_mode)
    assert xtm_hub_connect_origins() == ()


@pytest.mark.parametrize("enabled", ["", "FLOW_BUILDER"])
def test_the_flag_off_names_nothing(monkeypatch, enabled):
    monkeypatch.setattr(settings, "enabled_features", enabled)
    assert xtm_hub_connect_origins() == ()
