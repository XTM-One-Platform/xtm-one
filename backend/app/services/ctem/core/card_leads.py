# SPDX-License-Identifier: Apache-2.0

"""How each line the platform writes in a decision card's context begins (#6185).

A stored card holds its context as text, so these first words are what tells a line of the platform from the
agent's own. ``decision_ask.compose_context`` reads them to open every card with the agent's text. A module that
writes a new line in a card declares its first words here and adds them to :data:`PLATFORM_LEADS`.
"""

from __future__ import annotations

#: The version match of a case, what proves it, and the plain statement when nothing was compared.
VERSION_LEAD = "Version match:"
BLIND_LEAD = "Proposed without version matching:"
#: Never prescribes an upgrade: the card's recommended option may be another treatment (#2174).
BLIND_ACTION = "Verify the running version before acting: the hosts are not known to be vulnerable."
#: The proof lines of a card that is not blind for want of an affected range (#3245).
BELOW_FIXED_LEAD = "Vulnerable by version:"
NONE_BELOW_FIXED_LEAD = "Not below the fixed version:"
EXPOSURE_LEAD = "Exposure proven:"

ASSETS_LEAD = "Assets:"
MEASUREMENT_LEAD = "OpenCRQ measurement:"
#: What accepting the risk on this card covers (#7282): first among the platform's lines, so no cut takes it.
ACCEPT_COVERS_LEAD = "Accepting covers "
#: The answer a new decision replaces, and what changed since (#6580).
PREVIOUS_ANSWER_LEAD = "Previous answer:"

#: The scenario of a validation card: not playable, playable in part, another one than the case's latest, or none.
NOT_PLAYABLE_LEAD = "Scenario not playable:"
PARTIAL_LEAD = "Partial scenario:"
OTHER_SCENARIO_LEAD = "This gate re-tests"
MISSING_LEAD = "Scenario missing:"

#: The scopes a validation card offers (#6272).
SCOPE_LEAD = "Validation scope:"
LEFT_OUT_LEAD = "Sample group not offered:"
INACTIVE_LEAD = "Executor inactive:"

#: A scenario whose healthcheck reports an error (plain words, #6185), or could not be read (#5507).
HEALTHCHECK_LEAD = "Run results at risk:"
UNREAD_LEAD = "Run results unconfirmed:"
#: The precondition the filing agent recorded (#5507, #6185). A phrase the agent does not write itself: lines
#: starting with a lead are stripped before each re-write, so a generic lead such as "Before launching:" would
#: remove the agent's own lines.
PRECONDITION_LEAD = "Precondition to check before launching:"
#: The warnings of a healthcheck the agent recorded (#5552, #6185).
WARNING_LEAD = "OpenAEV readiness warnings:"
#: The verdict is read outside OpenAEV scoring (#5662, #6185).
VERDICT_LEAD = "Results read outside OpenAEV:"
#: The repair a recommended repair-first option waits for and who owns it (#6185 fix 6), or that the repair cannot
#: clear the check (#6171): the failing expectations sit on injects no registered security tool answers.
REPAIR_LEAD = "Repair before running:"
UNREPAIRABLE_LEAD = "Repair that cannot clear the check:"
#: The steps the launch leaves out for want of an expectation, and those only their findings answer (#6665).
NOT_RUN_LEAD = "Not run by this launch:"
FINDINGS_LEAD = "Findings only, no score:"
#: What an earlier build wrote for an undeclared verdict source (#6112): since #6185 the filing agent gets a write
#: warning instead.
UNDECLARED_LEAD = "Verdict source not declared:"
#: What earlier builds wrote on a card, removed before each re-write so a re-completed card reads the plain lines
#: only (#6185).
LEGACY_HEALTHCHECK_LEADS = (
    UNDECLARED_LEAD,
    "Scenario healthcheck error:",
    "Scenario healthcheck not read:",
    "Precondition recorded by the agent:",
    "Scenario healthcheck warnings:",
    "Verdict read outside OpenAEV scoring:",
    # The move of the recommendation, never written since #7190.
    "Recommendation moved by the platform:",
    "Agent recommended",
)
HEALTHCHECK_LEADS = (
    HEALTHCHECK_LEAD,
    REPAIR_LEAD,
    UNREPAIRABLE_LEAD,
    NOT_RUN_LEAD,
    FINDINGS_LEAD,
    UNREAD_LEAD,
    PRECONDITION_LEAD,
    WARNING_LEAD,
    VERDICT_LEAD,
    *LEGACY_HEALTHCHECK_LEADS,
)

