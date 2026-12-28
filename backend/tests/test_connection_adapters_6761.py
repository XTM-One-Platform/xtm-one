# SPDX-License-Identifier: Apache-2.0

"""What each provider declares about its connection and its tools (#6761).

The generic layers read these answers from ``connection_adapter`` and
``tool_build_adapter`` instead of naming the provider. The tables pin the answers
the branches they replace gave, so a provider that loses its module, or gains a
fact by accident, fails here and not at a person's sign-in.
"""

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from app.api.v1.integration_catalog import PROVIDER_CATALOG
from app.channels.profile import channel_profiles
from app.integrations import connectivity, oauth
from app.integrations.connection_adapter import connection_adapter, connection_adapters
from app.integrations.directory import directory_providers
from app.integrations.granted_scopes import requested_scopes
from app.integrations.tool_build_adapter import ToolBuild, tool_build_adapter, tool_build_log_fields
from app.integrations.webhook_adapter import webhook_adapters
from app.services.element_scope import enforceable_scope_labels
from app.services.fleet_docs import doc_modules
from app.services.mcp_tool_metadata import tool_title


def _declaring(fact: str) -> set[str]:
    return {provider for provider, adapter in connection_adapters() if getattr(adapter, fact)}


@pytest.mark.parametrize(
    ("fact", "providers"),
    [
        ("environment_url", {"docusign"}),
        ("token_client_options", {"openapi"}),
        ("user_token_key", {"slack"}),
        ("after_authorize", {"linkedin", "facebook", "jira"}),
        ("read_on_connect", {"github"}),
        ("record_on_connect", {"github"}),
        ("app_installed", {"github"}),
        ("forget_delegated_tokens", {"defender", "sentinel", "purview"}),
        ("delegated_test", {"defender"}),
        ("client_edited", {"oauth_a2a"}),
        ("issue_credential", {"oauth_a2a"}),
        ("directory_lookup", {"hibob"}),
        ("element_token", {"jira"}),
        ("register", {"entra_a2a", "google_a2a", "lmstudio", "nova", "oauth_a2a", "openapi"}),
    ],
)
def test_each_connection_fact_belongs_to_the_providers_it_was_written_for(fact: str, providers: set[str]) -> None:
    assert _declaring(fact) == providers


def test_who_signs_a_delivery_with_a_secret_of_its_own() -> None:
    # The security audit reads the declaration the signature check uses.
    assert [p for p, adapter in webhook_adapters() if adapter.client_secret_signature is not None] == ["linkedin"]
    assert [p for p, adapter in webhook_adapters() if adapter.webhook_secret is not None] == ["hubspot"]


def test_a_provider_without_a_module_connects_the_standard_way() -> None:
    standard = connection_adapter("a-provider-nobody-wrote")
    assert standard.scope_param == "scope"
    assert not standard.authorize_params
    assert not standard.element_listers
    assert standard is connection_adapter(None)
    assert tool_build_adapter("a-provider-nobody-wrote").builder_options is None


def test_every_adapter_module_is_named_after_a_catalog_provider() -> None:
    assert {provider for provider, _ in connection_adapters()} <= set(PROVIDER_CATALOG)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("slack", {"user_scope": "a b"}),
        ("google", {"scope": "a b", "access_type": "offline", "prompt": "consent"}),
        ("jira", {"scope": "a b", "audience": "api.atlassian.com", "prompt": "consent"}),
        ("microsoft", {"scope": "a b", "prompt": "select_account"}),
    ],
)
async def test_the_authorize_url_carries_what_the_provider_asks_for(
    monkeypatch: pytest.MonkeyPatch, provider: str, expected: dict[str, str]
) -> None:
    store = AsyncMock()
    monkeypatch.setattr(oauth, "redis_client", AsyncMock(return_value=store))
    monkeypatch.setattr(oauth, "decrypt_value", lambda value: value)
    monkeypatch.setattr(oauth, "_resolve_tenant_urls", AsyncMock(side_effect=lambda _i, url, token: (url, token)))
    integration = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        provider=provider,
        client_id_enc="client",
        authorize_url="https://provider.example/authorize",
        scopes="a b",
        extra_config_enc=None,
    )

    url = await oauth.build_authorize_url_for_integration(integration, "user-1")

    query = {key: values[0] for key, values in parse_qs(urlsplit(url).query).items()}
    standard = {"client_id", "redirect_uri", "response_type", "state"}
    assert {key: value for key, value in query.items() if key not in standard} == expected
    assert json.loads(store.set.await_args.args[1])["provider"] == provider


