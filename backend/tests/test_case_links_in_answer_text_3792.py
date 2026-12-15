"""XTM One case links in free-text answers and run results are guarded (#3792).

A CTEM loop run result linked a related case as ``https://ctem.ctem.<host>/ctem/cases/<id>``:
the #3784 guard covered the case page in structured fields only, so answer text kept the dead
link. The text pipeline now rebuilds a case link on the ``FRONTEND_URL`` host and demotes one it
cannot rebuild to plain text.
"""

import asyncio
import json

import pytest
from app.core.config import settings
from app.services.url_guard import (finalize_platform_links, guard_json_urls,
                                    guard_urls)

CASE = "11111111-2222-3333-4444-555555555555"
GOOD = f"https://one.example/ctem/cases/{CASE}"
DOUBLED = f"https://ctem.ctem.one.example/ctem/cases/{CASE}"


@pytest.fixture(autouse=True)
def _frontend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "https://one.example")
    monkeypatch.setattr(settings, "url_guard_enabled", True)


def test_a_raw_doubled_host_case_link_is_rebuilt() -> None:
    assert guard_urls(f"Related case: {DOUBLED}.", ["https://ocrq.example"]) == f"Related case: {GOOD}."


def test_a_markdown_doubled_host_case_link_is_rebuilt() -> None:
    assert guard_urls(f"See [the VPN case]({DOUBLED}).", []) == f"See [the VPN case]({GOOD})."


def test_a_relative_case_path_is_put_on_the_xtm_one_host() -> None:
    assert guard_urls(f"Open /ctem/cases/{CASE.upper()} now", []) == f"Open {GOOD} now"


@pytest.mark.parametrize(
    "text",
    [
        f"Case: {GOOD}",
        f"[case]({GOOD})",
        f"Foreign: https://elsewhere.example/ctem/cases/{CASE}",
        f"Code: `{DOUBLED}`",
        f"```\n{DOUBLED}\n```",
        "All cases: https://one.example/ctem/cases?state=open",
        "Board: https://one.example/ctem/cases/kanban",
    ],
)
def test_text_left_as_written(text: str) -> None:
    assert guard_urls(text, []) == text


def test_a_markdown_case_link_with_code_after_the_id_is_demoted_to_its_label() -> None:
    text = f'See [the case]({DOUBLED}".replace("ctem.ctem) today'
    assert guard_urls(text, []) == "See the case today"


def test_a_raw_case_link_with_a_short_id_is_not_an_active_link() -> None:
    out = guard_urls("Case https://one.example/ctem/cases/96ba1fe7 is open", [])
    assert out == "Case `https://one.example/ctem/cases/96ba1fe7` is open"


def test_a_raw_case_link_with_code_after_the_id_keeps_no_mangled_host() -> None:
    out = guard_urls(f'Link {DOUBLED}".replace("ctem.ctem", "ctem")', [])
    assert "ctem.ctem.one.example" not in out.split('"')[0]
    assert out.startswith(f"Link {GOOD}")


def test_the_switch_off_leaves_the_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "url_guard_enabled", False)
    text = f"Related case: {DOUBLED}"
    assert guard_urls(text, []) == text


def test_without_frontend_url_the_text_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "frontend_url", "")
    text = f"Related case: {DOUBLED}"
    assert guard_urls(text, []) == text


async def _no_bases() -> list[str]:
    return []


def test_finalize_guards_a_free_text_run_result() -> None:
    out = asyncio.run(finalize_platform_links(f"Related case: {DOUBLED}", _no_bases, json_payload=False))
    assert out == f"Related case: {GOOD}"


def test_a_prose_field_of_a_structured_result_is_guarded() -> None:
    text = json.dumps({"summary": f"Related case: {DOUBLED} is open"})
    assert json.loads(guard_json_urls(text, []))["summary"] == f"Related case: {GOOD} is open"
