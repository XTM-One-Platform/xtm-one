# SPDX-License-Identifier: Apache-2.0
"""The validation card of a case reads its scenario's OpenAEV healthcheck (#5302, ``dev-docs/ctem-cases.md``).

A broad case's validation card recommends the default scope, the scenario's whole
target groups (#3030, ``ctem_validation_scopes``). When OpenAEV reports a scenario
healthcheck in ``ERROR`` (no security system collector, no agent or executor...),
a run on the whole fleet comes back with results nobody can score. The card then:

- leads its context with one plain sentence naming the failed checks and saying
  that results would come back unscored (:func:`healthcheck_line`);
- moves a recommendation that runs the whole scope onto the sample option, else
  onto an option that runs nothing (a completion, a manual validation), never the
  cleanup (:func:`apply_errors`).

A healthcheck in ``WARNING`` or ``OK`` leaves the card as written. A healthcheck that
cannot be read (no user, no OpenAEV access, an HTTP error, an empty answer, an
exception) is never taken for a healthy one (#5507): the card leads with
:data:`UNREAD_LEAD`, shows the precondition the filing agent recorded on the payload,
and moves a whole-scope recommendation the same way as an error. The read is
:func:`scenario_errors`, as the item's user, scoped to the OpenAEV tenant the agent's
tools use; it logs a warning naming why it could not read, and never fails the work
item write.

When the platform's own read fails, a healthcheck the filing agent read and recorded on
the item (``payload.healthcheck``, :func:`recorded_healthcheck`, #5552) leads the card
instead: an error as above, warnings listed without moving the recommendation, an OK
healthcheck nothing. Only when nothing is recorded does the unread line stay, with the
reason the platform could not read it. A recommendation the platform moved is said on
the card.

A company-managed item has no owning user (#5643): the work item service passes the person
the filing run acts for, else the decision's recipient, as the reader. When no reader at all
resolves (:data:`NO_READER`), the platform could not perform its own read: the unread line
stays with that reason, and the recommendation stays the agent's. The move is kept for an
error (read or recorded) and for a read OpenAEV refused or answered badly.

A gate may declare where its verdict comes from (``payload.verdict_source``, #5662): ``openaev_score``
(the default), ``edr_direct``, ``manual_check`` or ``external``. A collector error only makes a run
unscored when OpenAEV scoring gives the verdict, so a gate whose verdict is read elsewhere lists the
failing checks and a :data:`VERDICT_LEAD` line, and keeps the agent's recommendation. When the platform
does move a recommendation, an :data:`AGENT_LEAD` line keeps the agent's own recommendation and its
reason (``payload.recommendation_reason``, else the option's label) beside the move line.
The source may also be declared per option (``payload.verdict_source_by_option``, #6179): a named
option keeps its effect and gets its own :data:`VERDICT_LEAD` line, the other run options stay unscored.
An option that runs only once the check is repaired (``requires_healthcheck_ok: true``, an effect
opening "Nothing runs now", a label "Repair ..., then run once") is never led as unscored.

Whether an option runs the whole scope is read from the agent's own words (#5662): the platform's
closing sentences ("Not tested: ...", "A run validates only the playable part, never the whole
threat.") and negated scope words ("never the whole", "not every") never count, and an option that
names its own injects, assets or steps (:data:`_BOUNDING_FIELDS`, ``planned_steps`` included, #6091) or one
device ("on one device", "4 planned steps") is bounded.

A bounded run is unscored too (#6091): under a failing check and OpenAEV scoring, every option that runs
gets the :data:`UNSCORED_LEAD` sentence first in its effect, so no option promises a verdict the card
already says the platform cannot give. The bounded recommendation stays the agent's; the sentence is
re-written on every completion and removed when the healthcheck recovers (:func:`without_unscored`).

A security system collector error is judged per inject (#6171): OpenAEV fails the whole scenario as soon as
one enabled inject carries an expectation no collector answers, even an inject the launch excludes. When the
platform reads the scenario's injects and the tenant's collectors (:func:`scenario_coverage`), an option
bounded to named injects (``approved_inject_ids`` / ``inject_ids``) whose expectations are all answered keeps
its effect, and when every running option is so bounded and no other check fails the card carries no error
line. An error that stays names the uncovered expectation types, the injects carrying them and the
registered platform types, and says the collector runs when it ran recently (:func:`healthcheck_line`).
#6280: that line reads only the injects the launch plays (:func:`card_scope`) and counts the others in one
clause. An option that names no injects plays the set the gate's payload approved (:func:`option_scope`).

The recommended option is achievable (#6185 fix 6): a recommended option that runs only after a repair gets a
:data:`REPAIR_LEAD` line naming the check to repair and who owns it. When the platform read shows a collector
repair cannot clear the check (:func:`repair_cannot_clear`: the collector ran recently, or the uncovered
expectations name only security tool types the tenant never registered), the repair is not recommended as
written: the recommendation moves to a run bounded to injects a collector answers, else to an option that runs
nothing and is no cleanup, and an :data:`UNREPAIRABLE_LEAD` line says why.

Two facts about the steps a launch plays (#6665), each its own line naming the steps. :data:`NOT_RUN_LEAD`: the
steps with no expectation, which the launch leaves out, read from the scenario's injects even when the
healthcheck is clean and judged by the launch's own rule (``inject_decides``). :data:`FINDINGS_LEAD`: the steps
whose only expectations name security platform types the tenant never registered (a port scan on a tenant with
endpoint tools only). Such a step fails OpenAEV's collector check, but it is no fault to repair and no reason
to leave the step out: it never marks an option unscored and never moves a run recommendation by itself.
"""

from __future__ import annotations

