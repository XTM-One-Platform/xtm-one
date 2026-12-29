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
from app.services.ctem.cases import case_issue_fold, cases_store, detection_gap_merge, side_finding_record
from app.services.ctem.decisions import decision_executor, gate_answer
from app.services.ctem.repairs import (
    aikido_bare_name_repair,
    case_device_id_repair,
    case_due_repair,
    case_gate_route_repair,
    cross_case_cancel_repair,
    device_case_fold_repair,
    drift_validation_reopen,
    has_cve_key_repair,
    has_lens_repair,
    lookup_wait_repair,
    mapped_cve_repair,
    merge_urgency_repair,
    openaev_copy_repair,
    openaev_finding_class_repair,
    openaev_link_repair,
    past_due_repair,
    scope_gate_backfill,
    scoped_join_repair,
    signal_routes_upgrade,
    signal_source_repair,
    threat_reach_backfill,
    unaffected_close_repair,
    upgrade_member_repair,
)
from app.services.ctem.repairs import family_key_repair as ctem_family_key_repair
from app.services.ctem.repairs import finding_subject_repair as ctem_finding_subject_repair
from app.services.ctem.reporting import object_reference_views
from app.services.ctem.signals import signal_filter_keys
from app.services.ctem.validation import copy_simulation

logger = logging.getLogger(__name__)

#: Seconds a web process waits after its boot before it asks whether a worker holds the work.
#: A worker starting in the same rollout writes its heartbeat within this time.
WEB_GRACE_SECONDS = 90.0


