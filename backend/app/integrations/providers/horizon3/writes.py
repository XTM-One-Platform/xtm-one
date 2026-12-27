# SPDX-License-Identifier: Apache-2.0

"""The NodeZero write tools: pentests, 1-Click Verify, templates, schedules, asset groups, annotations.

Two kinds of write are kept apart:

- a call that starts, resumes or arranges an attack on live systems carries ``starts_test``: it runs only
  when a person approved that very call, or the validation gate of the fleet it acts for is lifted
  (``services/launch_consent``). Each such tool checks it itself before anything is sent;
- pausing, cancelling and disabling are never held: stopping a test must stay easy.

A pentest NodeZero launches from a host of the customer needs a command run on that host. Its link is not
returned (``_common.SECRET_FIELDS``): the answer sends the person to the portal.
"""

from __future__ import annotations

from typing import Any

from app.tools.base import CallableToolExecutor, StartsTest, ToolDefinition
from app.tools.effects import Effects, ToolEffects

from ._common import PROVIDER, SOURCE, GqlResult, NodeZeroClient, csv, show

OP_TYPES = (
    "NodeZero",
    "ExternalAssetDiscovery",
    "ExternalAttack",
    "NetworkEnumeration",
    "ADPasswordAudit",
    "Phishing",
    "AWSPentest",
    "K8sPentest",
    "AzurePentest",
    "AzureInternalPentest",
    "AzureExternalPentest",
    "AzureEntraOnlyPentest",
    "InsiderThreatAttack",
    "TripwiresInternal",
    "WebApp",
    "InternalWebApp",
    "WebAppDiscovery",
    "InternalWebAppDiscovery",
)
#: The types that scan a network range: with no scope NodeZero picks one itself, and widens it.
NETWORK_TYPES = frozenset(
    {"NodeZero", "NetworkEnumeration", "K8sPentest", "InsiderThreatAttack", "Phishing", "AzureInternalPentest"}
)
SCHEDULE_ACTIONS = ("run-pentest", "pause-pentest", "resume-pentest", "cancel-pentest")
ANNOTATION_STATUSES = (
    "TO_DO",
    "FIXED",
    "POTENTIAL_FALSE_POSITIVE",
    "RISK_ACCEPTED",
    "COMPENSATING_CONTROL",
    "VERIFY_COMPENSATING_CONTROL",
    "MUTE",
    "CLOSED",
)

_OP = "op { op_id op_name op_type portal_op_state op_param_max_scope op_param_min_scope runner_name portal_url }"
_ACTION = "scheduled_action { uuid schedule_name action cron_expression op_template_uuid next_triggered_at }"
_TEMPLATE = "op_template { uuid op_template_name op_type }"

