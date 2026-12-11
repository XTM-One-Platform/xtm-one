"""The OpenAEV module health reads of the module checker (#101 S15b-2c,
platform-health.md 13.5): registered, read-only by name and by method, allow-listed,
and answering what the module holds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.integrations.providers.openaev import _common as openaev_common
from app.integrations.providers.openaev import build_tools, health_reads
from app.services.health import module_analyst
from app.services.tool_classification import infer_tool_type
from app.tools.base import CallableToolExecutor, ToolCall

TOKEN = "https://demo.openaev.io||test-token"
GET_NAMES = ("get_openaev_platform_health", "list_openaev_expectations_due")
SEARCH_NAMES = ("get_openaev_data_health", "get_openaev_error_rate")
HEALTH_NAMES = GET_NAMES + SEARCH_NAMES
SEARCH_PATHS = {"/api/scenarios/search", "/api/exercises/search", "/api/atomic-testings/search"}
HEALTH_DATA_PATH = "/api/xtm-one/health/data"


class _Resp:
    def __init__(self, body: Any) -> None:
        self._body = body

    def json(self) -> Any:
        return self._body


class _FakeApi:
    """Answers by path; records every (method, path) the reads send."""

    #: ``GET /api/me``: an admin by default, so the reads keep their full-scope answer.
    ME: tuple[Any, str | None] = ({"user_admin": True}, None)

    def __init__(self, answers: dict[str, tuple[Any, str | None]], me: tuple[Any, str | None] | None = None) -> None:
        self.answers = answers
        self.me = me or self.ME
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kwargs: Any
    ) -> tuple[_Resp | None, str | None]:
        if path == "/api/me":
            body, err = self.me
            return (None, err) if err else (_Resp(body), None)
        self.calls.append((method, path))
        if "json" in kwargs:
            self.bodies.append(kwargs["json"])
        body, err = self.answers.get(path, (None, "404 not found"))
        return (None, err) if err else (_Resp(body), None)


async def _call(monkeypatch: pytest.MonkeyPatch, fake: _FakeApi, name: str) -> str:
    monkeypatch.setattr(health_reads, "_api", fake)
    # The read scope (GET /api/me) goes through the shared helper.
    monkeypatch.setattr(openaev_common, "_api", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    result = await executor.execute_tool(ToolCall(id="c", name=name, arguments={}))
    assert not result.is_error, result.content
    return result.content


def test_the_module_health_reads_are_registered_read_only_and_allow_listed() -> None:
    executor = CallableToolExecutor()
    defs = {t.name: t for t in build_tools(TOKEN, executor)}
    for name in HEALTH_NAMES:
        assert name in defs and name in executor._handlers, name
        assert infer_tool_type(name) == "read", name
        assert module_analyst.refuse_module_tool("openaev", name) is None, name
        assert defs[name].input_schema["properties"] == {}, name
        assert len(defs[name].description) <= 200, name


async def test_every_request_of_the_reads_is_a_get(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeApi(
        {"/api/settings": ({}, None), "/api/tenant-settings": ({}, None), "/api/injects/expectations": ([], None)}
    )
    for name in GET_NAMES:
        await _call(monkeypatch, fake, name)
    assert fake.calls and all(method == "get" for method, _ in fake.calls)


class _Counts(_FakeApi):
    """Answers every search with ``totalElements`` from ``count(path, filters)``."""

    def __init__(self, count: Any, me: tuple[Any, str | None] | None = None) -> None:
        super().__init__({}, me)
        self.count = count

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kwargs: Any
    ) -> tuple[_Resp | None, str | None]:
        if path == "/api/me":
            return await super().__call__(base_url, headers, method, path, action, **kwargs)
        if "json" not in kwargs:
            # A GET (the #10040 health data read): the base answers, 404 unless given.
            return await super().__call__(base_url, headers, method, path, action, **kwargs)
        await super().__call__(base_url, headers, method, path, action, **kwargs)
        filters = (kwargs["json"].get("filterGroup") or {}).get("filters", [])
        value = self.count(path, filters)
        return (None, value) if isinstance(value, str) else (_Resp({"totalElements": value, "content": []}), None)


async def test_the_search_reads_post_size_one_searches_with_known_operators(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Counts(lambda path, filters: 3)
    for name in SEARCH_NAMES:
        await _call(monkeypatch, fake, name)
    searches = [(m, p) for m, p in fake.calls if p != HEALTH_DATA_PATH]
    assert searches and all(m == "post" and p in SEARCH_PATHS for m, p in searches)
    # #2997 S3: the one non-search request is the health data GET.
    assert all(m == "get" for m, p in fake.calls if p == HEALTH_DATA_PATH)
    assert all(body["size"] == 1 for body in fake.bodies)
    for body in fake.bodies:
        if "filterGroup" in body:
            assert openaev_common._validate_filter_group(body["filterGroup"]) == ""


async def test_data_health_counts_totals_weekly_updates_and_stuck_simulations(monkeypatch: pytest.MonkeyPatch) -> None:
    def count(path: str, filters: list[dict[str, Any]]) -> int:
        keys = {f["key"]: f for f in filters}
        if "exercise_status" in keys:
            return 2 if keys["exercise_status"]["values"] == ["RUNNING"] else 1
        if not filters:
            return 40
        return 6 if len(filters) == 1 else 9

    out = await _call(monkeypatch, _Counts(count), "get_openaev_data_health")
    assert "Scenarios: total 40; updated last 7 days 6, weekly mean of the 3 weeks before 3.0" in out
    assert "Atomic testings: total 40" in out
    assert "Simulations running over 24 h past their end: 2" in out
    assert "Simulations canceled in the last 24 h: 1" in out
    # An OpenAEV without the #10040 endpoint: those checks stay not run, with the cause.
    assert "not exposed by this OpenAEV (its health data endpoint, OpenAEV #10040, answered: 404 not found)" in out


async def test_data_health_keeps_going_past_a_refused_search(monkeypatch: pytest.MonkeyPatch) -> None:
    def count(path: str, filters: list[dict[str, Any]]) -> Any:
        return "timed out" if path == "/api/scenarios/search" else 5

    # A read that is not an auth failure keeps the others going; a refused
    # credential is the whole answer (#4765: test_openaev_health_reads_auth_failure_4765.py).
    out = await _call(monkeypatch, _Counts(count), "get_openaev_data_health")
    assert "Scenarios: timed out" in out
    assert "Simulations: total 5" in out


async def test_error_rate_counts_errors_per_day_with_the_mean(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[dict[str, Any]]] = []

    def count(path: str, filters: list[dict[str, Any]]) -> int:
        seen.append(filters)
        return len(seen)

    out = await _call(monkeypatch, _Counts(count), "get_openaev_error_rate")
    assert len(seen) == 7
    assert all(
        f[0] == {"key": "inject_status", "operator": "eq", "values": ["ERROR", "PARTIAL"], "mode": "or"} for f in seen
    )
    assert "7-day daily mean 4.0; today 7" in out
    assert "not exposed by the OpenAEV API" in out
    # A refused count is the whole answer, error first (#4765: test_openaev_health_reads_auth_failure_4765.py).
    out = await _call(monkeypatch, _Counts(lambda path, filters: "timed out"), "get_openaev_error_rate")
    assert out == "OpenAEV error rate: timed out"


HEALTH_DATA = {
    "data_completeness": {
        "scenarios_without_inject": {"count": 2, "total": 10, "sample": ["s1", "s2"]},
        "simulations_without_target": {"count": 0, "total": 4, "sample": []},
        "assets_without_group": {"count": 30, "total": 3300, "sample": ["a1"]},
        "injects_without_expectation": {"count": 0, "total": 0, "sample": []},
    },
    "data_consistency": {
        "duplicate_assets_by_hostname": {"groups": 1, "assets": 2, "sample": [["a1", "a2"]]},
        "duplicate_assets_by_ip": {"groups": 0, "assets": 0, "sample": []},
    },
    "module_link": {
        "opencti_configured": True,
        "opencti_last_call": {"at": "2026-11-29T09:00:00Z", "success": False, "error": "HTTP 502"},
    },
}


class _HealthData(_Counts):
    """The searches answer 0; the #10040 endpoint answers ``body``."""

    def __init__(self, body: Any) -> None:
        super().__init__(lambda path, filters: 0)
        self.body = body

    async def __call__(
        self, base_url: str, headers: Any, method: str, path: str, action: str, **kwargs: Any
    ) -> tuple[_Resp | None, str | None]:
        if path == HEALTH_DATA_PATH:
            self.calls.append((method, path))
            return _Resp(self.body), None
        return await super().__call__(base_url, headers, method, path, action, **kwargs)


