"""#6761: a failure carries its kind from the call that met it to the sync that retries, pauses or gives up.

Every vendor's answer is served by an in-process transport: no database, no network. The words of a failure decide
nothing: each case reads the decision (retried soon, paused, "unreachable") from a real client or reader.
"""

from __future__ import annotations

import copy
import json
import pickle
import uuid
from typing import TYPE_CHECKING, Any, cast

import asyncpg  # type: ignore[import-untyped]
import httpx
import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError, PendingRollbackError

from app.core.failures import PASSING, FailureKind, FailureText, failure, kind_of
from app.integrations import http as integration_http
from app.services.inventory import import_jobs
from app.services.inventory import sync as osync

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

SERVICES = ["Tenable", "OpenCTI", "Kubernetes", "Okta"]


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slept(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.integrations.http.asyncio.sleep", slept)


def _client(answer: Any) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        status, headers, body = answer
        return httpx.Response(status, headers=headers, json=body, request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


# ── The kind itself ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("cause", "kind"),
    [
        (429, FailureKind.THROTTLED),
        (408, FailureKind.TIMEOUT),
        (502, FailureKind.UNAVAILABLE),
        (503, FailureKind.UNAVAILABLE),
        (504, FailureKind.UNAVAILABLE),
        (500, FailureKind.SERVER_ERROR),
        (520, FailureKind.SERVER_ERROR),
        (400, FailureKind.REFUSED),
        (401, FailureKind.CREDENTIAL_REFUSED),
        (403, None),
        (404, FailureKind.REFUSED),
        (422, FailureKind.REFUSED),
        (None, None),
        ("", None),
        ("429 throttled: timed out, no token", None),
        (TimeoutError(), FailureKind.TIMEOUT),
        (httpx.ReadTimeout(""), FailureKind.TIMEOUT),
        (httpx.ConnectTimeout(""), FailureKind.TIMEOUT),
        (httpx.ConnectError(""), FailureKind.UNREACHABLE),
        (httpx.RemoteProtocolError(""), FailureKind.UNREACHABLE),
        (ConnectionResetError(), FailureKind.UNREACHABLE),
        (PendingRollbackError(""), FailureKind.STORE),
        (DBAPIError("SELECT 1", None, Exception("deadlock detected")), FailureKind.STORE),
        (DBAPIError("SELECT 1", None, asyncpg.QueryCanceledError("")), FailureKind.STORE),
        (IntegrityError("INSERT", None, Exception("duplicate key")), None),
        (ValueError("timed out"), None),
        (RuntimeError(FailureText("busy", FailureKind.STORE)), FailureKind.STORE),
    ],
)
def test_the_kind_is_read_from_the_status_or_the_type_never_from_the_words(
    cause: Any, kind: FailureKind | None
) -> None:
    assert kind_of(cause) is kind


def test_an_http_status_error_has_the_kind_of_its_status() -> None:
    response = httpx.Response(503, request=httpx.Request("GET", "https://api.test"))
    assert kind_of(httpx.HTTPStatusError("", request=response.request, response=response)) is FailureKind.UNAVAILABLE


def test_a_failure_is_its_text_everywhere_a_text_goes() -> None:
    text = failure("tenable: HTTP 429", 429)
    assert text == "tenable: HTTP 429" and json.dumps({"error": text}) == '{"error": "tenable: HTTP 429"}'
    assert kind_of(pickle.loads(pickle.dumps(text))) is FailureKind.THROTTLED  # noqa: S301 - our own bytes
    assert kind_of(copy.deepcopy(text)) is FailureKind.THROTTLED


def test_a_reworded_failure_keeps_the_kind_of_its_cause() -> None:
    first = failure("HTTP 503", 503)
    assert kind_of(failure(f"OpenAEV: {first}"[:12], first)) is FailureKind.UNAVAILABLE
    assert kind_of(failure("refused", "a plain text")) is None


# ── The clients ───────────────────────────────────────────────────────


@pytest.mark.parametrize("service", SERVICES)
@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ((429, {}, {}), FailureKind.THROTTLED),
        ((403, {"X-RateLimit-Remaining": "0"}, {}), FailureKind.THROTTLED),
        ((403, {}, {"message": "missing scope"}), None),
        ((401, {}, {}), FailureKind.CREDENTIAL_REFUSED),
        ((404, {}, {}), FailureKind.REFUSED),
        ((500, {}, {}), FailureKind.SERVER_ERROR),
        ((502, {}, {}), FailureKind.UNAVAILABLE),
        ((503, {}, {}), FailureKind.UNAVAILABLE),
        (httpx.ConnectError("refused"), FailureKind.UNREACHABLE),
        (httpx.ReadTimeout(""), FailureKind.TIMEOUT),
    ],
)
async def test_a_request_answers_the_kind_of_its_failure(service: str, answer: Any, kind: FailureKind | None) -> None:
    async with _client(answer) as client:
        resp, err = await integration_http.safe_request(client, "get", "https://api.test/v1", service, "read")
    assert resp is None and err and kind_of(err) is kind


