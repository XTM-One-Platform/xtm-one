# SPDX-License-Identifier: Apache-2.0
"""Every OpenAEV copy gets a clear name, and a case scenario is completed in place (#4584).

* :mod:`copy_naming`: ``<original> - <purpose> <id8> <YYYY-MM-DD>``, ``(duplicate)`` stripped,
  unique among the siblings read.
* Each duplicate path (scenario, simulation, inject, atomic test, payload, phishing template,
  threat arsenal action, sample launch copy) renames its copy right after the duplicate.
* A launch with ``case_id`` completes and launches the case scenario itself: no copy, the
  non-deciding injects disabled, placeholders kept disabled, the rest on the case assets.
* The boot repair names and links the ``(duplicate)`` copies case validations ran, idempotently.

HTTP is mocked.
"""

from __future__ import annotations

import copy
import uuid
from datetime import date
from typing import Any

import pytest
from app.integrations.providers.openaev import (build_tools, injects, phishing,
                                                simulations, testing,
                                                threat_arsenal)
from app.integrations.providers.openaev.copy_naming import (
    copy_answer, copy_name, has_duplicate_suffix, rename_copy,
    strip_duplicate_suffix, unique_name)
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
TODAY = date.today().isoformat()
COPY_ID = "c0ffee00-1111-2222-3333-444455556666"


class _Resp:
    def __init__(self, data: Any) -> None:
        self._data = data
        self.content = b"{}"

    def json(self) -> Any:
        return self._data


# --------------------------------------------------------------------------- the helper


def test_copy_name_strips_the_suffix_and_says_why() -> None:
    name = copy_name("Ransomware check (duplicate)", "Retest", COPY_ID, today=date(2026, 12, 10))
    assert name == "Ransomware check - retest c0ffee00 2026-12-10"
    assert not has_duplicate_suffix(name)


def test_copy_name_strips_stacked_suffixes_and_defaults_the_purpose() -> None:
    assert strip_duplicate_suffix("A (duplicate) (Duplicate)") == "A"
    assert copy_name("A (duplicate)", "", "ab-cd", today=date(2026, 1, 2)) == "A - copy abcd 2026-01-02"


def test_a_name_collision_gets_a_unique_name() -> None:
    taken = ["Check - edit c0ffee00 2026-12-10", "check - edit c0ffee00 2026-12-10 (2)"]
    name = copy_name("Check (duplicate)", "edit", COPY_ID, today=date(2026, 12, 10), taken=taken)
    assert name == "Check - edit c0ffee00 2026-12-10 (3)"
    assert unique_name("Free", taken) == "Free"


async def test_rename_copy_reports_a_failed_write_and_never_raises() -> None:
    async def read() -> tuple[Any, str | None]:
        return {"scenario_name": "S (duplicate)"}, None

    async def write(_: dict[str, Any], __: str) -> str | None:
        raise RuntimeError("boom")

    name, err = await rename_copy(read, write, "scenario_name", purpose="edit", ref=COPY_ID)
    assert name.startswith("S - edit c0ffee00 ")
    assert err and "boom" in err
    assert "failed" in copy_answer("scenario", COPY_ID, name, err)


# --------------------------------------------------------------------------- the duplicate paths


class _Fake:
    """A store of OpenAEV objects by path; a duplicate POST mints ``COPY_ID`` with OpenAEV's suffix."""

    def __init__(self, base: str, id_key: str, name_key: str, original: dict[str, Any], siblings: list[str]) -> None:
        self.base, self.id_key, self.name_key = base, id_key, name_key
        self.objects: dict[str, dict[str, Any]] = {"orig": {**original, id_key: "orig"}}
        self.siblings = siblings
        self.puts: list[tuple[str, dict[str, Any]]] = []

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        if (method == "post" and path.endswith("/search")) or (method == "get" and path.endswith("/injects")):
            rows = [{self.name_key: n} for n in self.siblings]
            return _Resp({"content": rows} if method == "post" else rows), None
        oid = path.rstrip("/").removesuffix("/duplicate").rsplit("/", 1)[-1]
        if method == "post" and oid == "orig":
            dup = copy.deepcopy(self.objects["orig"])
            dup[self.id_key] = COPY_ID
            dup[self.name_key] = f"{dup[self.name_key]} (duplicate)"
            self.objects[COPY_ID] = dup
            return _Resp(dup), None
        if method == "get" and oid in self.objects:
            return _Resp(copy.deepcopy(self.objects[oid])), None
        if method == "put" and oid in self.objects:
            body = kw["json"]
            self.puts.append((path, body))
            self.objects[oid].update(body)
            return _Resp(copy.deepcopy(self.objects[oid])), None
        return _Resp({}), None


async def _call(tool: str, arguments: dict[str, Any]) -> str:
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c1", name=tool, arguments=arguments))
    assert not result.is_error, result.content
    return result.content