async def test_data_health_reads_completeness_duplicates_and_the_link_from_the_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2997 S3: the three checks that were not run read OpenAEV #10040, counts and ids only."""
    fake = _HealthData(HEALTH_DATA)
    out = await _call(monkeypatch, fake, "get_openaev_data_health")
    assert ("get", HEALTH_DATA_PATH) in fake.calls
    assert "Scenarios with no inject: 2 of 10, 20.0% (sample ids: s1, s2)" in out
    assert "Simulations with no target: 0 of 4, 0.0%" in out
    assert "Assets in no asset group (dynamic groups resolved): 30 of 3300, 0.9% (sample ids: a1)" in out
    assert "Injects with no expectation: 0 of 0" in out
    assert "Duplicate assets by hostname: 1 group(s), 2 asset(s) involved (sample groups: a1, a2)" in out
    assert "Duplicate assets by IP: 0 group(s), 0 asset(s) involved" in out
    assert "OpenCTI link: configured true; last call at 2026-11-29T09:00:00Z: failure (HTTP 502)" in out
    assert "not exposed" not in out


async def test_data_health_reads_a_partial_endpoint_answer_as_not_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _call(
        monkeypatch, _HealthData({"module_link": {"opencti_configured": False}}), "get_openaev_data_health"
    )
    assert "Scenarios with no inject: not reported by this OpenAEV" in out
    assert "Duplicate assets by IP: not reported by this OpenAEV" in out
    assert "OpenCTI link: configured false; last call: none recorded since OpenAEV last started" in out


