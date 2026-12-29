# SPDX-License-Identifier: Apache-2.0

"""The CTEM cases layer: the case, from its opening to its close, and what it reads to decide.

CTEM cases as the record of the loop (#857): opened from signals, updated on events, closed on proof.

The third brick of the spine: signal -> reconcile and scope gate -> case. Rules here, no model call:

- ``case_open.open_from_signal``: a confirmed signal whose decision outcome is
  ``case`` opens the case of its fix, or joins the open case of the same fix
  (one case per remediation, every origin signal attached as a ``signal``
  member). Severity, SLA and risk scenarios come from the decision record; the
  signal moves to ``case_opened``.
- ``validation_record.record_validation``: a validation result (OpenAEV run, re-test,
  provider re-scan) is written on the case as a reference; a pass resolves the
  case (or ``mitigated_watching`` when only the mitigation is proven), a fail
  reopens a resolved or watched case. No manual recompute.
- ``ctem.scheduling.case_sweep.sweep``: the scheduled pass (``services/autonomous.py``): opens the
  cases of confirmed signals still waiting, escalates every SLA breach once,
  and raises every open case that waits on nobody (``ctem_case_stall``, #1736).

Every opening, reopen, resolve and SLA breach raises a platform event
(``case_topics.CASE_EVENTS``) once the caller has committed (``case_publish.publish_pending``),
so the seeded fleets can start a run from a case.
"""
