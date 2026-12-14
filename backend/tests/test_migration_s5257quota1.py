"""#5257 S8a-1: the data migration that stamps every stored quota config."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "s5257quota1_stamp_stored_quota_configs.py"


def _module():
    spec = importlib.util.spec_from_file_location("s5257quota1", _PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_an_override_without_a_limit_becomes_the_explicit_unlimited():
    m = _module()
    stored = {"agentic": {"default": None, "period": "monthly"}, "llm_proxy": {"period": "daily"}}

    assert m.stamp_quota_config(stored, override=True) == {
        "agentic": {"default": None, "period": "monthly", "unlimited": True, "rules_version": 2},
        "llm_proxy": {"period": "daily", "unlimited": True, "default": None, "rules_version": 2},
    }


def test_a_limit_is_kept_and_stamped():
    m = _module()
    stored = {"agentic": {"default": 0, "period": "monthly"}, "llm_proxy": {"per_model": {"m": 3}}}

    assert m.stamp_quota_config(stored, override=True) == {
        "agentic": {"default": 0, "period": "monthly", "rules_version": 2},
        "llm_proxy": {"per_model": {"m": 3}, "rules_version": 2},
    }


def test_the_platform_config_is_stamped_without_a_marker():
    m = _module()

    assert m.stamp_quota_config({"agentic": {"default": None}}, override=False) == {
        "agentic": {"default": None, "rules_version": 2}
    }


def test_the_stamp_is_idempotent_and_leaves_empty_types_alone():
    m = _module()
    stored = {"agentic": {"default": 5, "rules_version": 2}, "llm_proxy": None, "other": {}}

    once = m.stamp_quota_config(stored, override=True)

    assert once == stored
    assert m.stamp_quota_config(once, override=True) == once
    assert m.stamp_quota_config(None, override=True) is None