# ── The caller's read scope (#1444): OpenAEV answers an empty page, never a 403 ──

LIMITED = ({"user_admin": False, "user_is_admin_or_bypass": False, "user_capabilities": ["ACCESS_DASHBOARDS"]}, None)


async def test_data_health_under_a_grant_limited_identity_says_the_zero_is_not_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await _call(monkeypatch, _Counts(lambda path, filters: 0, me=LIMITED), "get_openaev_data_health")
    assert out.startswith("Scope: this OpenAEV identity reads only what it holds a grant on")
    assert "Scenarios: total 0 visible to this identity (scope-limited; not proof the platform is empty)" in out
    assert "Simulations running over 24 h past their end: 0 visible to this identity" in out
    assert "total 0;" not in out


async def test_data_health_under_an_admin_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _call(monkeypatch, _Counts(lambda path, filters: 0), "get_openaev_data_health")
    assert out.startswith("OpenAEV data health:")
    assert "Scenarios: total 0; updated last 7 days 0" in out
    assert "Scope:" not in out


@pytest.mark.parametrize(
    "me",
    [
        ({"user_admin": False, "user_capabilities": ["ACCESS_ASSESSMENT"]}, None),
        ({"user_admin": False, "user_is_admin_or_bypass": True, "user_capabilities": []}, None),
    ],
    ids=["access-assessment", "bypass"],
)
async def test_a_capability_that_reads_everything_is_full_scope(
    monkeypatch: pytest.MonkeyPatch, me: tuple[Any, str | None]
) -> None:
    out = await _call(monkeypatch, _Counts(lambda path, filters: 0, me=me), "get_openaev_error_rate")
    assert "Scope:" not in out
    assert "visible to this identity" not in out