async def test_the_openaev_and_opencrq_clients_keep_the_kind() -> None:
    from app.integrations.providers.openaev._common import _api
    from app.integrations.providers.opencrq._common import _trpc

    headers = {"Authorization": "Bearer token"}
    async with _client((503, {}, {})) as client:
        _, err = await _api("https://aev.test", headers, "get", "/api/x", "read", client=client, retry_transient=True)
        assert kind_of(err) is FailureKind.UNAVAILABLE
    async with _client((429, {}, {"error": {"message": "slow down"}})) as client:
        _, err = await _trpc("https://crq.test", headers, "assets.list", "list", client=client)
        assert kind_of(err) is FailureKind.THROTTLED


@pytest.mark.parametrize(
    ("codes", "kind"),
    [
        (["LOCK_ERROR"], FailureKind.UNAVAILABLE),
        (["DATABASE_ERROR", "LOCK_ERROR"], FailureKind.UNAVAILABLE),
        (["LOCK_ERROR", "FORBIDDEN_ACCESS"], None),
        (["VALIDATION_ERROR"], None),
        (["AUTH_REQUIRED"], FailureKind.CREDENTIAL_REFUSED),
        ([None], None),
    ],
)
async def test_an_opencti_refusal_passes_by_its_code(codes: list[str | None], kind: FailureKind | None) -> None:
    from app.integrations.providers.opencti._common import _graphql

    errors = [{"message": "Execution timeout", **({"extensions": {"code": c}} if c else {})} for c in codes]
    async with _client((200, {}, {"errors": errors})) as client:
        _, err = await _graphql(client, "https://cti.test", {"Authorization": "Bearer t"}, "query Q { me { id } }")
    assert err and kind_of(err) is kind


# ── The inventory readers ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ((429, {}, {}), FailureKind.THROTTLED),
        ((503, {}, {}), FailureKind.THROTTLED),
        ((504, {}, {}), FailureKind.UNAVAILABLE),
        ((404, {}, {}), FailureKind.REFUSED),
        ((403, {}, {}), None),
        (httpx.ReadTimeout(""), FailureKind.TIMEOUT),
        (httpx.ConnectError(""), FailureKind.UNREACHABLE),
    ],
)
async def test_a_device_reader_and_its_groups_keep_the_kind(
    monkeypatch: pytest.MonkeyPatch, answer: Any, kind: FailureKind | None
) -> None:
    from app.services.inventory.connectors import groups, intune_groups, microsoft

    async with _client(answer) as client:
        read = await microsoft.read_intune("token", {}, limit=5, client=client)
        assert read.error and kind_of(read.error) is kind
        if answer == (503, {}, {}):
            return  # the group reader does not wait a 503 out: its kind is the status's

        async def read_groups(token: str, filters: dict[str, Any], *, limit: int) -> groups.GroupRead:
            return await read_intune_groups(token, filters, limit=limit, client=client)

        async def bearer(_db: Any, _user_id: str, _source: str) -> tuple[str, str]:
            return "token", ""

        read_intune_groups = intune_groups.read_groups
        monkeypatch.setattr(intune_groups, "read_groups", read_groups)
        monkeypatch.setattr(microsoft, "access_token", bearer)
        members = await groups.read_groups(None, str(uuid.uuid4()), "intune", {}, limit=5)
        assert members.error and kind_of(members.error) is kind


@pytest.mark.parametrize("source", ["github", "gitlab"])
@pytest.mark.parametrize(
    ("answer", "kind"),
    [
        ((429, {}, {}), FailureKind.THROTTLED),
        ((502, {}, {}), FailureKind.UNAVAILABLE),
        ((401, {}, {}), None),
        (httpx.ConnectError(""), FailureKind.UNREACHABLE),
    ],
)
async def test_a_code_reader_keeps_the_kind(source: str, answer: Any, kind: FailureKind | None) -> None:
    from app.services.inventory.connectors import code

    async with _client(answer) as client:
        read = await code.read_repositories(source, "token", "https://api.test", {}, limit=5, client=client)
    assert read.error and kind_of(read.error) is kind