#: The lines of an execution fault's card: the cases it covers (#5558), the change a payload fault carries (#5724),
#: and why an answer is not offered (#5670, #5724).
CASES_LINE_LEAD = "One fault for "
DRAFTED_CHANGE_LEAD = "Drafted fix, applied if you choose to apply it: "
ACCEPT_UNAVAILABLE_LINE = (
    "Leaving out the failed step alone is not offered: failed step not found in the scenario, so it would "
    "remove nothing from the re-run."
)
ROUTE_UNAVAILABLE_LINE = (
    "Sending the repair to an owner is not offered: the card names no injector or integration to send it to."
)
#: The line of a re-run gate given back by the dependency sweep: the sweep's note stays in the description (#6099).
RESTORED_CARD_LINE = "The execution fault this re-run waited on ended: the re-run is asked again."
#: The re-run gate once its fault is answered: what the re-run leaves out (#5646), or that it can run (#6099).
NARROWED_LEAD = "Re-run narrowed:"
FAULT_FIXED_LEAD = "The execution fault was answered fixed:"
FAULT_RETRY_LEAD = "The execution fault was answered retry:"
#: The re-run gate asking a failed step again (#7551), or saying why this card cannot.
RETRIED_LEAD = "Re-run widened:"
NOT_RETRIED_LEAD = "Not in this re-run:"
#: The fault card while it waits on its repair (#5487), and once the repair ended, as written before #5487. The line
#: written since ("The repair of the ... ended") is not declared: an agent can open its own text with these words.
WAITS_REPAIR_LEAD = "Waits for the repair "
REPAIR_ENDED_LEAD = "The repair this fault waited on ended"
#: The line the kept decision's card shows about its folded drafts (#5558).
FOLDED_CONTEXT_LEAD = "Also decides the drafted text of "
#: The line of a folded change asked again on its own card (#5611).
REFILED_LEAD = "This drafted change ("

#: What one platform line leaves out of the card, kept under Full context only (#6185).
DETAIL_LEAD = "Detail:"
#: What happens without an answer (#6185 fix 5): the last line of the card, whatever is cut before it.
UNANSWERED_LINE = "If nobody answers, nothing runs and the case waits for this decision."

PLATFORM_LEADS = (
    VERSION_LEAD,
    BLIND_LEAD,
    BLIND_ACTION,
    BELOW_FIXED_LEAD,
    NONE_BELOW_FIXED_LEAD,
    EXPOSURE_LEAD,
    ASSETS_LEAD,
    MEASUREMENT_LEAD,
    ACCEPT_COVERS_LEAD,
    PREVIOUS_ANSWER_LEAD,
    NOT_PLAYABLE_LEAD,
    PARTIAL_LEAD,
    OTHER_SCENARIO_LEAD,
    MISSING_LEAD,
    SCOPE_LEAD,
    LEFT_OUT_LEAD,
    INACTIVE_LEAD,
    *HEALTHCHECK_LEADS,
    CASES_LINE_LEAD,
    DRAFTED_CHANGE_LEAD,
    ACCEPT_UNAVAILABLE_LINE,
    ROUTE_UNAVAILABLE_LINE,
    RESTORED_CARD_LINE,
    NARROWED_LEAD,
    FAULT_FIXED_LEAD,
    FAULT_RETRY_LEAD,
    RETRIED_LEAD,
    NOT_RETRIED_LEAD,
    WAITS_REPAIR_LEAD,
    REPAIR_ENDED_LEAD,
    FOLDED_CONTEXT_LEAD,
    REFILED_LEAD,
    "Overlap:",  # A line the platform wrote on cards filed before #6381, never the agent's subject.
)


def has_lead(context: str, lead: str) -> bool:
    """Whether a line of *context* starts with the platform *lead* (pure, #5302).

    A card can carry several platform lines, in any order and after the agent's text: a lead is found on any
    line, never on the first alone, so a re-completed card is unchanged.
    """
    return any(line.strip().startswith(lead) for line in str(context or "").splitlines())
