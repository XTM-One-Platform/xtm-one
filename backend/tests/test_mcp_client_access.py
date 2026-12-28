# SPDX-License-Identifier: Apache-2.0

"""A person lists the MCP clients they authorized, and ends one client's access."""

from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace

import jwt
import pytest
from fastapi import HTTPException

from app.api.v1 import mcp_auth, mcp_endpoint, mcp_oauth, mcp_platform, mcp_xtm
from app.api.v1 import mcp_client_access as api
from app.core.config import settings
from app.services import mcp_client_access as access
from app.services.mcp_client_access import ClientGrant

VERIFIER = "v" * 64
REGISTERED = "mcp-registered"
OTHER = "mcp-other"
DOCUMENT = "https://claude.ai/oauth/client.json"
REDIRECT = "http://localhost:3118/callback"


class _Redis:
    """The string and hash commands the authorization server uses."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key):
        return self.strings.get(key)

    async def set(self, key, value, ex=None):
        self.strings[key] = value
        self.ttls[key] = ex

    async def delete(self, key):
        self.strings.pop(key, None)

    async def hset(self, key, field, value):
        self.hashes.setdefault(key, {})[field] = value

    async def hget(self, key, field):
        return self.hashes.get(key, {}).get(field)

    async def hgetall(self, key):
        return dict(self.hashes.get(key, {}))

    async def hdel(self, key, *names):
        for name in names:
            self.hashes.get(key, {}).pop(name, None)

    async def expire(self, key, seconds):
        self.ttls[key] = seconds


class _DB:
    """Answers the two reads made here: a user by id, the registered client ids."""

    def __init__(self, user=None, registered=(REGISTERED, OTHER)) -> None:
        self.user = user
        self.registered = registered
        self.committed = False

    async def execute(self, _statement):
        return SimpleNamespace(
            scalar_one_or_none=lambda: self.user,
            scalars=lambda: iter(self.registered),
        )

    async def scalar(self, _statement):
        return "Registered name"

    async def commit(self):
        self.committed = True


@pytest.fixture
def redis(monkeypatch):
    store = _Redis()

    async def _client():
        return store

    async def _accept(*_args):
        return None

    monkeypatch.setattr(access, "redis_client", _client)
    monkeypatch.setattr(mcp_oauth, "redis_client", _client)
    monkeypatch.setattr(mcp_oauth, "_authenticate_token_client", _accept)
    return store


@pytest.fixture
def user():
    return SimpleNamespace(id=uuid.uuid4(), is_active=True, email="ada@example.com", full_name="Ada")


async def _authorize(user, client_id=REGISTERED, *, name="Cursor", resource=None) -> dict:
    """The tokens a client holds once *user* authorized it."""
    code = uuid.uuid4().hex
    await mcp_oauth._store_auth_code(
        code,
        client_id=client_id,
        redirect_uri=REDIRECT,
        user_id=str(user.id),
        code_challenge=mcp_oauth._hash_code_verifier(VERIFIER),
        code_challenge_method="S256",
        resource=resource,
        client_name=name,
    )
    return await _exchange(code, client_id)


async def _exchange(code, client_id=REGISTERED) -> dict:
    response = await mcp_oauth._handle_authorization_code(
        {"code": code, "code_verifier": VERIFIER, "client_id": client_id}, _DB()
    )
    return {"status": response.status_code, **json.loads(response.body)}


async def _refresh(tokens, client_id=REGISTERED) -> dict:
    response = await mcp_oauth._handle_refresh_token(
        {"refresh_token": tokens["refresh_token"], "client_id": client_id}, _DB()
    )
    return {"status": response.status_code, **json.loads(response.body)}


async def _accepted(tokens, user, path="mcp/user") -> bool:
    return await mcp_auth.try_oauth_token(tokens["access_token"], _DB(user), path) is user


async def _listed(user, **db) -> list[access.AuthorizedClient]:
    return await access.list_authorized_clients(_DB(**db), str(user.id))


@pytest.mark.asyncio
async def test_an_authorized_client_is_listed_with_what_the_person_needs_to_know_it(redis, user):
    await _authorize(user, name="Cursor", resource=f"{settings.base_url.rstrip('/')}/mcp/xtm")
    (client,) = await _listed(user)
    assert (client.client_id, client.client_name, client.client_host) == (REGISTERED, "Cursor", None)
    assert client.redirect_hosts == ["localhost"]
    assert client.endpoints == ["xtm"]
    assert client.authorized_at.timestamp() == pytest.approx(time.time(), abs=5)


@pytest.mark.asyncio
async def test_a_document_client_is_listed_with_the_host_that_vouches_for_it(redis, user):
    await _authorize(user, DOCUMENT, name="Claude")
    (client,) = await _listed(user, registered=())
    assert (client.client_name, client.client_host) == ("Claude", "claude.ai")
    # No ``resource``: its tokens are accepted on every endpoint.
    assert client.endpoints is None


@pytest.mark.asyncio
async def test_two_authorizations_of_one_client_are_one_row(redis, user):
    base = settings.base_url.rstrip("/")
    await _authorize(user, resource=f"{base}/mcp/user")
    await _authorize(user, resource=f"{base}/mcp/opencti")
    (client,) = await _listed(user)
    assert client.endpoints == ["opencti", "user"]


@pytest.mark.asyncio
async def test_a_refresh_keeps_the_row_and_its_authorization_date(redis, user):
    tokens = await _authorize(user)
    (before,) = await _listed(user)
    assert (await _refresh(tokens))["status"] == 200
    (after,) = await _listed(user)
    assert after.authorized_at == before.authorized_at
    assert after.last_used_at >= before.last_used_at


@pytest.mark.asyncio
async def test_using_the_access_updates_the_last_use(redis, user):
    tokens = await _authorize(user)
    (grants,) = (redis.hashes[access.GRANTS_KEY.format(user_id=user.id)],)
    for grant_id, raw in grants.items():
        grants[grant_id] = json.dumps({**json.loads(raw), "renewed_at": time.time() - 3000})
    assert await _accepted(tokens, user)
    (client,) = await _listed(user)
    assert client.last_used_at.timestamp() == pytest.approx(time.time(), abs=5)


@pytest.mark.asyncio
async def test_ending_an_access_refuses_its_next_refresh_and_its_access_token(redis, user):
    tokens = await _authorize(user)
    other = await _authorize(user, OTHER, name="VS Code")
    assert await _accepted(tokens, user)

    assert await access.end_client_access(str(user.id), REGISTERED) == "Cursor"

    assert not await _accepted(tokens, user)
    refused = await _refresh(tokens)
    assert (refused["status"], refused["error"]) == (400, "invalid_grant")
    # The person's other client keeps working.
    assert await _accepted(other, user)
    assert (await _refresh(other, OTHER))["status"] == 200
    assert [client.client_id for client in await _listed(user)] == [OTHER]


@pytest.mark.asyncio
async def test_ending_an_access_leaves_the_same_client_of_another_person(redis, user):
    someone = SimpleNamespace(id=uuid.uuid4(), is_active=True)
    await _authorize(user)
    theirs = await _authorize(someone)
    await access.end_client_access(str(user.id), REGISTERED)
    assert await _accepted(theirs, someone)
    assert (await _refresh(theirs))["status"] == 200


@pytest.mark.asyncio
async def test_a_code_granted_before_the_end_cannot_be_exchanged_after_it(redis, user):
    await _authorize(user)
    await mcp_oauth._store_auth_code(
        "pending",
        client_id=REGISTERED,
        redirect_uri=REDIRECT,
        user_id=str(user.id),
        code_challenge=mcp_oauth._hash_code_verifier(VERIFIER),
        code_challenge_method="S256",
        resource=None,
    )
    await access.end_client_access(str(user.id), REGISTERED)
    refused = await _exchange("pending")
    assert (refused["status"], refused["error"]) == (400, "invalid_grant")


@pytest.mark.asyncio
async def test_authorizing_the_client_again_gives_it_a_new_access(redis, user):
    await _authorize(user)
    await access.end_client_access(str(user.id), REGISTERED)
    tokens = await _authorize(user)
    assert await _accepted(tokens, user)
    assert (await _refresh(tokens))["status"] == 200
    assert len(await _listed(user)) == 1


# ── Accesses given before the list existed ───────────────────────────────────


def _stored_before(redis, user, **extra) -> dict:
    token = "old"
    redis.strings[f"{mcp_oauth.REDIS_PREFIX_REFRESH}{mcp_oauth.hashlib.sha256(token.encode()).hexdigest()}"] = (
        json.dumps({"user_id": str(user.id), "client_id": REGISTERED, "resource": None, **extra})
    )
    return {"refresh_token": token}


@pytest.mark.asyncio
async def test_an_earlier_access_keeps_working_and_joins_the_list_at_its_next_refresh(redis, user):
    tokens = _stored_before(redis, user)
    assert await _listed(user) == []
    assert (await _refresh(tokens))["status"] == 200
    (client,) = await _listed(user)
    assert (client.client_name, client.redirect_hosts) == ("Registered name", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("known_start", [True, False])
async def test_ending_an_access_ends_the_earlier_ones_of_that_client(redis, user, known_start):
    earlier = _stored_before(redis, user, **({"family_started_at": time.time() - 60} if known_start else {}))
    await _authorize(user)
    await access.end_client_access(str(user.id), REGISTERED)
    assert (await _refresh(earlier))["status"] == 400


@pytest.mark.asyncio
async def test_an_access_token_minted_before_is_judged_on_its_issue_date(redis, user):
    def _token(issued_at):
        claims = {"sub": str(user.id), "type": "mcp_oauth", "client_id": REGISTERED, "iat": issued_at}
        return {"access_token": jwt.encode(claims, settings.secret_key, algorithm=settings.jwt_algorithm)}

    old = _token(int(time.time()) - 60)
    assert await _accepted(old, user)
    await _authorize(user)
    await access.end_client_access(str(user.id), REGISTERED)
    assert not await _accepted(old, user)


# ── What leaves the list ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_client_that_gives_up_its_token_leaves_the_list(redis, user):
    tokens = await _authorize(user)

    class _Request:
        headers = {"content-type": "application/json"}

        async def json(self):
            return {"token": tokens["refresh_token"]}

    assert (await mcp_oauth.revoke_token(_Request())).status_code == 200
    assert await _listed(user) == []
    assert (await _refresh(tokens))["status"] == 400


@pytest.mark.asyncio
async def test_a_removed_registration_and_an_expired_grant_are_not_listed(redis, user):
    await _authorize(user)
    assert await _listed(user, registered=()) == []
    key = access.GRANTS_KEY.format(user_id=user.id)
    ((grant_id, raw),) = redis.hashes[key].items()
    redis.hashes[key][grant_id] = json.dumps({**json.loads(raw), "expires_at": time.time() - 1})
    assert await _listed(user) == []
    assert await access.end_client_access(str(user.id), REGISTERED) is None
    # The next authorization drops it for good.
    await _authorize(user, OTHER)
    assert grant_id not in redis.hashes[key]


@pytest.mark.asyncio
async def test_the_records_outlive_every_token_they_describe(redis, user):
    tokens = await _authorize(user)
    await _accepted(tokens, user)
    await access.end_client_access(str(user.id), REGISTERED)
    longest = mcp_oauth.REFRESH_TOKEN_EXPIRE_DAYS * 86400 + mcp_oauth.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    for key in (access.GRANTS_KEY, access.USED_KEY, access.ENDED_KEY):
        assert redis.ttls[key.format(user_id=user.id)] > longest


@pytest.mark.asyncio
async def test_a_request_is_served_while_redis_is_unreachable(monkeypatch, user):
    async def _down():
        raise ConnectionError("down")

    monkeypatch.setattr(access, "redis_client", _down)
    token = mcp_oauth._create_mcp_access_token(str(user.id), client_id=REGISTERED, granted_at=time.time())
    assert await _accepted({"access_token": token}, user)


# ── The routes ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_route_ends_the_access_and_audits_it(redis, user, monkeypatch):
    audited: list[dict] = []

    async def _audit(_db, **kwargs):
        audited.append(kwargs)

    monkeypatch.setattr(api, "log_audit", _audit)
    await _authorize(user)
    db = _DB()
    await api.end_my_client_access(SimpleNamespace(), REGISTERED, user, db)
    assert db.committed
    assert [entry["details"] for entry in audited] == [{"client_id": REGISTERED, "client_name": "Cursor"}]
    with pytest.raises(HTTPException) as exc:
        await api.end_my_client_access(SimpleNamespace(), REGISTERED, user, db)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_an_impersonating_administrator_ends_nothing(redis, user):
    tokens = await _authorize(user)
    user.impersonated_by = str(uuid.uuid4())
    with pytest.raises(HTTPException) as exc:
        await api.end_my_client_access(SimpleNamespace(), REGISTERED, user, _DB())
    assert exc.value.status_code == 403
    assert (await _refresh(tokens))["status"] == 200


# ── What the authorization page says the access covers ───────────────────────


def test_every_mcp_endpoint_has_a_name():
    served = {
        route.path.strip("/")
        for module in (mcp_endpoint, mcp_platform, mcp_xtm)
        for route in module.router.routes
        if "POST" in (getattr(route, "methods", None) or ())
    }
    assert served == set(access.MCP_ENDPOINTS)


@pytest.mark.parametrize(
    ("path", "words"),
    [
        ("mcp/user", "your agents via MCP"),
        ("mcp/xtm/", "the XTM One tools via MCP"),
        ("mcp/opencti", "OpenCTI via MCP"),
        ("mcp/elsewhere", "an address XTM One does not serve via MCP"),
        (
            None,
            "everything XTM One offers (your agents, the shared agents, the XTM One tools, OpenCTI, OpenAEV and "
            "OpenCRQ) via MCP",
        ),
    ],
)
def test_the_authorization_page_names_what_the_access_covers(path, words):
    resource = f"{settings.base_url.rstrip('/')}/{path}" if path else ""
    page = mcp_oauth._consent_html(client_name="Cursor", resource=resource, app_name="XTM One")
    assert words in " ".join(page.split())


def test_a_grant_is_read_back_from_a_token_and_a_malformed_one_is_not():
    grant = ClientGrant.new("Cursor", "localhost")
    assert ClientGrant.of({"grant": grant.as_dict()}) == grant
    assert ClientGrant.of({}) is None
    assert ClientGrant.of({"grant": {"grant_id": 1}}) is None
