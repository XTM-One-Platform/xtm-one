"""Install a fake ``_trpc`` for every module that reads OpenCRQ outside its agent tools.

Each of them binds ``_trpc`` by name, as ``test_opencrq_trpc_contract.py`` requires, so a fake set on
``_common`` alone would leave their calls going out.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.opencrq import _common, primary_assets, risk_scenarios, supporting_assets


def stub_trpc(monkeypatch: pytest.MonkeyPatch, fake: Any) -> None:
    """Answer the OpenCRQ calls of the services and of the provider's readers with *fake*."""
    for module in (_common, primary_assets, risk_scenarios, supporting_assets):
        monkeypatch.setattr(module, "_trpc", fake)
