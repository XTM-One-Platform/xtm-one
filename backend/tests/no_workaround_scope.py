"""What the no-workaround guard (``test_no_workarounds.py``) reads, and what it is told to leave out.

Every module under ``app/`` is checked, so a new one is covered the day it is
written. A module is left out only when it is named here, with the reason:

* an **adapter**: the module that speaks one vendor's API, protocol or file
  format, reached through a generic interface;
* a **catalog**: a table that describes vendors as data, read generically;
* **seeded data**: the agents, fleets, templates and examples the platform ships;
* **handled apart**: the module has its own guard and issue.

A module that merely serves several vendors is none of these: it is checked, and
what it still holds is in ``data/no_workaround_baseline.json``. Inside a checked
module, only what is named below with its reason is left out: a place where
adapters register (:data:`REGISTRATION_POINTS`), a literal that is no vendor
(:data:`NOT_A_VENDOR`) and a list that decides nothing from what somebody wrote
(:data:`NOT_WORKAROUNDS`). A list that does read what somebody wrote and stays,
because no fact answers in its place, is in :data:`KEPT` with what was looked for.
"""

from __future__ import annotations

from fnmatch import fnmatchcase

#: Reason -> patterns relative to ``app/`` (``*`` crosses directories). A module
#: is named one by one unless its whole directory is adapters by construction.
DECLARED: dict[str, tuple[str, ...]] = {
    "adapter: the provider's own package, reached through the integration registry": ("integrations/providers/*.py",),
    "adapter: how one provider connects and what its tools take, reached through connection_adapter and "
    "tool_build_adapter": ("integrations/connection_adapters/*.py", "integrations/tool_build_adapters/*.py"),
    "adapter: one messaging vendor's channel, reached through channels.router": (
        "channels/discord.py",
        "channels/google_chat.py",
        "channels/google_chat_run_notice.py",
        "channels/microsoft_notify.py",
        "channels/notify_channels/*.py",
        "channels/profiles/*.py",
        "channels/slack.py",
        "channels/slack_run_notice.py",
        "channels/teams.py",
        "channels/teams_decision_delivery.py",
        "channels/teams_graph_verdict.py",
        "channels/teams_graph_worker.py",
        "channels/teams_run_notice.py",
        "channels/telegram.py",
        "channels/whatsapp.py",
        "channels/whatsapp_run_notice.py",
    ),
    "adapter: one model provider's API, reached through llm.base": (
        "llm/abliteration_provider.py",
        "llm/anthropic_provider.py",
        "llm/anthropic_thinking_replay.py",
        "llm/azure_openai_provider.py",
        "llm/bedrock_provider.py",
        "llm/custom_openai_provider.py",
        "llm/elevenlabs_provider.py",
        "llm/gemini_provider.py",
        "llm/lmstudio_provider.py",
        "llm/meragpt_provider.py",
        "llm/mistral_provider.py",
        "llm/openai_provider.py",
        "llm/openai_thinking_blocks.py",
        "llm/openrouter_provider.py",
        "llm/ovhcloud_ai_endpoints_provider.py",
        "llm/vertex_ai_provider.py",
        "llm/xai_provider.py",
        "services/abliteration_llm_provider.py",
        "services/lmstudio_llm_provider.py",
        "services/meragpt_llm_provider.py",
        "services/openrouter_llm_provider.py",
        "services/ovhcloud_ai_endpoints_llm_provider.py",
    ),
    "adapter: one model provider's web search, reached through web_search_providers.SEARCH_APIS": (
        "services/web_search_providers/anthropic.py",
        "services/web_search_providers/openai.py",
    ),
    "adapter: one vendor's identity for an agent account, reached through agent_accounts.providers": (
        "services/agent_accounts/providers/google_gmail.py",
        "services/agent_accounts/providers/microsoft_graph.py",
        "services/agent_accounts/providers/microsoft_outlook.py",
        "services/agent_accounts/providers/microsoft_teams.py",
        # The Graph mentions of a Teams reply, read by microsoft_teams alone.
        "services/agent_accounts/providers/teams_mentions.py",
        "services/agent_accounts/providers/whatsapp.py",
    ),
    "adapter: how one module says who reads it, reached through module_account.probe_identity and the scope gate": (
        "services/ctem/assets/opencti_reader.py",
        "services/ctem/core/module_account.py",
    ),
    "adapter: one inventory source's reader, reached through inventory.connectors": (
        "services/inventory/connectors/aws.py",
        "services/inventory/connectors/azure.py",
        "services/inventory/connectors/code.py",
        "services/inventory/connectors/crowdstrike.py",
        "services/inventory/connectors/entra.py",
        "services/inventory/connectors/gcp.py",
        "services/inventory/connectors/intune_groups.py",
        "services/inventory/connectors/intune_rows.py",
        "services/inventory/connectors/kubernetes.py",
        "services/inventory/connectors/microsoft.py",
        "services/inventory/connectors/okta.py",
        "services/inventory/connectors/openaev.py",
        "services/inventory/connectors/opencrq.py",
        "services/inventory/connectors/opencrq_links.py",
        "services/inventory/connectors/opencti.py",
        "services/inventory/connectors/prisma.py",
        "services/inventory/connectors/qualys.py",
        "services/inventory/connectors/rapid7.py",
        "services/inventory/connectors/runzero.py",
        "services/inventory/connectors/sentinelone.py",
        "services/inventory/connectors/servicenow.py",
        "services/inventory/connectors/snyk.py",
        "services/inventory/connectors/tanium.py",
        "services/inventory/connectors/tenable.py",
        "services/inventory/connectors/wiz.py",
    ),
    "adapter: one knowledge base source's reader, reached through kb_source_registry": (
        "services/kb_source_drata.py",
        "services/kb_source_github.py",
        "services/kb_source_google_drive.py",
        "services/kb_source_microsoft_drive.py",
        "services/kb_source_notion.py",
        "services/kb_source_notion_pages.py",
    ),
    "adapter: one source's published routes, mounted by main": (
        "api/v1/datasets_github.py",
        "api/v1/kb_import_github.py",
        "api/v1/kb_import_google_drive.py",
        "api/v1/kb_import_microsoft_drive.py",
        "api/v1/kb_import_notion.py",
    ),
    "adapter: one code host's repositories, reached through repository_hosts": (
        "services/repository_host_github.py",
        "services/repository_host_gitlab.py",
    ),
    "adapter: one vendor's answer to a kind of investigation source, reached through investigation_queriers": (
        "services/investigation_passive_dns.py",
    ),
    "adapter: how one vendor names a message, a mail or a task a run wrote, kept by agent_posts": (
        "services/microsoft_posts.py",
        "services/slack_posts.py",
    ),
    "adapter: one vendor's events, webhooks or subscriptions": (
        "api/v1/integration_github_webhooks.py",
        "api/v1/integration_notion_webhook.py",
        "integrations/webhook_adapters/*.py",
        # The polls, filters and provisioning of one provider, reached through integrations.poll_adapter.
        "integrations/poll_adapters/*.py",
        "services/dealhub_events.py",
        "services/defender_stream.py",
        "services/docusign_connect.py",
        "services/drata_webhooks.py",
        "services/github_echo.py",
        "services/graph_event_polls.py",
        "services/graph_event_subscriptions.py",
        "services/graph_notification_auth.py",
        "services/jira_events.py",
        "services/jira_webhooks.py",
        "services/netsuite_events.py",
        "services/notion_webhooks.py",
        "services/opencrq_job_events.py",
        "services/openaev_trigger_provisioning.py",
        "services/opencti_trigger_provisioning.py",
        "services/pennylane_events.py",
        "services/slack_events.py",
        "services/slack_notification_auth.py",
        "services/whatsapp_gateway_inbound.py",
        "services/whatsapp_inbound.py",
        "services/wordsmith_webhooks.py",
    ),
    "adapter: the push receivers of Microsoft Graph, Slack and LinkedIn, one published URL and wire format each": (
        "api/v1/integration_notifications.py",
    ),
    "adapter: one messaging vendor's cards and formatting": (
        "services/decision_graph_card_tool.py",
        "services/decision_graph_cards.py",
        "services/decision_whatsapp.py",
        "services/google_chat_decision_cards.py",
        "services/slack_conversations.py",
        "services/slack_decision_cards.py",
        "services/teams_chat_posts.py",
        "services/teams_format.py",
        "services/teams_link_cards.py",
    ),
    "adapter: one directory's group names at sign-in, reached through services.sign_in_directory": (
        "services/sign_in_directories/*.py",
    ),
    "adapter: one vendor's console, pairing or credentials": (
        # The counterpart of google_federation.py for the tokens a Microsoft Entra tenant signs.
        "a2a/federation.py",
        "a2a/google_federation.py",
        "api/v1/abliteration.py",
        # The routes of an integration described by an OpenAPI document: its import, operations and sign-in.
        "api/v1/integration_openapi.py",
        "api/v1/lmstudio.py",
        "api/v1/meragpt.py",
        "api/v1/nova_rules.py",
        "api/v1/opencrq.py",
        "api/v1/openrouter.py",
        "api/v1/ovhcloud_ai_endpoints.py",
        "api/v1/schemas/abliteration.py",
        "api/v1/schemas/lmstudio.py",
        "api/v1/schemas/openrouter.py",
        "api/v1/supabase_console.py",
        "api/v1/whatsapp_gateway_pairing.py",
        "api/v1/xtm_hub_registration.py",
        "core/xtm_hub_key.py",
        "integrations/onepassword_connect.py",
        "services/evaluation/github_dataset_import.py",
        "services/evaluation/github_dataset_tools.py",
        "services/github_token_installations.py",
        "services/nova_calibration.py",
        "services/nova_engine.py",
        "services/nova_guard.py",
        "services/nova_matching.py",
        "services/nova_rule_sync.py",
        "services/vault/gcp.py",
        "services/vault/hashicorp.py",
        "services/vault/onepassword.py",
        "services/xtm_hub_connectivity_email.py",
        "services/xtm_hub_registration.py",
    ),
    "adapter: one suite product's objects, dashboards or checks": (
        "evaluation_metrics/quality/backends/stix_opencti.py",
        "services/dashboard_interop/openaev.py",
        "services/dashboard_interop/openaev_publish.py",
        "services/dashboard_interop/opencti.py",
        "services/dashboard_interop/opencti_publish.py",
        "services/dashboard_interop/xtm_hub_share.py",
        "services/dashboard_live/openaev.py",
        "services/dashboard_live/openaev_schema.py",
        "services/dashboard_live/opencrq.py",
        "services/dashboard_live/opencti.py",
        "services/dashboard_live/opencti_entities.py",
        "services/dashboard_live/opencti_schema.py",
        "services/dashboard_platform/openaev.py",
        "services/dashboard_platform/opencrq.py",
        "services/dashboard_platform/opencti.py",
        # The offline OpenAEV agents in the stored inventory, read by openaev_checks alone.
        "services/health/openaev_agents.py",
        "services/health/openaev_checks.py",
        "services/health/opencrq_checks.py",
        "services/health/opencti_checks.py",
        "services/inventory/opencrq_primary_assets.py",
        "services/inventory/opencrq_tenant.py",
        "services/inventory/outbound_openaev.py",
        "services/inventory/outbound_opencrq.py",
        "services/inventory/outbound_opencrq_primary_assets.py",
        "services/inventory/outbound_opencti.py",
        "services/inventory/outbound_opencti_deletions.py",
        "services/investigation_opencti.py",
        "api/v1/organization_opencti.py",
        "services/organization/opencrq_agent_tool.py",
        "services/investigation_opencti_querier.py",
        # The monitoring of tracked organizations: what it turns on, reads and counts is one trigger in OpenCTI.
        "services/organization/monitoring.py",
        "services/organization/opencti.py",
        "services/organization/opencti_agent_tool.py",
        "services/organization/opencti_pirs.py",
        # The draft cards of OpenCTI's PIR desk: their keys, links and threats, read out of OpenCTI's own ids.
        "services/work_item_pir_desk_cards.py",
        # The upgrade repair of those cards: every query of it is OpenCTI's or on the signals OpenCTI sent.
        "services/pir_desk_case_fold.py",
        "services/xtm_one_authorship/openaev.py",
        "services/xtm_one_authorship/opencrq.py",
        "services/xtm_one_authorship/opencti.py",
    ),
    "adapter: the autonomous runs of one suite product, its cycle and its rules": ("services/autonomous_pentest.py",),
    "adapter: the platform's own add-in, served to one vendor's applications": ("services/office_addin.py",),
    "adapter: a published file format or standard": (
        "api/v1/llm_proxy_messages.py",
        "integrations/word_comments.py",
        "services/flow_import_n8n.py",
        "services/openapi_import/*.py",
        "services/sandbox_workspace/actions_lint.py",
        "services/sandbox_workspace/kube.py",
        "services/stix_extraction/bundle.py",
        "services/stix_extraction/ontology.py",
    ),
    "adapter: the storage of one vendor's objects (table and index names)": (
        "models/integration_openapi_spec.py",
        "models/nova_rule.py",
        "models/nova_rule_source.py",
        "models/whatsapp_inbound_message.py",
        "models/whatsapp_poll_tally.py",
        "models/xtm_hub_registration.py",
    ),
    "catalog: vendors, their limits or their settings described as data, read generically": (
        # The A2A mechanisms: their provider keys and client prefixes, as stored and sent by the API.
        "a2a/mechanisms.py",
        "api/v1/integration_catalog.py",
        # The keys of the channels, as stored and sent by the API.
        "channels/types.py",
        "core/config.py",
        "core/security_controls.py",
        "core/suite_products.py",
        "llm/model_limits.py",
        "services/flow_import_n8n_apps.py",
        "services/hitl_whitelist_platform.py",
        # Microsoft Graph gives a detected application no category: which ones are security products is this table.
        "services/inventory/security_products.py",
        "services/inventory/source_catalog.py",
        "services/investigation_public_lookups.py",
        "services/model_catalog_announcements.py",
        "services/presentation_icons.py",
        # The vault types, as stored and sent by the API, and the settings of each.
        "services/vault/provider_types.py",
    ),
    "seeded data: the agents, fleets, skills, templates and examples the platform ships": (
        "core/migration_builtin_fold.py",
        "agents/builtin_agents.py",
        "agents/builtin_fleet_docs.py",
        "agents/builtin_fleets.py",
        "agents/builtin_roi_units.py",
        "agents/ctem_ai_security.py",
        "agents/ctem_third_party_risk.py",
        "agents/cti_skills.py",
        "agents/cti_templates.py",
        "agents/fimi_skills.py",
        "agents/openaev_detection_desk.py",
        "agents/opencrq_risk_budget_desk.py",
        "agents/opencti_pir_desk.py",
        "agents/templates.py",
        "services/flow_examples.py",
        "services/health/fleet_seed.py",
        "services/template_container_seed.py",
    ),
    "handled apart: the CTEM modules, whose own guard is #6760": (
        "services/exposure_*.py",
        # The modules moved from services/ctem_*.py (#7232) that this guard left out, one by one: any other
        # module of the package is checked.
        "services/ctem/assets/case_assets.py",
        "services/ctem/assets/case_devices.py",
        "services/ctem/assets/cve_software.py",
        "services/ctem/assets/fixed_version.py",
        "services/ctem/assets/primary_assets.py",
        "services/ctem/assets/product_identity.py",
        "services/ctem/assets/stated_versions.py",
        "services/ctem/assets/threat_software.py",
        "services/ctem/assets/version_missing.py",
        "services/ctem/assets/version_verdict.py",
        "services/ctem/cases/case_artifacts.py",
        "services/ctem/cases/case_asset_table.py",
        "services/ctem/cases/case_audit.py",
        "services/ctem/cases/case_delete.py",
        "services/ctem/cases/case_demo.py",
        "services/ctem/cases/case_drift_declared.py",
        "services/ctem/cases/case_rescope.py",
        "services/ctem/cases/case_stall.py",
        "services/ctem/cases/cases.py",
        "services/ctem/cases/cases_source.py",
        "services/ctem/cases/coverage_cases.py",
        "services/ctem/cases/data_context_loop.py",
        "services/ctem/cases/dependency_matches.py",
        "services/ctem/cases/detection_gap_merge.py",
        "services/ctem/cases/detection_platform.py",
        "services/ctem/cases/exposure_settle.py",
        "services/ctem/cases/first_measurement.py",
        "services/ctem/cases/gate_answers.py",
        "services/ctem/cases/inbox_drain.py",
        "services/ctem/cases/member_close.py",
        "services/ctem/cases/member_ends.py",
        "services/ctem/cases/openaev_deliveries.py",
        "services/ctem/cases/openaev_events.py",
        "services/ctem/cases/patch_case_title.py",
        "services/ctem/cases/rescan_plans.py",
        "services/ctem/cases/review_gate.py",
        "services/ctem/cases/source_control_reads.py",
        "services/ctem/cases/source_events.py",
        "services/ctem/cases/source_signals.py",
        "services/ctem/cases/validation_record.py",
        "services/ctem/cases/validation_state.py",
        "services/ctem/core/case_header_text.py",
        "services/ctem/core/context_scoring.py",
        "services/ctem/core/verticals.py",
        "services/ctem/decisions/card_quality.py",
        "services/ctem/decisions/case_gate_records.py",
        "services/ctem/decisions/decision_retarget.py",
        "services/ctem/decisions/gate_answer.py",
        "services/ctem/decisions/gate_order.py",
        "services/ctem/decisions/remediation_decision.py",
        "services/ctem/repairs/family_key_repair.py",
        "services/ctem/repairs/gate_state_repair.py",
        "services/ctem/repairs/openaev_asset_redecide.py",
        "services/ctem/repairs/openaev_finding_relabel.py",
        "services/ctem/repairs/repository_scope_repair.py",
        "services/ctem/repairs/upgrade_repairs.py",
        "services/ctem/reporting/cases_overview.py",
        "services/ctem/reporting/cases_view.py",
        "services/ctem/reporting/funnel.py",
        "services/ctem/reporting/metrics_collector.py",
        "services/ctem/risks/signal_facts.py",
        "services/ctem/scheduling/background_passes.py",
        "services/ctem/scheduling/case_sweep.py",
        "services/ctem/scheduling/module_preflight.py",
        "services/ctem/scheduling/signal_resync.py",
        "services/ctem/scoping/accept_answers.py",
        "services/ctem/scoping/analyst_mark.py",
        "services/ctem/scoping/case_join.py",
        "services/ctem/scoping/coverage_causes.py",
        "services/ctem/scoping/data_context.py",
        "services/ctem/scoping/exposure_hold.py",
        "services/ctem/scoping/exposure_read.py",
        "services/ctem/scoping/exposure_rescan.py",
        "services/ctem/scoping/exposure_title.py",
        "services/ctem/scoping/finding_families.py",
        "services/ctem/scoping/lens_verdict.py",
        "services/ctem/scoping/scope_gate.py",
        "services/ctem/scoping/scope_gate_store.py",
        "services/ctem/scoping/threat_keys.py",
        "services/ctem/scoping/trigger_rules.py",
        "services/ctem/signals/evidence_pass.py",
        "services/ctem/signals/signal_inbox.py",
        "services/ctem/signals/signal_listeners.py",
        "services/ctem/signals/signal_sources.py",
        "services/ctem/signals/signals.py",
        "services/ctem/signals/source_paths.py",
        "services/ctem/signals/version_card.py",
        "services/ctem/sources/code_findings.py",
        "services/ctem/sources/evidence_health.py",
        "services/ctem/sources/platform_sources.py",
        "services/ctem/surface/attack_surface.py",
        "services/ctem/surface/crypto_inventory.py",
        "services/ctem/surface/pqc_readiness.py",
        "services/ctem/surface/surface_crypto.py",
        "services/ctem/ticketing/ticket_contract.py",
        "services/ctem/ticketing/ticket_ownership.py",
        "services/ctem/validation/atomic_test_watch.py",
        "services/ctem/validation/control_measurement.py",
        "services/ctem/validation/copy_simulation.py",
        "services/ctem/validation/coverage_watchdog.py",
        "services/ctem/validation/execution_failure_link.py",
        "services/ctem/validation/threat_package_live.py",
        "services/ctem/validation/validation_healthcheck.py",
        "services/ctem/validation/validation_scenario.py",
        "services/ctem/validation/validation_scope_card.py",
        "services/ctem/validation/validation_scopes.py",
        "services/ctem/validation/validation_window.py",
    ),
}