DOCUMENTS: dict[str, str] = {
    "create_op": (
        "mutation CreateOp($op_template_uuid: String, $op_name: String, $schedule_op_form: ScheduleOpFormInput, "
        "$runner_uuid: String) { create_op(op_template_uuid: $op_template_uuid, op_name: $op_name, "
        f"schedule_op_form: $schedule_op_form, runner_uuid: $runner_uuid) {{ {_OP} }} }}"
    ),
    "rerun_op": (
        "mutation RerunOp($op_id: String!, $op_name: String, $runner_uuid: String) { "
        f"rerun_op(op_id: $op_id, op_name: $op_name, runner_uuid: $runner_uuid) {{ {_OP} }} }}"
    ),
    "pause_op": "mutation PauseOp($op_id: String!) { pause_op(op_id: $op_id) { op_id op_name portal_op_state } }",
    "resume_op": "mutation ResumeOp($op_id: String!) { resume_op(op_id: $op_id) { op_id op_name portal_op_state } }",
    "cancel_op": "mutation CancelOp($op_id: String!) { cancel_op(op_id: $op_id) { op_id op_name portal_op_state } }",
    "schedule_weakness_1cv_ops": (
        "mutation VerifyWeaknesses($input: ScheduleWeakness1CVOpsInput!) { schedule_weakness_1cv_ops(input: $input) { "
        "ops_count ops { op { op_id op_name portal_op_state op_param_max_scope runner_name portal_url "
        "one_click_verify_data { op_id vuln_ids weakness_uuids } } } failures { reason for_weakness_uuids } } }"
    ),
    "create_op_template": (
        "mutation CreateTemplate($op_template_name: String!, $schedule_op_form: ScheduleOpFormInput!) { "
        "create_op_template(op_template_name: $op_template_name, schedule_op_form: $schedule_op_form) "
        f"{{ {_TEMPLATE} }} }}"
    ),
    "update_op_template": (
        "mutation UpdateTemplate($input: UpdateOpTemplateInput!) { "
        f"update_op_template(input: $input) {{ {_TEMPLATE} }} }}"
    ),
    "delete_op_template_by_uuid": (
        f"mutation DeleteTemplate($uuid: String!) {{ delete_op_template_by_uuid(uuid: $uuid) {{ {_TEMPLATE} }} }}"
    ),
    "create_scheduled_action": (
        "mutation CreateScheduledAction($input: CreateScheduledActionInput!) { "
        f"create_scheduled_action(input: $input) {{ {_ACTION} }} }}"
    ),
    "trigger_scheduled_action": (
        "mutation TriggerScheduledAction($input: TriggerScheduledActionInput!) { "
        f"trigger_scheduled_action(input: $input) {{ {_ACTION} }} }}"
    ),
    "enable_schedule": (
        "mutation EnableSchedule($schedule_name: String!) { "
        "enable_schedule(schedule_name: $schedule_name) { schedule { uuid name state } } }"
    ),
    "disable_schedule": (
        "mutation DisableSchedule($schedule_name: String!) { "
        "disable_schedule(schedule_name: $schedule_name) { schedule { uuid name state } } }"
    ),
    "create_asset_group": (
        "mutation CreateAssetGroup($schedule_op_form: ScheduleOpFormInput!) { "
        "create_asset_group(schedule_op_form: $schedule_op_form) { asset_group { uuid name op_series_uuid } } }"
    ),
    **{
        f"{verb}_{kind}": (
            f"mutation {verb.title()}{kind.title()}($uuids: [String!]!) {{ {verb}_{kind}({argument}: $uuids) {{ "
            "pentestable_entities { uuid is_authorized } blocked_pentestable_entities { "
            "pentestable_entity { uuid } pentestable_rules { is_allowed authz_warning } } } }"
        )
        for verb in ("authorize", "deauthorize")
        for kind, argument in (("domains", "external_domain_xop_uuids"), ("ips", "host_tab_xop_uuids"))
    },
    "apply_annotations_to_weakness_series": (
        "mutation Annotate($inputs: [AnnotationInput!]!) { "
        "apply_annotations_to_weakness_series(inputs: $inputs) { annotations_count } }"
    ),
    "test_tripwire": (
        "mutation TestTripwire($uuid: String!) { test_tripwire(uuid: $uuid) "
        "{ uuid type deployment_asset_name state last_tested_at } }"
    ),
}

#: The mutations of ours that start, resume or arrange a test.
LAUNCHING_MUTATIONS: frozenset[str] = frozenset(
    {
        "create_op",
        "rerun_op",
        "resume_op",
        "schedule_weakness_1cv_ops",
        "update_op_template",
        "create_scheduled_action",
        "trigger_scheduled_action",
        "enable_schedule",
    }
)

UNKNOWN_STATE = (
    " Its outcome is unknown: NodeZero may have applied it. Read the pentests (list_nodezero_pentests) before "
    "doing anything else, and never send it again blindly."
)


async def send(client: NodeZeroClient, mutation: str, variables: dict[str, Any], action: str) -> GqlResult:
    """Send one of our mutations; it is never retried once it may have been applied."""
    return await client.call(DOCUMENTS[mutation], variables, action, write=True)


def test_form(
    *,
    op_name: str = "",
    op_type: str = "",
    scope: str = "",
    expand_scope: bool = False,
    exclude: str = "",
    asset_group_uuid: str = "",
    web_application_uuid: str = "",
    osint_domains: str = "",
    maximum_run_time: int = 0,
    start_paused: bool = False,
) -> tuple[dict[str, Any], str | None]:
    """The ``ScheduleOpFormInput`` of a pentest or a template, or the error of a value the API does not know."""
    form: dict[str, Any] = {}
    if op_type:
        by_fold = {t.casefold(): t for t in OP_TYPES}
        if op_type.strip().casefold() not in by_fold:
            return {}, f"Error: op_type must be one of {', '.join(OP_TYPES)} (got {op_type})."
        form["op_type"] = by_fold[op_type.strip().casefold()]
    if targets := ",".join(csv(scope)):
        form["op_param_min_scope" if expand_scope else "op_param_max_scope"] = targets
    for key, value in (
        ("op_name", op_name.strip()),
        ("op_param_blacklist", ",".join(csv(exclude))),
        ("asset_group_uuid", asset_group_uuid.strip()),
        ("web_application_uuid", web_application_uuid.strip()),
        ("osint_domains", csv(osint_domains)),
        ("maximum_run_time", int(maximum_run_time or 0)),
        ("start_paused", bool(start_paused)),
    ):
        if value:
            form[key] = value
    return form, None


