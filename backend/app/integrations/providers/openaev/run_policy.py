# SPDX-License-Identifier: Apache-2.0

"""What each OpenAEV tool may do around an autonomous attack-path run (``app.integrations.run_policy``)."""

from __future__ import annotations

from app.integrations.run_policy import LibraryTool, RunPolicy

# The unified ``manage_openaev_*`` tools are all mutation-capable (create/update/delete via
# an ``action`` arg), so they are matched by prefix instead of being listed. A definition that
# declares ``read_only`` is never a write, whatever its name: the gate reads that first.
_WRITE_PREFIX = "manage_openaev_"

# The run-scoped authoring and writing tools, which do NOT share that prefix.
_RUN_WRITE_TOOLS = frozenset(
    {
        "author_openaev_attack_path_step",
        "update_openaev_attack_path_step",
        # Deleting a step is a run-scoped MUTATION: an advisory specialist must
        # have it stripped like author/update, or a consulted agent could delete
        # the orchestrator's attack-path steps and break the single-author boundary.
        "delete_openaev_attack_path_step",
        "evaluate_openaev_attack_path",
        "promote_openaev_finding_to_asset",
        "ensure_openaev_target_team",
        "set_openaev_run_scope",
        "record_openaev_event",
        "update_openaev_run_status",
        # Marks pending operator directives consumed (POST .../directives/consume).
        # A consulted specialist must never call it: it would acknowledge (and so
        # hide) operator steering before the orchestrator - the single author -
        # ever sees it.
        "consume_openaev_directives",
    }
)

# Every tool that acts on ONE autonomous run (``/api/autonomous-runs/{id}/...``): the
# run-scoped writes above plus the two run-scoped reads. Outside an autonomous cycle no
# run id exists, so a call can only answer 404 (#4823).
_RUN_SCOPED_TOOLS = _RUN_WRITE_TOOLS | frozenset({"read_openaev_attack_path_state", "get_openaev_run_scope"})

# Arsenal sub-actions an advisory specialist (the Payload Creator) must never
# run. delete / bulk_delete are destructive on the reusable library (a prompt
# injection could otherwise wipe it). fork / duplicate are refused because
# forking a payload-based dead-end is the Attack Path Orchestrator's OWN atomic
# 'fork' operation (D1): the copy's rename + AI tag + REGEX parsers + read-back
# verify happen in one call the orchestrator owns, and de-dup is code-level. The
# specialist creates ORIGINALS only; routing forks through it is exactly the
# "dumb PC double-dup" this removes. create / update (of an original) stay
# allowed. The allowlisted tool still supports every action for the orchestrator
# and for chat - this set only narrows the advisory surface.
# revoke / lift_revocation change what runs in the whole tenant.
_AUTHOR_WITHHELD_ACTIONS = frozenset({"delete", "bulk_delete", "fork", "duplicate", "revoke", "lift_revocation"})

# The orchestrator is deliberately FREE with the arsenal. Samuel's standing
# instruction (do not re-litigate it in a future sweep): NEVER forbid authoring
# sub-actions to the orchestrator. It is smarter than a static allow-list at
# deciding when to reuse, fork, duplicate+update, or create outright - and an
# over-tight gate is exactly what produced weeks of thrash (an earlier sweep
# forbade ``duplicate``/``create`` "to stop orphans", which just made the model
# fail differently). We are OUTCOME-driven, not tool-restrictive: a run is judged
# by whether the arsenal it leaves behind is CLEAN - as few new payloads as
# possible, each producing REAL findings, each USED in an authored step, and
# nothing chain-useless orphaned - NOT by which sub-action it took to get there.
#
# Those outcomes are guaranteed by mechanisms that never remove a tool from the
# model's hand:
#   * findings param + strict normalizer + read-back verify -> payloads produce
#     real findings (see _common._expand_findings / _normalize_output_parsers);
#   * step-before-more phase gate (builtin_tools/filtering.py) -> every payload gets
#     wired into a step;
#   * Semaphore(3) write cap (threat_arsenal._arsenal_write_guard) -> Samuel's
#     "max 3 at once", which also kills the parallel-burst orphan race;
#   * session-scoped delete (orchestrator_may_delete_action) -> it cleans up its
#     OWN unused/bad copies instead of us pre-forbidding creation.
#
# So the ONLY sub-action refused here is ``bulk_delete``: its scope is a FILTER,
# not an id list, so it cannot be bounded to "only what THIS run created", and the
# one hard line Samuel drew is that the orchestrator must NEVER delete a payload
# from another session or authored by someone else. Plain per-id ``delete`` is
# ALLOWED, bounded to this run's own creations by orchestrator_may_delete_action.
# create / duplicate / update / fork / reads are all allowed. Do NOT add create,
# duplicate, or delete back to this set in a future sweep - that regression is
# the exact thing this comment exists to prevent.
_ORCHESTRATOR_WITHHELD_ACTIONS = frozenset({"bulk_delete"})