#: The layers every agent, integration, language and model goes through (``*``
#: stays in its directory). No module of them is ever declared: they hold no
#: adapter, catalog or seed. A vendor named in a sentence is refused in them
#: too; elsewhere a message to a person may name the product it is about.
CORE_LAYERS: tuple[str, ...] = (
    "llm/router.py",
    "services/url_guard.py",
    "tools/*.py",
    "services/builtin_tools/*.py",
    "services/agent_*.py",
    "services/assignment_*.py",
    "services/autonomous.py",
    "services/channel_*.py",
    "services/chat_*.py",
    "services/content_safety.py",
    "services/conversation_*.py",
    "services/delegation.py",
    "services/general_chat.py",
    "services/mcp_tool_*.py",
    "services/memory_*.py",
    "services/parent_wake.py",
    "services/persistent_memory.py",
    "services/presentations.py",
    "services/prompt_*.py",
    "services/sub_agent*.py",
    "services/tool_*.py",
    "services/user_memory*.py",
)


#: Module -> the module-level names (a table, a function) where an adapter is
#: registered, as ``backend-integrations-adding.md`` asks: a new provider adds
#: its line there and nowhere else. Every other line of the module is checked,
#: and an import is left out when only these names use it. A function here still
#: branches per provider: it leaves the list when the provider declares it.
REGISTRATION_POINTS: dict[str, frozenset[str]] = {
    # The tools of each integration, and how its stored credential becomes the
    # token its builder takes.
    "services/integration_tools.py": frozenset(
        {
            "CHANNEL_BOT_TOOLS",
            "PROVIDER_MEDIA_HOSTS",
            "PROVIDER_TOOLS",
            "_PERSIST_FILE_CHANNEL_BOTS",
            "_PERSIST_FILE_PROVIDERS",
            "_USER_FACING_BASE_URL_PROVIDERS",
            "_resolve_token",
        }
    ),
    # What each product's tools may do around its autonomous runs.
    "integrations/run_policy.py": frozenset({"run_policies"}),
    # Test Connection, one call per provider.
    "api/v1/integration_testing.py": frozenset({"test_provider_connectivity"}),
    "api/v1/integrations.py": frozenset({"_test_integration"}),
    # The OAuth dialect of each provider.
    "integrations/oauth.py": frozenset(
        {
            "_BASIC_AUTH_FORM_PROVIDERS",
            "_BASIC_AUTH_TOKEN_PROVIDERS",
            "_ENTRA_ID_PROVIDERS",
            "_PKCE_PROVIDERS",
        }
    ),
    "services/token_refresh.py": frozenset({"_JSON_REFRESH_PROVIDERS"}),
    # The poller and the webhook provisioning of each provider.
    # The routes of each adapter, mounted by the composition root, and what a channel runs next to them.
    "main.py": frozenset({"CHANNEL_GATEWAYS", "CHANNEL_WORKERS", "application.include_router"}),
    # What a request to each model family may carry, by the prefix of its model
    # ids: a gateway serves a family under any provider's name, so the rule
    # belongs to the model and not to one adapter.
    "llm/model_capabilities.py": frozenset({"MODEL_PARAMETER_RULES"}),
    # The tools each suite product may call over MCP: allow lists, a security boundary.
    "api/v1/mcp_platform.py": frozenset(
        {
            "MCP_TOOL_ALLOW_LISTS",
            "MCP_TOOL_READ_LISTS",
            "OPENAEV_MCP_READ_TOOLS",
            "OPENAEV_MCP_TOOLS",
            "OPENCRQ_MCP_READ_TOOLS",
            "OPENCRQ_MCP_TOOLS",
            "OPENCTI_MCP_READ_TOOLS",
            "OPENCTI_MCP_TOOLS",
            "PLATFORM_MCP_DESCRIPTIONS",
            "PLATFORM_MCP_PROVIDERS",
            "PLATFORM_MCP_SURFACES",
        }
    ),
    # The page of an exposure finding in each product, one published field each.
    "api/v1/exposure_findings.py": frozenset({"FINDING_PAGES"}),
    # The key that signs each product's licences: a security boundary.
    "enterprise/platform_license_validator.py": frozenset({"TRUST_ANCHORS"}),
}

