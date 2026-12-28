# SPDX-License-Identifier: Apache-2.0

"""#4812: a declaration manifest's range (caret, tilde, >=) is read as a range, never as an "unreadable" pin."""

from __future__ import annotations

from typing import Any

import pytest

from app.integrations.providers.github import dependabot_close_guard as guard

SHA = "0123456789abcdef0123456789abcdef01234567"


def _facts(manifest: str, package: str, vulnerable_range: str, patched: str) -> dict[str, str]:
    return {
        "repository": "acme/app",
        "default_branch": "main",
        "manifest": manifest,
        "package": package,
        "vulnerable_range": vulnerable_range,
        "patched": patched,
        "alert": "12",
    }


def _decide(manifest: str, text: str, package: str, vulnerable_range: str, patched: str) -> guard.Verdict:
    return guard.decide(_facts(manifest, package, vulnerable_range, patched), SHA, text)


POETRY = '[tool.poetry]\nname = "app"\n\n[tool.poetry.dependencies]\npython = "^3.11"\ncryptography = "{spec}"\n'


# ── The acceptance cases of the issue ─────────────────────────────────


def test_a_poetry_caret_above_the_patched_version_closes_without_a_contradiction() -> None:
    verdict = _decide("pyproject.toml", POETRY.format(spec="^51.0.0"), "cryptography", "< 48.0.1", "48.0.1")
    assert verdict.action == guard.CLOSE
    assert "cryptography ^51.0.0 (>=51.0.0, <52.0.0)" in verdict.note and SHA[:12] in verdict.note
    assert "unreadable" not in verdict.note


def test_a_poetry_caret_still_admitting_a_vulnerable_version_contradicts_naming_the_range() -> None:
    verdict = _decide("pyproject.toml", POETRY.format(spec="^46.0.0"), "cryptography", "< 48.0.1", "48.0.1")
    assert verdict.action == guard.CONTRADICTION
    assert "^46.0.0" in verdict.note and "unreadable" not in verdict.note
    assert verdict.facts["pinned"] == "^46.0.0"
    assert verdict.facts["declared_range"] == ">=46.0.0, <47.0.0"
    assert verdict.facts["sha"] == SHA


def test_a_poetry_table_with_a_version_is_read() -> None:
    text = '[tool.poetry.group.dev.dependencies]\ncryptography = { version = "~51.2", extras = ["ssh"] }\n'
    assert _decide("pyproject.toml", text, "cryptography", "< 48.0.1", "48.0.1").action == guard.CLOSE


def test_a_pep_621_compound_range_closes() -> None:
    text = '[project]\nname = "app"\ndependencies = ["requests>=2", "cryptography>=51.0.0,<52"]\n'
    verdict = _decide("pyproject.toml", text, "cryptography", "< 48.0.1", "48.0.1")
    assert verdict.action == guard.CLOSE and ">=51.0.0" in verdict.note


def test_a_pep_621_optional_dependency_still_vulnerable_contradicts() -> None:
    text = '[project]\nname = "app"\n[project.optional-dependencies]\nssh = ["cryptography >= 40, < 49"]\n'
    assert _decide("pyproject.toml", text, "cryptography", "< 48.0.1", "48.0.1").action == guard.CONTRADICTION


def test_npm_tilde_at_the_patched_version_closes_and_caret_below_it_contradicts() -> None:
    closes = _decide("package.json", '{"dependencies": {"lodash": "~4.17.21"}}', "lodash", "< 4.17.21", "4.17.21")
    assert closes.action == guard.CLOSE
    stays = _decide("package.json", '{"dependencies": {"lodash": "^4.17.0"}}', "lodash", "< 4.17.21", "4.17.21")
    assert stays.action == guard.CONTRADICTION and stays.facts["declared_range"] == ">=4.17.0, <5.0.0"


def test_npm_or_ranges_contradict_when_one_alternative_is_vulnerable() -> None:
    text = '{"devDependencies": {"lodash": "^3.10.0 || ^4.17.21"}}'
    assert _decide("package.json", text, "lodash", "< 4.17.21", "4.17.21").action == guard.CONTRADICTION
    text = '{"devDependencies": {"lodash": ">=4.17.21 <5 || 5.x"}}'
    assert _decide("package.json", text, "lodash", "< 4.17.21", "4.17.21").action == guard.CLOSE


def test_a_cargo_bare_version_is_a_caret() -> None:
    text = '[package]\nname = "app"\nversion = "0.1.0"\n\n[dependencies]\nfoo = "1.5"\n'
    assert _decide("Cargo.toml", text, "foo", "< 1.4.0", "1.4.0").action == guard.CLOSE
    assert _decide("Cargo.toml", text, "foo", "< 1.6.0", "1.6.0").action == guard.CONTRADICTION


def test_a_requirements_range_is_read() -> None:
    text = "requests==2.32.3\ncryptography>=51.0.0  # bumped\n"
    assert _decide("requirements.txt", text, "cryptography", "< 48.0.1", "48.0.1").action == guard.CLOSE
    text = "cryptography~=46.0\n"
    assert _decide("requirements/base.txt", text, "cryptography", "< 48.0.1", "48.0.1").action == guard.CONTRADICTION