def _assert_named(fake: _Fake, answer: str, base: str, purpose: str, suffix: str = "") -> None:
    stored = fake.objects[COPY_ID][fake.name_key]
    assert stored == f"{base} - {purpose} c0ffee00 {TODAY}{suffix}", stored
    assert "(duplicate)" not in stored
    assert f"named '{stored}'" in answer


@pytest.mark.parametrize(
    ("module", "tool", "fake_args", "arguments"),
    [
        (
            simulations,
            "manage_openaev_scenario",
            ("/api/scenarios", "scenario_id", "scenario_name", {"scenario_name": "Base"}),
            {"action": "duplicate", "scenario_id": "orig"},
        ),
        (
            simulations,
            "manage_openaev_simulation",
            ("/api/exercises", "exercise_id", "exercise_name", {"exercise_name": "Base"}),
            {"action": "duplicate", "exercise_id": "orig"},
        ),
        (
            testing,
            "manage_openaev_payload",
            (
                "/api/payloads",
                "payload_id",
                "payload_name",
                {
                    "payload_name": "Base",
                    "payload_type": "Command",
                    "payload_source": "MANUAL",
                    "payload_status": "VERIFIED",
                    "payload_platforms": ["Linux"],
                    "command_executor": "bash",
                    "command_content": "id",
                },
            ),
            {"action": "duplicate", "payload_id": "orig"},
        ),
        (
            phishing,
            "manage_openaev_phishing",
            (
                "/api/phishing/email-templates",
                "phishing_email_template_id",
                "phishing_email_template_name",
                {"phishing_email_template_name": "Base", "phishing_email_template_subject": "Hi"},
            ),
            {"action": "duplicate", "resource": "email_template", "resource_id": "orig"},
        ),
    ],
)
async def test_each_duplicate_path_names_its_copy(
    monkeypatch: pytest.MonkeyPatch, module: Any, tool: str, fake_args: tuple[Any, ...], arguments: dict[str, Any]
) -> None:
    base, id_key, name_key, original = fake_args
    fake = _Fake(base, id_key, name_key, original, siblings=[])
    monkeypatch.setattr(module, "_api", fake.api)
    answer = await _call(tool, {**arguments, "copy_purpose": "Retest"})
    _assert_named(fake, answer, "Base", "retest")