import contextvars
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The first words of the card line of a scenario whose healthcheck reports an error (plain words, #6185).
HEALTHCHECK_LEAD = "Run results at risk:"
#: The first words of the card line of a scenario whose healthcheck could not be read (#5507, #6185).
UNREAD_LEAD = "Run results unconfirmed:"
#: The card line of a scenario whose healthcheck could not be read (#5507, #6185).
UNREAD_LINE = (
    f"{UNREAD_LEAD} OpenAEV's readiness checks for this scenario could not be read, so nothing says a run "
    "would give a result for each step; check the security tool connection in OpenAEV before launching."
)
#: The first words of the card line carrying the precondition the filing agent recorded (#5507, #6185). A phrase
#: the agent does not write itself: lines starting with a lead are stripped before each re-write, so a generic
#: lead such as "Before launching:" would remove the agent's own lines.
PRECONDITION_LEAD = "Precondition to check before launching:"
#: The first words of the card line listing the warnings of a healthcheck the agent recorded (#5552, #6185).
WARNING_LEAD = "OpenAEV readiness warnings:"
#: The first words of the card line saying the platform moved the recommendation (#5552).
MOVED_LEAD = "Recommendation moved by the platform:"
#: The room of that precondition on the card.
_MAX_PRECONDITION_CHARS = 240
#: The room of the reason the platform could not read the healthcheck (#5552).
_MAX_REASON_CHARS = 160
#: The first words of the card line saying the verdict is read outside OpenAEV scoring (#5662, #6185).
VERDICT_LEAD = "Results read outside OpenAEV:"
#: The first words of the card line keeping the agent's recommendation beside a move (#5662).
AGENT_LEAD = "Agent recommended"
#: The first words of the sentence a run option's effect closes with under a failing check (#6091, #6185: after
#: the agent's own text, never in front of it).
UNSCORED_LEAD = "Results may come back unscored:"
#: That sentence as a previous completion wrote it, anywhere in the effect, the pre-#6185 lead included: removed
#: before each re-write (#6091).
_UNSCORED = re.compile(rf"(?:^|\s+)(?:{re.escape(UNSCORED_LEAD)}|Results unscored:)[^.]*\.(?=\s|$)")
#: The verdict source of a gate whose payload declares none: OpenAEV scores the run (#5662).
OPENAEV_SCORE = "openaev_score"
#: The verdict sources a gate may declare, and how the card says each one (#5662).
VERDICT_SOURCES = {
    OPENAEV_SCORE: "OpenAEV scoring",
    "edr_direct": "a direct read in the EDR",
    "manual_check": "a manual alert check",
    "external": "a source outside OpenAEV",
}
#: Where each declared verdict source takes a gate's results from, as the card line says it (#6209).
_VERDICT_FROM = {
    "edr_direct": "directly from the EDR",
    "manual_check": "from a manual alert check",
    "external": "from a source outside OpenAEV",
}
#: The room of the agent's reason on the card (#5662).
_MAX_AGENT_REASON_CHARS = 200
#: The first words of the card line an earlier build wrote for an undeclared verdict source (#6112). Since #6185
#: it never reaches the card: the filing agent gets :data:`UNDECLARED_WARNING` instead; old lines are removed.
UNDECLARED_LEAD = "Verdict source not declared:"
#: The write warning for a verdict read outside OpenAEV that the gate never declared (#6112, #6185).
UNDECLARED_WARNING = (
    "The card says results are read outside OpenAEV (in the EDR or from an alert) while a scenario check "
    "fails, but the gate declares no verdict_source, so OpenAEV scoring applies: set payload.verdict_source "
    "(edr_direct, manual_check or external) or verdict_source_by_option, or drop the claim (#6185)."
)
#: The leads earlier builds wrote on a card, removed before each re-write so a re-completed card reads the
#: plain lines only (#6185).
_LEGACY_LEADS = (
    "Scenario healthcheck error:",
    "Scenario healthcheck not read:",
    "Precondition recorded by the agent:",
    "Scenario healthcheck warnings:",
    "Verdict read outside OpenAEV scoring:",
)
#: The warnings of the last :func:`apply_errors` of this task, for the work item write (#6185).
_LAST_WARNINGS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "ctem_healthcheck_warnings", default=()
)
#: Agent text that reads the verdict outside OpenAEV scoring (#6112): "verdicts will be read directly in
#: the EDR", "each step is judged from an alert", "an EDR alert read two hours later".
_READ_ELSEWHERE = re.compile(
    r"\b(?:verdicts?|results?|each\s+step|every\s+step)\b[^.]{0,80}?\b(?:read|judged|checked|confirmed)\s+"
    r"(?:directly\s+)?(?:in|from|on)\b(?!\s+(?:the\s+)?OpenAEV)"
    r"|\b(?:EDR|XDR|SIEM)\s+alerts?\b[^.]{0,40}?\bread\b"
    r"|\bread\s+(?:directly\s+)?in\s+(?:the\s+)?(?:EDR|XDR|SIEM)\b",
    re.I,
)
#: An effect that says the option runs nothing now (#6179): "Nothing runs now. The collector is repaired...".
_NOTHING_NOW = re.compile(r"^\s*nothing\s+(?:runs|is\s+(?:run|launched))\s+(?:now|yet)\b", re.I)
#: A label that repairs first and runs only then (#6179): "Repair the collector, then run once".
_REPAIR_THEN_RUN = re.compile(
    r"\b(?:repair|fix|restore|reconnect|restart|re-enable|bring)\b[^.]*?\bthen\s+"
    r"(?:re-?)?(?:run|launch|play|start|validate|execute)\b",
    re.I,
)
#: The first words of the card line naming the repair a recommended repair-first option waits for and who owns
#: it (#6185 fix 6).
REPAIR_LEAD = "Repair before running:"
#: The first words of the card line saying a repair-first option waits for a repair that cannot clear the check
#: (#6185 fix 6, #6171): the failing expectations sit on injects no registered security tool answers.
UNREPAIRABLE_LEAD = "Repair that cannot clear the check:"
#: The first words of the card line naming the steps the launch leaves out for want of an expectation (#6665).
NOT_RUN_LEAD = "Not run by this launch:"
#: The first words of the card line naming the steps only their findings answer (#6665).
FINDINGS_LEAD = "Findings only, no score:"
#: The room of one step's title in those lines (#6665).
_MAX_STEP_TITLE_CHARS = 80
#: What naming the steps may cost over counting them on a card whose text is cut either way (#6665).
_STEP_NAMES_ROOM = 120
#: Who repairs each healthcheck type, in plain words (#6185 fix 6); any other type is the OpenAEV administrator's.
_REPAIR_OWNERS = {
    "security_system_collector": "an OpenAEV administrator (the security tool connection)",
    "agent_or_executor": "the endpoint owners (the OpenAEV agents back online)",
}
_DEFAULT_REPAIR_OWNER = "an OpenAEV administrator"
#: The lines the platform writes from the healthcheck, removed before each re-write.
_LEADS = (
    HEALTHCHECK_LEAD,
    REPAIR_LEAD,
    UNREPAIRABLE_LEAD,
    NOT_RUN_LEAD,
    FINDINGS_LEAD,
    UNREAD_LEAD,
    PRECONDITION_LEAD,
    WARNING_LEAD,
    MOVED_LEAD,
    VERDICT_LEAD,
    AGENT_LEAD,
    UNDECLARED_LEAD,
    *_LEGACY_LEADS,
)
#: The status of an OpenAEV healthcheck that makes results unscored.
ERROR_STATUS = "ERROR"
#: The statuses of an OpenAEV healthcheck that warn without making results unscored.
_WARNING_STATUSES = frozenset({"WARNING", "WARN"})
#: Why the healthcheck was not read when no identity resolves to read it with (#5643): the platform's
#: own gap, never evidence about the scenario, so it never moves the recommendation.
NO_READER = "no user to read it as"
#: How long a healthcheck the agent recorded on the item stands in for the platform's read (#5552).
RECORDED_FRESHNESS = timedelta(hours=24)
#: The move line a previous completion wrote: the option it moved from and to.
_MOVED = re.compile(rf"^{re.escape(MOVED_LEAD)} from (\S+) to (\S+)\b")
#: Why the last :func:`scenario_errors` of this task could not read the healthcheck (#5552).
_LAST_UNREAD_REASON: contextvars.ContextVar[str] = contextvars.ContextVar("ctem_healthcheck_unread", default="")
#: The plain names of the OpenAEV healthcheck types a person reads (``HealthCheck.Type``); any other type
#: is written in words from its value.
_TYPE_NAMES = {
    "security_system_collector": "security system collector",
    "agent_or_executor": "OpenAEV agent or executor",
    "smtp": "mail sending (SMTP)",
    "imap": "mail reading (IMAP)",
    "asset_groups": "asset groups",
    "scope_definition": "scope definition",
    "injector_contract": "injector contract",
    "credential_reference": "credential reference",
}
#: An option that runs on the whole scope: the default scope, the scenario's targets, every endpoint.
_WHOLE = re.compile(r"\b(?:default|whole|every|entire|fleet|full)\b|\bscenario'?s?\s+(?:own\s+)?targets?\b", re.I)
#: An option bounded to the case's own assets (#3030): never the whole fleet.
_CASE_ASSETS = re.compile(r"\bcase'?s?\s+(?:own\s+)?assets?\b", re.I)
#: An option that runs on a sample of the scope.
_SAMPLE = re.compile(r"\bsample[sd]?\b", re.I)
#: A negated scope word (#5662): "never the whole threat", "not every endpoint" bound nothing to the whole.
_NEGATED_WHOLE = re.compile(
    r"\b(?:never|not|no|nor|without)\s+(?:on\s+)?(?:the\s+|a\s+|an\s+|its\s+)?(?:default|whole|every|entire|fleet|full)"
    r"(?:\s+(?:default|whole|every|entire|fleet|full))*\b",
    re.I,
)
#: The option fields that bound a run to named injects or assets (#5662).
_BOUNDING_FIELDS = (
    "approved_inject_ids",
    "inject_ids",
    "asset_ids",
    "approved_asset_ids",
    "device_ids",
    "endpoint_ids",
    "planned_steps",
)
#: An option bounded in its own words to one target or to counted planned steps (#6091).
_BOUNDED_WORDS = re.compile(
    r"\b(?:one|a\s+single|single|1)\s+(?:device|endpoint|host|asset|machine|workstation|server)s?\b"
    r"|\b\d+\s+planned\s+steps?\b",
    re.I,
)