@pytest.mark.parametrize("name", ["aws", "azure", "gcp"])
@pytest.mark.parametrize("status", [429, 503, 404])
async def test_a_cloud_reader_keeps_the_kind_in_the_permission_it_names(name: str, status: int) -> None:
    from app.services.inventory.connectors import aws, azure, gcp

    err = failure(f"HTTP {status}", status)

    async def refused(*_args: Any, **_kwargs: Any) -> tuple[Any, str]:
        return None, err

    if name == "aws":
        result = await aws.read_assets("", {}, limit=5, call=refused)
    elif name == "azure":
        result = await azure.read_assets("", {}, limit=5, graph=refused)
    else:
        result = await gcp.read_assets("", {}, limit=5, search=refused)
    assert result.error and "refused the read" in result.error
    assert kind_of(result.error) is kind_of(status)


async def test_a_reader_that_stops_on_an_exception_of_its_own_keeps_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.inventory.connectors import okta

    async def throttled(_path: str, _action: str, _params: dict[str, Any]) -> tuple[Any, str, str | None]:
        return None, "", failure("rate limited", 429)

    monkeypatch.setattr(okta, "_client_get_page", lambda _token: throttled)
    read = await okta.read_assets("https://org.okta.test||token", {}, limit=5)
    assert read.error == "rate limited" and kind_of(read.error) is FailureKind.THROTTLED


# ── The decisions ─────────────────────────────────────────────────────


@pytest.mark.parametrize("kind", list(FailureKind))
def test_only_a_missing_credential_pauses_and_only_what_passes_is_tried_again(kind: FailureKind) -> None:
    error = FailureText("any words", kind)
    assert osync._pausing(error) is (kind is FailureKind.NO_CREDENTIAL)
    assert osync.is_transient(error) is (kind in PASSING)
    waits = {
        FailureKind.REFUSED,
        FailureKind.CREDENTIAL_REFUSED,
        FailureKind.SERVER_ERROR,
        FailureKind.NO_CREDENTIAL,
        FailureKind.INTERRUPTED,
    }
    assert (kind in PASSING) is (kind not in waits)


@pytest.mark.parametrize("error", ["not connected, or no token", "HTTP 429", "statement timeout", "", None])
def test_words_alone_neither_pause_nor_retry(error: str | None) -> None:
    assert not osync._pausing(error) and not osync.is_transient(error)


@pytest.mark.parametrize("source", ["intune", "defender"])
def test_the_sources_that_pause_on_a_lost_token_still_do(source: str) -> None:
    from app.services.inventory.connectors import code, microsoft

    assert osync._pausing(failure(f"{source}: x", microsoft.no_token_message(source)))
    assert osync._pausing(code.no_token_message("github")) and osync._pausing(code.no_token_message("gitlab"))


async def test_openaev_and_opencti_without_a_connection_pause_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.core import product_credentials
    from app.services.inventory import platform_import

    async def none(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(product_credentials, "user_creds", none)
    for source, section in (("openaev", "assets"), ("opencti", "pirs")):
        read = await platform_import.read_source(
            cast("AsyncSession", None), user_id=uuid.uuid4(), section=section, source=source, filters={}
        )
        assert osync._pausing(read.error), (source, read.error)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (TimeoutError(), import_jobs.ERROR_TIMEOUT),
        (ConnectionResetError("reset"), import_jobs.ERROR_UNREACHABLE),
        (httpx.ConnectError("name or service not known"), import_jobs.ERROR_UNREACHABLE),
        (
            import_jobs.ImportRefusedError(422, FailureText("wiz: x", FailureKind.TIMEOUT)),
            import_jobs.ERROR_UNREACHABLE,
        ),
        (import_jobs.ImportRefusedError(422, FailureText("wiz: x", FailureKind.THROTTLED)), import_jobs.ERROR_REFUSED),
        (import_jobs.ImportRefusedError(422, "the group 'unreachable' was refused"), import_jobs.ERROR_REFUSED),
        (DBAPIError("SELECT 1", None, asyncpg.QueryCanceledError("")), import_jobs.ERROR_UNEXPECTED),
        (ValueError("timed out"), import_jobs.ERROR_UNEXPECTED),
    ],
)
def test_an_import_says_unreachable_only_without_an_answer(exc: BaseException, code: str) -> None:
    assert import_jobs.failure_code(exc) == code
