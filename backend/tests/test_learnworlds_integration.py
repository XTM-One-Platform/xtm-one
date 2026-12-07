"""LearnWorlds provider: credential, school host, auth, paging, dates, summary, writes, catalog."""

from __future__ import annotations

import json

import httpx
import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG, build_dummy_token
from app.integrations.providers import learnworlds
from app.integrations.providers.learnworlds import _client
from app.integrations.providers.learnworlds._client import (
    build_learnworlds_token,
    envelope_error,
    iso_utc,
    normalize_school_url,
    parse_learnworlds_token,
    token_from_config,
)
from app.services.integration_tools import PROVIDER_TOOLS
from app.tools.base import CallableToolExecutor

SCHOOL = "https://academy.example.com"
TOKEN = build_learnworlds_token(SCHOOL, "lw-client", "client_credentials", "csecret")
API = "/admin/api/v2"

#: Recorded answers, shapes of the LearnWorlds API v2 (1 Apr 2026 = 1775001600).
APRIL_1 = 1775001600
COURSES_P1 = {
    "data": [
        {"id": "opencti-101", "title": "OpenCTI 101", "access": "free", "created": 1704067200, "modified": APRIL_1},
        {"id": "opencti-201", "title": "OpenCTI 201", "access": "paid", "price": 490, "created": 1735689600},
    ],
    "meta": {"page": 1, "totalItems": 3, "totalPages": 2},
}
COURSES_P2 = {
    "data": [{"id": "draft-x", "title": "Draft", "access": "draft", "created": APRIL_1}],
    "meta": {"page": 2, "totalItems": 3, "totalPages": 2},
}
PAYMENTS = {
    "data": [
        {
            "id": "p1",
            "product": {"id": "opencti-201", "type": "course"},
            "price": 490,
            "currency": "EUR",
            "created": APRIL_1 + 86400,
        },
        {
            "id": "p2",
            "product": {"id": "opencti-201", "type": "course"},
            "price": 490,
            "currency": "EUR",
            "created": 1735689600,
        },
    ],
    "meta": {"page": 1, "totalItems": 2, "totalPages": 1},
}


class _Recorder:
    """An httpx transport: the token endpoint, then API answers by path (a list is served in order)."""

    def __init__(self, routes: dict[str, object]):
        self.routes = routes
        self.requests: list[httpx.Request] = []
        self.token_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/admin/api/oauth2/access_token":
            self.token_calls += 1
            assert request.headers["Lw-Client"] == "lw-client"
            assert json.loads(request.content)["grant_type"] == "client_credentials"
            return httpx.Response(
                200,
                json={"success": True, "tokenData": {"access_token": f"bearer-{self.token_calls}", "expires_in": 8000}},
            )
        self.requests.append(request)
        answer = self.routes.get(request.url.path)
        if isinstance(answer, list) and answer and isinstance(answer[0], (httpx.Response, dict)):
            answer = answer.pop(0)
        if isinstance(answer, httpx.Response):
            return answer
        if answer is None:
            return httpx.Response(404, json={"errors": [{"code": 404, "message": "Not found"}], "success": False})
        return httpx.Response(200, json=answer)


@pytest.fixture
def lw_api(monkeypatch):
    def _install(routes):
        recorder = _Recorder(routes)
        transport = httpx.MockTransport(recorder)

        def _http(*args, **kwargs):
            kwargs.pop("transport", None)
            kwargs.pop("mounts", None)
            return httpx.AsyncClient(*args, transport=transport, **kwargs)

        monkeypatch.setattr(_client, "egress_client", _http)
        monkeypatch.setattr(_client, "guarded_client_options", lambda **_: {})
        monkeypatch.setattr(_client, "get_cached_app_token", lambda key: None)
        return recorder

    return _install


def _tools_for(token: str = TOKEN):
    executor = CallableToolExecutor()
    return learnworlds.build_tools(token, executor), executor


async def _call(executor, tool_name, /, **kwargs):
    return await executor.handler(tool_name)(**kwargs)


# --- credential ------------------------------------------------------------------


def test_token_round_trip():
    creds = parse_learnworlds_token(TOKEN)
    assert (creds.school_url, creds.client_id, creds.credential_type, creds.secret) == (
        SCHOOL,
        "lw-client",
        "client_credentials",
        "csecret",
    )
    assert creds.api_base == f"{SCHOOL}/admin/api/v2"
    assert creds.token_url == f"{SCHOOL}/admin/api/oauth2/access_token"


