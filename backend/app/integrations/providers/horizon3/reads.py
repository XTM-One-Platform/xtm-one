# SPDX-License-Identifier: Apache-2.0

"""The NodeZero read tools: one table of paged lists, the single objects, reports and a query-only tool.

Every list is one row of :data:`PAGES`: the documented ``*_page`` query, the fields it asks for and the
filters it takes. No selection names a field of ``_common.SECRET_FIELDS``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.core.egress import egress_client
from app.integrations.file_delivery import PersistFileFn, deliver_file, fetch_file
from app.integrations.graphql_documents import document_names, read_only_refusal
from app.services.web_fetch import validate_outbound_url_async
from app.tools.base import CallableToolExecutor, ToolDefinition, ToolResult
from app.tools.effects import Effects

from ._common import (
    MAX_PAGE_SIZE,
    PROVIDER,
    SECRET_FIELDS,
    SOURCE,
    NodeZeroClient,
    csv,
    page_number,
    page_size,
    show,
)

_MAX_QUERY_CHARS = 60_000
_MAX_REPORT_BYTES = 50 * 1024 * 1024

OP_STATES = (
    "done",
    "ended",
    "error",
    "installation_needed",
    "awaiting_runner",
    "start_paused",
    "user_paused",
    "paused",
    "pausing",
    "preparing",
    "preparing_start_paused",
    "processing",
    "resuming",
    "running",
    "scheduled",
    "queued",
    "unknown",
)
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
SERIES_STATUSES = ("OPEN", "REGRESSED", "MITIGATED", "NO_LONGER_FOUND")
REPORT_TYPES = (
    "EXEC_SUMMARY_REPORT_V2",
    "PENTEST_REPORT_V2",
    "FIX_ACTIONS_REPORT_V2",
    "SEGMENTATION_REPORT_V2",
    "SEGMENTATION_EXEC_SUMMARY_REPORT",
)

PENTEST_FIELDS = (
    "op_id op_type name state user_name scheduled_at launched_at completed_at etl_completed_at canceled_at "
    "min_scope max_scope exclude_scope hosts_count weaknesses_count credentials_count impacts_count attack_paths_count"
)
WEAKNESS_FIELDS = (
    "uuid op_id created_at vuln_id vuln_name vuln_aliases vuln_category vuln_cisa_kev "
    "vuln_known_ransomware_campaign_use ip has_proof proof_failure_code proof_failure_reason score severity "
    "base_score context_score affected_asset_display_name downstream_impact_types attack_paths_count portal_url"
)
SERIES_FIELDS = (
    "name last_weakness_uuid first_seen_at last_seen_at vuln_id vuln_name vuln_category vuln_aliases status "
    "severity score is_one_click_verify affected_asset_name ip port protocol first_found_op_id last_found_op_id "
    "last_pentested_op_id last_mitigated_at last_mitigated_op_id annotation_status attack_paths_count "
    "critical_impacts_count weakness_series_found_count"
)
CREDENTIAL_FIELDS = (
    "uuid op_id created_at cred_type user_name ip product role_name has_proof is_validated is_injected is_cracked "
    "is_local_admin is_domain_admin is_entra_global_admin score severity services_count data_stores_count "
    "attack_paths_count portal_url"
)
ATTACK_PATH_FIELDS = (
    "uuid op_id impact_type impact_title name attack_path_title score severity ip host_name "
    "target_entity_text affected_asset_text time_to_finding_hms proofs_count portal_url"
)
HOST_FIELDS = (
    "uuid op_id ip mac host_name host_names os_names is_in_scope is_domain_controller is_public cloud_provider "
    "cloud_region cloud_arns score severity weaknesses_count attack_paths_count portal_url"
)
OP_FIELDS = (
    "op_id op_type op_name op_state portal_op_state op_param_max_scope op_param_min_scope op_param_blacklist "
    "scheduled_at launched_at completed_at etl_completed_at canceled_at duration_s hosts_count weaknesses_count "
    "credentials_count attack_paths_count runner_uuid runner_name schedule_name asset_group_uuid portal_url "
    "one_click_verify_data { op_id vuln_ids weakness_uuids }"
)


@dataclass(frozen=True)
class PageRead:
    """One paged list tool: the query it sends and what an agent may filter on."""

    tool: str
    description: str
    query: str
    #: The list under the page object of the answer.
    items: str
    fields: str
    #: How the query names the pentest: ``input`` (OpInput), ``op_id``, or empty for an account-wide list.
    op_argument: str = ""
    op_required: bool = True
    #: Tool parameter -> (field of the returned type, description, allowed values).
    filters: dict[str, tuple[str, str, tuple[str, ...]]] = field(default_factory=dict)
    sort: tuple[str, str] | None = None

    def document(self) -> str:
        """The GraphQL document of this list."""
        declared, passed = ["$page_input: PageInput"], ["page_input: $page_input"]
        if self.query == "weakness_series_page":
            declared = ["$page_input: PageInput!"]
        if self.op_argument == "input":
            declared.append("$input: OpInput!" if self.op_required else "$input: OpInput")
            passed.append("input: $input")
        elif self.op_argument == "op_id":
            declared.append("$op_id: String!")
            passed.append("op_id: $op_id")
        elif self.op_argument == "op_series_uuid":
            declared.append("$op_series_uuid: String!")
            passed.append("op_series_uuid: $op_series_uuid")
        return (
            f"query NodeZeroList({', '.join(declared)}) {{ "
            f"{self.query}({', '.join(passed)}) {{ {self.items} {{ {self.fields} }} }} }}"
        )


_SEVERITY = {"severity": ("severity", f"Comma list of {', '.join(SEVERITIES)}.", SEVERITIES)}

PAGES: tuple[PageRead, ...] = (
    PageRead(
        "list_nodezero_pentests",
        "List NodeZero pentests, newest first: state, type, scope, dates and counts.",
        "pentests_page",
        "pentests",
        PENTEST_FIELDS,
        filters={
            "state": ("state", f"Comma list of {', '.join(OP_STATES)}.", OP_STATES),
            "op_type": ("op_type", "Comma list of pentest types, e.g. NodeZero (internal), ExternalAttack.", ()),
        },
        sort=("scheduled_at", "DESC"),
    ),
    PageRead(
        "list_nodezero_weaknesses",
        "List the weaknesses NodeZero found, of one pentest or across all of them. has_proof says whether it "
        "captured proof of exploitation. Filter on vuln_id and ip to read one weakness's history.",
        "weaknesses_page",
        "weaknesses",
        WEAKNESS_FIELDS,
        op_argument="input",
        op_required=False,
        filters={
            **_SEVERITY,
            "vuln_id": ("vuln_id", "Comma list of CVE or NodeZero vulnerability ids.", ()),
            "ip": ("ip", "Comma list of IP addresses.", ()),
        },
    ),
    PageRead(
        "list_nodezero_weakness_series",
        "List weaknesses tracked across every pentest, one row per vulnerability and asset: status, first and last "
        "seen, attack paths. NO_LONGER_FOUND means not observed, not proven fixed.",
        "weakness_series_page",
        "weakness_series",
        SERIES_FIELDS,
        filters={
            "status": ("status", f"Comma list of {', '.join(SERIES_STATUSES)}.", SERIES_STATUSES),
            **_SEVERITY,
            "vuln_id": ("vuln_id", "Comma list of CVE or NodeZero vulnerability ids.", ()),
            "ip": ("ip", "Comma list of IP addresses.", ()),
        },
    ),
    PageRead(
        "list_nodezero_attack_paths",
        "List the attack paths and impacts of one pentest: what an attacker reached, on which asset.",
        "attack_paths_page",
        "attack_paths",
        ATTACK_PATH_FIELDS,
        op_argument="input",
        filters={
            **_SEVERITY,
            "impact_type": ("impact_type", "Comma list of impact types, e.g. DomainCompromise, HostCompromise.", ()),
        },
    ),
    PageRead(
        "list_nodezero_credentials",
        "List the credentials one pentest captured: account, type, rights and whether NodeZero used it. The secret "
        "is never returned.",
        "credentials_page",
        "credentials",
        CREDENTIAL_FIELDS,
        op_argument="input",
        filters={**_SEVERITY, "cred_type": ("cred_type", "Comma list of credential types.", ())},
    ),
    PageRead(
        "list_nodezero_hosts",
        "List the hosts one pentest saw: addresses, names, system, exposure and weakness counts.",
        "hosts_page",
        "hosts",
        HOST_FIELDS,
        op_argument="input",
        filters={"ip": ("ip", "Comma list of IP addresses.", ())},
    ),
    PageRead(
        "list_nodezero_security_control_events",
        "List how security controls answered one pentest's actions. result Success means the attack was NOT blocked; "
        "Failure means the control blocked it.",
        "security_control_events_page",
        "security_control_events",
        "uuid op_id endpoint_uuid name category type subtype result occurred_at is_edr_event mitre_tactics "
        "severity failure_type proof_exists",
        op_argument="op_id",
        filters={"result": ("result", "Success, Failure or Unknown.", ("Success", "Failure", "Unknown"))},
    ),
    PageRead(
        "list_nodezero_action_logs",
        "List the actions NodeZero ran during one pentest: target, module, ATT&CK technique and times.",
        "action_logs_page",
        "action_logs",
        "uuid start_time end_time endpoint_ip module_id module_name module_description exit_code "
        "mitre_mappings { mitre_tactic_id mitre_technique_id mitre_subtechnique_id }",
        op_argument="input",
        filters={"endpoint_ip": ("endpoint_ip", "Comma list of target IP addresses.", ())},
    ),
    PageRead(
        "list_nodezero_asset_groups",
        "List the asset groups external pentests use as their scope.",
        "asset_groups_page",
        "asset_groups",
        "uuid name op_template_uuid op_series_uuid user_account_name last_ead_etl_completed_at created_at "
        "assets_count authorized_assets_count external_domain_xops_count",
    ),
    PageRead(
        "list_nodezero_asset_group_domains",
        "List the domains of an asset group and whether each is authorized for pentesting.",
        "external_domain_xops_page",
        "external_domain_xops",
        "uuid xop_id last_op_id is_authorized is_dynamic_ip third_party_aliases "
        "pentestable_rules { is_allowed authz_warning }",
        op_argument="op_series_uuid",
    ),
    PageRead(
        "list_nodezero_asset_group_ips",
        "List the IP addresses of an asset group and whether each is authorized for pentesting.",
        "host_tab_xops_page",
        "host_tab_xops",
        "uuid ip last_op_id is_authorized third_party_aliases pentestable_rules { is_allowed authz_warning }",
        op_argument="op_series_uuid",
    ),
    PageRead(
        "list_nodezero_templates",
        "List the pentest templates: type, scope and runner.",
        "op_templates_page",
        "op_templates",
        "uuid op_template_name op_type runner_name minimum_run_time maximum_run_time row_created_at row_updated_at "
        "schedule_op_form { op_param_max_scope op_param_min_scope op_param_blacklist asset_group_uuid runner_uuid }",
    ),
    PageRead(
        "list_nodezero_schedules",
        "List the pentest schedules: actions, cron expression (UTC), next run and whether they are enabled.",
        "schedules_page",
        "schedules",
        "uuid name op_template_name state is_disabled ops_count created_at last_updated_at "
        "actions { uuid action cron_expression cron_description op_template_uuid last_triggered_at next_triggered_at }",
    ),
    PageRead(
        "list_nodezero_runners",
        "List the NodeZero Runners that launch internal pentests: heartbeat, version and queue.",
        "agents_page",
        "agents",
        "uuid name user_account_name last_heartbeat_at h3_cli_version is_kubernetes kubernetes_namespace "
        "active_op_id op_next_scheduled_at queued_ops_count",
    ),
    PageRead(
        "list_nodezero_rapid_responses",
        "List the Rapid Response advisories on emerging vulnerabilities: status, products and test availability.",
        "rapid_responses_page",
        "rapid_responses",
        "uuid name short_name status status_text vendors products test_available test_availability_status "
        "targeted_test_id risk_assessment config { vuln_ids } asset_status_counts { status count }",
    ),
    PageRead(
        "list_nodezero_rapid_response_assets",
        "List the assets Rapid Response advisories concern, with the exposure status of each.",
        "rapid_response_assets_page",
        "rapid_response_assets",
        "uuid rapid_response_uuid asset_name exposure_status status_changed_at is_external exposure_opened_at "
        "exposure_mitigated_at was_unreachable_in_latest_pentest_event last_reached_at last_reached_op_id "
        "last_annotation_status rapid_response { name short_name config { vuln_ids } }",
        filters={
            "rapid_response_uuid": ("rapid_response_uuid", "Comma list of advisory uuids.", ()),
            "exposure_status": (
                "exposure_status",
                "Comma list of POTENTIALLY_RELEVANT, VULNERABLE, EXPLOITABLE, MITIGATED, NOT_EXPLOITABLE, REGRESSED.",
                ("POTENTIALLY_RELEVANT", "VULNERABLE", "EXPLOITABLE", "MITIGATED", "NOT_EXPLOITABLE", "REGRESSED"),
            ),
        },
    ),
    PageRead(
        "list_nodezero_tripwires",
        "List the tripwires NodeZero placed: type, asset, state and last test.",
        "tripwires_page",
        "tripwires",
        "uuid type op_id deployment_asset_name state active_at inactive_at last_tested_at",
    ),
    PageRead(
        "list_nodezero_tripwire_alerts",
        "List the tripwire alerts. is_test true is a test someone ran, never a real intrusion.",
        "notifications_page",
        "notifications",
        "type data { tripwire { uuid type deployment_asset_name state } trip { tripped_at detected_at is_test "
        "attributes { source_hostname source_ip_address source_process_name source_username dc_hostname } } }",
    ),
)


@dataclass(frozen=True)
class ObjectRead:
    """One single-object tool: the query it sends for one id."""

    tool: str
    description: str
    query: str
    argument: str
    parameter: str
    fields: str

    def document(self) -> str:
        """The GraphQL document of this object."""
        return f"query NodeZeroObject($id: String!) {{ {self.query}({self.argument}: $id) {{ {self.fields} }} }}"


OBJECTS: tuple[ObjectRead, ...] = (
    ObjectRead(
        "get_nodezero_pentest",
        "Read one NodeZero pentest: state, scope, dates, counts, and for a 1-Click Verify the weaknesses it re-tests.",
        "op",
        "op_id",
        "op_id",
        OP_FIELDS,
    ),
    ObjectRead(
        "get_nodezero_weakness",
        "Read one weakness: proof status, scores, the vulnerability, its mitigations and references.",
        "weakness",
        "uuid",
        "weakness_uuid",
        f"{WEAKNESS_FIELDS} context_score_description vuln {{ id name description impact aliases cisa_kev "
        "has_exploit one_click_verify mitigations { description } }",
    ),
    ObjectRead(
        "get_nodezero_attack_path",
        "Read one attack path: the impact, and the weaknesses, hosts and accounts it goes through.",
        "attack_path",
        "uuid",
        "attack_path_uuid",
        f"{ATTACK_PATH_FIELDS} impact_description context_score_description business_risks "
        "weaknesses { uuid vuln_id vuln_name severity ip has_proof } hosts { uuid ip host_name } "
        "credentials { uuid cred_type user_name is_validated severity } "
        "attack_vector { nodes_count narrative { label_line1 description } }",
    ),
    ObjectRead(
        "get_nodezero_host",
        "Read one host of a pentest: names, system, exposure, cloud location and counts.",
        "host",
        "uuid",
        "host_uuid",
        HOST_FIELDS,
    ),
)

#: The documents above by the query they send: the CTEM reads (``signals``, ``retest``) send the same ones.
PAGE_DOCUMENTS: dict[str, str] = {page.query: page.document() for page in PAGES}
OBJECT_DOCUMENTS: dict[str, str] = {one.query: one.document() for one in OBJECTS}

REPORT_DOCUMENT = (
    "query NodeZeroReport($input: OpInput!, $report_type: ReportType!) { "
    "op_report_of_type(input: $input, report_type: $report_type) { uuid report_type op_id presigned_url } }"
)
ACCOUNT_DOCUMENT = "query NodeZeroAccount { session_user_account { name user_role_id has_tripwires_access has_rapid_response_access } }"


def filter_inputs(page: PageRead, values: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """The ``filter_by_inputs`` of a list call, or the error of a value the API does not know."""
    out: list[dict[str, Any]] = []
    for name, (field_name, _description, allowed) in page.filters.items():
        wanted = csv(values.get(name))
        if not wanted:
            continue
        if allowed:
            by_fold = {a.casefold(): a for a in allowed}
            unknown = [w for w in wanted if w.casefold() not in by_fold]
            if unknown:
                return [], f"Error: {name} must be among {', '.join(allowed)} (got {', '.join(unknown)})."
            wanted = [by_fold[w.casefold()] for w in wanted]
        out.append({"field_name": field_name, "values": wanted})
    return out, None


def query_refusal(document: str) -> str | None:
    """Why the query tool does not send *document*: it changes something, or asks for a captured secret."""
    if refusal := read_only_refusal(document):
        return (
            f"Error: query not sent: it holds {refusal}. This tool runs query documents only; a mutation is "
            "never sent, use the dedicated NodeZero tools."
        )
    if named := sorted(document_names(document) & SECRET_FIELDS):
        return f"Error: query not sent: {', '.join(named)} can hold a captured secret or its proof. Remove them."
    return None


def register(
    client: NodeZeroClient, executor: CallableToolExecutor, persist_file_fn: PersistFileFn | None = None
) -> list[ToolDefinition]:
    """Register the read callables and answer their definitions."""

    def _definition(
        name: str, description: str, properties: dict[str, Any], required: list[str], **flags: Any
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=Effects.READ,
            answers_data=True,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=SOURCE,
            read_only=True,
            **flags,
        )

    definitions: list[ToolDefinition] = []

    def _page_tool(page: PageRead) -> None:
        parameter = "op_series_uuid" if page.op_argument == "op_series_uuid" else "op_id"

        async def _list(**values: Any) -> str:
            scope = str(values.get(parameter) or "").strip()
            if page.op_argument and page.op_required and not scope:
                return f"Error: {parameter} is required."
            filters, err = filter_inputs(page, values)
            if err:
                return err
            number, size = page_number(values.get("page")), page_size(values.get("count"))
            page_input: dict[str, Any] = {"page_num": number, "page_size": size}
            if filters:
                page_input["filter_by_inputs"] = filters
            if text := str(values.get("search") or "").strip():
                page_input["text_search"] = text
            if page.sort:
                page_input["sort_inputs"] = [{"order_by": page.sort[0], "sort_order": page.sort[1]}]
            variables: dict[str, Any] = {"page_input": page_input}
            if scope and page.op_argument == "input":
                variables["input"] = {"op_id": scope}
            elif scope and page.op_argument:
                variables[page.op_argument] = scope
            result = await client.call(page.document(), variables, f"list {page.items.replace('_', ' ')}")
            if result.error or result.data is None:
                return result.error or f"Error: {PROVIDER} answered nothing."
            rows = (result.data.get(page.query) or {}).get(page.items) or []
            if not rows:
                return f"No NodeZero {page.items.replace('_', ' ')} on page {number} for these filters."
            more = f"\nNext page: call again with page={number + 1}." if len(rows) == size else ""
            return f"{len(rows)} {page.items.replace('_', ' ')} (page {number}):\n{show(rows)}{more}"

        properties: dict[str, Any] = {}
        if page.op_argument:
            properties[parameter] = {
                "type": "string",
                "description": "The asset group's op_series_uuid (list_nodezero_asset_groups)."
                if parameter == "op_series_uuid"
                else "The pentest's op_id (list_nodezero_pentests)."
                + ("" if page.op_required else " Empty reads every pentest."),
            }
        for name, (_field, description, _allowed) in page.filters.items():
            properties[name] = {"type": "string", "description": description}
        properties |= {
            "search": {"type": "string", "description": "Free text searched in the text fields."},
            "count": {"type": "integer", "description": f"Rows per page, 1 to {MAX_PAGE_SIZE} (default 25)."},
            "page": {"type": "integer", "description": "Page number, from 1."},
        }
        executor.register(page.tool, _list)
        required = [parameter] if page.op_argument and page.op_required else []
        definitions.append(_definition(page.tool, page.description, properties, required))

    def _object_tool(item: ObjectRead) -> None:
        async def _get(**values: Any) -> str:
            wanted = str(values.get(item.parameter) or "").strip()
            if not wanted:
                return f"Error: {item.parameter} is required."
            result = await client.call(item.document(), {"id": wanted}, f"read {item.query.replace('_', ' ')}")
            if result.error or result.data is None:
                return result.error or f"Error: {PROVIDER} answered nothing."
            found = result.data.get(item.query)
            return show(found) if found else f"No NodeZero {item.query.replace('_', ' ')} has the id {wanted}."

        executor.register(item.tool, _get)
        definitions.append(
            _definition(
                item.tool,
                item.description,
                {item.parameter: {"type": "string", "description": "Its id, from the matching list tool."}},
                [item.parameter],
            )
        )

    for page in PAGES:
        _page_tool(page)
    for item in OBJECTS:
        _object_tool(item)

    async def download_nodezero_report(op_id: str, report_type: str = REPORT_TYPES[0]) -> str | ToolResult:
        """Fetch one report of a pentest through its short-lived link, which is never shown."""
        if not op_id.strip():
            return "Error: op_id is required."
        kind = report_type.strip().upper()
        if kind not in REPORT_TYPES:
            return f"Error: report_type must be one of {', '.join(REPORT_TYPES)} (got {report_type})."
        result = await client.call(
            REPORT_DOCUMENT, {"input": {"op_id": op_id.strip()}, "report_type": kind}, "read the report"
        )
        if result.error or result.data is None:
            return result.error or f"Error: {PROVIDER} answered nothing."
        link = (result.data.get("op_report_of_type") or {}).get("presigned_url")
        if not link:
            return f"NodeZero has no {kind} report for pentest {op_id.strip()}."
        try:
            await validate_outbound_url_async(link)
        except ValueError as exc:
            return f"Error: the report was not downloaded: {exc}"
        async with egress_client(timeout=120) as http:
            fetched = await fetch_file(
                http, "get", link, provider=PROVIDER, action="download the report", max_bytes=_MAX_REPORT_BYTES
            )
        if isinstance(fetched, str):
            return fetched
        stem = re.sub(r"[^A-Za-z0-9-]+", "-", op_id.strip())
        return await deliver_file(
            data=fetched.data,
            filename=f"nodezero-{stem}-{kind.lower()}.pdf",
            content_type="application/pdf",
            source=PROVIDER,
            persist_file_fn=persist_file_fn,
        )

    async def query_nodezero_graphql(query: str, variables: str = "") -> str:
        """Run one query document; anything that changes something is refused before it is sent."""
        if refusal := query_refusal(query):
            return refusal
        try:
            parsed = json.loads(variables) if variables.strip() else {}
        except ValueError:
            return 'Error: variables must be a JSON object, e.g. {"page_input": {"page_size": 10}}.'
        if not isinstance(parsed, dict):
            return "Error: variables must be a JSON object."
        result = await client.call(query, parsed, "run the query")
        if result.error or result.data is None:
            return result.error or f"Error: {PROVIDER} answered nothing."
        text = show(result.data)
        if len(text) > _MAX_QUERY_CHARS:
            cut = f"cut at {_MAX_QUERY_CHARS:,} of {len(text):,} characters: ask for a smaller page"
            return f"{text[:_MAX_QUERY_CHARS]}\n({cut})"
        return text

    async def get_nodezero_account() -> str:
        """The account the API key belongs to: its role and the features it reaches."""
        result = await client.call(ACCOUNT_DOCUMENT, None, "read the account")
        if result.error or result.data is None:
            return result.error or f"Error: {PROVIDER} answered nothing."
        return show(result.data.get("session_user_account") or {})

    for fn in (download_nodezero_report, query_nodezero_graphql, get_nodezero_account):
        executor.register(fn.__name__, fn)
    definitions += [
        _definition(
            "download_nodezero_report",
            "Download a report of a finished pentest into the conversation. Include the returned [[FILE:...]] marker.",
            {
                "op_id": {"type": "string", "description": "The pentest's op_id."},
                "report_type": {
                    "type": "string",
                    "description": f"One of {', '.join(REPORT_TYPES)} (default {REPORT_TYPES[0]}).",
                },
            },
            ["op_id"],
            workspace_ingest=True,
        ),
        _definition(
            "query_nodezero_graphql",
            "Run a read-only GraphQL query against the NodeZero API, for what the other tools do not cover. Queries "
            "only: a mutation is refused, and so are the fields that hold captured secrets.",
            {
                "query": {"type": "string", "description": "A GraphQL query document."},
                "variables": {"type": "string", "description": "Its variables, as a JSON object."},
            },
            ["query"],
        ),
        _definition(
            "get_nodezero_account",
            "Read the NodeZero account of the API key: role, tripwire and Rapid Response access.",
            {},
            [],
        ),
    ]
    return definitions