async def test_a_failed_me_read_is_an_unknown_scope_never_a_full_one(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _Counts(lambda path, filters: 0, me=(None, "OpenAEV error (HTTP 500)"))
    out = await _call(monkeypatch, fake, "get_openaev_error_rate")
    assert out.startswith("Scope: unknown (GET /api/me failed: OpenAEV error (HTTP 500))")
    assert "0 visible to this identity (scope unknown; not proof the platform is empty)" in out


async def test_the_scope_is_read_once_per_tool_set(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[str] = []

    class _Me(_Counts):
        async def __call__(
            self, base_url: str, headers: Any, method: str, path: str, action: str, **kwargs: Any
        ) -> tuple[_Resp | None, str | None]:
            if path == "/api/me":
                reads.append(path)
            return await super().__call__(base_url, headers, method, path, action, **kwargs)

    fake = _Me(lambda path, filters: 0, me=LIMITED)
    monkeypatch.setattr(health_reads, "_api", fake)
    monkeypatch.setattr(openaev_common, "_api", fake)
    executor = CallableToolExecutor()
    build_tools(TOKEN, executor)
    for name in SEARCH_NAMES:
        await executor.execute_tool(ToolCall(id="c", name=name, arguments={}))
    assert reads == ["/api/me"]


async def test_platform_health_answers_version_licence_services_and_links(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeApi(
        {
            "/api/settings": (
                {
                    "platform_version": "3.261116.1",
                    "platform_license": {
                        "license_type": "standard",
                        "license_is_enterprise": True,
                        "license_is_validated": True,
                        "license_is_expired": False,
                        "license_expiration_date": "2027-01-31T00:00:00Z",
                    },
                    "xtm_composer_version": "1.2.0",
                    "xtm_hub_enable": True,
                    "xtm_hub_reachable": False,
                    "smtp_service_available": "true",
                },
                None,
            ),
            "/api/tenant-settings": (
                {"xtm_opencti_enable": True, "xtm_opencti_url": "https://cti.example", "xtm_opencrq_enable": False},
                None,
            ),
        }
    )
    out = await _call(monkeypatch, fake, "get_openaev_platform_health")
    assert "Version: 3.261116.1" in out
    # #2997: judged against XTM One's own supported minimum, so platform_version_licence runs.
    assert 'version "3.261116.1" is within the supported range' in out
    assert "enterprise true, validated true, expired false, expires 2027-01-31T00:00:00Z" in out
    assert "XTM Hub reachable: false" in out
    assert "IMAP available: unknown" in out
    assert "OpenCTI link: enabled true, URL set true" in out
    assert "not exposed" not in out
    assert "OpenCRQ link: enabled false, URL set false" in out


async def test_platform_health_keeps_going_past_a_refused_read(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeApi(
        {"/api/settings": (None, "timed out"), "/api/tenant-settings": ({"xtm_opencti_enable": False}, None)}
    )
    out = await _call(monkeypatch, fake, "get_openaev_platform_health")
    assert "Platform settings: timed out" in out
    assert "OpenCTI link: enabled false" in out


async def test_expectations_due_count_by_type_overdue_and_oldest(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.now(UTC)
    rows = [
        {
            "inject_expectation_type": "DETECTION",
            "inject_expectation_created_at": (now - timedelta(hours=10)).isoformat(),
            "inject_expiration_time": 3600,
        },
        {
            "inject_expectation_type": "PREVENTION",
            "inject_expectation_created_at": (now - timedelta(minutes=5)).isoformat(),
            "inject_expiration_time": 3600,
        },
        {"inject_expectation_type": "MANUAL"},
    ]
    fake = _FakeApi({"/api/injects/expectations": (rows, None)})
    out = await _call(monkeypatch, fake, "list_openaev_expectations_due")
    assert "3 (DETECTION 1, MANUAL 1, PREVENTION 1)" in out
    assert "1 past their expiration time" in out
    assert "oldest created " + (now - timedelta(hours=10)).isoformat()[:16] in out


async def test_expectations_due_none_and_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    out = await _call(monkeypatch, _FakeApi({"/api/injects/expectations": ([], None)}), "list_openaev_expectations_due")
    assert out == "OpenAEV expectations due: none waiting for a result."
    out = await _call(
        monkeypatch, _FakeApi({"/api/injects/expectations": (None, "timed out")}), "list_openaev_expectations_due"
    )
    assert out == "OpenAEV expectations due: timed out"