def _repairs() -> list[tuple[str, Callable[[], Awaitable[Any]]]]:
    """The repairs, in the order they run: (task name, coroutine function)."""
    from app.services.exposure_finding_issue_repair import run_upgrade_repair as finding_issue_rebuild
    from app.services.inventory.opencrq_detail_repair import run_upgrade_repair as opencrq_detail
    from app.services.pir_desk_case_fold import run_upgrade_repair as pir_desk_case_fold
    from app.services.work_item_case_decision_fold import run_upgrade_repair as case_decision

    return [
        ("ctem-family-key-repair", ctem_family_key_repair.run_upgrade_repair),
        # #6859: the findings another flaw of the same package overwrote, rebuilt from the signals still kept.
        ("ctem-finding-issue-rebuild", finding_issue_rebuild),
        # #6301: the (CVE, family) has-signals folded into one signal per CVE, held ones kept, after the family fix.
        ("ctem-has-cve-key-repair", has_cve_key_repair.run_upgrade_repair),
        # #6334: the OpenCTI has-signals whose software resolved to nothing, world lens; the resolved ones inside.
        ("ctem-has-lens-repair", has_lens_repair.run_upgrade_repair),
        # #6301: one case issue per CVE x asset: the duplicate members and their join history rows folded.
        ("ctem-case-issue-fold", case_issue_fold.run_upgrade_repair),
        # #6328: the upgrade-case members whose asset does not run the product, moved out and decided again.
        ("ctem-upgrade-member-repair", upgrade_member_repair.run_upgrade_repair),
        ("ctem-finding-subject-repair", ctem_finding_subject_repair.run_upgrade_repair),
        # #6699: the cached case views that list an OpenAEV reference as an asset, retired.
        ("ctem-object-reference-views", object_reference_views.run_upgrade_repair),
        ("ctem-detection-gap-merge", detection_gap_merge.run_upgrade_merge),
        ("ctem-past-due-repair", past_due_repair.run_upgrade_repair),
        # #4802: the items another case's close cancelled, reopened while their own case is open.
        ("ctem-cross-case-cancel-repair", cross_case_cancel_repair.run_upgrade_repair),
        # #6033: the open case gates an agent sent to one person move to the case's team route.
        ("ctem-case-gate-route-repair", case_gate_route_repair.run_upgrade_repair),
        ("ctem-gate-answer-repair", gate_answer.run_upgrade_repair),
        # #5144: the drift cases the declared-host sweep closed over an approved validation, reopened.
        ("ctem-drift-validation-reopen", drift_validation_reopen.run_upgrade_repair),
        ("ctem-openaev-link-repair", openaev_link_repair.run_upgrade_repair),
        ("ctem-openaev-copy-repair", openaev_copy_repair.run_upgrade_repair),
        ("ctem-openaev-finding-class-repair", openaev_finding_class_repair.run_upgrade_repair),
        ("ctem-copy-simulation-gap-sweep", copy_simulation.run_upgrade_sweep),
        ("ctem-merged-work-cleanup", cases_store.run_merged_work_cleanup),
        # #5672: an open case a manual split emptied folds into the case its issues went to.
        ("ctem-split-fold-repair", cases_store.run_split_fold_repair),
        # #5690: the open cases a split or a merge left with no severity take their members' or sources'.
        ("ctem-priority-fill-repair", cases_store.run_priority_fill_repair),
        # #6450: the priority and SLA a merge took from a case proven not affected, put back.
        ("ctem-merge-urgency-repair", merge_urgency_repair.run_upgrade_repair),
        # #6869: the due date nobody chose is the SLA again, after the repairs above gave the cases their SLA.
        ("ctem-case-due-repair", case_due_repair.run_upgrade_repair),
        # #5572: the per-device patch cases of one CVE or fix folded, one card per survivor, accepted risk kept.
        ("ctem-device-case-fold-repair", device_case_fold_repair.run_upgrade_repair),
        # #4968: the waiting PIR desk cards land in their CTEM case before the #4388 fold reads the cases.
        ("ctem-pir-desk-case-fold", pir_desk_case_fold),
        ("ctem-case-decision-fold", case_decision),
        ("ctem-executor-refile-repair", decision_executor.run_upgrade_repair),
        # #4686: the sources and routes in effect today, written once (the rows are the marker).
        ("ctem-signal-routes-upgrade", signal_routes_upgrade.run_upgrade_repair),
        # #5458: the OpenCRQ asset syncs run again with every detail, so the hosts split by name alone merge.
        ("inventory-opencrq-detail-repair", opencrq_detail),
        # #6136: the Aikido signals parked on a bare repository name, decided again with its owner/name.
        ("ctem-aikido-bare-name-repair", aikido_bare_name_repair.run_upgrade_repair),
        # #6238: the free-text sources agents wrote, moved to the integration key they read (else xtm_one).
        ("ctem-signal-source-repair", signal_source_repair.run_upgrade_repair),
        # #6237: the signals given up on ("retries stopped") or parked Unmatched without their OpenCTI read, back to New.
        ("ctem-lookup-wait-repair", lookup_wait_repair.run_upgrade_repair),
        # #6263: the CVE the relevance analyst mapped an open case's advisory id to, recorded on the case.
        ("ctem-mapped-cve-repair", mapped_cve_repair.run_upgrade_repair),
        # #6302: the patch cases the unaffected-close pass resolved while a member is exposed, reopened.
        ("ctem-unaffected-close-repair", unaffected_close_repair.run_upgrade_repair),
        # #6306: device directory ids off the stored "not in inventory" hosts; cases closed over an open question noted.
        ("ctem-case-device-id-repair", case_device_id_repair.run_upgrade_repair),
        # #6828: the findings a scoped join put on a case of another fix, moved to the case of their own; it may wait
        # for the opening budget, so it runs late.
        ("ctem-scoped-join-repair", scoped_join_repair.run_upgrade_repair),
        # #6880: the reason code and CVE keys of the signals written before the trigger that keeps them.
        ("ctem-signal-filter-keys", signal_filter_keys.run_upgrade_repair),
        # #4994: the side findings marked in the notes of recently closed cases, recorded as signals.
        ("ctem-side-finding-backfill", side_finding_record.run_upgrade_repair),
        # #6008: the open threat cases opened on a reach with no verified version close as not relevant.
        ("ctem-threat-reach-backfill", threat_reach_backfill.run_upgrade_repair),
        # The longest (16 minutes on a large tenant) last, so it never delays the others.
        ("ctem-vulnerability-backfill", scope_gate_backfill.run_upgrade_repair),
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
