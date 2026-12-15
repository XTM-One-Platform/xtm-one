"""``FILIGRAN_EXPERIENCE`` is a registered flag, off by default, and documented.

UI only for now: no backend route reads it. It reaches the frontend through
``GET /auth/config`` (``resolve_enabled_feature_flags``), which lists it only
when enabled. See ``dev-docs/filigran-experience-feature-flag.md``.
"""

from __future__ import annotations

from pathlib import Path

from app.core.feature_flags import (FLAG_CONDITIONS, KNOWN_FEATURE_FLAGS,
                                    is_feature_enabled,
                                    resolve_enabled_feature_flags)

FLAG = "FILIGRAN_EXPERIENCE"
REPO = Path(__file__).resolve().parents[2]


def test_flag_is_registered_with_no_condition_of_the_deployment():
    assert FLAG in KNOWN_FEATURE_FLAGS
    assert FLAG not in FLAG_CONDITIONS


def test_flag_is_off_and_not_listed_by_default(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.enabled_features", "")
    assert is_feature_enabled(FLAG) is False
    assert FLAG not in resolve_enabled_feature_flags()


def test_flag_is_listed_when_named_or_with_the_wildcard(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.enabled_features", FLAG)
    assert FLAG in resolve_enabled_feature_flags()
    monkeypatch.setattr("app.core.config.settings.enabled_features", "*")
    assert FLAG in resolve_enabled_feature_flags()


def test_flag_is_in_the_frontend_registry_and_documented():
    utils = (REPO / "frontend" / "src" / "lib" / "utils.ts").read_text(encoding="utf-8")
    assert f'"{FLAG}"' in utils
    assert (REPO / "dev-docs" / "filigran-experience-feature-flag.md").is_file()
    config_doc = (REPO / "docs" / "docs" / "deployment" / "configuration.md").read_text(encoding="utf-8")
    assert f"`{FLAG}`" in config_doc
