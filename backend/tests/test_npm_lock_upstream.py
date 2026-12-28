"""The Office add-in's package-lock.json names registry.npmjs.org only, and a mirrored lock is mapped back (#7165)."""

import json
from pathlib import Path

import pytest

from scripts import lock_upstream_urls as up

LOCK = Path(__file__).resolve().parents[2] / "apps" / "microsoft-office" / "package-lock.json"
MIRROR = "http://registry-mirror.example:8080"


def _lock(url: str) -> str:
    entry = {"version": "1.0.0", "resolved": url, "integrity": "sha512-AA=="}
    return json.dumps({"lockfileVersion": 3, "packages": {"node_modules/@scope/x": entry}}, indent=2) + "\n"


def test_the_committed_lock_names_the_public_registry_only() -> None:
    packages = json.loads(LOCK.read_text(encoding="utf-8"))["packages"]
    resolved = {name: entry["resolved"] for name, entry in packages.items() if "resolved" in entry}
    assert resolved
    other = {name: url for name, url in resolved.items() if not url.startswith(up.NPM_REGISTRY)}
    assert not other, f"run office-addin-lock-update again (#7165): {other}"


@pytest.mark.parametrize("registry", [f"{MIRROR}/npm/", f"{MIRROR}/npm"])
def test_the_mirror_base_is_read_from_the_registry_the_sandbox_sets(registry: str) -> None:
    assert up.npm_mirror_base(registry) == MIRROR


@pytest.mark.parametrize("registry", ["", "https://registry.npmjs.org/", "https://npm.example.com/"])
def test_any_other_registry_is_no_mirror(registry: str) -> None:
    assert up.npm_mirror_base(registry) is None


def test_main_maps_the_mirror_back_and_keeps_the_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "package-lock.json"
    lock.write_text(_lock(f"{MIRROR}/npm/@scope/x/-/x-1.0.0.tgz"), encoding="utf-8")
    monkeypatch.setenv("NPM_CONFIG_REGISTRY", f"{MIRROR}/npm/")
    assert up.main(["x", str(lock)]) == 0
    assert lock.read_text(encoding="utf-8") == _lock("https://registry.npmjs.org/@scope/x/-/x-1.0.0.tgz")


@pytest.mark.parametrize("left", [f"{MIRROR}/other/x.tgz", "https://registry-mirror.example/npm/x.tgz"])
def test_main_fails_when_the_mirror_host_is_left(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str) -> None:
    lock = tmp_path / "package-lock.json"
    lock.write_text(_lock(left), encoding="utf-8")
    monkeypatch.setenv("NPM_CONFIG_REGISTRY", f"{MIRROR}/npm/")
    assert up.main(["x", str(lock)]) == 1


def test_main_changes_nothing_without_a_mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "package-lock.json"
    before = _lock(f"{MIRROR}/npm/@scope/x/-/x-1.0.0.tgz")
    lock.write_text(before, encoding="utf-8")
    monkeypatch.delenv("NPM_CONFIG_REGISTRY", raising=False)
    assert up.main(["x", str(lock)]) == 0
    assert lock.read_text(encoding="utf-8") == before