@pytest.mark.parametrize(
    ("environment", "host"),
    [
        ("demo", "account-d.docusign.com"),
        (" Demo ", "account-d.docusign.com"),
        ("production", "account.docusign.com"),
        ("", "account.docusign.com"),
        ("unknown", "account.docusign.com"),
    ],
)
def test_docusign_signs_in_on_the_host_of_its_environment(environment: str, host: str) -> None:
    environment_url = connection_adapter("docusign").environment_url
    assert environment_url is not None
    url = environment_url("https://account.docusign.com/oauth/token", {"environment": environment})
    assert url == f"https://{host}/oauth/token"
    assert environment_url(None, {}) is None


def test_the_element_types_a_provider_lists() -> None:
    listed = {(provider, kind) for provider, adapter in connection_adapters() for kind in adapter.element_listers}
    assert listed == {
        ("microsoft", "teams_channel"),
        ("slack", "slack_channel"),
        ("jira", "jira_project"),
        ("github", "organization"),
        ("github", "repository"),
        ("hubspot", "crm_object_type"),
    }


def test_the_element_types_held_as_a_boundary() -> None:
    # A list: the refusal of an unknown type names them in this order.
    assert list(enforceable_scope_labels().items()) == [
        ("github:repository", "GitHub repositories"),
        ("slack:slack_channel", "Slack channels"),
        ("microsoft:teams_channel", "Microsoft Teams channels"),
        ("hubspot:crm_object_type", "HubSpot CRM object types"),
    ]


def test_the_scope_readers_use_the_keys_the_catalog_declares() -> None:
    from app.integrations.providers.github.scope import GITHUB_REPOSITORY_SCOPE_KEY
    from app.integrations.providers.hubspot_scope import HUBSPOT_OBJECT_TYPE_SCOPE_KEY
    from app.integrations.providers.microsoft.teams_scope import TEAMS_CHANNEL_SCOPE_KEY
    from app.integrations.providers.slack_scope import SLACK_CHANNEL_SCOPE_KEY

    assert set(enforceable_scope_labels()) == {
        GITHUB_REPOSITORY_SCOPE_KEY,
        HUBSPOT_OBJECT_TYPE_SCOPE_KEY,
        TEAMS_CHANNEL_SCOPE_KEY,
        SLACK_CHANNEL_SCOPE_KEY,
    }


def test_an_answer_read_from_the_catalog_follows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # An answer kept from a replaced catalog failed whichever test read it next in the process (#7126).
    with monkeypatch.context() as replaced:
        replaced.setattr("app.api.v1.integration_catalog.PROVIDER_CATALOG", {"acme": {}})
        assert enforceable_scope_labels() == {}
        assert "acme" in doc_modules()
        assert "OpenCTI" not in tool_title("search_opencti")

    assert "github:repository" in enforceable_scope_labels()
    assert "acme" not in doc_modules()
    assert "github" in doc_modules()
    assert "OpenCTI" in tool_title("search_opencti")


def test_the_company_directory() -> None:
    assert directory_providers() == frozenset({"hibob"})


@pytest.mark.parametrize(
    ("extra", "key"),
    [({"account_type": "page"}, "scopes_page"), ({"account_type": "personal"}, "scopes_personal"), ({}, "scopes")],
)
def test_linkedin_asks_for_the_scopes_of_its_account_type(
    monkeypatch: pytest.MonkeyPatch, extra: dict[str, str], key: str
) -> None:
    monkeypatch.setattr("app.core.security.decrypt_json", lambda _value: extra)
    entry: Any = PROVIDER_CATALOG["linkedin"]
    assert requested_scopes(entry, "stored") == entry[key]