# A consulted Payload Creator ADVISES; it never mutates the reusable library
# (WS10 / D3). Replaces the shared create-oriented description so the model does
# not try to create on a consult - enum narrowing alone is not enough, tool-
# calling models still follow the prose.
_CONSULT_DESCRIPTION = (
    "Read-only on a consult: search and inspect the OpenAEV Threat Arsenal "
    "(list, list_non_tabletop, get, usages, counts, schemas, argument_types, "
    "security_platforms) to inform your ADVICE. You are being CONSULTED for a "
    "decision, not asked to build - creating, updating, forking or duplicating "
    "an arsenal action is NOT available here. Return the reuse / fork / create "
    "decision and a compact spec; the orchestrator forks dead-ends itself and "
    "DELEGATES you (a background task) when an original actually needs creating."
)

# The orchestrator copy keeps every authoring path in the schema (only
# bulk_delete is dropped; see _ORCHESTRATOR_WITHHELD_ACTIONS) but the
# description STEERS a strict precedence: reuse first, fork a payload-based
# dead-end (the default), create an original only to fill a genuine gap. The gate
# stays permissive; the steering is what stops "always creates, never forks".
_ORCHESTRATOR_DESCRIPTION = (
    "Read AND author the OpenAEV Threat Arsenal. Follow this precedence STRICTLY, "
    "in order - it is what keeps the arsenal clean: (1) REUSE a contract that "
    "already emits the finding type you need and wire its id into a step - always "
    "try installed first. (2) FORK a relevant payload-based contract that produces "
    "NONE - this is the default, not an option. The platform ships payloads that "
    "do the technique but emit nothing (a PowerShell password-history dump, a "
    "Wi-Fi extraction with no parser); action='fork' duplicates the source, strips "
    "'(duplicate)', stamps 'ai generated', applies your findings, reads back to "
    "verify, and REUSES its own copy on retry so it never orphans. Never skip an "
    "interesting payload-based action to avoid a fork, and never write a fresh "
    "original in its place. (3) CREATE an original ONLY to fill a genuine gap "
    "nothing installed or forkable serves - the LAST resort, never the opening "
    "move; for a genuinely complex original delegate the Payload Creator "
    "(spawn_background_task, agent openaev-payload-creator). Authoring an original "
    "when a fork would have served is the exact failure this precedence stops. "
    "Across all of it the outcome that matters: as FEW new payloads as possible, "
    "every one PRODUCES real findings, every one is USED in an authored step, "
    "nothing chain-useless left behind. Add outputs via the dedicated 'findings' "
    'param - a flat list like findings=[{"type": "credentials", "regex": '
    '"([^:]+):(.+)", "fields": {"username": 1, "password": 2}}] - and the tool '
    "builds OpenAEV's nested output-parser DTO for you; do NOT hand-build "
    "action_output_parsers in config. Rename via action='update' (name field). To "
    "purge an unused or bad copy YOU created this run, action='delete' its "
    "action_id - but you can NEVER delete a payload from another session or "
    "authored elsewhere, and bulk_delete is unavailable. NEVER fork/duplicate a "
    "native injector (no payload) - reuse its id. Interleave: author a step that "
    "USES each item soon after you author it - do not batch many payloads before "
    "authoring any steps."
)


def _is_write(name: str) -> bool:
    return name.startswith(_WRITE_PREFIX) or name in _RUN_WRITE_TOOLS


# The threat arsenal is the ONE write an advisory specialist may keep. It is a GLOBAL,
# reusable library (``POST /api/threat_arsenals``): creating an action there has NO run /
# simulation / scope / discovery-mode implications - it just mints a reusable injector
# contract. Letting the Payload Creator author it DIRECTLY is what makes "delegate -> a
# payload actually gets created" hold, instead of the lossy JSON-spec hand-off the
# orchestrator had to re-serialize into a create call (the source of the 400s and the
# "delegated but nothing landed in the arsenal" failure). Every RUN-SCOPED write (author /
# evaluate / promote / scope / record / status / consume) still gets stripped, so the
# orchestrator remains the single author of the attack PATH and no out-of-band run entity
# can be created.
RUN_POLICY = RunPolicy(
    is_write=_is_write,
    run_scoped=_RUN_SCOPED_TOOLS,
    library=LibraryTool(
        name="manage_openaev_threat_arsenal",
        write_actions=_AUTHOR_WITHHELD_ACTIONS | {"create", "update"},
        withheld_from_author=_AUTHOR_WITHHELD_ACTIONS,
        withheld_from_orchestrator=_ORCHESTRATOR_WITHHELD_ACTIONS,
        consult_description=_CONSULT_DESCRIPTION,
        orchestrator_description=_ORCHESTRATOR_DESCRIPTION,
    ),
)