def failing_types(rows: object) -> list[str]:
    """The healthcheck types OpenAEV reports in ``ERROR``, once each, in order (pure)."""
    out: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or str(row.get("status") or "").upper() != ERROR_STATUS:
            continue
        kind = str(row.get("type") or "unknown").strip().lower() or "unknown"
        if kind not in out:
            out.append(kind)
    return out


def _type_words(kind: str) -> str:
    return _TYPE_NAMES.get(kind, kind.replace("_", " "))


#: The healthcheck type OpenAEV raises for an expectation no collector answers (#6171).
COLLECTOR_CHECK = "security_system_collector"
#: The option fields that bound a run to named injects, judged per inject under a collector error (#6171).
_INJECT_FIELDS = ("approved_inject_ids", "inject_ids")


@dataclass
class ScenarioCoverage:
    """The scenario's injects and what the tenant's collectors answer, read for a collector error (#6171)."""

    rows: list[Any]
    tenant: Any

    def _played(self, inject_ids: Iterable[str] | None) -> list[Any]:
        if inject_ids is None:
            return [r for r in self.rows if r.get("inject_enabled") is not False]
        wanted = {str(i) for i in inject_ids}
        # A launch plays the injects it names, enabled or not: judge them as enabled.
        return [{**r, "inject_enabled": True} for r in self.rows if str(r.get("inject_id")) in wanted]

    def uncovered(self, inject_ids: Iterable[str] | None = None, *, findings_only: bool = False) -> list[Any]:
        """The uncovered expectations of the enabled injects, of *inject_ids* only when given (pure).

        A step only its findings answer (:meth:`findings_only`, #6665) is left out unless *findings_only*.
        """
        from app.integrations.providers.openaev.expectation_coverage import uncovered_expectations

        rows = self._played(inject_ids)
        if not findings_only:
            apart = {str(r.get("inject_id")) for r in self.findings_only(inject_ids)}
            rows = [r for r in rows if str(r.get("inject_id")) not in apart]
        return uncovered_expectations(rows, self.tenant)

    def findings_only(self, inject_ids: Iterable[str] | None = None) -> list[Any]:
        """The played injects whose only expectations nothing registered can score (pure, #6665)."""
        from app.integrations.providers.openaev.expectation_coverage import reads_findings_only

        return [r for r in self._played(inject_ids) if reads_findings_only(r, self.tenant.registered)]

    def knows(self, inject_ids: Iterable[str]) -> bool:
        """Whether every inject of *inject_ids* is among the scenario's injects read (pure)."""
        known = {str(r.get("inject_id")) for r in self.rows}
        return all(str(i) in known for i in inject_ids)


def option_inject_ids(option: Mapping[str, Any]) -> list[str] | None:
    """The inject ids *option* bounds its run to, ``None`` when it names none (pure, #6171)."""
    for name in _INJECT_FIELDS:
        value = option.get(name)
        if isinstance(value, list | tuple):
            ids = [str(v).strip() for v in value if not isinstance(v, Mapping) and str(v or "").strip()]
            if ids:
                return ids
    return None


def option_scope(option: Mapping[str, Any], payload: object = None) -> list[str] | None:
    """The injects a launch of *option* plays, ``None`` for the whole scenario (pure, #6280).

    The ids the option names win; else the set the gate's *payload* approved (``approved_inject_ids``).
    """
    from app.services.ctem_validation_scenario import approved_inject_ids

    return option_inject_ids(option) or approved_inject_ids(payload)


def card_scope(options: object, payload: object = None) -> list[str] | None:
    """The injects a card's launch plays: the union of :func:`option_scope` over the options that run (pure, #6280).

    An option that runs now or once a repair is done counts. ``None`` (the whole scenario) when no option runs
    or when neither a running option nor the gate's *payload* names injects.
    """
    from app.services.ctem_validation_scenario import _runs

    scope: list[str] = []
    running = False
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, Mapping) or not (_runs(option) or runs_after_repair(option)):
            continue
        running = True
        ids = option_scope(option, payload)
        if ids is None:
            return None
        scope.extend(i for i in ids if i not in scope)
    return scope if running else None


def _runs_now(options: object) -> bool:
    """Whether some option of *options* runs the scenario, now or once a repair is done (pure, #6665)."""
    from app.services.ctem_validation_scenario import _runs

    return any(
        isinstance(o, Mapping) and (_runs(o) or runs_after_repair(o))
        for o in (options if isinstance(options, list) else [])
    )


def steps_left_out(rows: object, options: object, payload: object = None) -> list[str]:
    """The titles of the steps the card's launch plays that carry no expectation, so it leaves them out (pure, #6665).

    The launch's own rule (``inject_decides``, #4584) on the injects of :func:`card_scope`: the approved ones,
    enabled or not, else every enabled inject of the scenario. *rows* that were not read, a row that carries
    neither its content nor its expectations and a retired step (another reason not to run) say nothing.
    """
    from app.integrations.providers.openaev.injects import superseded_by
    from app.integrations.providers.openaev.simulations import inject_decides

    if not isinstance(rows, list) or not _runs_now(options):
        return []
    scope = card_scope(options, payload)
    out: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping) or not ("inject_content" in row or "inject_expectations" in row):
            continue
        played = row.get("inject_enabled") is not False if scope is None else str(row.get("inject_id")) in scope
        if played and superseded_by(dict(row)) is None and not inject_decides(dict(row)):
            out.append(str(row.get("inject_title") or ""))
    return out


def _step_title(title: object) -> str:
    """One step's title as a card may show it: no code mark, no id, at most 80 characters (pure, #6665)."""
    from app.services.decision_ask import fit, unreadable_reasons

    text = " ".join(str(title or "").replace("`", "").replace("_", " ").split())
    if not text or unreadable_reasons(text):
        # A line holding an id is left off the card whole: the step is counted, never lost.
        return "a step with no readable name"
    return fit(text, _MAX_STEP_TITLE_CHARS)


def _step_names(titles: list[str]) -> str:
    """The steps in words, each title once with its count (pure, #6665)."""
    counts: dict[str, int] = {}
    for title in map(_step_title, titles):
        counts[title] = counts.get(title, 0) + 1
    return ", ".join(t if n == 1 else f"{t} ({n} steps)" for t, n in counts.items())


def step_lines(left_out: list[str], findings_only: list[str], *, short: bool = False) -> str:
    """The lines saying which steps do not run and which give findings only, or ``""`` (pure, #6665).

    *short* counts the steps instead of naming them, for a card whose text leaves no room for the names.
    """
    lines: list[str] = []
    if left_out:
        one = len(left_out) == 1
        lines.append(
            f"{NOT_RUN_LEAD} {len(left_out)} {'step has' if one else 'steps have'} no expectation "
            "(named under Full context)."
            if short
            else f"{NOT_RUN_LEAD} {_step_names(left_out)}. {'It carries' if one else 'They carry'} no expectation, "
            f"so the launch leaves {'it' if one else 'them'} out."
        )
    if findings_only:
        one = len(findings_only) == 1
        lines.append(
            f"{FINDINGS_LEAD} {len(findings_only)} {'step' if one else 'steps'} (named under Full context)."
            if short
            else f"{FINDINGS_LEAD} {_step_names(findings_only)}. No registered security tool can score "
            f"{'its' if one else 'their'} detection and prevention; what {'it reads' if one else 'they read'} "
            "(the findings) is still usable."
        )
    return "\n".join(lines)