async def test_a_duplicate_whose_name_is_taken_gets_a_unique_name(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Fake(
        "/api/scenarios",
        "scenario_id",
        "scenario_name",
        {"scenario_name": "Base"},
        siblings=[f"Base - edit c0ffee00 {TODAY}"],
    )
    monkeypatch.setattr(simulations, "_api", fake.api)
    answer = await _call(
        "manage_openaev_scenario", {"action": "duplicate", "scenario_id": "orig", "copy_purpose": "edit"}
    )
    _assert_named(fake, answer, "Base", "edit", " (2)")


async def test_the_inject_duplicate_names_its_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Fake("/api/scenarios/s1/injects", "inject_id", "inject_title", {"inject_title": "Base"}, siblings=[])
    monkeypatch.setattr(injects, "_api", fake.api)
    monkeypatch.setattr(
        injects, "stored_inject_input", lambda stored, change: ({**stored, **change}, None), raising=True
    )
    answer = await _call(
        "manage_openaev_inject", {"action": "duplicate", "scope": "scenario", "parent_id": "s1", "inject_id": "orig"}
    )
    _assert_named(fake, answer, "Base", "copy")


async def test_the_atomic_test_duplicate_names_its_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Fake("/api/atomic-testings", "inject_id", "inject_title", {"inject_title": "Base"}, siblings=[])

    async def api(base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        # The atomic copy is read at /api/injects/{id} and written at /api/atomic-testings/{id}.
        return await fake.api(
            base_url, headers, method, path.replace("/api/injects/", "/api/atomic-testings/"), action, **kw
        )

    monkeypatch.setattr(testing, "_api", api)
    monkeypatch.setattr(testing, "stored_atomic_input", lambda stored, change: ({**stored, **change}, None))
    answer = await _call("manage_openaev_atomic_testing", {"action": "duplicate", "inject_id": "orig"})
    _assert_named(fake, answer, "Base", "copy")


async def test_the_threat_arsenal_duplicate_names_and_tags_its_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Fake("/api/threat_arsenals", "action_id", "action_name", {"action_name": "Base"}, siblings=[])
    monkeypatch.setattr(threat_arsenal, "_api", fake.api)

    async def no_siblings(_: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(threat_arsenal, "_search_arsenal_by_name", no_siblings, raising=False)
    monkeypatch.setattr(threat_arsenal, "_merge_update_body", lambda current, changes: ({**current, **changes}, None))
    answer = await _call("manage_openaev_threat_arsenal", {"action": "duplicate", "action_id": "orig"})
    assert "(duplicate)" not in fake.objects[COPY_ID]["action_name"]
    assert fake.objects[COPY_ID]["action_name"].startswith("Base - copy c0ffee00 ")
    assert "named 'Base - copy c0ffee00" in answer


# --------------------------------------------------------------------------- the case scenario in place


def _case_inject(inject_id: str, *, enabled: bool = True, expects: bool = True) -> dict[str, Any]:
    return {
        "inject_id": inject_id,
        "inject_title": f"Inject {inject_id}",
        "inject_injector_contract": {"injector_contract_id": "contract-1", "injector_contract_platforms": []},
        "inject_content": {"asset_groups": ["windows-fleet"]},
        "inject_teams": [],
        "inject_assets": [],
        "inject_asset_groups": [{"asset_group_id": "windows-fleet"}],
        "inject_tags": [],
        "inject_enabled": enabled,
        "inject_expectations": [{"expectation_type": "PREVENTION"}] if expects else [],
    }


class _CaseOpenAEV:
    """Case scenario ``s1``: a placeholder (disabled), an inconclusive check on a group, a new check."""

    def __init__(self) -> None:
        self.injects = {
            "placeholder": _case_inject("placeholder", enabled=False),
            "inconclusive": _case_inject("inconclusive", expects=False),
            "new": _case_inject("new"),
        }
        self.created: list[str] = []
        self.launched: list[str] = []

    async def api(self, base_url: str, headers: Any, method: str, path: str, action: str, **kw: Any) -> Any:
        parts = path.strip("/").split("/")
        if method == "post" and path.endswith("/exercise/running"):
            self.launched.append(parts[2])
            return _Resp({"simulation_id": f"sim-of-{parts[2]}"}), None
        if method == "post" and len(parts) == 3 and parts[1] == "scenarios":
            self.created.append(parts[2])
            return _Resp({"scenario_id": "copy"}), None
        if method == "get" and path.startswith("/api/exercises/"):
            return _Resp({"exercise_name": "Run", "exercise_status": "RUNNING"}), None
        if method == "get" and path.startswith("/api/endpoints/"):
            return _Resp({"asset_id": parts[2], "endpoint_platform": "Windows"}), None
        if method == "get" and len(parts) == 4:
            return _Resp(list(copy.deepcopy(self.injects).values())), None
        if method == "get" and len(parts) == 5:
            return _Resp(copy.deepcopy(self.injects[parts[4]])), None
        if method == "put" and len(parts) == 6 and parts[5] == "activation":
            self.injects[parts[4]]["inject_enabled"] = kw["json"]["inject_enabled"]
            return _Resp({}), None
        if method == "put" and len(parts) == 5:
            body = kw["json"]
            stored = self.injects[parts[4]]
            stored["inject_assets"] = list(body["inject_assets"])
            stored["inject_asset_groups"] = list(body["inject_asset_groups"])
            return _Resp(stored), None
        raise AssertionError((method, path))


async def test_a_case_validation_completes_and_launches_the_case_scenario_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _CaseOpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    answer = await _call(
        "manage_openaev_scenario",
        {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["h1", "h2"]},
    )
    assert fake.created == []  # zero new scenarios
    assert fake.launched == ["s1"]  # the original, so case.scenario == the simulation's scenario
    assert fake.injects["placeholder"]["inject_enabled"] is False
    assert fake.injects["inconclusive"]["inject_enabled"] is False
    assert fake.injects["new"]["inject_enabled"] is True
    assert fake.injects["new"]["inject_assets"] == ["h1", "h2"]
    assert fake.injects["new"]["inject_asset_groups"] == []
    assert "completed in place" in answer and "Launched scenario s1" in answer


async def test_a_retest_of_the_same_case_creates_no_scenario(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _CaseOpenAEV()
    monkeypatch.setattr(simulations, "_api", fake.api)
    for _ in range(2):
        await _call(
            "manage_openaev_scenario",
            {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["h1"]},
        )
    assert fake.created == []
    assert fake.launched == ["s1", "s1"]


async def test_a_case_with_no_deciding_inject_is_refused_before_any_write(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _CaseOpenAEV()
    fake.injects.pop("new")
    monkeypatch.setattr(simulations, "_api", fake.api)
    answer = await _call(
        "manage_openaev_scenario",
        {"action": "launch", "scenario_id": "s1", "case_id": "case-1", "asset_ids": ["h1"]},
    )
    assert "refused" in answer
    assert fake.launched == [] and fake.injects["inconclusive"]["inject_enabled"] is True


# --------------------------------------------------------------------------- the boot repair


class _Case:
    def __init__(self, validations: list[dict[str, Any]]) -> None:
        self.id = uuid.UUID("12345678-0000-0000-0000-000000000000")
        self.validations = validations


async def test_the_boot_repair_names_and_links_a_duplicate_copy_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import ctem_openaev_copy_repair as repair_mod

    monkeypatch.setattr(repair_mod, "flag_modified", lambda *_: None)
    scenarios = {"copy-1": {"scenario_id": "copy-1", "scenario_name": "Coverage (duplicate)", "scenario_tags": []}}
    writes: list[tuple[str, dict[str, Any]]] = []

    async def read(path: str) -> Any:
        if path.startswith("/api/exercises/"):
            return {"exercise_scenario": {"scenario_id": "copy-1"}}
        return copy.deepcopy(scenarios.get(path.rsplit("/", 1)[-1]))

    async def write(path: str, body: dict[str, Any]) -> str | None:
        writes.append((path, body))
        scenarios[path.rsplit("/", 1)[-1]].update(body)
        return None

    case = _Case([{"provider": "openaev", "kind": "validation", "ref": "sim-1", "result": "pending"}])
    assert await repair_mod.repair_case(case, read, write, today=date(2026, 12, 10)) == (1, 0)  # type: ignore[arg-type]
    assert scenarios["copy-1"]["scenario_name"] == "Coverage - validation 12345678 2026-12-10"
    assert case.validations[0]["copy_scenario_id"] == "copy-1"
    assert await repair_mod.repair_case(case, read, write, today=date(2026, 12, 10)) == (0, 0)  # type: ignore[arg-type]
    assert len(writes) == 1


async def test_the_boot_repair_leaves_a_clean_scenario_and_a_scenario_ref_alone() -> None:
    from app.services import ctem_openaev_copy_repair as repair_mod

    async def read(path: str) -> Any:
        if path.startswith("/api/exercises/"):
            return {"exercise_scenario": "s1"}
        return {"scenario_id": "s1", "scenario_name": "Coverage"}

    async def write(path: str, body: dict[str, Any]) -> str | None:
        raise AssertionError("no write expected")

    case = _Case(
        [
            {"provider": "openaev", "ref": "sim-1"},
            {"provider": "openaev", "ref": "scenario:s1"},
            {"provider": "tenable", "ref": "scan-1"},
        ]
    )
    assert await repair_mod.repair_case(case, read, write) == (0, 0)  # type: ignore[arg-type]


async def test_the_boot_repair_counts_an_unread_or_refused_entry_pending_and_a_gone_one_not() -> None:
    from app.services import ctem_openaev_copy_repair as repair_mod

    async def read(path: str) -> Any:
        if path == "/api/exercises/sim-unread":
            return None
        if path == "/api/exercises/sim-gone":
            return repair_mod.MISSING
        if path.startswith("/api/exercises/"):
            return {"exercise_scenario": {"scenario_id": path.rsplit("-", 1)[-1]}}
        if path.endswith("/unreadscn"):
            return None
        return {"scenario_id": "refused", "scenario_name": "Coverage (duplicate)"}

    async def write(path: str, body: dict[str, Any]) -> str | None:
        return "not written"

    case = _Case(
        [
            {"provider": "openaev", "ref": "sim-unread"},
            {"provider": "openaev", "ref": "sim-gone"},
            {"provider": "openaev", "ref": "sim-unreadscn"},
            {"provider": "openaev", "ref": "sim-refused"},
        ]
    )
    assert await repair_mod.repair_case(case, read, write) == (0, 3)  # type: ignore[arg-type]
    assert not any(repair_mod.COPY_FIELD in e for e in case.validations)


class _Session:
    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def scalar(self, *_: object, **__: object) -> bool:
        return True

    async def execute(self, *_: object, **__: object) -> None:
        return None

    async def commit(self) -> None:
        return None


@pytest.mark.parametrize(("pending", "marked"), [(0, True), (2, False)])
async def test_the_boot_repair_writes_its_marker_only_when_nothing_is_pending(
    monkeypatch: pytest.MonkeyPatch, pending: int, marked: bool
) -> None:
    from app.core import database
    from app.services import ctem_openaev_copy_repair as repair_mod

    marks: list[bool] = []

    async def not_done() -> bool:
        return False

    async def mark() -> None:
        marks.append(True)

    async def integrations(_db: Any) -> list[str]:
        return ["int-1"]

    async def fake_repair(*_: Any, **__: Any) -> dict[str, int]:
        return {"scanned": 1, "linked": 0, "pending": pending}

    monkeypatch.setattr(database, "async_session", _Session)
    monkeypatch.setattr(repair_mod, "_upgrade_done", not_done)
    monkeypatch.setattr(repair_mod, "_mark_upgrade_done", mark)
    monkeypatch.setattr(repair_mod, "_connected_integrations", integrations)
    monkeypatch.setattr(repair_mod, "repair", fake_repair)
    totals = await repair_mod.run_upgrade_repair()
    assert totals["pending"] == pending
    assert bool(marks) is marked