#: Module -> literals spelled like a provider that name something else.
NOT_A_VENDOR: dict[str, frozenset[str]] = {
    # OpenCTI's own ``/dashboard/xtm-hub`` route section, in the table of
    # OpenCTI routes a link may point at: a path segment, not the integration;
    # and OpenAEV's own ``/admin/teams`` section, its teams of players.
    "services/url_guard.py": frozenset({"teams", "xtm-hub"}),
    # Published paths of the CTEM API, and a published field of the signal counts.
    "api/v1/ctem_signals.py": frozenset(
        {
            "/openaev/asset-created/redecide",
            "/openaev/finding-labels",
            "/sources/legacy-opencti-objects",
            "opencti_wait",
        }
    ),
    "api/v1/exposure_findings.py": frozenset({"/destination-modules/opencti/markings"}),
    # A published field of the autonomous run API and of the payload its runs are woken with.
    "api/v1/platform.py": frozenset({"openaev_run_id"}),
    "services/orchestration_adapters/autonomous.py": frozenset({"openaev_run_id"}),
    # Published fields and an object type of the ``ctem_case.validation_*`` events.
    "services/platform_events.py": frozenset(
        {"openaev.event", "openaev.resource_id", "openaev.resource_type", "openaev_simulation"}
    ),
    # Redis Sentinel, and a process sentinel; not Microsoft Sentinel.
    "core/queue.py": frozenset({"sentinel"}),
    "core/redis.py": frozenset({"sentinel"}),
    "core/worker_process.py": frozenset({"sentinel"}),
    # Two published formats many servers speak, by the name each is known under;
    # not the provider that wrote them.
    "llm/decisions.py": frozenset({"openai_decisions"}),
    "llm/openai_compat.py": frozenset({"openai_compat"}),
    # The only host the model list may be read from: the server fetches what an
    # administrator typed, a security boundary.
    "llm/model_catalog.py": frozenset({"github.com", "www.github.com"}),
    # The Python package sandboxed code may not import (the cloud SDKs): a security boundary.
    "services/_sandbox_utils.py": frozenset({"google"}),
    # The voice called Nova; not the Nova rule engine.
    "llm/speech.py": frozenset({"nova"}),
    "services/video_studio/voice.py": frozenset({"nova"}),
    # The platform's own OpenAPI document; not the OpenAPI integration.
    "main.py": frozenset({"/api/openapi.json"}),
    "services/work_item_blocked_refs.py": frozenset({"/api/openapi.json"}),
    "api/v1/settings.py": frozenset({"refresh_openapi_branding"}),
    # The part of an audit entry that describes the imported OpenAPI document.
    "api/v1/integrations.py": frozenset({"openapi"}),
    # Published finding ids: an administrator's dismissal is stored under one, and the finding id
    # contract wants each literal. The URL a published finding names. Redis Sentinel.
    "api/v1/security_audit.py": frozenset(
        {
            "/api/channels/teams/graph-notifications",
            "agents.nova_semantic_override_ignored",
            "agents.nova_semantics_calibrated",
            "agents.nova_semantics_uncalibrated",
            "agents.nova_semantics_uncalibrated_block_rules",
            "channels.teams_graph_notifications_unverified",
            "channels.teams_graph_notifications_verified",
            "integrations.linkedin_notifications_dropped",
            "integrations.linkedin_notifications_unverified",
            "integrations.linkedin_notifications_verified",
            "integrations.slack_events_unverified",
            "integrations.slack_events_verified",
            "integrations.slack_integrations_polled",
            "integrations.slack_integrations_unverified",
            "integrations.slack_signing_secret_unusable",
            "sentinel",
        }
    ),
    # The slack left at a scene's held end.
    "services/video_studio/compositor_page.py": frozenset({"__HELD_END_SLACK__"}),
    # Registered media types and a Kubernetes label key.
    "services/branding.py": frozenset({"image/vnd.microsoft.icon"}),
    "services/file_responses.py": frozenset({"image/vnd.microsoft.icon"}),
    "services/sandbox_workspace/labs.py": frozenset({"app.kubernetes.io/managed-by"}),
    # The cloud metadata host the sandbox may never reach: a security boundary.
    "services/_sandbox_selector.py": frozenset({"metadata.google.internal"}),
    # The variables a CI runner sets and the directory it reads its workflows from.
    "services/telemetry.py": frozenset({"GITHUB_ACTIONS", "GITLAB_CI"}),
    "services/sandbox_workspace/commands.py": frozenset({"GITHUB_"}),
    "services/sandbox_workspace/detect.py": frozenset(
        {".github/workflows", ".github/workflows/*.yaml", ".github/workflows/*.yml", "GITHUB_"}
    ),
    # Where the platform publishes its own releases.
    "services/health/platform_checks.py": frozenset({"https://api.github.com/repos/XTM-One-Platform/xtm-one/releases"}),
    # The icon of the company's own page in the footer of an email.
    "services/email.py": frozenset({"https://www.linkedin.com/company/filigran", "linkedin.png", "slack.png"}),
    # The column of the platform's own registration key.
    "models/platform_settings.py": frozenset({"ck_platform_settings_xtm_hub_key_version_positive"}),
    # The published names of the STIX extension properties.
    "agents/output_schema.py": frozenset(
        {
            "x_opencti_additional_names",
            "x_opencti_cisa_kev",
            "x_opencti_cvss_attack_vector",
            "x_opencti_cvss_availability_impact",
            "x_opencti_cvss_base_score",
            "x_opencti_cvss_base_severity",
            "x_opencti_cvss_confidentiality_impact",
            "x_opencti_cvss_integrity_impact",
            "x_opencti_description",
            "x_opencti_detection",
            "x_opencti_epss_percentile",
            "x_opencti_epss_score",
            "x_opencti_main_observable_type",
            "x_opencti_organization_type",
            "x_opencti_score",
        }
    ),
    "evaluation_metrics/quality/families/stix_bundle/alignment.py": frozenset(
        {"x_opencti_aliases", "x_opencti_location_type"}
    ),
    "services/evaluation/bundle_review.py": frozenset({"x_opencti_aliases"}),
    # The ``source_name`` STIX gives an ATT&CK reference, and the two published datasets
    # the extraction ships: MISP's galaxy clusters and the sectors of OpenCTI's datasets.
    "services/stix_extraction/pipeline.py": frozenset(
        {"misp_galaxy_aliases.json", "mitre-attack", "opencti_sectors.json"}
    ),
    # The error details of the published google.rpc.Status, and the format markers
    # of an imported flow, dashboard or card.
    "llm/provider_errors.py": frozenset({"google.rpc.QuotaFailure", "google.rpc.RetryInfo"}),
    "services/flow_import.py": frozenset({"n8n"}),
    "services/dashboard_interop/__init__.py": frozenset({"openCTI_version"}),
    # The value stored on every notice of a work item message that could not be
    # sent, whichever channel it was for: rows already hold it.
    "services/work_item_notify.py": frozenset({"work_item_teams_not_sent"}),
    # Words a person types in the flow builder to find the node that calls an
    # integration or that a platform starts: examples, compared with nothing.
    "services/flow_catalog.py": frozenset({"github", "jira", "opencti"}),
    # The loggers of the model SDKs, by the name each library logs under.
    "core/logging.py": frozenset({"anthropic", "google", "openai"}),
    # The kinds of profile a contact slide links to.
    "services/presentation_layout_switch.py": frozenset({"GitHub", "LinkedIn", "github", "linkedin"}),
    "services/presentation_spec.py": frozenset({"github", "linkedin"}),
    # The fix code every ticketing system answers with, GitHub included: stored on the cases
    # and worded by the UI, so it keeps the name it was first given.
    "integrations/ticketing.py": frozenset({"grant_jira_create_permission"}),
    # A kind of integration in the catalog's taxonomy, and the platform's own tool.
    "services/fleet_capability_slots.py": frozenset({"Vulnerability intelligence", "xdr"}),
    "services/sandbox_workspace/checkout.py": frozenset({' create_github_commit(from_checkout="'}),
    # The key a service saved before #5263 still holds in a stored profile, dropped when it is read.
    "services/organizations.py": frozenset({"opencrq_asset_id"}),
    # The box drawn above the suite in the example of an architecture slide.
    "services/presentation_guidance.py": frozenset({"XTM Hub"}),
    # Who publishes an operating system, in the inventory's table of their names.
    "services/inventory/systems.py": frozenset({"google", "microsoft"}),
    # The name the OIDC sign-in button has until an administrator writes another: the default the
    # column has always stored and the API has always answered (its published schema included).
    "models/sso_config.py": frozenset({"Microsoft"}),
    # The taxonomy of an asset (a Kubernetes object, an XDR) and the kinds of AI target OpenAEV publishes
    # (``Asset.AI_TARGET_PROVIDER``): values an asset stores and the API answers, none of which decides anything.
    "services/organization/profile.py": frozenset(
        {
            "anthropic",
            "azure_openai",
            "google_vertex",
            "kubernetes",
            "kubernetes_cluster",
            "kubernetes_node",
            "kubernetes_pod",
            "openai_compatible",
            "xdr",
        }
    ),
    # The package identity Windows gives the legacy in-box browser, whose name the identity does not spell.
    "services/software_names.py": frozenset({"microsoft.microsoftedge"}),
    # The published route of the primary asset reconcile.
    "api/v1/organization_profile.py": frozenset({"/opencrq-sync"}),
    # The claim URIs of the SAML and WS-Federation profile.
    "api/auth_sso.py": frozenset(
        {
            "http://schemas.microsoft.com/identity/claims/displayname",
            "http://schemas.microsoft.com/identity/claims/jobtitle",
        }
    ),
}