def test_the_providers_without_agent_tools_register_with_the_integrations_router() -> None:
    import app.api.v1.integrations  # noqa: F401 - registers them

    assert connectivity.has_connectivity_probe("nova")


def test_the_channels_whose_bots_hear_shared_channels() -> None:
    profiles = channel_profiles().values()
    assert {p.bot_provider for p in profiles if p.hears_shared_channels} == {"slack_bot", "teams_bot", "discord_bot"}
    assert [p.bot_provider for p in profiles if p.subscription_health is not None] == ["teams_bot"]


def test_the_log_fields_of_a_resolved_integration() -> None:
    assert tool_build_log_fields() == ("github_installation_ids", "github_account_logins", "github_account_types")


async def _options(provider: str, build: ToolBuild) -> dict[str, Any] | None:
    builder_options = tool_build_adapter(provider).builder_options
    assert builder_options is not None
    return await builder_options(build)


def _build(**changes: Any) -> ToolBuild:
    async def _extra(name: str) -> str:
        return f"<{name}>"

    facts: dict[str, Any] = {
        "db": None,
        "integration_id": "integration-1",
        "integration": None,
        "auth_type": "oauth",
        "holder": "holder-1",
        "own_account": False,
        "read_only": False,
        "context": {},
        "element_scope": None,
        "extra_value": _extra,
    }
    return ToolBuild(**{**facts, **changes})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "changes", "names"),
    [
        ("slack", {}, set()),
        ("hubspot", {}, set()),
        ("notion", {}, {"integration_id"}),
        ("platform_email", {}, {"agent_id", "user_id"}),
        ("openaev", {}, {"tenant_id"}),
        ("defender", {}, {"token_acquirer"}),
        ("defender", {"auth_type": "api_key"}, set()),
        ("sentinel", {}, {"token_acquirer"}),
        ("purview", {}, {"account_name", "token_acquirer"}),
        ("purview", {"auth_type": "api_key"}, {"account_name"}),
        ("microsoft", {}, {"sp_token_fn"}),
        ("microsoft", {"context": {"agent_id": "a"}}, {"sp_token_fn", "agent_id"}),
        ("opencti", {}, set()),
        ("opencti", {"own_account": True}, {"user_credentials"}),
        (
            "opencti",
            {"context": {"autonomous": True, "direct_mutations": True, "hitl_enabled": True, "run_id": "r"}},
            {"autonomous", "direct_mutations", "hitl_approval_fn"},
        ),
    ],
)
async def test_what_a_provider_s_builder_takes(provider: str, changes: dict[str, Any], names: set[str]) -> None:
    options = await _options(provider, _build(**changes))
    assert options is not None
    assert set(options) == names


@pytest.mark.asyncio
async def test_an_openapi_integration_without_a_document_offers_no_tools() -> None:
    assert await _options("openapi", _build()) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("read_only", "live"), [(False, True), (True, False)])
async def test_live_writes_follow_the_setting_and_never_a_read_only_binding(read_only: bool, live: bool) -> None:
    async def _on(_name: str) -> str:
        return "on"

    options = await _options("opencti", _build(read_only=read_only, extra_value=_on))
    assert options is not None
    assert options.get("live_writes", False) is live


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "option", "key"),
    [
        ("github", "repo_scope", "github:repository"),
        ("slack", "channel_scope", "slack:slack_channel"),
        ("microsoft", "teams_channel_scope", "microsoft:teams_channel"),
        ("hubspot", "object_type_scope", "hubspot:crm_object_type"),
    ],
)
async def test_every_run_builds_the_tools_under_its_scope(provider: str, option: str, key: str) -> None:
    unscoped = await _options(provider, _build())
    assert unscoped is not None
    assert option not in unscoped
    # A selection narrowed to nothing is a boundary that allows nothing, never no boundary.
    narrowed = await _options(provider, _build(element_scope={key: []}))
    assert narrowed is not None
    assert option in narrowed
    assert narrowed[option] is not None


@pytest.mark.asyncio
async def test_the_mail_send_guard_is_given_the_agent_of_the_run() -> None:
    options = await _options("microsoft", _build(context={"agent_id": "agent-1"}))
    assert options is not None
    assert options["agent_id"] == "agent-1"
