# SPDX-License-Identifier: Apache-2.0

"""The CTEM one-off repairs run once per repair version after an upgrade: in the worker (#4671).

Each repair (#4367, #4418, #4380, #4383, #4802, #4655, #4566, #4584, #4557, #4444, #4377, #4379, #4388,
#4435, #4897, #4994, #5055, #5144, #5458, #5572, #5672, #5690, #6008, #6033, #6136, #6237, #6238, #6263, #6302, #6301, #6306, #6328, #6334, #6450, #6699, #6828, #6859, #6869, #6880) keeps its own Redis marker and its own advisory lock, so it runs once per repair version on
one replica. They were started by every web process at boot, all at once: on ctem.one on 10 Dec
2026 the vulnerability backfill (#4444) ran 16 minutes inside a web pod and held its database pool
at 19 and 20 connections of 20, while that pod's loop stalled 2.5 to 2.9 s at a time (#4671).

Now:

* the worker runs them at its start, one after the other (:func:`run_in_worker`, from
  ``background_role.run_worker_loops``), so one repair holds at most its own two connections;
* a web process runs them only when no worker holds the background work once
  :data:`WEB_GRACE_SECONDS` have passed after its boot (:func:`run_in_web`): a deployment without a
  worker keeps them, a rollout leaves them to the new worker.

Never raises: each repair already logs and swallows its own failure; a repair that raises anyway
is logged and the next one runs.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.utils import format_exception_message

logger = logging.getLogger(__name__)

#: Seconds a web process waits after its boot before it asks whether a worker holds the work.
#: A worker starting in the same rollout writes its heartbeat within this time.
WEB_GRACE_SECONDS = 90.0


def _repairs() -> list[tuple[str, Callable[[], Awaitable[Any]]]]:
    """The repairs, in the order they run: (task name, coroutine function)."""
    from app.services.ctem.cases.case_issue_fold import run_upgrade_repair as case_issue_fold
    from app.services.ctem.cases.cases_store import (
        run_merged_work_cleanup,
        run_priority_fill_repair,
        run_split_fold_repair,
    )
    from app.services.ctem.cases.detection_gap_merge import run_upgrade_merge
    from app.services.ctem.cases.side_finding_record import run_upgrade_repair as side_finding_backfill
    from app.services.ctem.decisions.decision_executor import run_upgrade_repair as executor_refile
    from app.services.ctem.decisions.gate_answer import run_upgrade_repair as gate_answer
    from app.services.ctem.repairs import family_key_repair as ctem_family_key_repair
    from app.services.ctem.repairs import finding_subject_repair as ctem_finding_subject_repair
    from app.services.ctem.repairs.aikido_bare_name_repair import run_upgrade_repair as aikido_bare_name
    from app.services.ctem.repairs.case_device_id_repair import run_upgrade_repair as case_device_id
    from app.services.ctem.repairs.case_due_repair import run_upgrade_repair as case_due
    from app.services.ctem.repairs.case_gate_route_repair import run_upgrade_repair as case_gate_route
    from app.services.ctem.repairs.cross_case_cancel_repair import run_upgrade_repair as cross_case_cancel
    from app.services.ctem.repairs.device_case_fold_repair import run_upgrade_repair as device_case_fold
    from app.services.ctem.repairs.drift_validation_reopen import run_upgrade_repair as drift_validation_reopen
    from app.services.ctem.repairs.has_cve_key_repair import run_upgrade_repair as has_cve_key
    from app.services.ctem.repairs.has_lens_repair import run_upgrade_repair as has_lens
    from app.services.ctem.repairs.lookup_wait_repair import run_upgrade_repair as lookup_wait
    from app.services.ctem.repairs.mapped_cve_repair import run_upgrade_repair as mapped_cve
    from app.services.ctem.repairs.merge_urgency_repair import run_upgrade_repair as merge_urgency
    from app.services.ctem.repairs.openaev_copy_repair import run_upgrade_repair as openaev_copy
    from app.services.ctem.repairs.openaev_finding_class_repair import run_upgrade_repair as finding_class
    from app.services.ctem.repairs.openaev_link_repair import run_upgrade_repair as openaev_link
    from app.services.ctem.repairs.past_due_repair import run_upgrade_repair as past_due
    from app.services.ctem.repairs.scope_gate_backfill import run_upgrade_repair as vulnerability_backfill
    from app.services.ctem.repairs.scoped_join_repair import run_upgrade_repair as scoped_join
    from app.services.ctem.repairs.signal_routes_upgrade import run_upgrade_repair as signal_routes
    from app.services.ctem.repairs.signal_source_repair import run_upgrade_repair as signal_source
    from app.services.ctem.repairs.threat_reach_backfill import run_upgrade_repair as threat_reach_backfill
    from app.services.ctem.repairs.unaffected_close_repair import run_upgrade_repair as unaffected_close
    from app.services.ctem.repairs.upgrade_member_repair import run_upgrade_repair as upgrade_member
    from app.services.ctem.reporting.object_reference_views import run_upgrade_repair as object_reference_views
    from app.services.ctem.signals.signal_filter_keys import run_upgrade_repair as signal_filter_keys
    from app.services.ctem.validation.copy_simulation import run_upgrade_sweep
    from app.services.exposure_finding_issue_repair import run_upgrade_repair as finding_issue_rebuild
    from app.services.inventory.opencrq_detail_repair import run_upgrade_repair as opencrq_detail
    from app.services.pir_desk_case_fold import run_upgrade_repair as pir_desk_case_fold
    from app.services.work_item_case_decision_fold import run_upgrade_repair as case_decision

    return [
        ("ctem-family-key-repair", ctem_family_key_repair.run_upgrade_repair),
        # #6859: the findings another flaw of the same package overwrote, rebuilt from the signals still kept.
        ("ctem-finding-issue-rebuild", finding_issue_rebuild),
        # #6301: the (CVE, family) has-signals folded into one signal per CVE, held ones kept, after the family fix.
        ("ctem-has-cve-key-repair", has_cve_key),
        # #6334: the OpenCTI has-signals whose software resolved to nothing, world lens; the resolved ones inside.
        ("ctem-has-lens-repair", has_lens),
        # #6301: one case issue per CVE x asset: the duplicate members and their join history rows folded.
        ("ctem-case-issue-fold", case_issue_fold),
        # #6328: the upgrade-case members whose asset does not run the product, moved out and decided again.
        ("ctem-upgrade-member-repair", upgrade_member),
        ("ctem-finding-subject-repair", ctem_finding_subject_repair.run_upgrade_repair),
        # #6699: the cached case views that list an OpenAEV reference as an asset, retired.
        ("ctem-object-reference-views", object_reference_views),
        ("ctem-detection-gap-merge", run_upgrade_merge),
        ("ctem-past-due-repair", past_due),
        # #4802: the items another case's close cancelled, reopened while their own case is open.
        ("ctem-cross-case-cancel-repair", cross_case_cancel),
        # #6033: the open case gates an agent sent to one person move to the case's team route.
        ("ctem-case-gate-route-repair", case_gate_route),
        ("ctem-gate-answer-repair", gate_answer),
        # #5144: the drift cases the declared-host sweep closed over an approved validation, reopened.
        ("ctem-drift-validation-reopen", drift_validation_reopen),
        ("ctem-openaev-link-repair", openaev_link),
        ("ctem-openaev-copy-repair", openaev_copy),
        ("ctem-openaev-finding-class-repair", finding_class),
        ("ctem-copy-simulation-gap-sweep", run_upgrade_sweep),
        ("ctem-merged-work-cleanup", run_merged_work_cleanup),
        # #5672: an open case a manual split emptied folds into the case its issues went to.
        ("ctem-split-fold-repair", run_split_fold_repair),
        # #5690: the open cases a split or a merge left with no severity take their members' or sources'.
        ("ctem-priority-fill-repair", run_priority_fill_repair),
        # #6450: the priority and SLA a merge took from a case proven not affected, put back.
        ("ctem-merge-urgency-repair", merge_urgency),
        # #6869: the due date nobody chose is the SLA again, after the repairs above gave the cases their SLA.
        ("ctem-case-due-repair", case_due),
        # #5572: the per-device patch cases of one CVE or fix folded, one card per survivor, accepted risk kept.
        ("ctem-device-case-fold-repair", device_case_fold),
        # #4968: the waiting PIR desk cards land in their CTEM case before the #4388 fold reads the cases.
        ("ctem-pir-desk-case-fold", pir_desk_case_fold),
        ("ctem-case-decision-fold", case_decision),
        ("ctem-executor-refile-repair", executor_refile),
        # #4686: the sources and routes in effect today, written once (the rows are the marker).
        ("ctem-signal-routes-upgrade", signal_routes),
        # #5458: the OpenCRQ asset syncs run again with every detail, so the hosts split by name alone merge.
        ("inventory-opencrq-detail-repair", opencrq_detail),
        # #6136: the Aikido signals parked on a bare repository name, decided again with its owner/name.
        ("ctem-aikido-bare-name-repair", aikido_bare_name),
        # #6238: the free-text sources agents wrote, moved to the integration key they read (else xtm_one).
        ("ctem-signal-source-repair", signal_source),
        # #6237: the signals given up on ("retries stopped") or parked Unmatched without their OpenCTI read, back to New.
        ("ctem-lookup-wait-repair", lookup_wait),
        # #6263: the CVE the relevance analyst mapped an open case's advisory id to, recorded on the case.
        ("ctem-mapped-cve-repair", mapped_cve),
        # #6302: the patch cases the unaffected-close pass resolved while a member is exposed, reopened.
        ("ctem-unaffected-close-repair", unaffected_close),
        # #6306: device directory ids off the stored "not in inventory" hosts; cases closed over an open question noted.
        ("ctem-case-device-id-repair", case_device_id),
        # #6828: the findings a scoped join put on a case of another fix, moved to the case of their own; it may wait
        # for the opening budget, so it runs late.
        ("ctem-scoped-join-repair", scoped_join),
        # #6880: the reason code and CVE keys of the signals written before the trigger that keeps them.
        ("ctem-signal-filter-keys", signal_filter_keys),
        # #4994: the side findings marked in the notes of recently closed cases, recorded as signals.
        ("ctem-side-finding-backfill", side_finding_backfill),
        # #6008: the open threat cases opened on a reach with no verified version close as not relevant.
        ("ctem-threat-reach-backfill", threat_reach_backfill),
        # The longest (16 minutes on a large tenant) last, so it never delays the others.
        ("ctem-vulnerability-backfill", vulnerability_backfill),
    ]


async def run_all(role: str) -> int:
    """Run every repair once, one after the other, with a per-repair timing line; how many ran."""
    ran = 0
    for name, repair in _repairs():
        started = time.monotonic()
        try:
            await repair()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("CTEM upgrade repair %s failed in the %s: %s", name, role, format_exception_message(exc))
        else:
            ran += 1
        logger.info("CTEM upgrade repair %s ended in the %s in %.1fs", name, role, time.monotonic() - started)
    return ran


async def run_in_worker() -> int:
    """The worker's start: every repair, one after the other."""
    return await run_all("worker")


async def run_in_web(grace_seconds: float | None = None) -> int:
    """A web process's boot: the repairs only when no worker holds the background work after the grace."""
    from app.services.background_role import web_runs_background_work

    await asyncio.sleep(WEB_GRACE_SECONDS if grace_seconds is None else grace_seconds)
    if not await web_runs_background_work():
        logger.info("CTEM upgrade repairs left to the worker that holds the background work")
        return 0
    return await run_all("web process")