#: Reason -> module -> the lists that are not workarounds.
NOT_WORKAROUNDS: dict[str, dict[str, frozenset[str]]] = {
    "a security boundary: it matches identifiers, secrets or known attack phrasings, never what a request asks for": {
        "core/redaction.py": frozenset({"REDACT_PATTERNS"}),
        "core/utils.py": frozenset(
            {"_AUTH_SCHEME_RE", "_REFERENCE_NAME_WORDS", "_SECRET_NAME_WORDS", "_SETTING_NAME_WORDS"}
        ),
        "services/persistent_memory.py": frozenset({"_TRADECRAFT_FORBIDDEN_PATTERNS"}),
        # The literals and type names of code: a value that is exactly one of them is no secret.
        "services/pii_redactor.py": frozenset({"NON_SECRET_WORDS"}),
        "services/prompt_guard.py": frozenset({"_PATTERNS"}),
    },
    "a content filter: the words an audience may not put on a public word cloud": {
        "services/presentation_polls.py": frozenset({"BLOCKED_WORDS"}),
    },
    "the names of the operating systems a device reports, written once: every system then follows one rule": {
        "services/inventory/systems.py": frozenset({"SYSTEMS"}),
    },
    "what an inventory writes after a product's name (architecture, edition, channel, language): it says the name ends, "
    "never which product it is, and no product is listed (#7547)": {
        "services/ctem/assets/longer_products.py": frozenset(
            {
                "EDITION_WORDS",
                "_ADD_ON_WORDS",
                "_CHANNEL_WORDS",
                "_JOINING_WORDS",
                "_LANGUAGE_WORDS",
                "_OTHER_EDITION_WORDS",
            }
        ),
    },
    "parts of a model id, read only for an id the model catalog does not list: a fact it holds wins": {
        "llm/router.py": frozenset({"_NON_CHAT_MODEL_MARKERS"}),
    },
    "the syntax of a published format, protocol or command-line tool": {
        "core/db_availability.py": frozenset({"_WORK_SQL"}),
        "core/index_maintenance.py": frozenset({"_CREATE_INDEX_RE"}),
        # The keywords of JSON Schema.
        "core/procedure_manifest.py": frozenset({"UNDERSTOOD_KEYWORDS", "VALUE_KEYWORDS"}),
        "integrations/ci_logs.py": frozenset({"_CUE", "_GIT_HEADER"}),
        "services/builtin_tools/image_assets.py": frozenset({"_SVG_ATTR_RE"}),
        "services/csp_reports.py": frozenset({"_BLOCKED_KEYWORDS"}),
        "services/email_html.py": frozenset({"_MARGIN_RE"}),
        "services/output_schema_validation.py": frozenset({"_NON_MONOTONE_KEYWORDS"}),
        "services/platform_chat_artifacts.py": frozenset({"_PARTIAL_MARKER_RE"}),
        "services/sandbox_workspace/affected.py": frozenset({"SCHEMA_KEYWORDS"}),
        "services/sandbox_workspace/checks.py": frozenset({"_COVERAGE_START", "_MISSING_FILE", "_VITEST_TOTALS"}),
        "services/sandbox_workspace/commands.py": frozenset({"_MISSING_LINE"}),
        "services/sandbox_workspace/detect.py": frozenset({"_NODE_CODEGEN", "_SCRIPT_STEP"}),
        "services/sandbox_workspace/reading.py": frozenset({"_DECLARATIONS"}),
        "services/skill_package_manager.py": frozenset({"_YAML_NON_STRING_WORDS"}),
        "services/stix_extraction/iocs.py": frozenset({"_DEFANGED", "_PATTERNS"}),
        "services/structured_output.py": frozenset({"_LITERAL_WORDS", "_STRICT_UNSUPPORTED_KEYWORDS"}),
        "services/svg_raster.py": frozenset({"_CSS_BOUND_SAFE_PREFIXES", "_CSS_LENGTH", "_DATA_IMAGE"}),
        # The fixed messages of ffmpeg's log, which gives no code: they word one line, and decide nothing.
        "services/video_studio/take_repair.py": frozenset({"_EXTRACTION_REASONS"}),
        "services/video_studio/themes.py": frozenset({"_FUNC"}),
    },
    "words the platform writes for a person or a model, never compared with what one wrote": {
        "api/v1/chat_web_stream.py": frozenset({"PICKER_WORDS"}),
        "api/v1/settings.py": frozenset({"_GA_PROVIDER_ID_FIELDS"}),
        "llm/env_capability_defaults.py": frozenset({"ROLES"}),
        "services/code_interpreter.py": frozenset({"_STAGE_HINTS"}),
        "services/fleet_doc_generation.py": frozenset({"TRIGGER_WORDS"}),
        "services/flow_catalog.py": frozenset({"NODE_KINDS"}),
        "services/kb_figure_pass.py": frozenset({"_REASON_WORDS"}),
        "services/mcp_tool_metadata.py": frozenset({"_TITLE_WORDS"}),
        "services/organization/profile.py": frozenset({"CONTRACT_FIELDS"}),
        "services/organizations.py": frozenset({"TRACKED_CONTRACT_FIELDS"}),
        "services/quota_exhausted_notice.py": frozenset({"_PERIOD_WORDS"}),
        "services/template_package.py": frozenset({"_FIELD_TYPES"}),
        "services/video_studio/capture_rate.py": frozenset({"_PROBE_SPANS"}),
        "services/video_studio/frame_qc.py": frozenset({"_FRAME_WORDS"}),
        "services/video_studio/insert_checks.py": frozenset({"_BAND_FILL_WORDS"}),
        "services/video_studio/insert_tracking.py": frozenset({"_CORNERS"}),
        "services/video_studio/jobs.py": frozenset({"_PREVIEW_NOUNS"}),
        "services/video_studio/logo_integration.py": frozenset({"MEASURE_WORDS"}),
        "services/video_studio/music.py": frozenset({"_PLAYED_WORDS"}),
        "services/video_studio/phonetics.py": frozenset({"TEN_WORDS", "UNIT_WORDS"}),
        "services/video_studio/pronunciation_check.py": frozenset({"_READING_WORDS"}),
        "services/video_studio/quality.py": frozenset({"_CORNERS", "_OVERLAYS"}),
        "services/video_studio/reference_drift.py": frozenset({"FRAME_WORDS"}),
        "services/video_studio/render_preflight.py": frozenset({"PRICED_WORDS"}),
        "services/video_studio/render_retry.py": frozenset({"CAUSE_WORDS"}),
        "services/video_studio/score.py": frozenset({"STYLES"}),
        "services/video_studio/spec.py": frozenset({"_MUSIC_SOURCE_WORDS", "_SOUND_REASON_WORDS"}),
        "services/video_studio/voice_check.py": frozenset({"_KIND_WORDS"}),
    },
}


