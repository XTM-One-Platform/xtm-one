"""Long setting values in the three Intune policy reads: the filter reads them whole, and they are read to their end.

Each tool runs for real against a fake Microsoft Graph served through
``httpx.MockTransport``. The payloads keep the shape Graph answers (data invented).
"""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from app.integrations.http import clip_text
from app.integrations.providers import intune
from app.tools.base import CallableToolExecutor, ToolCall

BASE = "/beta/deviceManagement"
DENY = '<Deny ID="ID_DENY_X" FileName="bad.sys"/>'
XML = "<SiPolicy>" + '<Allow ID="ID_ALLOW_A" FileName="good.sys"/>' * 42 + DENY + "</SiPolicy>"

CATALOG = "intune_get_settings_catalog_policy"
ADMIN = "intune_get_admin_template"
INTENT = "intune_get_security_intent"
ID_ARGUMENT = {CATALOG: "policy_id", ADMIN: "template_id", INTENT: "intent_id"}
READS = tuple(ID_ARGUMENT)


def _simple(name: str, *values: Any, children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if children is not None:
        return {"settingDefinitionId": name, "groupSettingCollectionValue": [{"children": children}]}
    if len(values) == 1:
        return {"settingDefinitionId": name, "simpleSettingValue": {"value": values[0]}}
    return {"settingDefinitionId": name, "simpleSettingCollectionValue": [{"value": v} for v in values]}


def _setting(tool: str, name: str, value: Any) -> dict[str, Any]:
    """One setting holding one *value*, in the shape the read of *tool* gets from Graph."""
    if tool == CATALOG:
        return {"settingInstance": _simple(name, value)}
    if tool == ADMIN:
        presentation = {"value": value, "presentation": {"label": "Rules"}}
        return {"enabled": True, "definition": {"displayName": name}, "presentationValues": [presentation]}
    return {"definitionId": name, "valueJson": json.dumps(value)}


def _stored(tool: str, value: str) -> str:
    """*value* as the read of *tool* shows it: an intent holds JSON text."""
    return json.dumps(value) if tool == INTENT else value


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The settings of the policy ``p-1``, whichever read asks for them."""
    held: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith(("/definitionValues", "/settings")):
            return httpx.Response(200, json={"value": held})
        if path.endswith("/assignments"):
            return httpx.Response(200, json={"value": []})
        return httpx.Response(200, json={"id": "p-1", "name": "WDAC", "displayName": "WDAC", "settings": held})

    real_client = httpx.AsyncClient

    class _Client(real_client):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(answer)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return held


async def _call(tool: str, /, **arguments: Any) -> str:
    executor = CallableToolExecutor()
    intune.build_tools("tok", executor)
    call = ToolCall(id="c1", name=tool, arguments={ID_ARGUMENT[tool]: "p-1", **arguments})
    return (await executor.execute_tool(call)).content


def _matches(out: str) -> int:
    found = re.search(r"matching '.*?': (\d+)$", out, re.M | re.S)
    assert found, out
    return int(found[1])


def _named_calls(tool: str, out: str) -> list[dict[str, Any]]:
    """The arguments of every call that continues a value, as *out* names them."""
    calls = re.findall(rf"{tool}\({ID_ARGUMENT[tool]}='p-1', value_id='([\d:]+)', value_offset=(\d+)\)\]", out)
    return [{"value_id": value_id, "value_offset": int(offset)} for value_id, offset in calls]


async def _read_on(tool: str, call: dict[str, Any], **extra: Any) -> tuple[str, int]:
    """Follow *call* to the end of its value: the text read, and the number of calls."""
    text, count = "", 0
    following: list[dict[str, Any]] = [call]
    while following:
        assert count < 20
        out = await _call(tool, **following[0], **extra)
        assert len(out) < 13_000
        count += 1
        window = re.search(r", characters (\d+)-(\d+) of \d+:\n", out)
        assert window, out[:300]
        start, end = int(window[1]) - 1, int(window[2])
        assert start == following[0]["value_offset"]
        text += out[window.end() : window.end() + end - start]
        rest = out[window.end() + end - start :]
        following = _named_calls(tool, rest)
        assert following or rest == "\n[End of the value.]", rest
    return text, count


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS)
async def test_the_filter_finds_text_past_the_displayed_part_and_shows_it(
    settings: list[dict[str, Any]], tool: str
) -> None:
    settings += [_setting(tool, "other", "nothing here"), _setting(tool, "wdac", XML)]
    assert "bad.sys" not in await _call(tool)

    for wanted in ("bad.sys", "BAD.SYS", "ID_DENY_X", '<Deny ID="ID_DENY_X"'):
        out = await _call(tool, setting_filter=wanted)
        assert _matches(out) == 1, wanted
        assert "bad.sys" in out and "other" not in out, wanted
    out = await _call(tool, setting_filter="ID_DENY_Y")
    assert _matches(out) == 0
    assert "No setting at offset 0 (0 in all)." in out


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS)
@pytest.mark.parametrize(
    "value",
    [
        XML,
        "x" * 30_000,
        "".join(f"line {i}\n" for i in range(4_000)),
        "word " * 700 + "end",
        " " * 700 + "end  ",
        "a" * 490 + " " + "b" * 600,
    ],
    ids=["xml", "no-space", "newlines", "words", "spaces", "word-boundary"],
)
async def test_the_markers_rebuild_the_exact_value(settings: list[dict[str, Any]], tool: str, value: str) -> None:
    settings.append(_setting(tool, "wdac", value))
    stored = _stored(tool, value)
    out = await _call(tool)
    (first,) = _named_calls(tool, out)
    cut = first["value_offset"]
    head = f"{stored[:cut]} ... [truncated, {len(stored) - cut} more characters: read on with {tool}("
    assert head in out, out[:900]

    rest, count = await _read_on(tool, first)
    assert stored[:cut] + rest == stored
    assert count == -(-(len(stored) - cut) // 12_000)
    whole, _ = await _read_on(tool, {**first, "value_offset": 0})
    assert whole == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS)
async def test_the_named_call_holds_with_and_without_the_filter(settings: list[dict[str, Any]], tool: str) -> None:
    settings += [_setting(tool, f"other_{i}", "y" * 900) for i in range(3)]
    settings.append(_setting(tool, "wdac", XML))
    (call,) = _named_calls(tool, await _call(tool, setting_filter="Deny"))
    assert call["value_id"] == "3:0"
    assert call == _named_calls(tool, await _call(tool))[3]
    text, _ = await _read_on(tool, call)
    assert DENY in (json.loads('"' + text) if tool == INTENT else text)
    assert (text, 1) == await _read_on(tool, call, setting_filter="Deny")


@pytest.mark.asyncio
async def test_each_long_value_of_one_setting_is_read_to_its_end(settings: list[dict[str, Any]]) -> None:
    first, second, child, twin = ("a" * 700, "b" * 800, "c" * 900, "d" * 1_000)
    children = [_simple("child", child), _simple("child", "short"), _simple("child", twin)]
    settings += [
        {"settingInstance": _simple("two", first, second)},
        {"settingInstance": _simple("group", children=children)},
    ]
    calls = _named_calls(CATALOG, await _call(CATALOG))
    assert [c["value_id"] for c in calls] == ["0:0", "0:1", "1:0", "1:2"]
    for call, value in zip(calls, (first, second, child, twin), strict=True):
        assert (value, 1) == await _read_on(CATALOG, {**call, "value_offset": 0})
    assert "Value 1:2 (group / child), characters 1-1000 of 1000:" in await _call(CATALOG, value_id="1:2")


@pytest.mark.asyncio
async def test_each_long_presentation_value_is_read_to_its_end(settings: list[dict[str, Any]]) -> None:
    listed = [{"name": f"path{i}", "value": "C:\\Trusted"} for i in range(60)]
    held = [
        {"value": "a" * 700, "presentation": {"label": "First"}},
        {"values": listed, "presentation": {"label": "Second"}},
    ]
    settings.append({"enabled": True, "definition": {"displayName": "Locations"}, "presentationValues": held})
    calls = _named_calls(ADMIN, await _call(ADMIN))
    assert [c["value_id"] for c in calls] == ["0:0", "0:1"]
    text, _ = await _read_on(ADMIN, {**calls[1], "value_offset": 0})
    assert text == ", ".join(f"path{i}=C:\\Trusted" for i in range(60))


@pytest.mark.asyncio
async def test_the_intent_filter_matches_the_decoded_and_the_raw_json(settings: list[dict[str, Any]]) -> None:
    escaped = json.dumps(XML).replace("<", "\\u003c").replace(">", "\\u003e")
    nested = json.dumps([{"rules": [XML]}])
    fallback = {"definitionId": "fallback", "value": {"text": "z" * 600 + "Sécurité"}}
    for setting, wanted in (
        ({"definitionId": "escaped", "valueJson": escaped}, DENY),
        ({"definitionId": "escaped", "valueJson": escaped}, "\\u003cDeny"),
        ({"definitionId": "nested", "valueJson": nested}, DENY),
        ({"definitionId": "nested", "valueJson": nested}, '\\"ID_DENY_X\\"'),
        ({"definitionId": "not-json", "valueJson": XML}, DENY),
        (fallback, "sécurité"),
    ):
        settings[:] = [setting]
        out = await _call(INTENT, setting_filter=wanted)
        assert _matches(out) == 1, (setting["definitionId"], wanted)
        assert wanted.lower() in out.split("\nSettings 1-1 of 1:\n")[1].lower(), out


@pytest.mark.asyncio
async def test_the_excerpt_is_placed_in_the_original_text(settings: list[dict[str, Any]]) -> None:
    """A character that lowers to two never shifts the excerpt or the offset it names."""
    value = "\u0130" * 1_000 + "NEEDLE" + "z" * 200
    settings.append(_setting(CATALOG, "s", value))
    out = await _call(CATALOG, setting_filter="needle")
    assert f"[match at value_offset 1000: ...{'\u0130' * 80}NEEDLE{'z' * 80}...]" in out


@pytest.mark.asyncio
async def test_a_match_across_two_values_is_still_shown(settings: list[dict[str, Any]]) -> None:
    settings.append({"settingInstance": _simple("two", "a" * 600 + "end", "start")})
    out = await _call(CATALOG, setting_filter="end, start")
    assert _matches(out) == 1
    assert "end, start]" in out


@pytest.mark.asyncio
async def test_a_match_already_displayed_gets_no_excerpt(settings: list[dict[str, Any]]) -> None:
    settings += [_setting(CATALOG, "wdac", XML), _setting(CATALOG, "short", "SiPolicy")]
    out = await _call(CATALOG, setting_filter="SiPolicy")
    assert _matches(out) == 2
    assert "[match" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", READS)
async def test_a_value_that_is_not_there_is_refused(settings: list[dict[str, Any]], tool: str) -> None:
    settings.append(_setting(tool, "wdac", XML))
    for value_id in ("1:0", "0:1", "0", "wdac", "-1:0"):
        out = await _call(tool, value_id=value_id)
        assert out.startswith(f"Error: no value '{value_id}'."), out
    out = await _call(tool, value_id="0:0", value_offset=99_999)
    assert "no character at value_offset 99999" in out


def test_clip_text_keeps_its_cut_on_a_word_boundary() -> None:
    assert clip_text("alpha beta gamma", 12) == "alpha beta ... [truncated, 6 more characters]"