def _outside_words(coverage: ScenarioCoverage, scope: list[str] | None) -> str:
    """The clause naming the enabled injects outside *scope* that also lack a collector, or '' (pure, #6280)."""
    if scope is None:
        return ""
    wanted = set(scope)
    outside: list[str] = []
    for u in coverage.uncovered():
        if u.inject_id not in wanted and u.inject_id not in outside:
            outside.append(u.inject_id)
    if not outside:
        return ""
    noun = "inject" if len(outside) == 1 else "injects"
    verb = "lacks" if len(outside) == 1 else "lack"
    return f" {len(outside)} other {noun} outside this launch also {verb} a collector."


def healthcheck_line(
    types: Iterable[str], coverage: ScenarioCoverage | None = None, scope: list[str] | None = None
) -> str:
    """The one sentence a card leads with when the scenario healthcheck fails (pure).

    With *coverage* and a collector error (#6171), it names the uncovered expectations instead of a
    collector fault. #6280: only those of the injects of *scope* (the launch, :func:`card_scope`; ``None``
    is the whole scenario); the injects outside it are counted in one clause, never listed as at risk. A
    collector that ran recently is said to run, never "not in error" next to the ERROR row.
    """
    types = list(types)
    uncovered = coverage.uncovered(scope) if coverage is not None and COLLECTOR_CHECK in types else []
    outside = _outside_words(coverage, scope) if coverage is not None and COLLECTOR_CHECK in types else ""
    if coverage is None or not uncovered:
        names = ", ".join(_type_words(t) for t in types) or "unknown"
        return (
            f"{HEALTHCHECK_LEAD} the {names} check failed in OpenAEV, so a run's results would come back unscored "
            f"until an OpenAEV administrator repairs it.{outside}"
        )
    from app.integrations.providers.openaev.expectation_coverage import coverage_words

    others = [t for t in types if t != COLLECTOR_CHECK]
    line = f"{HEALTHCHECK_LEAD} {coverage_words(uncovered, coverage.tenant.registered)}, so a run playing them comes back unscored"
    if others:
        line += f"; the {', '.join(_type_words(t) for t in others)} check failed in OpenAEV too"
    line += "; an OpenAEV administrator repairs it, or the launch leaves those injects out."
    line += outside
    if coverage.tenant.ran_recently():
        line += " The collector runs; the error comes from expectations no collector answers."
    return line


def recorded_precondition(payload: object) -> str:
    """The precondition the filing agent recorded on the item's payload, in one line, or ``""`` (pure, #5507).

    Reads ``precondition`` (a text or a list of texts), else ``preconditions``.
    """
    if not isinstance(payload, Mapping):
        return ""
    value = payload.get("precondition") or payload.get("preconditions")
    if isinstance(value, (list, tuple)):
        value = "; ".join(str(v).strip() for v in value if str(v or "").strip())
    text = " ".join(str(value or "").split())
    if len(text) > _MAX_PRECONDITION_CHARS:
        text = text[: _MAX_PRECONDITION_CHARS - 3].rstrip() + "..."
    return text


def unread_lines(payload: object = None, reason: str = "") -> str:
    """The lines a card leads with when the scenario healthcheck could not be read (pure, #5507).

    *reason* is why the platform could not read it (#5552), said after the line so a decider and
    an operator can act.
    """
    why = " ".join(str(reason or "").split())
    if len(why) > _MAX_REASON_CHARS:
        why = why[: _MAX_REASON_CHARS - 3].rstrip() + "..."
    line = f"{UNREAD_LINE} The platform could not read it: {why}." if why else UNREAD_LINE
    precondition = recorded_precondition(payload)
    return f"{line}\n{PRECONDITION_LEAD} {precondition}" if precondition else line


def warning_types(rows: object) -> list[str]:
    """The healthcheck types OpenAEV reports in ``WARNING``, once each, in order (pure, #5552)."""
    out: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or str(row.get("status") or "").upper() not in _WARNING_STATUSES:
            continue
        kind = str(row.get("type") or "unknown").strip().lower() or "unknown"
        if kind not in out:
            out.append(kind)
    return out


def warning_line(types: Iterable[str]) -> str:
    """The line a card carries for the warnings of a healthcheck the agent recorded (pure, #5552)."""
    names = ", ".join(_type_words(t) for t in types) or "unknown"
    return f"{WARNING_LEAD} the {names} check reports a warning in OpenAEV; a run's results stay scored."


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def recorded_healthcheck(payload: object, *, now: datetime | None = None) -> tuple[list[str], list[str]] | None:
    """The ``(error types, warning types)`` of the healthcheck the filing agent recorded on *payload* (pure, #5552).

    ``payload.healthcheck`` is the rows ``manage_openaev_scenario`` (action ``healthcheck``) answered,
    either as the list itself or as ``{"read_at": ISO 8601, "rows": [...]}`` (``checks`` is read too).
    A record older than :data:`RECORDED_FRESHNESS` is stale and ignored; one without ``read_at`` is
    taken as read in the run that wrote the item. ``None`` when nothing usable is recorded.
    """
    if not isinstance(payload, Mapping):
        return None
    value = payload.get("healthcheck")
    rows: object = value
    if isinstance(value, Mapping):
        read_at = _parse_time(value.get("read_at"))
        if read_at is not None and (now or datetime.now(UTC)) - read_at > RECORDED_FRESHNESS:
            return None
        rows = value.get("rows") if value.get("rows") is not None else value.get("checks")
    if not isinstance(rows, list):
        return None
    return failing_types(rows), warning_types(rows)


def last_unread_reason() -> str:
    """Why the last :func:`scenario_errors` of this task could not read the healthcheck, or ``""`` (#5552)."""
    return _LAST_UNREAD_REASON.get()


def _text(option: Mapping[str, Any]) -> str:
    return f"{option.get('label') or ''} {option.get('effect') or ''}"


def _agent_text(option: Mapping[str, Any]) -> str:
    """The label and effect of *option* without the platform's closing sentences (pure, #5662)."""
    from app.services.ctem_validation_scenario import PARTIAL_RUN, _closing_tails

    effect = str(option.get("effect") or "").strip()
    for tail in _closing_tails(effect):
        if tail and effect.endswith(tail):
            effect = effect[: -len(tail)]
            break
    return f"{option.get('label') or ''} {effect.replace(PARTIAL_RUN, ' ')}"


def _bounded(option: Mapping[str, Any]) -> bool:
    """Whether *option* names its own injects, assets or steps, or one device, so never the whole scope (pure).

    #5662 read the id fields; #6091 adds a planned step list and the agent's own words for one target.
    """
    for field in _BOUNDING_FIELDS:
        value = option.get(field)
        if isinstance(value, list | tuple) and any(str(v or "").strip() for v in value if not isinstance(v, Mapping)):
            return True
        if isinstance(value, list | tuple) and any(isinstance(v, Mapping) and v for v in value):
            return True
    return bool(_BOUNDED_WORDS.search(_NEGATED_WHOLE.sub(" ", _agent_text(option))))


