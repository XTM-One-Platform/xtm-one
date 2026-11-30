"""The compose overlays run under Docker Compose and podman-compose alike.

podman-compose keeps the value of a ``!override`` tag as written: a ``${...}``
in it reaches the engine unsubstituted (the dev platform failed with "invalid
port format" and never started). So a tagged value carries no variable, and the
dev platform drops the base ``4000:4000`` with a ``!reset`` while
``platform-proxy`` publishes its API on ``DEV_PLATFORM_PORT``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

_OVERLAYS = ["docker-compose.dev.yml", "docker-compose.e2e.yml", "docker-compose.relay-e2e.yml"]


@dataclass(frozen=True)
class _Tagged:
    tag: str
    value: Any


def _compose(name: str) -> dict:
    """A compose file of the repository, its ``!reset`` / ``!override`` values kept with their tag."""

    class _Loader(yaml.SafeLoader):
        pass

    def tagged(loader, suffix, node):
        if isinstance(node, yaml.ScalarNode):
            value = loader.construct_scalar(node)
        elif isinstance(node, yaml.SequenceNode):
            value = loader.construct_sequence(node, deep=True)
        else:
            value = loader.construct_mapping(node, deep=True)
        return _Tagged(f"!{suffix}", value)

    _Loader.add_multi_constructor("!", tagged)
    return yaml.load((REPO_ROOT / name).read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506 - SafeLoader with tags kept as values


def _tagged_values(node: Any, path: str = ""):
    if isinstance(node, _Tagged):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _tagged_values(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _tagged_values(value, f"{path}[{index}]")


def _strings(node: Any):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(key)
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)


@pytest.mark.parametrize("overlay", _OVERLAYS)
def test_no_tagged_value_carries_a_variable(overlay):
    tagged = list(_tagged_values(_compose(overlay)))

    for path, value in tagged:
        assert not any("$" in text for text in _strings(value.value)), f"{overlay}{path}"


def test_the_dev_platform_publishes_its_api_on_the_dev_port_only():
    base = _compose("docker-compose.yml")["services"]
    dev = _compose("docker-compose.dev.yml")["services"]

    assert base["platform"]["ports"] == ["4000:4000"]
    assert dev["platform"]["ports"] == _Tagged("!reset", [])
    assert dev["platform"]["depends_on"]["platform-proxy"] == {"condition": "service_started"}
    assert dev["platform-proxy"]["ports"] == ["${DEV_BIND_ADDRESS:-127.0.0.1}:${DEV_PLATFORM_PORT:-8100}:8100"]
    assert "8100" in dev["platform"]["command"]
    assert 'net.connect(8100, "platform")' in dev["platform-proxy"]["command"][-1]