def test_secret_with_separator_round_trips():
    assert parse_learnworlds_token(build_learnworlds_token(SCHOOL, "c", "access_token", "a||b")).secret == "a||b"


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("academy.example.com", SCHOOL),
        ("https://academy.example.com/admin/api/v2", SCHOOL),
        ("https://Academy.Example.com/", SCHOOL),
        ("http://academy.example.com", ""),
        ("https://user:pw@academy.example.com", ""),
        ("", ""),
    ],
)
def test_school_url_is_https_host_only(typed, expected):
    assert normalize_school_url(typed) == expected


def test_token_from_config_reads_extra_config():
    token = token_from_config("s", {"school_url": "academy.example.com", "client_id": "c", "credential_type": "bogus"})
    creds = parse_learnworlds_token(token)
    assert (creds.school_url, creds.client_id, creds.credential_type, creds.secret) == (
        SCHOOL,
        "c",
        "client_credentials",
        "s",
    )


async def test_a_missing_credential_is_named_at_call_time():
    _, executor = _tools_for(build_learnworlds_token("http://insecure.example.com", "", "client_credentials", ""))
    answer = await _call(executor, "list_learnworlds_courses")
    assert "school URL, client ID, client secret" in answer and "https" in answer


def test_dates_and_envelope():
    assert iso_utc(APRIL_1) == "2026-04-01T00:00:00Z"
    assert iso_utc(APRIL_1 * 1000) == "2026-04-01T00:00:00Z"
    assert iso_utc("not a date") is None
    assert (
        envelope_error({"errors": [{"code": 400, "message": "Missing client_id"}], "success": False})
        == "Missing client_id"
    )
    assert envelope_error({"data": []}) is None


# --- auth, paging, dates ---------------------------------------------------------


async def test_courses_read_every_page_with_bearer_lw_client_and_iso_dates(lw_api):
    api = lw_api({f"{API}/courses": [COURSES_P1, COURSES_P2]})
    _, executor = _tools_for()
    answer = await _call(executor, "list_learnworlds_courses")
    assert "3 row(s) kept, 3 of 3 read over 2 page(s)" in answer
    assert "2026-04-01T00:00:00Z" in answer and "csecret" not in answer
    sent = api.requests[0]
    assert sent.headers["Authorization"] == "Bearer bearer-1"
    assert sent.headers["Lw-Client"] == "lw-client"
    assert [r.url.params["page"] for r in api.requests] == ["1", "2"]


async def test_since_filters_on_the_row_date(lw_api):
    lw_api({f"{API}/courses": [COURSES_P1, COURSES_P2]})
    _, executor = _tools_for()
    answer = await _call(executor, "list_learnworlds_courses", since="2026-01-01")
    # A course is dated by its creation: only the draft was created in 2026.
    assert "1 row(s) kept" in answer and "draft-x" in answer and "opencti-201" not in answer


async def test_a_401_mints_a_new_token_once(lw_api):
    unauthorized = httpx.Response(401, json={"errors": [{"message": "expired"}], "success": False})
    api = lw_api({f"{API}/users/a@b.c": [unauthorized, {"id": "u1", "email": "a@b.c"}]})
    _, executor = _tools_for()
    assert "u1" in await _call(executor, "get_learnworlds_user", user="a@b.c")
    assert api.token_calls == 2


async def test_access_token_mode_never_mints(lw_api):
    api = lw_api({f"{API}/users/u1": {"id": "u1"}})
    _, executor = _tools_for(build_learnworlds_token(SCHOOL, "lw-client", "access_token", "tok"))
    assert "u1" in await _call(executor, "get_learnworlds_user", user="u1")
    assert api.token_calls == 0
    assert api.requests[0].headers["Authorization"] == "Bearer tok"


async def test_an_error_envelope_on_a_200_is_a_failure(lw_api):
    lw_api({f"{API}/bundles/b1": {"errors": [{"message": "Bundle archived"}], "success": False}})
    _, executor = _tools_for()
    answer = await _call(executor, "get_learnworlds_bundle", bundle_id="b1")
    assert answer.startswith("Error:") and "Bundle archived" in answer


async def test_an_empty_listing_404_reads_as_no_rows(lw_api):
    lw_api({})
    _, executor = _tools_for()
    assert "0 row(s) kept" in await _call(executor, "list_learnworlds_certificates", course_id="opencti-101")


async def test_certificates_need_a_user_or_a_course(lw_api):
    api = lw_api({})
    _, executor = _tools_for()
    answer = await _call(executor, "list_learnworlds_certificates")
    assert answer.startswith("Error: give user or course_id")
    assert api.requests == []


# --- summary ---------------------------------------------------------------------