def test_a_lock_file_still_wins_and_behaves_as_before() -> None:
    lock = '[[package]]\nname = "cryptography"\nversion = "46.0.3"\n'
    verdict = _decide("poetry.lock", lock, "cryptography", "< 48.0.1", "48.0.1")
    assert verdict.action == guard.CONTRADICTION and verdict.facts["pinned"] == "46.0.3"
    package_lock = '{"packages": {"": {}, "node_modules/lodash": {"version": "4.17.21"}}}'
    assert _decide("package-lock.json", package_lock, "lodash", "< 4.17.21", "4.17.21").action == guard.CLOSE


def test_an_exact_pin_in_a_requirements_file_reads_as_today() -> None:
    verdict = _decide("requirements.txt", "cryptography==46.0.3\n", "cryptography", "< 48.0.1", "48.0.1")
    assert verdict.action == guard.CONTRADICTION and verdict.facts["pinned"] == "46.0.3"


@pytest.mark.parametrize(
    ("manifest", "text"),
    [
        ("package.json", '{"dependencies": {"lodash": "github:lodash/lodash#main"}}'),
        ("package.json", '{"dependencies": {"lodash": "workspace:*"}}'),
        (
            "pyproject.toml",
            '[tool.poetry.dependencies]\ncryptography = { git = "https://github.com/pyca/cryptography" }\n',
        ),
        ("requirements.txt", "cryptography @ git+https://github.com/pyca/cryptography@main\n"),
        ("Cargo.toml", '[dependencies]\nfoo = { path = "../foo" }\n'),
        ("requirements.txt", "cryptography\n"),
    ],
)
def test_a_declaration_without_a_readable_range_is_unread_never_a_false_contradiction(manifest, text) -> None:
    package = "lodash" if "lodash" in text else "foo" if "foo" in text else "cryptography"
    verdict = _decide(manifest, text, package, "< 48.0.1", "48.0.1")
    assert verdict.action == guard.UNREAD
    assert verdict.facts == {}


def test_a_package_gone_from_the_declaration_closes_as_before() -> None:
    verdict = _decide("package.json", '{"dependencies": {"react": "^18.0.0"}}', "lodash", "< 4.17.21", "4.17.21")
    assert verdict.action == guard.CLOSE and "no longer in" in verdict.note


# ── The range reader (pure) ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("spec", "bare", "expected"),
    [
        ("^51.0.0", "=", [">=51.0.0, <52.0.0"]),
        ("^0.2.3", "=", [">=0.2.3, <0.3.0"]),
        ("^0.0.3", "=", [">=0.0.3, <0.0.4"]),
        ("~4.17.21", "=", [">=4.17.21, <4.18.0"]),
        ("~1", "=", [">=1, <2"]),
        ("~=51.0", "==", [">=51.0, <52.0"]),
        (">=51.0.0,<52", "==", [">=51.0.0, <52"]),
        (">= 1.2.3 < 2", "=x", [">=1.2.3, <2"]),
        ("1.2.x", "=x", [">=1.2, <1.3"]),
        ("1.2", "=x", [">=1.2, <1.3"]),
        ("==1.2.*", "==", [">=1.2, <1.3"]),
        ("1.2.3 - 2.3.4", "=x", [">=1.2.3, <=2.3.4"]),
        ("1.5", "^", [">=1.5, <2.0"]),
        ("1.5.0", "=", ["==1.5.0"]),
        ("^1 || ^3", "=x", [">=1, <2", ">=3, <4"]),
    ],
)
def test_declared_interval_reads_the_common_range_syntaxes(spec: str, bare: str, expected: list[str]) -> None:
    read = guard.declared_interval(spec, bare=bare)
    assert read is not None and [interval.text() for interval in read] == expected


@pytest.mark.parametrize("spec", ["git+https://x/y.git", "file:../lib", "npm:other@1", "latest", "^not.a.version"])
def test_declared_interval_answers_none_for_what_is_not_a_range(spec: str) -> None:
    assert guard.declared_interval(spec) is None


def test_declared_ranges_reads_each_manifest_kind() -> None:
    pipfile = '[packages]\nrequests = "*"\n[dev-packages]\ncryptography = {version = ">=51"}\n'
    assert guard.declared_ranges("Pipfile", pipfile, "cryptography") == [(">=51", "==")]
    cargo = '[target."cfg(unix)".dependencies]\nbar = { package = "foo", version = "~1.5" }\n'
    assert guard.declared_ranges("Cargo.toml", cargo, "foo") == [("~1.5", "^")]
    assert guard.declared_ranges("setup.cfg", "install_requires = foo>=1\n", "foo") == []


async def test_the_reproduction_of_the_issue_closes_through_check() -> None:
    payload: dict[str, Any] = {
        "action": "fixed",
        "alert": {
            "number": 12,
            "dependency": {"package": {"ecosystem": "pip", "name": "cryptography"}, "manifest_path": "pyproject.toml"},
            "security_vulnerability": {
                "vulnerable_version_range": "< 48.0.1",
                "first_patched_version": {"identifier": "48.0.1"},
            },
        },
        "repository": {"id": 7, "full_name": "acme/app", "default_branch": "main"},
    }

    async def _read(_repository: str, _branch: str, _manifest: str) -> tuple[str, str | None]:
        return SHA, POETRY.format(spec="^51.0.0")

    verdict = await guard.check(payload, None, fetch=_read)
    assert verdict.action == guard.CLOSE and "^51.0.0" in verdict.note