def runs_whole_scope(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs the scenario on its whole scope, never on a sample (pure).

    Read from the agent's words only (#5662): the platform's closing sentences and negated scope words
    never count, and an option naming its own injects or assets is bounded.
    """
    from app.services.ctem_validation_scenario import _runs

    if not _runs(option) or _bounded(option):
        return False
    text = _NEGATED_WHOLE.sub(" ", _agent_text(option))
    return not _SAMPLE.search(text) and not _CASE_ASSETS.search(text) and bool(_WHOLE.search(text))


def verdict_source(payload: object) -> str:
    """The verdict source a gate's *payload* declares, :data:`OPENAEV_SCORE` by default (pure, #5662).

    An unknown value is read as the default: only a declared source outside OpenAEV keeps the card.
    """
    value = payload.get("verdict_source") if isinstance(payload, Mapping) else None
    source = str(value or "").strip().lower()
    return source if source in VERDICT_SOURCES else OPENAEV_SCORE


def verdict_line(source: str) -> str:
    """The card line of a gate whose verdict is read outside OpenAEV scoring (pure, #5662)."""
    words = _VERDICT_FROM.get(source, _VERDICT_FROM["external"])
    return f"{VERDICT_LEAD} this gate takes its results {words}, so the recommendation stays as proposed."


def option_verdict_sources(payload: object) -> dict[str, str]:
    """The options a gate's *payload* declares read outside OpenAEV scoring, by option key (pure, #6179).

    Read from ``payload.verdict_source_by_option`` (``{"<option key>": "edr_direct"}``): keys are
    compared case-insensitively, and an unknown value or ``openaev_score`` declares nothing.
    """
    given = payload.get("verdict_source_by_option") if isinstance(payload, Mapping) else None
    if not isinstance(given, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, value in given.items():
        name = str(key or "").strip().casefold()
        source = str(value or "").strip().lower()
        if name and source in VERDICT_SOURCES and source != OPENAEV_SCORE:
            out[name] = source
    return out


def _option_source(option: Mapping[str, Any], declared: Mapping[str, str]) -> str | None:
    """The verdict source *declared* names for *option*, ``None`` when it names none (pure, #6179)."""
    return declared.get(str(option.get("key") or "").strip().casefold())


def option_verdict_line(key: str, source: str) -> str:
    """The card line of one option whose verdict is read outside OpenAEV scoring (pure, #6179)."""
    words = _VERDICT_FROM.get(source, _VERDICT_FROM["external"])
    return f"{VERDICT_LEAD} option {key} takes its results {words}, so they do not depend on this check."


def runs_after_repair(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs nothing now and runs only once the failing check is repaired (pure, #6179).

    The structured ``requires_healthcheck_ok: true`` flag says it; so does an effect opening with "Nothing
    runs now", or a label that repairs first and runs then ("Repair the collector, then run once").
    """
    if option.get("requires_healthcheck_ok") is True:
        return True
    if _NOTHING_NOW.match(str(option.get("effect") or "")):
        return True
    return bool(_REPAIR_THEN_RUN.search(str(option.get("label") or "")))


def agent_line(option: Mapping[str, Any] | None, key: str, payload: object = None) -> str:
    """The line keeping the agent's recommendation *key* and its reason beside a move (pure, #5662).

    The reason is ``payload.recommendation_reason`` when the agent recorded one, else the option's label.
    """
    reason = payload.get("recommendation_reason") if isinstance(payload, Mapping) else None
    text = " ".join(str(reason or (option or {}).get("label") or "").split()).rstrip(".")
    if len(text) > _MAX_AGENT_REASON_CHARS:
        text = text[: _MAX_AGENT_REASON_CHARS - 3].rstrip() + "..."
    return f"{AGENT_LEAD} {key}: {text}." if text else f"{AGENT_LEAD} {key}."


def runs_sample(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs the scenario on a sample (pure)."""
    from app.services.ctem_validation_scenario import _runs

    return _runs(option) and bool(_SAMPLE.search(_text(option)))


def unscored_sentence(types: Iterable[str]) -> str:
    """The sentence a run option's effect closes with while a check fails under OpenAEV scoring (pure, #6091).

    #6185: short, after the option's own words; the card's consequence line says which check and who repairs it.
    """
    del types
    return f"{UNSCORED_LEAD} see the first lines of the card."


def trailed_effect(effect: str, sentence: str) -> str:
    """*effect* closed by a platform *sentence*, within the effect cap, its closing sentences kept last (pure).

    #6185: the option's own words come first, never pushed behind a platform prefix; the platform's closing
    sentences (what a launch does not test, the partial-run line, a patch case rule) stay last. Only the
    option's own text is shortened, at a sentence end first, then on a word boundary.
    """
    from app.services.ctem_validation_scenario import _closing_tails, _keeps_guarded
    from app.services.decision_ask import CUT_MARK, MAX_EFFECT_CHARS, fit, fit_sentences

    effect = effect.strip()
    tail = next(iter(_closing_tails(effect)), "")
    body = effect[: len(effect) - len(tail)].strip() if tail else effect
    whole = " ".join(part for part in (body, sentence, tail) if part)
    if len(whole) <= MAX_EFFECT_CHARS:
        return whole
    if body.endswith(CUT_MARK):
        ends = [i for i, char in enumerate(body) if char in ".!?"]
        body = body[: ends[-1] + 1] if ends else ""
    room = MAX_EFFECT_CHARS - len(sentence) - len(tail) - (2 if tail else 1)
    if room > 0:
        kept = fit_sentences(body, room, _keeps_guarded) or (fit(body, room) if body else "")
        return " ".join(part for part in (kept, sentence, tail) if part)
    return fit(whole, MAX_EFFECT_CHARS)


def without_unscored(ask: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """*ask* with the :data:`UNSCORED_LEAD` sentence removed from every option's effect (pure, #6091).

    The card is completed from the agent's own effects, so every guard that reads an effect's first words
    (an unsafe step, a re-enable) sees them as the agent wrote them; :func:`apply_errors` writes it again.
    """
    if not ask or not isinstance(ask.get("options"), list):
        return ask
    options: list[Any] = []
    changed = False
    for option in ask["options"]:
        effect = option.get("effect") if isinstance(option, Mapping) else None
        if isinstance(effect, str) and _UNSCORED.search(effect.strip()):
            option = {**option, "effect": " ".join(_UNSCORED.sub(" ", effect.strip()).split())}
            changed = True
        options.append(option)
    return {**ask, "options": options} if changed else ask


def claims_verdict_elsewhere(text: object) -> bool:
    """Whether agent *text* reads the verdict outside OpenAEV scoring, in the EDR or an alert (pure, #6112)."""
    return bool(_READ_ELSEWHERE.search(str(text or "")))


def _covered_bounded(option: Mapping[str, Any], coverage: ScenarioCoverage | None, payload: object = None) -> bool:
    """Whether *option* plays named injects (:func:`option_scope`) a collector all answers (pure, #6171, #6280).

    A step only its findings answer does not count against it (#6665). An option that names no injects is
    covered only when such steps are all the scenario's error comes from.
    """
    if coverage is None:
        return False
    ids = option_scope(option, payload)
    if ids is None:
        return bool(coverage.findings_only()) and not coverage.uncovered()
    return coverage.knows(ids) and not coverage.uncovered(ids)


def _mark_unscored(
    options: list[Any],
    types: list[str],
    *,
    skip_claims: bool = False,
    coverage: ScenarioCoverage | None = None,
    declared: Mapping[str, str] | None = None,
    payload: object = None,
) -> list[Any]:
    """*options* with every option that runs closed by :func:`unscored_sentence` (pure, idempotent, #6091).

    #6185: the sentence follows the option's own words (:func:`trailed_effect`), never in front of them. With
    *skip_claims* (#6112), an option whose own text reads the verdict outside OpenAEV keeps its effect: the
    filing agent gets :data:`UNDECLARED_WARNING` instead of stacking both sentences. With *coverage* and a
    collector error alone (#6171), an option bounded to injects a collector answers, by its own ids or by the
    gate's *payload* (#6280), keeps it.
    An option *declared* read outside OpenAEV scoring (``verdict_source_by_option``) and an option that runs
    only after the repair (:func:`runs_after_repair`) keep their effect too (#6179).
    """
    from app.services.ctem_validation_scenario import _runs

    lead = unscored_sentence(types)
    collector_only = list(types) == [COLLECTOR_CHECK]
    out: list[Any] = []
    for option in options:
        if collector_only and isinstance(option, Mapping) and _covered_bounded(option, coverage, payload):
            out.append(option)
            continue
        if skip_claims and isinstance(option, Mapping) and claims_verdict_elsewhere(_agent_text(option)):
            out.append(option)
            continue
        if isinstance(option, Mapping) and (_option_source(option, declared or {}) or runs_after_repair(option)):
            out.append(option)
            continue
        if isinstance(option, Mapping) and _runs(option):
            effect = str(option.get("effect") or "").strip()
            option = {**option, "effect": trailed_effect(effect, lead)}
        out.append(option)
    return out


#: How a visible context line of the agent starts when it is a platform line, not the agent's subject (#6185).
_SUBJECT_SENTENCE = re.compile(r"^.*?[.!?](?=\s|$)")


def _platform_leads() -> tuple[str, ...]:
    from app.services import ctem_case_assets, ctem_control_measurement, ctem_validation_scenario
    from app.services import ctem_version_match as vm

    return (
        *_LEADS,
        vm.LINE_LEAD,
        vm.BLIND_LEAD,
        vm.BELOW_FIXED_LEAD,
        vm.NONE_BELOW_FIXED_LEAD,
        vm.EXPOSURE_LEAD,
        ctem_case_assets.LINE_LEAD,
        ctem_control_measurement.LINE_LEAD,
        ctem_validation_scenario.NOT_PLAYABLE_LEAD,
        ctem_validation_scenario.PARTIAL_LEAD,
        ctem_validation_scenario.OTHER_SCENARIO_LEAD,
        "Overlap:",  # A line the platform wrote on cards filed before #6381, never the agent's subject.
    )


def split_subject(rest: str) -> tuple[str, str]:
    """``(subject, remainder)``: the agent's first sentence of *rest* and the text without it (pure, #6185).

    The subject is the first sentence of the first line the platform did not write (what the decision is
    about); it leads the visible card, before any platform line. A text with no agent line has no subject.
    When that sentence is a question (the agent's own question, moved into the context when the platform asks
    its stock one, #5507), the first sentence of the agent's next line (why the decision is needed now) is
    part of the subject too, on its own line (#6211), so the cut of the card never drops it.
    """
    lines = str(rest or "").splitlines()
    subject: list[str] = []
    while len(subject) < 2:
        taken = _take_agent_sentence(lines)
        if taken is None:
            break
        sentence, lines, remainder = taken
        subject.append(sentence)
        if remainder or not sentence.endswith("?"):
            break
    return "\n".join(subject), "\n".join(lines).strip()


def _take_agent_sentence(lines: list[str]) -> tuple[str, list[str], str] | None:
    """``(sentence, lines without it, rest of its line)`` for the first agent line of *lines* (pure, #6211)."""
    leads = _platform_leads()
    for index, line in enumerate(lines):
        text = line.strip()
        if not text or text.startswith(leads):
            continue
        found = _SUBJECT_SENTENCE.match(text)
        sentence = found.group(0).strip() if found else text
        remainder = text[len(sentence) :].strip()
        return sentence, [*lines[:index], *([remainder] if remainder else []), *lines[index + 1 :]], remainder
    return None


def _subject_first(
    out: dict[str, Any], visible: str, rest: str, limit: int, keep: Any, under: str = ""
) -> dict[str, Any]:
    """*out* whose visible context is the agent's subject, then *visible*, then the rest (pure, #6185).

    *under* (the move bookkeeping) is kept under Full context only, after the agent's text.
    """
    from app.services.decision_ask import lead_full_context, lead_then_fit, with_full_context

    subject, remainder = split_subject(rest)
    head = f"{subject}\n{visible}" if subject else visible
    if not under:
        return lead_full_context(out, head, remainder, limit, keep=keep)
    led = dict(out)
    led["context"] = lead_then_fit(head, remainder, limit, keep=keep)
    whole = "\n".join(part for part in (head, remainder, under) if part.strip())
    return with_full_context(led, whole)


def add_warning(text: str) -> None:
    """Leave a write warning for the filing agent, read by :func:`take_warnings`."""
    _LAST_WARNINGS.set((*_LAST_WARNINGS.get(), text))


def take_warnings() -> list[str]:
    """The write warnings the card completion left for the filing agent in this task, cleared (#6185)."""
    found = list(_LAST_WARNINGS.get())
    _LAST_WARNINGS.set(())
    return found


def repair_cannot_clear(
    types: Iterable[str] | None, coverage: ScenarioCoverage | None, scope: list[str] | None = None
) -> bool:
    """Whether a collector repair cannot clear the failing check, from what the platform read (pure, #6185 fix 6).

    Only a security system collector error judged per inject (#6171): some enabled inject carries an expectation
    no collector answers, and either the collector ran recently (it is not broken) or every such expectation
    names security tool types the tenant never registered. Repairing the collector changes neither.
    #6280: judged on the injects of *scope* (the card's launch) when given.
    """
    if list(types or []) != [COLLECTOR_CHECK] or coverage is None:
        return False
    # #6665: a step only its findings answer fails the check too, and no repair changes that.
    uncovered = coverage.uncovered(scope, findings_only=True)
    if not uncovered:
        return False
    registered = {str(t).upper() for t in coverage.tenant.registered}
    return coverage.tenant.ran_recently() or all(u.scope and not set(u.scope) & registered for u in uncovered)


def repair_line(
    key: str, types: Iterable[str], coverage: ScenarioCoverage | None = None, scope: list[str] | None = None
) -> str:
    """The card line of a recommended option that runs only after a repair: what it is and who owns it (pure).

    #6185 fix 6. When the platform knows the repair cannot clear the check (:func:`repair_cannot_clear`), the
    line says so and names what does clear it: a launch leaving those injects out.
    """
    types = list(types)
    if repair_cannot_clear(types, coverage, scope):
        why = (
            "the collector itself ran recently"
            if coverage is not None and coverage.tenant.ran_recently()
            else "the failing expectations match no registered security tool"
        )
        if coverage is not None and not coverage.uncovered(scope):
            # #6665: only findings-only steps fail the check: running them is right, waiting is not.
            return (
                f"{UNREPAIRABLE_LEAD} option {key} waits for a collector repair, but the failing expectations match "
                "no registered security tool, so no repair changes what a run gives."
            )
        return (
            f"{UNREPAIRABLE_LEAD} option {key} waits for a collector repair, but {why}, so only a launch that "
            "leaves those injects out is scored."
        )
    names = ", ".join(_type_words(t) for t in types) or "unknown"
    owners: list[str] = []
    for kind in types:
        owner = _REPAIR_OWNERS.get(kind, _DEFAULT_REPAIR_OWNER)
        if owner not in owners:
            owners.append(owner)
    return (
        f"{REPAIR_LEAD} option {key} runs only once the {names} check passes in OpenAEV; "
        f"who repairs it: {' and '.join(owners) or _DEFAULT_REPAIR_OWNER}."
    )


def _waits_without_cleanup(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs nothing, waits for no repair and cleans nothing up (pure, #6185 fix 6)."""
    from app.services.ctem_validation_scenario import _intent, _runs

    return not _runs(option) and not runs_after_repair(option) and _intent(option) != "cleanup"


def _runs_nothing(option: Mapping[str, Any]) -> bool:
    from app.services.ctem_validation_scenario import _intent, _runs

    return not _runs(option) and _intent(option) in {"complete", "manual"}


def apply_errors(
    ask: Mapping[str, Any],
    types: list[str] | None,
    *,
    payload: object = None,
    reason: str = "",
    warnings: list[str] | None = None,
    move: bool = True,
    coverage: ScenarioCoverage | None = None,
    left_out: list[str] | None = None,
) -> dict[str, Any]:
    """*ask* with the healthcheck line first and its recommendation off the whole scope (pure, idempotent).

    The healthcheck line is re-written on every call: an existing one is removed first, so a re-completed
    card is unchanged and a healthcheck that recovered leaves no stale line (#5302 review). No failing type:
    *ask* as given, without that line. *types* ``None`` is a healthcheck that could not be read (#5507):
    the card leads with :data:`UNREAD_LINE` and the precondition recorded on *payload*, and the
    recommendation moves as for an error, since nothing says the run would be scored. A recommendation that does not run the whole scope stays (the agent
    already chose a sample, a custom set or no run). One that does moves onto the first sample option, else
    onto the first option that runs nothing and is no cleanup (a completion, a manual validation); with
    neither, the recommendation stays and the line says what the run gives.

    *reason* says why an unread healthcheck could not be read (#5552). *warnings* (no failing type) are
    the warnings of a healthcheck the agent recorded: listed first, the recommendation unchanged. A
    recommendation the platform moved is said in a :data:`MOVED_LEAD` line, kept while it holds.

    *move* False (#5643: an unread healthcheck whose cause is the platform's, :data:`NO_READER`) writes
    the lines and leaves the recommendation as written. A *payload* declaring a verdict source outside
    OpenAEV scoring (#5662) does the same, with a :data:`VERDICT_LEAD` line; a move writes an
    :data:`AGENT_LEAD` line with the agent's recommendation and reason.

    *coverage* (#6171) judges a security system collector error per inject: when it is the only failing
    check and every running option is bounded to injects a collector answers, the card reads as healthy.

    *left_out* (#6665, :func:`steps_left_out`) are the titles of the steps the launch does not run; they and the
    steps of *coverage* only their findings answer get their own lines (:func:`step_lines`) whatever the
    healthcheck says, counted instead of named when the names would push the agent's text off the card.
    """
    from app.services.ctem_validation_scenario import _MAX_CONTEXT_CHARS, _keeps_sentence, _runs
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(without_unscored(ask) or {})
    whole = full_context(out)
    rest = _without_healthcheck_line(whole)
    # #6280: the injects the launch plays; the line, the repair judgement and the move read only those.
    scope = card_scope(out.get("options"), payload)
    collector_failed = COLLECTOR_CHECK in (types or []) and coverage is not None and _runs_now(out.get("options"))
    findings = coverage.findings_only(scope) if collector_failed and coverage is not None else []
    # #6665: the collector error of this launch comes from steps only their findings answer: no fault to repair.
    explained = bool(findings) and coverage is not None and not coverage.uncovered(scope)
    if explained and types != [COLLECTOR_CHECK]:
        types = [t for t in types or [] if t != COLLECTOR_CHECK]
    read_only = [str(r.get("inject_title") or "") for r in findings]
    if types == [COLLECTOR_CHECK] and coverage is not None:
        running = [
            o for o in (out.get("options") or []) if isinstance(o, Mapping) and _runs(o) and not runs_after_repair(o)
        ]
        waits_for_repair = any(
            isinstance(o, Mapping) and runs_after_repair(o) for o in (out.get("options") or [])
        ) and repair_cannot_clear(types, coverage, scope)
        if running and all(_covered_bounded(o, coverage, payload) for o in running) and not waits_for_repair:
            # #6171: the injects the launch plays are all answered; the scenario-wide error is not this run's.
            # #6185 fix 6: kept while an option waits for a repair that cannot clear it, so the card says so.
            types = []

    def with_steps(head: str) -> tuple[str, str]:
        """*head* and the step lines, and the named lines kept under Full context when only counted (#6665)."""
        named = step_lines(left_out or [], read_only)
        full = "\n".join(part for part in (head, named) if part)
        room = _MAX_CONTEXT_CHARS - 1 - len(rest)
        if not named or len(full) <= room:
            return full, ""
        counted = step_lines(left_out or [], read_only, short=True)
        brief = "\n".join(part for part in (head, counted) if part)
        if len(brief) > room and len(full) - len(brief) <= _STEP_NAMES_ROOM:
            # The agent's text is cut whatever the form: a short list of names is worth its few characters.
            return full, ""
        return brief, named

    if types is not None and not types:
        head, named = with_steps(warning_line(warnings) if warnings else "")
        if head:
            return _subject_first(out, head, rest, _MAX_CONTEXT_CHARS, _keeps_sentence, named)
        if rest == whole:
            return out
        head, _, tail = rest.partition("\n")
        return lead_full_context(out, head, tail, _MAX_CONTEXT_CHARS, keep=_keeps_sentence)
    source = verdict_source(payload)
    # #6179: the per-option shape the agent writes; an option it names is declared, never undeclared.
    declared = option_verdict_sources(payload) if source == OPENAEV_SCORE else {}
    moved = _previous_move(whole, str(out.get("recommendation") or ""))
    options = [o for o in (out.get("options") or []) if isinstance(o, Mapping)]
    if moved is not None and source != OPENAEV_SCORE:
        # #5662: a move an earlier completion wrote before the gate declared its source is undone.
        out["recommendation"], moved = moved[0], None
    recommended = str(out.get("recommendation") or "")
    chosen = next((o for o in options if str(o.get("key")) == recommended), None)
    if (
        move
        and source == OPENAEV_SCORE
        and chosen is not None
        and runs_whole_scope(chosen)
        and not (explained and types == [COLLECTOR_CHECK])
        and not _option_source(chosen, declared)
        and not runs_after_repair(chosen)
    ):
        # #6209: first a run whose declared verdict source avoids the failing check, then the repair that clears
        # it; a sample or an option that runs nothing leaves the fault in place, so they come last.
        better = (
            next(
                (o for o in options if _runs(o) and _option_source(o, declared) and not runs_after_repair(o)),
                None,
            )
            or next(
                (
                    o
                    for o in options
                    if types and runs_after_repair(o) and not repair_cannot_clear(types, coverage, scope)
                ),
                None,
            )
            or next((o for o in options if runs_sample(o)), None)
            or next((o for o in options if _runs_nothing(o)), None)
        )
        if better is not None:
            out["recommendation"] = str(better.get("key"))
            moved = (recommended, str(better.get("key")))
    if (
        move
        and source == OPENAEV_SCORE
        and chosen is not None
        and out.get("recommendation") == recommended
        and runs_after_repair(chosen)
        and repair_cannot_clear(types, coverage, scope)
    ):
        # #6185 fix 6: never recommend a repair the platform knows cannot clear the check (#6171); prefer a run
        # bounded to injects a collector answers, else an option that runs nothing.
        better = next(
            (o for o in options if _runs(o) and not runs_after_repair(o) and _covered_bounded(o, coverage, payload)),
            None,
        ) or next((o for o in options if _waits_without_cleanup(o)), None)
        if better is not None:
            out["recommendation"] = str(better.get("key"))
            moved = (recommended, str(better.get("key")))
    per_option = [(str(o.get("key")), s) for o in options if (s := _option_source(o, declared))]
    # #6112: the agent wrote a verdict read outside OpenAEV without declaring verdict_source.
    undeclared = (
        bool(types)
        and source == OPENAEV_SCORE
        and (
            (not per_option and claims_verdict_elsewhere(rest))
            or any(claims_verdict_elsewhere(_agent_text(o)) and not _option_source(o, declared) for o in options)
        )
    )
    if undeclared:
        # #6185: a lint for the filing agent, never card prose for the person.
        add_warning(UNDECLARED_WARNING)
    if types and source == OPENAEV_SCORE and isinstance(out.get("options"), list):
        # #6091: a bounded run is unscored too; no run option promises a verdict the card says is lost.
        out["options"] = _mark_unscored(
            out["options"], types, skip_claims=undeclared, coverage=coverage, declared=declared, payload=payload
        )
    if types is None:
        head = unread_lines(payload, reason)
    elif explained and types == [COLLECTOR_CHECK]:
        head = ""  # #6665: kept for the repair line below; the steps' own line says the rest.
    else:
        head = healthcheck_line(types, coverage, scope)
    if types:
        # #6185 fix 6: a recommendation that waits for a repair says what it is and who owns it; a repair-first
        # option the platform moved off says why.
        origin = next((o for o in options if moved and str(o.get("key")) == moved[0]), None)
        current = next((o for o in options if str(o.get("key")) == str(out.get("recommendation") or "")), None)
        if origin is not None and runs_after_repair(origin):
            head = f"{head}\n{repair_line(str(origin.get('key')), types, coverage, scope)}"
        elif current is not None and runs_after_repair(current):
            head = f"{head}\n{repair_line(str(current.get('key')), types, coverage, scope)}"
    if source != OPENAEV_SCORE:
        head = f"{head}\n{verdict_line(source)}"
    else:
        for key, option_source in per_option:
            head = f"{head}\n{option_verdict_line(key, option_source)}"
    head, under = with_steps(head.strip())
    if moved is not None:
        # #6185: the move bookkeeping is under Full context, after the agent's own text.
        origin = next((o for o in options if str(o.get("key")) == moved[0]), None)
        because = (
            "the repair it waits for cannot clear the failing check"
            if origin is not None and runs_after_repair(origin)
            else "nothing says a run on the whole scope would be scored"
        )
        moves = f"{MOVED_LEAD} from {moved[0]} to {moved[1]}, because {because}."
        moves = f"{moves}\n{agent_line(origin, moved[0], payload)}"
        under = f"{under}\n{moves}" if under else moves
    return _subject_first(out, head, rest, _MAX_CONTEXT_CHARS, _keeps_sentence, under)


def _previous_move(context: str, recommendation: str) -> tuple[str, str] | None:
    """The move a previous completion wrote, while the card still recommends its target (pure)."""
    for line in str(context or "").splitlines():
        found = _MOVED.match(line.strip())
        if found and found.group(2).rstrip(",.") == recommendation:
            return found.group(1), recommendation
    return None


def _without_healthcheck_line(context: str) -> str:
    """*context* without the lines a previous :func:`apply_errors` wrote (pure)."""
    lines = str(context or "").splitlines()
    return "\n".join(line for line in lines if not line.strip().startswith(_LEADS)).strip()


def _unread(scenario_id: object, why: str) -> None:
    _LAST_UNREAD_REASON.set(why)
    logger.warning("CTEM validation: healthcheck of scenario %s not read: %s", scenario_id, why)


async def scenario_errors(db: AsyncSession, user_id: object, scenario_id: object) -> list[str] | None:
    """The healthcheck types in ``ERROR`` of OpenAEV scenario *scenario_id*, read as *user_id*.

    A tri-state (#5507): the failing types, ``[]`` for a healthy scenario, ``None`` when the healthcheck
    could not be read (no user, no OpenAEV access, an HTTP error, an empty answer, an exception), with a
    warning naming why. Never raises.
    """
    _LAST_UNREAD_REASON.set("")
    if not user_id or not scenario_id:
        _unread(scenario_id, NO_READER if not user_id else "no scenario id")
        return None
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds

    try:
        # release False: the work item write's transaction stays open under this read.
        cred = await _user_creds(db, str(user_id), "openaev", release=False)
        if cred is None:
            _unread(scenario_id, "no OpenAEV credentials for the item's user")
            return None
        base_url, headers = cred
        await _scope_like_the_tools(db, str(user_id), base_url, headers)
        resp, err = await _api(
            base_url, headers, "get", f"/api/scenarios/{scenario_id}/healthchecks", "scenario healthchecks"
        )
        if err or resp is None:
            _unread(scenario_id, f"HTTP error: {err or 'no response'}")
            return None
        if not resp.content:
            _unread(scenario_id, "empty answer")
            return None
        return failing_types(resp.json())
    except Exception as exc:  # the card is written whatever OpenAEV answers
        _LAST_UNREAD_REASON.set(f"exception {type(exc).__name__}")
        logger.warning("CTEM validation: healthcheck of scenario %s not read: exception", scenario_id, exc_info=True)
        return None


async def scenario_injects(db: AsyncSession, user_id: object, scenario_id: object) -> list[Any] | None:
    """The injects of OpenAEV scenario *scenario_id*, read as *user_id*; ``None`` when not read (#6665). Never raises."""
    if not user_id or not scenario_id:
        return None
    from app.integrations.providers.openaev._common import _api
    from app.services.ctem_metrics_collector import _user_creds

    try:
        cred = await _user_creds(db, str(user_id), "openaev", release=False)
        if cred is None:
            return None
        base_url, headers = cred
        await _scope_like_the_tools(db, str(user_id), base_url, headers)
        resp, err = await _api(base_url, headers, "get", f"/api/scenarios/{scenario_id}/injects", "injects coverage")
        if err or resp is None or not resp.content:
            return None
        data = resp.json()
        items = data.get("content") if isinstance(data, Mapping) else data
        return [r for r in items if isinstance(r, Mapping)] if isinstance(items, list) else None
    except Exception:  # the card is written whatever OpenAEV answers
        logger.info("CTEM validation: injects of scenario %s not read", scenario_id, exc_info=True)
        return None


async def scenario_coverage(db: AsyncSession, user_id: object, rows: list[Any] | None) -> ScenarioCoverage | None:
    """The scenario's injects *rows* (:func:`scenario_injects`) and the tenant's collector coverage (#6171).

    ``None`` when either cannot be read: the card then judges the scenario-wide healthcheck as before.
    Never raises.
    """
    if not user_id or rows is None:
        return None
    from app.integrations.providers.openaev.expectation_coverage import read_tenant_coverage
    from app.services.ctem_metrics_collector import _user_creds

    try:
        cred = await _user_creds(db, str(user_id), "openaev", release=False)
        if cred is None:
            return None
        base_url, headers = cred
        await _scope_like_the_tools(db, str(user_id), base_url, headers)
        tenant = await read_tenant_coverage(base_url, headers)
        return ScenarioCoverage(rows=rows, tenant=tenant) if tenant is not None else None
    except Exception:  # the card is written whatever OpenAEV answers
        logger.info("CTEM validation: collector coverage not read", exc_info=True)
        return None


async def _scope_like_the_tools(db: AsyncSession, user_id: str, base_url: str, headers: Any) -> None:
    """Scope *headers* to the OpenAEV tenant the agent's tools use (#5552).

    The agent's ``manage_openaev_scenario`` routes ``/api/scenarios/...`` to the tenant twin of the
    integration's Tenant field, else of the tenant chosen from the caller's memberships
    (``PlatformCapabilities``). The collector headers carried no resolver, so the platform read the
    legacy unscoped path: on a multi-tenant OpenAEV the scenario of another tenant than the default
    one answered an error there while the agent's read succeeded. Never raises: unscoped stays the
    fallback.
    """
    if getattr(headers, "tenant_scope", None) is not None:
        return
    try:
        from app.integrations.providers.openaev._common import PlatformCapabilities

        tenant = await _configured_tenant(db, user_id)
        headers.tenant_scope = PlatformCapabilities(base_url, headers, configured_tenant_id=tenant)
    except Exception:  # unscoped is the read of #5302
        logger.info("CTEM validation: healthcheck read left unscoped", exc_info=True)


async def _configured_tenant(db: AsyncSession, user_id: str) -> str:
    """The Tenant field of the OpenAEV integration :func:`_user_creds` picks for *user_id*, or ``""``."""
    from sqlalchemy import case, select

    from app.api.v1.helpers import integration_visible_filter
    from app.models.integration import Integration
    from app.services.integration_tools import _get_extra_config_value

    found = await db.execute(
        select(Integration.id)
        .where(
            Integration.provider == "openaev",
            # access_restricted: honoured - a restricted row serves its grantees only.
            Integration.is_company_managed.is_(True),
            await integration_visible_filter(db, user_id),
        )
        .order_by(case((Integration.auth_type == "platform_managed", 0), else_=1), Integration.created_at)
        .limit(1)
    )
    integration_id = found.scalars().first()
    if integration_id is None:
        return ""
    return str(await _get_extra_config_value(db, str(integration_id), "tenant_id") or "").strip()