async def test_course_summary_counts_enrolments_completions_and_sales_of_the_window(lw_api):
    lw_api(
        {
            f"{API}/courses": [COURSES_P1, COURSES_P2],
            f"{API}/payments": PAYMENTS,
            f"{API}/courses/opencti-101/analytics": {"students": 120, "completed": 40},
            f"{API}/courses/opencti-201/analytics": {"students": 12, "completed": 3},
            f"{API}/courses/draft-x/users": {"data": [], "meta": {"totalItems": 0}},
        }
    )
    _, executor = _tools_for()
    answer = await _call(executor, "get_learnworlds_course_summary", since="2026-04-01")
    title, body = answer.split("\n", 1)
    rows = {row["id"]: row for row in json.loads(body)}
    assert "3 course(s) of 3" in title
    assert rows["opencti-101"]["enrollments"] == 120 and rows["opencti-101"]["completions"] == 40
    assert rows["opencti-101"]["last_update"] == "2026-04-01T00:00:00Z"
    assert rows["opencti-201"]["sales_in_window"] == 1 and rows["opencti-201"]["revenue_in_window"] == 490
    assert rows["draft-x"]["enrollments"] == 0


# --- writes ----------------------------------------------------------------------


async def test_enrol_posts_the_product_body(lw_api):
    api = lw_api({f"{API}/users/u1/enrollment": {"success": True}})
    _, executor = _tools_for()
    answer = await _call(executor, "enroll_learnworlds_user", user="u1", product_id="opencti-101")
    assert "done" in answer
    sent = api.requests[0]
    assert sent.method == "POST"
    assert json.loads(sent.content) == {
        "productId": "opencti-101",
        "productType": "course",
        "price": 0,
        "send_enrollment_email": False,
    }


async def test_a_write_is_never_retried_on_a_5xx(lw_api):
    api = lw_api({f"{API}/users/u1/tags": httpx.Response(503, json={"success": False})})
    _, executor = _tools_for()
    assert (await _call(executor, "set_learnworlds_user_tags", user="u1", tags=["vip"])).startswith("Error")
    assert len(api.requests) == 1


def test_reads_and_writes_are_declared():
    tools, executor = _tools_for()
    writes = {t.name for t in tools if t.writes}
    assert writes == {
        "create_learnworlds_user",
        "update_learnworlds_user",
        "set_learnworlds_user_tags",
        "enroll_learnworlds_user",
        "unenroll_learnworlds_user",
    }
    for tool in tools:
        assert tool.read_only is (tool.name not in writes)
        assert executor.handler(tool.name) is not None
        assert len(tool.name) <= 64
    assert len({t.name for t in tools}) == len(tools) == 20


# --- catalog and validation ------------------------------------------------------


async def test_validate_counts_the_courses(lw_api):
    lw_api({f"{API}/courses": COURSES_P1})
    ok, message = await learnworlds.validate_connection(TOKEN)
    assert ok and "3 course(s)" in message and "csecret" not in message


async def test_validate_names_a_plan_without_api(lw_api):
    lw_api({f"{API}/courses": httpx.Response(403, json={"errors": [{"message": "Forbidden"}], "success": False})})
    ok, message = await learnworlds.validate_connection(TOKEN)
    assert not ok and "plan" in message


def _token_endpoint(monkeypatch, handler):
    transport = httpx.MockTransport(handler)

    def _http(*args, **kwargs):
        kwargs.pop("transport", None)
        kwargs.pop("mounts", None)
        return httpx.AsyncClient(*args, transport=transport, **kwargs)

    monkeypatch.setattr(_client, "egress_client", _http)
    monkeypatch.setattr(_client, "guarded_client_options", lambda **_: {})
    monkeypatch.setattr(_client, "get_cached_app_token", lambda key: None)


async def test_validate_names_the_school_url_when_nothing_answers(monkeypatch):
    def _down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    _token_endpoint(monkeypatch, _down)
    ok, message = await learnworlds.validate_connection(TOKEN)
    assert not ok
    assert "did not answer on" in message and "school URL" in message
    assert "refused" not in message and "client ID" not in message


async def test_validate_names_the_credential_once_on_a_refusal(monkeypatch):
    def _refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"errors": [{"message": "Invalid client"}], "success": False})

    _token_endpoint(monkeypatch, _refuse)
    ok, message = await learnworlds.validate_connection(TOKEN)
    assert not ok
    assert "refused the client ID or client secret (HTTP 401" in message
    assert message.count("client ID") == 1 and "csecret" not in message


def test_catalog_entry_and_dispatcher():
    entry = PROVIDER_CATALOG["learnworlds"]
    assert entry["logo"] == "/logos/learnworlds.svg"
    assert set(entry["extra_fields"]) == {  # type: ignore[index]
        "school_url",
        "client_id",
        "credential_type",
        "webhook_signature_secret",
    }
    assert PROVIDER_TOOLS["learnworlds"] is learnworlds.build_tools
    assert parse_learnworlds_token(build_dummy_token("learnworlds")).missing() == []
