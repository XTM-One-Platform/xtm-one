# SPDX-License-Identifier: Apache-2.0

"""A package of adapters answers for the modules it holds and for nothing else (#6761)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.channels.base import CHANNEL_MAX_CHARS, CHANNEL_TO_BOT_PROVIDER
from app.channels.profile import channel_profile
from app.channels.types import ChannelType
from app.core.adapter_package import AdapterPackage


@dataclass(frozen=True)
class _Adapter:
    name: str = ""


@pytest.fixture
def package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AdapterPackage[_Adapter]:
    name = f"adapters_{uuid.uuid4().hex}"
    root = tmp_path / name
    root.mkdir()
    (root / "__init__.py").write_text("")
    (root / "acme.py").write_text(f"from {__name__} import _Adapter\nADAPTER = _Adapter(name='Acme')\n")
    (root / "broken.py").write_text("ADAPTER = 'not an adapter'\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    return AdapterPackage(name, _Adapter)


def test_an_owner_is_answered_by_its_own_module(package: AdapterPackage[_Adapter]) -> None:
    adapter = package.get("acme")
    assert adapter == _Adapter(name="Acme")
    assert package.get("acme") is adapter
    assert package.keys() == ("acme", "broken")


@pytest.mark.parametrize("key", [None, "", "unknown", "acme.sub", "..acme", "__init__", "../acme"])
def test_a_key_the_package_does_not_hold_is_never_imported(package: AdapterPackage[_Adapter], key: str | None) -> None:
    assert package.get(key) is None


def test_a_module_without_an_adapter_is_refused(package: AdapterPackage[_Adapter]) -> None:
    with pytest.raises(TypeError, match="must export ADAPTER"):
        package.get("broken")


def test_the_channels_keep_their_bot_and_their_limit() -> None:
    assert list(CHANNEL_TO_BOT_PROVIDER.items()) == [
        ("slack", "slack_bot"),
        ("teams", "teams_bot"),
        ("whatsapp", "whatsapp_bot"),
        ("telegram", "telegram_bot"),
        ("discord", "discord_bot"),
        ("google_chat", "googlechat_bot"),
    ]
    assert CHANNEL_MAX_CHARS == {
        "whatsapp": 4096,
        "telegram": 4096,
        "slack": 39000,
        "teams": 20000,
        "discord": 2000,
        "google_chat": 4096,
        "web": 100000,
    }


def test_every_channel_but_the_web_has_a_profile() -> None:
    without = {channel for channel in ChannelType if channel_profile(channel.value) is None}
    assert without == {ChannelType.WEB, ChannelType.WEB_EMBED}
