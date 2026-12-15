# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""How every seeded "Re-test due" run ends (#5446).

The CTEM re-test prompts (f1, f2) and the OpenAEV Detection desk re-test prompt
told the run what to propose and record, never how to leave its work item. A run
with nothing more to do in its turn ended with the item still claimed; the inbox
read that as a release and dispatched the item again about a second later, and
the next run did what the first should have done (block it, or defer it). One
rule, appended to the three prompts, states the end-of-run invariant; a second, on the Detection
desk "Simulation finished" prompt, lets the simulation's end settle the re-test items it carries.
"""

from __future__ import annotations

#: Appended to every "Re-test due" prompt: the run never ends with its re-test item
#: still claimed (block it on the decision, defer it open with a backstop not_before
#: while a run is under way, since no blocker the platform releases exists then, or
#: complete it).
RETEST_END_OF_RUN_RULE = (
    "Before ending, never leave this re-test item claimed and in progress: once you filed or "
    "joined the launch decision (the id create_work_item answered, the dedupe included), block "
    "this item on it with update_work_item (status blocked, blocked_on that id); when the re-run "
    "is already launched and its result is pending with no decision open, there is no blocker the "
    "platform releases, so never set it blocked: defer it with update_work_item (status open, "
    "not_before only as a backstop hours past the re-run's expected end, never minutes); the "
    "simulation's result event settles it before that, not the clock; otherwise complete it with "
    "complete_work_item."
)

#: Appended to every "Re-test due" prompt (#5646): a re-test is never parked on a CTEM re-run gate
#: that cannot carry its step (an accepted execution failure excluded it), so the loop never spins.
RETEST_EXCLUDED_STEP_RULE = (
    "Before blocking this re-test on a ctem:validation: gate (the one filed or the one already open), "
    "read the gate's payload: when its excluded_inject_ids (or excluded_injectors) remove the inject "
    "this re-test needs, never block on that gate: file the case's re-run gate again (ctem:validation: "
    "followed by the case id) scoped to that inject alone (approved_inject_ids set to it), never a desk "
    "launch approval, which a case launch never reads (#5684), and block this re-test on that gate; or, "
    "when it cannot run at all, mark the re-test unavailable with the reason (the execution failure "
    "accepted on it) and complete this item."
)

#: Appended to the Detection desk "Re-test due" prompt (#5684, #5685): a gap of a CTEM case is re-tested
#: through that case's re-run gate, the only authority a case launch reads (#5431), never through a desk
#: launch approval or an atomic test outside the case.
RETEST_CASE_GATE_RULE = (
    "When the gap belongs to a CTEM case (its remediation item's payload names a ctem_case_id, or the "
    "scenario to re-run is that case's validation scenario), the re-run is a case launch and runs only the "
    "injects the case's re-run gate approved: read that gate's approved_inject_ids; when the inject this "
    "re-test needs is outside it, file the case's re-run gate (create_work_item correlation_key "
    "ctem:validation: followed by the case id, needs_human, approved_inject_ids set to that inject, "
    "validation_scenario_id, the re-test item id as retest_ids, owned by the agent that owns the case's last "
    "re-run gate) and block this re-test on it; never a desk launch approval for it (the platform refuses "
    "one at filing and names the case gate path), and never an atomic test outside the case."
)

#: Appended to every "Re-test due" prompt (#5478): a step a person retired with 'replace' is never
#: proposed again; the re-test names its successor, and a disabled inject is never named without its why.
RETEST_RETIRED_INJECT_RULE = (
    "Before naming an inject in the launch decision, read the scenario's injects (manage_openaev_inject "
    "list) and the decisions already answered on this case or scenario: an inject listed with "
    "superseded_by was retired on purpose by a person, so name its successor (superseded_by), else an "
    "enabled inject of the same technique and asset in the same scenario, never the retired one, and "
    "say on the card 'replaced on' the day the list gives and why. Never propose to enable a disabled "
    "inject without stating why it is disabled (built disabled for safety, or retired, and by which "
    "decision)."
)

#: Appended to the Detection desk "Simulation finished" prompt: the end of a re-test simulation
#: settles every re-test item it carries, so no re-test item waits on a clock (#5446).
SIMULATION_FINISHED_RETEST_SETTLE_RULE = (
    "When this simulation is a re-test (its launch record lists retest_ids), once each of its gaps "
    "is closed or kept open, settle every listed re-test item: complete_work_item with the gaps it "
    "closed and kept, never left blocked or deferred on this simulation."
)