#: Why it stays -> module -> the lists that read what somebody wrote. Never a way
#: out for a new list: each was read against every fact the platform holds first (#6761).
KEPT: dict[str, dict[str, frozenset[str]]] = {
    "a refused call of a tool server: MCP answers with free text and `isError`, no status and no code, and without "
    "the words a dead credential is called again until the server blocks it": {
        "services/assignment_engine.py": frozenset({"_CREDENTIAL_FAILURE_RE"}),
        "tools/base.py": frozenset({"_AUTH_FAILURE_KEYWORDS", "_RATE_LIMIT_KEYWORDS"}),
    },
    "an answer that announces work and stops: the loop holds no fact that tells it from a finished one, and asking "
    "the model would add a call at the end of nearly every turn": {
        "tools/agent_loop.py": frozenset({"_ACTION_INTENT_RE", "_HANDBACK_RE"}),
    },
    "a dead refresh token some OAuth servers answer with the code of a refused client (`invalid_client`, "
    "`unauthorized_client`): only the description tells which of the two an administrator has to fix": {
        "services/token_refresh.py": frozenset({"_TERMINAL_REFRESH_TOKEN_MARKERS"}),
    },
    "a tool the platform does not define (a tool server's, a custom tool's): its server's own `readOnlyHint` is not "
    "trusted to skip a person, and with no word read every one of its reads would ask; a tool of the platform declares "
    "its effects and never reaches them": {
        "services/tool_classification.py": frozenset({"READ_TOKENS", "READ_VERBS", "WRITE_TOKENS"}),
    },
    "an answer imported, or stored before its run's failure was: its text is all there is of the run that wrote "
    "it (a run that raises is classified from its error)": {
        "services/evaluation/framing.py": frozenset({"_TRANSIENT_EXECUTION_KEYWORDS"}),
    },
    "a report somebody published, read for its facts: the word beside a number is all that says it is a version or "
    "another kind of hash, and a table or a product name is told by how it is written": {
        "services/stix_extraction/iocs.py": frozenset({"_NOT_A_FILE_DIGEST", "_VERSION"}),
        "services/stix_extraction/pipeline.py": frozenset({"_PRODUCT_QUALIFIER", "_TABLE_WORDS"}),
    },
    "two texts compared word by word, no field naming what they share: the words that carry no subject are left out "
    "of the count, and the count only ranks a suggestion, joins a twin filed in the same minutes or scores a benchmark": {
        "evaluation_metrics/quality/families/stix_bundle/alignment.py": frozenset({"_GENERIC_WORDS"}),
        "services/roi_suggest.py": frozenset({"_STOP_WORDS"}),
        "services/work_item.py": frozenset({"_FILLER_WORDS"}),
    },
    "the table a run writes in its answer, the only record of the follow-ups it names: a run that files its own work "
    "items uses the tool, and nothing marks an answer that holds the table instead": {
        "services/action_register.py": frozenset({"_ACTION_REGISTER_RE", "_TITLE_HEADERS"}),
    },
    "an ask whose words want a typed value while no option declares it (`needs_text`): the missing declaration is "
    "what is looked for, and the result is a warning to the agent that wrote it, never a refusal": {
        "services/decision_ask.py": frozenset({"_TYPED_VALUE"}),
    },
    "ids a model wrote in its prose, taken out before a person reads it: the noun beside a short id is all that tells "
    "it from a hash or a host name": {
        "services/readable_ids.py": frozenset({"_NOUNS", "_PARENS_LEFT"}),
    },
    "a narration whose voice-over names no language: a named one always wins, and the speech model guesses otherwise": {
        "services/video_studio/voice.py": frozenset({"_ENGLISH_WORDS"}),
    },
}


def not_open(relative: str) -> frozenset[str]:
    """The lists of *relative* declared with a reason, in :data:`NOT_WORKAROUNDS` or :data:`KEPT`."""
    declared = (*NOT_WORKAROUNDS.values(), *KEPT.values())
    return frozenset().union(*(modules.get(relative, frozenset()) for modules in declared))


def is_core(relative: str) -> bool:
    """Whether *relative* is a layer every agent, integration, language and model goes through."""
    return any(fnmatchcase(relative, pattern) and relative.count("/") == pattern.count("/") for pattern in CORE_LAYERS)


def declared_reason(relative: str) -> str | None:
    """Why *relative* (a path under ``app/``) is left out, or ``None`` when it is checked."""
    for reason, patterns in DECLARED.items():
        if any(fnmatchcase(relative, pattern) for pattern in patterns):
            return reason
    return None