def unscoped_refusal(form: dict[str, Any]) -> str | None:
    """Why a network test is not sent without a scope: NodeZero would choose one and keep widening it."""
    if form.get("op_type", "NodeZero") not in NETWORK_TYPES:
        return None
    if form.get("op_param_max_scope") or form.get("op_param_min_scope"):
        return None
    return (
        "Error: nothing was started: give the scope (IP addresses or CIDR ranges) or a template. Without one "
        "NodeZero chooses its own scope from the host it runs on and expands it to nearby subnets."
    )


def register(client: NodeZeroClient, executor: CallableToolExecutor) -> list[ToolDefinition]:
    """Register the write callables and answer their definitions."""

    async def _run(mutation: str, variables: dict[str, Any], action: str, *, tool: str = "") -> str:
        if mutation in LAUNCHING_MUTATIONS:
            from app.services.launch_consent import launch_refusal

            if refusal := launch_refusal(tool):
                return refusal
        result = await send(client, mutation, variables, action)
        if result.error or result.data is None:
            message = result.error or f"Error: {PROVIDER} answered nothing."
            return message + (UNKNOWN_STATE if result.unknown else "")
        return show(result.data.get(mutation) or {})

    async def create_nodezero_pentest(
        op_name: str,
        op_template_uuid: str = "",
        op_type: str = "",
        scope: str = "",
        expand_scope: bool = False,
        exclude: str = "",
        asset_group_uuid: str = "",
        web_application_uuid: str = "",
        osint_domains: str = "",
        runner_uuid: str = "",
        maximum_run_time: int = 0,
        start_paused: bool = False,
    ) -> str:
        """Start a pentest from a template or an explicit scope."""
        form, err = test_form(
            op_type=op_type,
            scope=scope,
            expand_scope=expand_scope,
            exclude=exclude,
            asset_group_uuid=asset_group_uuid,
            web_application_uuid=web_application_uuid,
            osint_domains=osint_domains,
            maximum_run_time=maximum_run_time,
            start_paused=start_paused,
        )
        if err or (not op_template_uuid.strip() and (err := unscoped_refusal(form))):
            return err
        variables = {
            "op_name": op_name.strip(),
            "op_template_uuid": op_template_uuid.strip() or None,
            "schedule_op_form": form or None,
            "runner_uuid": runner_uuid.strip() or None,
        }
        answer = await _run("create_op", variables, "create the pentest", tool="create_nodezero_pentest")
        if "installation_needed" in answer:
            answer += "\nNo runner launches it: a person must run its launch command, shown in the NodeZero Portal."
        return answer

    async def rerun_nodezero_pentest(op_id: str, op_name: str = "", runner_uuid: str = "") -> str:
        """Run a past pentest again with the same configuration."""
        variables = {
            "op_id": op_id.strip(),
            "op_name": op_name.strip() or None,
            "runner_uuid": runner_uuid.strip() or None,
        }
        return await _run("rerun_op", variables, "re-run the pentest", tool="rerun_nodezero_pentest")

    async def resume_nodezero_pentest(op_id: str) -> str:
        """Resume a paused pentest."""
        return await _run("resume_op", {"op_id": op_id.strip()}, "resume the pentest", tool="resume_nodezero_pentest")

    async def pause_nodezero_pentest(op_id: str) -> str:
        """Pause a running pentest."""
        return await _run("pause_op", {"op_id": op_id.strip()}, "pause the pentest")

    async def cancel_nodezero_pentest(op_id: str) -> str:
        """End a pentest early."""
        return await _run("cancel_op", {"op_id": op_id.strip()}, "cancel the pentest")

    async def verify_nodezero_weaknesses(weakness_uuids: str, runner_uuid: str = "") -> str:
        """Start the 1-Click Verify of weaknesses."""
        wanted = csv(weakness_uuids)
        if not wanted:
            return "Error: weakness_uuids is required (last_weakness_uuid of the weakness series)."
        form: dict[str, Any] = {"weakness_uuids": wanted, "skip_if_active_or_queued": True}
        if runner_uuid.strip():
            form["runner_uuid"] = runner_uuid.strip()
        return await _run(
            "schedule_weakness_1cv_ops",
            {"input": form},
            "start the 1-Click Verify",
            tool="verify_nodezero_weaknesses",
        )

    async def save_nodezero_template(
        name: str = "",
        template_uuid: str = "",
        op_type: str = "",
        scope: str = "",
        expand_scope: bool = False,
        exclude: str = "",
        asset_group_uuid: str = "",
        web_application_uuid: str = "",
        maximum_run_time: int = 0,
    ) -> str:
        """Create a template; it runs nothing until a pentest or a schedule uses it."""
        form, err = test_form(
            op_name=name,
            op_type=op_type,
            scope=scope,
            expand_scope=expand_scope,
            exclude=exclude,
            asset_group_uuid=asset_group_uuid,
            web_application_uuid=web_application_uuid,
            maximum_run_time=maximum_run_time,
        )
        if err:
            return err
        if template_uuid.strip():
            changes = {"uuid": template_uuid.strip(), "op_template_name": name.strip() or None}
            if form:
                changes["schedule_op_form"] = form  # type: ignore[assignment]
            return await _run(
                "update_op_template", {"input": changes}, "update the template", tool="save_nodezero_template"
            )
        if not name.strip():
            return "Error: name is required to create a template."
        if err := unscoped_refusal(form):
            return err.replace("nothing was started", "nothing was created")
        return await _run(
            "create_op_template", {"op_template_name": name.strip(), "schedule_op_form": form}, "create the template"
        )

    async def delete_nodezero_template(template_uuid: str) -> str:
        """Delete a template."""
        return await _run("delete_op_template_by_uuid", {"uuid": template_uuid.strip()}, "delete the template")

    async def schedule_nodezero_pentest(
        schedule_name: str, cron_expression: str, op_template_uuid: str = "", action: str = "run-pentest"
    ) -> str:
        """Add an action to a schedule, creating the schedule when it does not exist."""
        if action not in SCHEDULE_ACTIONS:
            return f"Error: action must be one of {', '.join(SCHEDULE_ACTIONS)} (got {action})."
        fields = cron_expression.split()
        if len(fields) != 5 or fields[0] not in ("0", "*"):
            return "Error: cron_expression takes 5 fields in UTC, its minute 0 or *: NodeZero schedules by the hour."
        if action == "run-pentest" and not op_template_uuid.strip():
            return "Error: op_template_uuid is required to schedule a pentest."
        form = {
            "schedule_name": schedule_name.strip(),
            "action": action,
            "cron_expression": " ".join(fields),
            "op_template_uuid": op_template_uuid.strip() or None,
        }
        return await _run(
            "create_scheduled_action", {"input": form}, "create the schedule", tool="schedule_nodezero_pentest"
        )

    async def set_nodezero_schedule_enabled(schedule_name: str, enabled: bool) -> str:
        """Enable or disable a schedule."""
        mutation = "enable_schedule" if enabled else "disable_schedule"
        return await _run(
            mutation,
            {"schedule_name": schedule_name.strip()},
            f"{'enable' if enabled else 'disable'} the schedule",
            tool="set_nodezero_schedule_enabled",
        )

    async def trigger_nodezero_schedule(schedule_name: str) -> str:
        """Run a schedule's pentest now."""
        return await _run(
            "trigger_scheduled_action",
            {"input": {"schedule_name": schedule_name.strip(), "action": "run-pentest"}},
            "trigger the schedule",
            tool="trigger_nodezero_schedule",
        )

    async def create_nodezero_asset_group(name: str, domains: str, scope: str = "") -> str:
        """Create an asset group; its assets are not tested until they are authorized."""
        if not csv(domains) and not csv(scope):
            return "Error: give at least one domain or IP range."
        form: dict[str, Any] = {"op_name": name.strip(), "op_type": "ExternalAssetDiscovery"}
        if csv(domains):
            form["osint_domains"] = csv(domains)
        if csv(scope):
            form["op_param_max_scope"] = ",".join(csv(scope))
        return await _run("create_asset_group", {"schedule_op_form": form}, "create the asset group")

    async def set_nodezero_asset_authorization(asset_uuids: str, kind: str, authorized: bool) -> str:
        """Authorize or deauthorize domains or IP addresses of an asset group for external pentests."""
        if kind not in ("domains", "ips"):
            return f"Error: kind must be domains or ips (got {kind})."
        wanted = csv(asset_uuids)
        if not wanted:
            return "Error: asset_uuids is required."
        verb = "authorize" if authorized else "deauthorize"
        return await _run(f"{verb}_{kind}", {"uuids": wanted}, f"{verb} the {kind}")

    async def annotate_nodezero_weakness_series(weakness_series_uuids: str, status: str, note: str = "") -> str:
        """Set the customer's own status on weakness series."""
        kind = status.strip().upper()
        if kind not in ANNOTATION_STATUSES:
            return f"Error: status must be one of {', '.join(ANNOTATION_STATUSES)} (got {status})."
        if kind == "RISK_ACCEPTED" and not note.strip():
            return "Error: note is required to accept a risk."
        inputs = [
            {"target_entity_uuid": u, "status": kind, **({"text": note.strip()} if note.strip() else {})}
            for u in csv(weakness_series_uuids)
        ]
        if not inputs:
            return "Error: weakness_series_uuids is required."
        return await _run("apply_annotations_to_weakness_series", {"inputs": inputs}, "annotate the weaknesses")

    async def test_nodezero_tripwire(tripwire_uuid: str) -> str:
        """Trigger a test alert from a tripwire."""
        return await _run("test_tripwire", {"uuid": tripwire_uuid.strip()}, "test the tripwire")

    text = {"type": "string"}
    op_id = {"op_id": {**text, "description": "The pentest's op_id."}}
    form_properties = {
        "op_type": {**text, "description": f"One of {', '.join(OP_TYPES)}. NodeZero is the internal pentest."},
        "scope": {**text, "description": "Comma list of IP addresses and CIDR ranges to test, and nothing beyond."},
        "expand_scope": {
            "type": "boolean",
            "description": "Let NodeZero go beyond scope to the hosts it discovers (default false).",
        },
        "exclude": {**text, "description": "Comma list of IP addresses and CIDR ranges never to touch."},
        "asset_group_uuid": {**text, "description": "Asset group of an external pentest."},
        "web_application_uuid": {**text, "description": "Web application of a WebApp pentest."},
        "maximum_run_time": {"type": "integer", "description": "Minutes after which the pentest stops."},
    }
    runner = {"runner_uuid": {**text, "description": "Runner that launches it (list_nodezero_runners)."}}
    schedule = {"schedule_name": {**text, "description": "Name of the schedule."}}
    launch = StartsTest()

    def _write(
        fn: Any, effects: ToolEffects, description: str, properties: dict[str, Any], required: list[str], **flags: Any
    ) -> ToolDefinition:
        executor.register(fn.__name__, fn)
        return ToolDefinition(
            name=fn.__name__,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=SOURCE,
            writes=True,
            always_ask=flags.pop("always_ask", "starts_test" in flags),
            **flags,
        )

    return [
        _write(
            create_nodezero_pentest,
            Effects.ADDS,
            "Start a NodeZero pentest from a template or an explicit scope. It attacks live systems: a person "
            "approves each call.",
            {
                "op_name": {**text, "description": "Name of the pentest."},
                "op_template_uuid": {**text, "description": "Template to run (list_nodezero_templates)."},
                **form_properties,
                "osint_domains": {**text, "description": "Comma list of domains of an external pentest."},
                **runner,
                "start_paused": {"type": "boolean", "description": "Start paused, to open a firewall first."},
            },
            ["op_name"],
            starts_test=launch,
        ),
        _write(
            rerun_nodezero_pentest,
            Effects.ADDS,
            "Run a past pentest again with the same scope and settings. It attacks live systems: a person approves "
            "each call.",
            {**op_id, "op_name": {**text, "description": "Name of the new pentest."}, **runner},
            ["op_id"],
            starts_test=launch,
        ),
        _write(
            resume_nodezero_pentest,
            Effects.CHANGES,
            "Resume a paused pentest: the attack goes on. A person approves each call.",
            op_id,
            ["op_id"],
            starts_test=launch,
        ),
        _write(pause_nodezero_pentest, Effects.CHANGES, "Pause a running pentest.", op_id, ["op_id"]),
        _write(
            cancel_nodezero_pentest,
            Effects.CHANGES,
            "End a pentest early. What it found so far is kept.",
            op_id,
            ["op_id"],
        ),
        _write(
            verify_nodezero_weaknesses,
            Effects.ADDS,
            "Start a 1-Click Verify: a targeted re-test telling whether weaknesses are fixed, with the scope of the "
            "pentest that found them. It attacks live systems: a person approves each call. To re-test a CTEM case, "
            "use the case's own re-test.",
            {
                "weakness_uuids": {
                    **text,
                    "description": "Comma list of weakness uuids (last_weakness_uuid of a weakness series).",
                },
                **runner,
            },
            ["weakness_uuids"],
            starts_test=launch,
        ),
        _write(
            save_nodezero_template,
            Effects.CHANGES,
            "Create a pentest template, or change one with template_uuid. A template runs nothing by itself, but a "
            "schedule may use the one you change: a person approves a change.",
            {
                "name": {**text, "description": "Template name."},
                "template_uuid": {**text, "description": "Template to change; empty creates one."},
                **form_properties,
            },
            [],
            starts_test=StartsTest(when="template_uuid"),
        ),
        _write(
            delete_nodezero_template,
            Effects.DELETES,
            "Delete a pentest template.",
            {"template_uuid": {**text, "description": "Template to delete."}},
            ["template_uuid"],
        ),
        _write(
            schedule_nodezero_pentest,
            Effects.ADDS,
            "Schedule a recurring action on pentests, a run from a template by default. Runs attack live systems: a "
            "person approves each call.",
            {
                **schedule,
                "cron_expression": {
                    **text,
                    "description": "Five cron fields in UTC, minute 0 or *: e.g. 0 2 * * 1.",
                },
                "op_template_uuid": {**text, "description": "Template to run."},
                "action": {**text, "description": f"One of {', '.join(SCHEDULE_ACTIONS)}."},
            },
            ["schedule_name", "cron_expression"],
            starts_test=launch,
        ),
        _write(
            set_nodezero_schedule_enabled,
            Effects.CHANGES,
            "Enable or disable a pentest schedule. A person approves enabling one; disabling is never held.",
            {**schedule, "enabled": {"type": "boolean", "description": "true to enable, false to disable."}},
            ["schedule_name", "enabled"],
            starts_test=StartsTest(when="enabled"),
            always_ask=False,
        ),
        _write(
            trigger_nodezero_schedule,
            Effects.ADDS,
            "Run a schedule's pentest now. It attacks live systems: a person approves each call.",
            schedule,
            ["schedule_name"],
            starts_test=launch,
        ),
        _write(
            create_nodezero_asset_group,
            Effects.ADDS,
            "Create an asset group from domains and IP ranges. Its assets are not attacked until authorized.",
            {
                "name": {**text, "description": "Asset group name."},
                "domains": {**text, "description": "Comma list of domains."},
                "scope": {**text, "description": "Comma list of IP addresses and CIDR ranges."},
            },
            ["name", "domains"],
        ),
        _write(
            set_nodezero_asset_authorization,
            Effects.CHANGES,
            "Authorize domains or IP addresses of an asset group for external pentests, or withdraw it. Authorize "
            "only assets the organization owns.",
            {
                "asset_uuids": {**text, "description": "Comma list of uuids, from the asset group's lists."},
                "kind": {**text, "description": "domains or ips."},
                "authorized": {"type": "boolean", "description": "true to authorize, false to withdraw."},
            },
            ["asset_uuids", "kind", "authorized"],
            always_ask=True,
        ),
        _write(
            annotate_nodezero_weakness_series,
            Effects.CHANGES,
            "Set the status your team gives to weakness series in the Vulnerability Management Hub. It changes no "
            "CTEM case.",
            {
                "weakness_series_uuids": {**text, "description": "Comma list of weakness series uuids."},
                "status": {**text, "description": f"One of {', '.join(ANNOTATION_STATUSES)}."},
                "note": {**text, "description": "Note; required to accept a risk."},
            },
            ["weakness_series_uuids", "status"],
        ),
        _write(
            test_nodezero_tripwire,
            Effects.ADDS,
            "Trigger a test alert from a tripwire, to check who receives it.",
            {"tripwire_uuid": {**text, "description": "Tripwire uuid (list_nodezero_tripwires)."}},
            ["tripwire_uuid"],
            always_ask=True,
        ),
    ]
