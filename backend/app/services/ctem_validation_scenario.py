# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the OpenAEV scenario of a case, its playability and the validation gate card (#2468).

The validation step builds (or adopts) an OpenAEV scenario that emulates the
threat. A scenario whose techniques have no enabled inject carrying a payload
tests nothing of the threat: launching it proves nothing. The orchestrator
records the scenario on the case with what it read (techniques of the package,
techniques with at least one enabled payload inject, what the playable injects
test), and the platform states it on the ``ctem.validation.non_readonly`` card:

- :func:`record_scenario`: one ``scenario`` event on the case (``to`` the
  scenario id, ``reason`` its name, ``evidence`` its OpenAEV page, ``from`` the
  playability figures); the same scenario again writes nothing;
- :func:`scenario_of` / :func:`scenario_for`: the newest scenario, and the case
  page's ``scenario`` (link and figures), name and link to an OpenAEV reader only;
- :func:`complete_gate_ask`: the validation card keyed by the case carries the
  scenario and the threat package in ``links``. A scenario playable in part (#4817:
  at least one playable technique, some untested) keeps a launch of the playable
  part, says what it will not test, and offers the completion only while one can
  still add a payload; techniques no scoped platform can run never count against
  playability. A scenario with no playable technique opens with "Scenario not
  playable" and offers the three options below instead of a launch, whatever the
  agent wrote; the recommendation is never the cleanup by fallback; on a patch (upgrade) case,
  which validation evidence never closes, every agent option but a plain launch
  is kept in its order, each saying whether its pass closes the case (a version
  read or remediation evidence closes it, a cleanup or a validation does not),
  one that closes it is recommended, and a stock option is added only for an
  intent the agent did not cover, within the card's option cap (#2683, #2749,
  the #2461 rule). A gate whose work item payload marks it a re-test of one existing atomic test
  (``validation_scope: "atomic"``, set by the loop) launches no scenario: it keeps the agent's
  question, context, options and recommendation, and only gains the links (#4913). A scoped gate (#6101:
  ``validation_scope`` ``steps`` or ``build``, a non-empty ``planned_steps``, ``retest_ids`` or
  ``approved_inject_ids`` on its payload, or an ``approved_inject_ids`` sent as an empty list while no option
  runs the scenario; never inferred from option wording alone) keeps the agent's question,
  options and recommendation too: it gains the links and the partial or not-playable line in its context,
  never a stock launch, manual validation, cleanup or case-wide overlap lead; an option of it that runs
  injects keeps the unsafe-step and re-enable confirmations (#5091, #6026).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.ctem.core.card_leads import NOT_PLAYABLE_LEAD, OTHER_SCENARIO_LEAD, PARTIAL_LEAD, has_lead

logger = logging.getLogger(__name__)

#: The case history kind of the scenario record.
SCENARIO_KIND = "scenario"
#: The validation provider whose simulations run the case scenario (#4817).
SCENARIO_PROVIDER = "openaev"
#: The payload key, and its value, of a validation gate that re-runs or reads one existing atomic test (#4913):
#: no scenario runs, so the scenario's playability never rewrites its card. Set by the loop, never read from wording.
ATOMIC_SCOPE_KEY = "validation_scope"
ATOMIC_SCOPE = "atomic"
#: The values of that key declaring a scoped gate (#6101): ``steps`` re-tests named steps or injects, ``build``
#: only builds or prepares steps. Its card keeps the agent's question, options and recommendation, gains the
#: links and the partial or not-playable line in its context, never a stock launch, cleanup or overlap lead.
BUILD_SCOPE = "build"
SCOPED_SCOPES = frozenset({"steps", BUILD_SCOPE})
#: The payload lists that scope a gate to named steps or re-tests when non-empty (#6101).
_SCOPING_LISTS = ("planned_steps", "retest_ids")
#: The payload key of a validation gate naming the inject ids its plan presented (#5431): an in-place case launch
#: runs only those, enabling the approved ones built disabled for safety for that launch, and refuses any other.
APPROVED_INJECTS_KEY = "approved_inject_ids"
#: The payload key of a validation gate recording the activation of every inject of its scenario when it was filed
#: (#5482): an inject filed disabled and found enabled at the launch was enabled out of band and is left disabled.
FILED_ACTIVATIONS_KEY = "filed_inject_activations"
#: The payload key of a validation gate recording, for every inject of its scenario disabled for safety when it
#: was filed, the payload it carried then (#6026): ``{inject id: {contract, content}}``. A launch never enables
#: such an inject while its payload is unchanged: a cleanup command added alone does not make it safe.
SAFETY_FINGERPRINTS_KEY = "safety_disabled_fingerprints"
#: The payload key of a validation gate naming the OpenAEV scenario it re-tests (#5639): on a merged case the newest
#: ``scenario`` event may belong to another threat, so the card, its links and its healthcheck read this one.
SCENARIO_ID_KEY = "validation_scenario_id"
#: The question of a card whose scenario is not playable: none of its options launches it (#2468).
NOT_PLAYABLE_QUESTION = "The scenario cannot test this threat: how should the case be validated?"
_MAX_CONTEXT_CHARS = 800
#: The playable tests a scenario event keeps, in whole items only (#4842): never cut inside a test.
_MAX_TESTS_CHARS = 2000
#: The ``from`` column of a case event holds at most this many characters.
_MAX_FIGURES_CHARS = 300
#: What separates the scenario name from its playable tests in the ``reason`` of a scenario event (#4842).
_TESTS_MARK = "\nPlayable tests: "
#: What opens the reasons of the untested techniques no scoped platform can run, after the name and the tests
#: in the ``reason`` of a scenario event: one ``ids: reason`` line per reason, kept whole (#5075).
_WHY_MARK = "\nNot runnable:\n"
#: What opens the reasons of the techniques whose inject carries a payload but was disabled for safety (#5093),
#: after the reasons of :data:`_WHY_MARK`: one ``ids: reason`` line per reason, kept whole.
_DISABLED_MARK = "\nDisabled for safety:\n"
#: What opens the steps the scenario-creator step judged unsafe as built (#5091), last in the ``reason`` of a
#: scenario event: one ``step: reason`` line per step.
_UNSAFE_MARK = "\nUnsafe as built:\n"
#: A scenario records at most this many unsafe steps; a launch names at most :data:`_LINE_UNSAFE` of them.
_MAX_UNSAFE_STEPS = 10
_LINE_UNSAFE = 3
#: The fewest characters of an option's own text a guarded effect keeps as a marked prefix, when not one of its
#: sentences fits between the unsafe-step warning and the closing sentence (#5104).
_MIN_GUARDED_BODY = 40
#: An unsafe step is named in at most this many characters.
_MAX_STEP_CHARS = 60
#: One reason is kept up to this many characters, cut on a word with the cut mark beyond (#5075).
_MAX_REASON_CHARS = 300
#: The not-playable line names at most this many tests, in at most this many characters, then "and K more".
_LINE_TESTS = 3
_LINE_TESTS_CHARS = 200
#: The remediation kinds of a patch case: a version fix, proven by remediation evidence only, never a
#: validation (#2683). ``patch`` is the same version proof as ``upgrade`` (#2970).
PATCH_KINDS: frozenset[str] = frozenset({"upgrade", "patch"})
#: What the validation options of a patch case say of their pass (#2683, the #2461 rule).
PATCH_NOT_CLOSING = "; its pass does not close the case: a patch case closes on remediation evidence only."
#: What a kept remediation option of a patch case says of its pass when the agent did not say it.
PATCH_CLOSING = " Its pass closes the case."
#: What an agent option of a patch case that is no remediation evidence says when the agent did not say it.
PATCH_AGENT_NOT_CLOSING = " Its pass does not close the case: a patch case closes on remediation evidence only."
#: What a cleanup option of a patch case says: it runs no validation (#2749).
PATCH_CLEANUP = " No validation runs: this does not close the case."
#: "build" as the noun of an installed build (#4908): the installed build, a build check, read or report, or
#: the object right after a read ("Reads the Office build"). Never the verb of a completion ("builds
#: payloads", "Records the gaps and builds payloads"): the read must sit at most two words before the noun.
_BUILD_NOUN = (
    r"\binstalled\s+(?:\w+\s+)?builds?\b"
    r"|\bbuilds?\s+(?:check|checks|read|reads|reading|readings|inventory|report|reports)\b"
    r"|\b(?:read|reads|reading|report|reports|reporting|record|records)\s+"
    r"(?:\w+\s+){0,2}?builds?\b(?!\s+(?:\w+\s+)?payloads?\b)"
)
#: An option that brings remediation evidence on a patch case: a version read, installed, reported or checked (#2749).
_REMEDIATION = re.compile(
    r"\bremediation evidence\b"
    r"|\b(?:installed|fixed|product|running|patched|software)\s+(?:\w+\s+)?versions?\b"
    r"|\bversions?\s+(?:check|checks|read|reading|readings|report|reports)\b"
    r"|\b(?:read|reads|reading|report|reports|reporting|record|records|check|checks|checking)\b[^.;]{0,60}\bversions?\b"
    # #4908: a read of the installed build is the same version read. "build" is read as the noun only (the
    # installed build, a build check or number, the object right after a read): never the verb of "builds
    # payloads", which is a completion.
    r"|" + _BUILD_NOUN,
    re.I,
)
#: What an option does when it reads the installed version or build (#4908): the version-check intent, read
#: from its key and label, whatever closure words the agent wrote (never the platform's own outcome sentence).
_VERSION_READ = re.compile(
    r"\b(?:installed|fixed|product|running|patched|software)\s+(?:\w+\s+)?versions?\b"
    r"|\bversions?\s+(?:check|checks|read|reads|reading|readings|inventory|report|reports)\b"
    r"|\b(?:read|reads|reading|report|reports|reporting|record|records|check|checks|checking)\b[^.;]{0,60}"
    r"\bversions?\b"
    r"|" + _BUILD_NOUN,
    re.I,
)
#: A read that reached part of its scope, written in its note ("reached 1 of 6 endpoints", #4908). The count
#: follows wording that states reach: a result count ("4 of 6 endpoints are on the fixed build") is no partial read.
_PARTIAL_READ = re.compile(
    r"\b(?:reached|reaches|reaching|answered|responded|covered|covers|covering|read|reads|reading|reporting)"
    r"\s+(?:only\s+)?(\d{1,6})\s*(?:\s(?:of|out of)\s|/)\s*(\d{1,6})\s+(?:in\s+scope\s+)?"
    r"(?:endpoints?|assets?|hosts?|devices?|machines?|agents?)\b",
    re.I,
)
#: The intent of an option, read from its key and label (#2749): a cleanup, a manual validation, a completion.
_CLEANUP = re.compile(r"\b(?:reject|rejects|clean|cleanup|do not run|don't run|discard|abandon)\b", re.I)
_MANUAL = re.compile(r"\b(?:manual|manually|by hand)\b", re.I)
_COMPLETE = re.compile(r"\b(?:complete|completes|completion|build|builds|payloads?)\b", re.I)
#: A plain launch of the scenario: kept on every validation card, a not-playable one included (#5322).
_LAUNCH = re.compile(r"^\s*(?:launch|run|play|start)\b", re.I)
#: An option that runs the scenario in any wording, read from its label and effect (#5091): "Swap in decoys,
#: then validate", "Use local-only versions", "Validate the 6 safe steps only". A cleanup, a manual validation,
#: a completion and a version read never count.
_RUNS = re.compile(
    r"\b(?:launch|launches|run|runs|play|plays|start|starts|validate|validates|execute|executes|swap|swaps"
    r"|replace|replaces|emulate|emulates)\b",
    re.I,
)
#: A run verb a negation turns off (#5162): "Nothing runs", "no test is launched", "does not run", "never
#: starts", "without running". Removed from an option's text before :data:`_RUNS` reads it.
_NEGATED_RUN = re.compile(
    r"\b(?:nothing|none|no\s+\w+(?:\s+(?:is|are|gets|get))?|not|never|without|don't|doesn't|won't)\s+"
    r"(?:(?:be|being|get|gets|\w+ly)\s+)?"
    r"(?:launch\w*|run\w*|play\w*|start\w*|validat\w*|execut\w*|swap\w*|replac\w*|emulat\w*)\b",
    re.I,
)
#: The suffix :func:`_unsafe_steps` writes on a step whose inject is disabled for safety (#5162): it never runs.
#: Only the structured ``disabled: true`` / ``enabled: false`` flag writes it; a "(disabled ...)" the agent wrote
#: at the end of a step name is removed first (:data:`_FREE_DISABLED`), so wording alone never drops a step from
#: the guard (fails closed).
_DISABLED_SUFFIX = " (disabled)"
_FREE_DISABLED = re.compile(r"\s*\(\s*disabled\b[^)]*\)\s*$", re.I)
#: The intent each stock not-playable option carries, by its key in :data:`NOT_PLAYABLE_OPTIONS`.
_STOCK_INTENT = {"A": "complete", "B": "manual", "C": "cleanup", "L": "launch", "R": "launch"}
#: Which stock option a card short of room keeps first (#4587): the exit that stops and cleans up, then the
#: manual validation, then the completion that builds payloads, the least needed on a not-playable card.
_STOCK_NEED = {"L": -1, "V": 0, "C": 1, "R": 1.5, "B": 2, "A": 3}
#: A letter an agent put before its label (``(C) Do not run``, ``B. Validate``): keys are rewritten by position.
_LETTER_PREFIX = re.compile(r"^\s*(?:\(?[A-H]\)|[A-H][.:)])\s+")
#: A sentence a shortened text keeps first: a figure, a request to the person deciding (#2749), or a blocker
#: naming the collector, the healthcheck, a precondition, unscored results or an ERROR (#5507).
_KEEP_SENTENCE = re.compile(
    r"\d|\?|\b(?:please|give|tell|confirm|provide|state|explain|reply|answer|choose)\b"
    r"|\b(?:collectors?|healthchecks?|preconditions?|unscored)\b|\bERROR\b",
    re.I,
)
#: Characters of a raw list a person should not read in the not-playable line (#2683).
_RAW_LIST = re.compile(r"[\[\]{}\"]")
#: ``playable/total[/incompatible][-disabled][+c][|tests][|inc=...;miss=...;dis=...]``, the ``from`` value of a
#: scenario event (#4817: the incompatible count, ``+c`` once a completion ran, the untested technique ids;
#: #5093: the count and ids of the techniques disabled for safety).
_FIGURES = re.compile(r"^(\d{1,4})/(\d{1,4})(?:/(\d{1,4}))?(?:-(\d{1,4}))?(\+c)?(?:\|([^|]*))?(?:\|(.*))?$", re.S)
#: A MITRE ATT&CK technique id (#4817).
_TECHNIQUE = re.compile(r"^T\d{4}(?:\.\d{3})?$")
#: The technique ids a step's title names (#6590).
_TECHNIQUE_IN_TEXT = re.compile(r"\bT\d{4}(?:\.\d{3})?\b")
#: A CVE id, which a caller lists as not tested when no template covers it (#1458), kept as given (#5574).
_CVE = re.compile(r"^CVE-\d{4}-\d+$", re.I)
#: The ``from`` column of a case event holds at most this many characters.
_MAX_FIGURES_CHARS = 300
#: The question of a card whose scenario is playable in part: the launch of the playable part is kept (#4817).
PARTIAL_QUESTION = "The scenario tests part of the threat: how should the case be validated?"
#: What a partial launch says it is (#4817): never a full validation of the threat.
PARTIAL_RUN = "A run validates only the playable part, never the whole threat."
#: The stock run of a scenario that is not playable (#5322): validation is advice, never a block, so the card
#: always offers a run of the scenario as it stands (placeholders, the operator's own edits in OpenAEV included).
RUN_AS_IS_LABEL = "Run the scenario as it is"
#: What :data:`RUN_AS_IS_LABEL` does, before the untested part :func:`_launch_effect` adds (#5322).
RUN_AS_IS_EFFECT = (
    "Launch the scenario in OpenAEV as it stands now; a placeholder step tests nothing. The operator may "
    "complete it by hand in OpenAEV before running."
)
#: An OpenAEV scenario page, with or without the tenant segment.
_SCENARIO_URL = re.compile(
    r"^https?://[^\s/?#]+(?:/[A-Za-z0-9._-]+)*/scenarios/([0-9a-fA-F-]{36})(?:/[A-Za-z0-9._-]*)?$"
)

#: The options of a card whose scenario is not playable (#2468); the run as it is is added beside them (#5322).
NOT_PLAYABLE_OPTIONS: tuple[dict[str, str], ...] = (
    {
        "key": "A",
        "label": "Complete the scenario, then validate",
        "effect": (
            "The OpenAEV Payload Creator builds payloads for exactly the techniques that have none; "
            "a new validation gate follows with the completed scenario."
        ),
    },
    {
        "key": "B",
        "label": "Validate manually",
        "effect": "A person tests the threat outside this scenario and records the result on the case.",
    },
    {
        "key": "C",
        "label": "Reject and clean up",
        "effect": (
            "No validation: delete the scenario, set its arsenal actions UNVERIFIED, turn the coverage's auto "
            "enrichment off, keep the Grouping."
        ),
    },
)

#: The option a not-playable card of a patch case offers when no option closes it (#2970): the version
#: read-back that proves the fix, passive, recommended over building exploitation payloads.
VERSION_CHECK_OPTION: dict[str, str] = {
    "key": "V",
    "label": "Read-only version check",
    "effect": (
        "Read the installed version on every in-scope endpoint and compare it with the fixed build; "
        "nothing is exploited. Its pass closes the case."
    ),
}
#: The effect of :data:`VERSION_CHECK_OPTION` when the case records that the last read-only version check did not
#: complete since the last remediation change (#4590): offered, never recommended, its blocker named.
VERSION_CHECK_FAILED_EFFECT = (
    "The last read-only version check on this case did not complete; a new read reaches only the endpoints "
    "whose agent answers. Nothing is exploited. Its pass closes the case."
)
#: A validation result that says nothing ran yet: a check written ``pending`` is no executed check (#4590).
_PENDING_RESULT = "pending"
#: The stored result of a pass that proves nothing (``ctem_case_loop.record_validation``, #1692).
_INCONCLUSIVE_RESULT = "inconclusive"


def _int(value: object) -> int | None:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def playability(total: int, playable: int, incompatible: int = 0, disabled: int = 0) -> dict[str, Any]:
    """``{techniques_total, techniques_playable, techniques_missing, techniques_incompatible,
    techniques_disabled, techniques_missing_emulable, playable}`` (pure).

    Playable when every technique the scoped platforms can emulate has an enabled inject carrying a
    payload (#4817): *incompatible* techniques (no scoped platform can run them, Linux-only techniques on
    Windows targets) are never counted against it. A scenario with no playable technique never is.
    *disabled* (#5093): techniques whose inject carries a payload but was disabled for safety; they are
    untested, never counted as without a payload.
    """
    total = max(int(total), 0)
    playable = min(max(int(playable), 0), total)
    incompatible = min(max(int(incompatible), 0), total - playable)
    disabled = min(max(int(disabled), 0), total - playable - incompatible)
    emulable_missing = total - playable - incompatible - disabled
    out: dict[str, Any] = {
        "techniques_total": total,
        "techniques_playable": playable,
        "techniques_missing": total - playable,
        "techniques_incompatible": incompatible,
        "techniques_missing_emulable": emulable_missing,
        "playable": total > 0 and playable > 0 and emulable_missing == 0 and disabled == 0,
    }
    if disabled:
        # A scenario with no technique disabled for safety keeps its figures as before #5093.
        out["techniques_disabled"] = disabled
    return out


def _technique_ids(raw: object, field: str) -> list[str]:
    """The technique ids of *raw* (a list, or a comma-separated text), deduplicated in order (#4817)."""
    from app.services import ctem_cases as rules

    if raw is None or raw == "":
        return []
    items = raw.split(",") if isinstance(raw, str) else raw if isinstance(raw, list) else None
    if items is None:
        raise rules.CaseRuleError(f"scenario.{field} must be a list of ATT&CK technique ids (T1059.004)")
    ids: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            # #5075: a technique given as ``{id, reason}`` carries its own reason.
            item = item.get("id") or item.get("technique_id")
        value = str(item or "").strip().upper()
        if not value:
            continue
        if not _TECHNIQUE.match(value):
            raise rules.CaseRuleError(f"scenario.{field}: {value[:40]!r} is no ATT&CK technique id (T1059.004)")
        if value not in ids:
            ids.append(value)
    return ids


def _gap_segment(incompatible: list[str], missing: list[str], disabled: list[str] | None = None) -> str:
    parts = []
    if incompatible:
        parts.append("inc=" + ",".join(incompatible))
    if missing:
        parts.append("miss=" + ",".join(missing))
    if disabled:
        parts.append("dis=" + ",".join(disabled))
    return ";".join(parts)


def _one_line(raw: object) -> str:
    return " ".join(str(raw or "").split())


def _own_reasons(raw: object) -> dict[str, str]:
    """The reason each technique given as ``{id, reason}`` carries, by technique id (pure, #5075)."""
    out: dict[str, str] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, Mapping):
            continue
        technique = str(item.get("id") or item.get("technique_id") or "").strip().upper()
        why = _one_line(item.get("reason"))
        if technique and why and technique not in out:
            out[technique] = why
    return out


def _reason_groups(ids: list[str], own: Mapping[str, str], shared: str) -> list[tuple[str, list[str]]]:
    """``(reason, ids)`` per reason, in the order of *ids* (pure, #5075).

    A technique's own reason first, else the reason shared by every incompatible technique; a technique
    with neither is in no group. Each reason is kept whole up to :data:`_MAX_REASON_CHARS`, then cut on a
    word with the cut mark, never silently. A shared reason with no id recorded is one group without ids.
    """
    from app.services.decision_ask import fit

    groups: dict[str, list[str]] = {}
    for technique in ids:
        why = own.get(technique) or shared
        if why:
            groups.setdefault(why, []).append(technique)
    if shared and not ids:
        groups[shared] = []
    return [(fit(why, _MAX_REASON_CHARS), techniques) for why, techniques in groups.items()]


def _unsafe_steps(raw: object) -> list[tuple[str, str]]:
    """The ``(step, reason)`` of each step the scenario-creator step judged unsafe as built (pure, #5091).

    *raw* is a list of ``{step, reason}`` (``inject_id`` or ``name`` stand for the step) or of step names;
    each step is named on one line, at most :data:`_MAX_UNSAFE_STEPS` of them. A step whose inject is disabled
    for safety (``disabled: true`` or ``enabled: false``, #5162) is named with :data:`_DISABLED_SUFFIX`: it
    stays on the record but never runs, so no option is guarded for it. The flag is the only signal: a
    "(disabled ...)" written at the end of the step name is removed, and the step stays guarded.
    """
    from app.services import ctem_cases as rules
    from app.services.decision_ask import fit

    if raw is None or raw == "":
        return []
    if not isinstance(raw, list):
        raise rules.CaseRuleError(
            "scenario.unsafe_steps must be a list of {step, reason}: the inject judged unsafe as built and why"
        )
    out: list[tuple[str, str]] = []
    for item in raw:
        off = False
        if isinstance(item, Mapping):
            step = _one_line(item.get("step") or item.get("name") or item.get("inject_id"))
            why = _one_line(item.get("reason"))
            off = item.get("disabled") is True or item.get("enabled") is False
        else:
            step, why = _one_line(item), ""
        # The step and its reason are written "step: reason" on one line: the step never holds that separator.
        step = _FREE_DISABLED.sub("", step.replace(": ", " ")).strip()
        if off and step:
            step = fit(step, _MAX_STEP_CHARS - len(_DISABLED_SUFFIX)) + _DISABLED_SUFFIX
        step = fit(step, _MAX_STEP_CHARS)
        if step and all(step != known for known, _ in out):
            out.append((step, fit(why, _MAX_REASON_CHARS) if why else ""))
    return out[:_MAX_UNSAFE_STEPS]


def _unsafe_text(steps: list[tuple[str, str]]) -> str:
    return "\n".join(f"{step}: {why}" if why else step for step, why in steps)


def _parse_unsafe(text: str) -> list[dict[str, str]]:
    """The ``{step, reason}`` lines :func:`_unsafe_text` wrote (pure, #5091)."""
    steps: list[dict[str, str]] = []
    for line in text.split("\n"):
        step, colon, why = line.partition(": ")
        step = step.strip() if colon else line.strip()
        if step:
            steps.append({"step": step, "reason": why.strip() if colon else ""})
    return steps


def _why_text(groups: list[tuple[str, list[str]]]) -> str:
    return "\n".join(f"{', '.join(ids)}: {why}" if ids else why for why, ids in groups)


def _parse_why(text: str) -> list[dict[str, Any]]:
    """The ``{reason, ids}`` groups :func:`_why_text` wrote (pure, #5075)."""
    groups: list[dict[str, Any]] = []
    for line in text.split("\n"):
        head, colon, rest = line.partition(": ")
        ids = [part.strip() for part in head.split(",")] if colon else []
        if ids and all(_TECHNIQUE.match(part) for part in ids):
            why = rest.strip()
        else:
            ids, why = [], line.strip()
        if why:
            groups.append({"reason": why, "ids": ids})
    return groups


def _parse_gap(raw: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {"incompatible_ids": [], "missing_ids": [], "disabled_ids": [], "incompatible_reason": None}
    for part in str(raw or "").split(";"):
        name, _, value = part.partition("=")
        if name == "inc":
            out["incompatible_ids"] = [v for v in value.split(",") if v]
        elif name == "miss":
            out["missing_ids"] = [v for v in value.split(",") if v]
        elif name == "dis":
            out["disabled_ids"] = [v for v in value.split(",") if v]
        elif name == "why":
            out["incompatible_reason"] = value.strip() or None
    return out


def record_scenario(
    db: AsyncSession,
    case: Any,
    scenario: object,
    previous: Mapping[str, Any] | None = None,
    *,
    actor: str,
    now: datetime | None = None,
) -> Any:
    """Attach the OpenAEV scenario of the validation to the case (#2468). The caller commits.

    *scenario* is ``{scenario_id, name, url, techniques_total, techniques_playable, playable_tests}``:
    the scenario id, its name, its OpenAEV page (the tenant segment included on a
    tenant-scoped OpenAEV), the techniques of the package and how many have an
    enabled inject carrying a payload, and what the playable injects test. The same
    scenario with the same figures again writes nothing; never moves the case state.
    """
    from app.services import ctem_case_loop as loop
    from app.services import ctem_cases as rules

    if not isinstance(scenario, dict):
        raise rules.CaseRuleError(
            "scenario must be an object with scenario_id, name, url, techniques_total and techniques_playable"
        )
    try:
        scenario_id = str(uuid.UUID(str(scenario.get("scenario_id") or "").strip()))
    except ValueError:
        raise rules.CaseRuleError("scenario.scenario_id must be the OpenAEV scenario id (its UUID)") from None
    url = str(scenario.get("url") or "").strip()
    found = _SCENARIO_URL.match(url) if url else None
    if url and (found is None or found.group(1).lower() != scenario_id.lower()):
        raise rules.CaseRuleError(
            "scenario.url must be the OpenAEV page of that scenario (.../scenarios/ then its id, the tenant "
            "segment included on a tenant-scoped OpenAEV)"
        )
    total = _int(scenario.get("techniques_total"))
    playable = _int(scenario.get("techniques_playable"))
    if total is None or playable is None or playable > total:
        raise rules.CaseRuleError(
            "scenario.techniques_total and scenario.techniques_playable are counts read from the scenario: the "
            "techniques of the package, and those with at least one enabled inject carrying a payload"
        )
    # #4817: the techniques no scoped platform can emulate, and the emulable ones still without a payload.
    incompatible_ids = _technique_ids(scenario.get("incompatible_techniques"), "incompatible_techniques")
    missing_ids = _technique_ids(scenario.get("missing_techniques"), "missing_techniques")
    incompatible = _int(scenario.get("techniques_incompatible"))
    incompatible = len(incompatible_ids) if incompatible is None else incompatible
    if incompatible < len(incompatible_ids) or playable + incompatible > total:
        raise rules.CaseRuleError(
            "scenario.techniques_incompatible counts the techniques no scoped platform can emulate: at least "
            "the ids of incompatible_techniques, and with techniques_playable at most techniques_total"
        )
    if set(incompatible_ids) & set(missing_ids):
        raise rules.CaseRuleError("a technique is either incompatible with the scoped platforms or missing, not both")
    # #5093: a technique whose inject carries a payload but was disabled for safety is its own category.
    disabled_ids = _technique_ids(scenario.get("disabled_techniques"), "disabled_techniques")
    if set(disabled_ids) & (set(missing_ids) | set(incompatible_ids)):
        raise rules.CaseRuleError(
            "a technique disabled for safety (disabled_techniques) is neither missing nor incompatible: list it once"
        )
    disabled = _int(scenario.get("techniques_disabled"))
    disabled = len(disabled_ids) if disabled is None else disabled
    if disabled < len(disabled_ids) or playable + incompatible + disabled > total:
        raise rules.CaseRuleError(
            "scenario.techniques_disabled counts the techniques whose inject was disabled for safety: at least "
            "the ids of disabled_techniques, and with techniques_playable and techniques_incompatible at most "
            "techniques_total"
        )
    # #5075: each reason is kept whole in the event's reason, never cut into the 300-character figures.
    groups = _reason_groups(
        incompatible_ids,
        _own_reasons(scenario.get("incompatible_techniques")),
        _one_line(scenario.get("incompatible_reason")),
    )
    why = _why_text(groups) or None
    disabled_why = (
        _why_text(
            _reason_groups(
                disabled_ids,
                _own_reasons(scenario.get("disabled_techniques")),
                _one_line(scenario.get("disabled_reason")),
            )
        )
        or None
    )
    unsafe = _unsafe_text(_unsafe_steps(scenario.get("unsafe_steps"))) or None
    completed = scenario.get("completion_ran") is True
    items = _fit(playable_items(scenario.get("playable_tests")), _MAX_TESTS_CHARS)
    tests = "; ".join(items) or None
    head = (
        f"{playable}/{total}"
        + (f"/{incompatible}" if incompatible else "")
        + (f"-{disabled}" if disabled else "")
        + ("+c" if completed else "")
    )
    gap = _gap_segment(incompatible_ids, missing_ids, disabled_ids)
    room = _MAX_FIGURES_CHARS - len(head) - len(gap) - 2
    if room < 0:
        # The ids never cost the figures: a list too long for the event is cut to its counts.
        gap = _gap_segment([], [])
        room = _MAX_FIGURES_CHARS - len(head) - len(gap) - 2
    # The ``from`` value keeps the tests that fit whole; the ``reason`` keeps every one (#4842).
    shown = "; ".join(_fit(items, max(room, 0)))
    figures = head + (f"|{shown}" if shown or gap else "") + (f"|{gap}" if gap else "")
    name = " ".join(str(scenario.get("name") or "").split())[:300] or None
    stored = {
        "scenario_id": scenario_id,
        "name": name,
        "url": url or None,
        "figures": figures,
        "playable_tests": tests,
        "incompatible_why": why,
        "disabled_why": disabled_why,
        "unsafe_why": unsafe,
    }
    if previous and all(previous.get(k) == v for k, v in stored.items()):
        return case
    tail = (_WHY_MARK + why if why else "") + (_DISABLED_MARK + disabled_why if disabled_why else "")
    tail += _UNSAFE_MARK + unsafe if unsafe else ""
    db.add(
        loop._event(
            case.id,
            actor,
            SCENARIO_KIND,
            now or datetime.now(UTC),
            from_value=stored["figures"],
            to_value=scenario_id,
            reason=(((name or "") + _TESTS_MARK + tests if tests else name or "") + tail) or None,
            evidence=stored["url"],
        )
    )
    return case


def playable_items(raw: object) -> list[str]:
    """The playable tests as whole items (pure, #4842): a list, or a text with one test per ``;``."""
    parts = raw if isinstance(raw, list | tuple) else str(raw or "").split(";")
    items = [" ".join(str(part or "").replace("|", " ").replace(";", ",").split()).strip(" .,") for part in parts]
    return [item for item in items if item]


def _fit(items: list[str], limit: int) -> list[str]:
    """The first *items* whose ``"; "`` join holds in *limit* characters, each whole (pure, #4842)."""
    kept: list[str] = []
    for item in items:
        if len("; ".join([*kept, item])) > limit:
            break
        kept.append(item)
    return kept


def _figures(raw: object) -> tuple[dict[str, Any], str | None]:
    found = _FIGURES.match(str(raw or ""))
    if found is None:
        return {}, None
    tests = (found.group(6) or "").strip() or None
    figures = playability(int(found.group(2)), int(found.group(1)), int(found.group(3) or 0), int(found.group(4) or 0))
    return {**figures, "completion_ran": bool(found.group(5)), **_parse_gap(found.group(7))}, tests


def scenario_of(events: list[Any]) -> dict[str, Any] | None:
    """The newest ``scenario`` event of the case as a dict, else ``None`` (pure)."""
    rows = [row for row in events if row.kind == SCENARIO_KIND and row.at is not None and row.to_value]
    if not rows:
        return None
    newest = max(rows, key=lambda row: row.at)
    figures, tests = _figures(newest.from_value)
    # Every test is in the reason after the name since #4842; an older event keeps them in ``from`` only.
    # #5075: the reasons of the techniques no scoped platform can run follow, whole, after their mark;
    # #5093 and #5091: then the techniques disabled for safety and the steps judged unsafe as built.
    rest, unsafe_marked, unsafe = str(newest.reason or "").partition(_UNSAFE_MARK)
    rest, disabled_marked, disabled_why = rest.partition(_DISABLED_MARK)
    body, why_marked, why = rest.partition(_WHY_MARK)
    name, marked, full = body.partition(_TESTS_MARK)
    if marked:
        tests = full.strip() or tests
    if why_marked:
        figures["incompatible_reasons"] = _parse_why(why)
    if disabled_marked:
        figures["disabled_reasons"] = _parse_why(disabled_why)
    figures["unsafe_steps"] = _parse_unsafe(unsafe) if unsafe_marked else []
    any_mark = marked or why_marked or disabled_marked or unsafe_marked
    return {
        "scenario_id": newest.to_value,
        "name": (name.strip() or None) if any_mark else newest.reason,
        "url": newest.evidence,
        "figures": newest.from_value,
        **figures,
        "playable_tests": tests,
        "incompatible_why": (why.strip() or None) if why_marked else None,
        "disabled_why": (disabled_why.strip() or None) if disabled_marked else None,
        "unsafe_why": (unsafe.strip() or None) if unsafe_marked else None,
        "at": newest.at.isoformat() if newest.at else None,
    }


def validation_copy_of(validations: object) -> str | None:
    """#4934: the scenario the newest linked validation simulation ran when it is a copy, else ``None`` (pure).

    A validation entry carries ``copy_scenario_id`` once the boot repair linked the copy its
    simulation ran (:mod:`app.services.ctem_openaev_copy_repair`); a case run in place has none.
    """
    rows = [v for v in validations if isinstance(v, dict)] if isinstance(validations, list) else []
    for entry in reversed(rows):
        copied = str(entry.get("copy_scenario_id") or "").strip()
        if copied:
            return copied
    return None


def scenario_for(events: list[Any], view: Any, validations: object = None) -> dict[str, Any] | None:
    """The case page's scenario: figures to every viewer, name, id and link to an OpenAEV reader only.

    #4934: ``validation_scenario_id`` names, next to the case scenario, the copy the newest linked
    validation simulation ran (``None`` when it ran the case scenario itself).
    """
    found = scenario_of(events)
    if found is None:
        return None
    figures = {k: found.get(k) for k in ("techniques_total", "techniques_playable", "techniques_missing", "playable")}
    # #5355: the page counts each kind apart (no payload, disabled for safety, no scoped platform);
    # ``techniques_missing`` alone counted the disabled and incompatible ones as "no payload".
    disabled = int(found.get("techniques_disabled") or 0)
    incompatible = int(found.get("techniques_incompatible") or 0)
    emulable = found.get("techniques_missing_emulable")
    figures["techniques_disabled"] = disabled
    figures["techniques_incompatible"] = incompatible
    figures["techniques_no_payload"] = (
        int(emulable)
        if emulable is not None
        else max(int(found.get("techniques_missing") or 0) - incompatible - disabled, 0)
    )
    if not getattr(view, "openaev", False):
        return {"restricted": True, **figures, "at": found["at"]}
    return {
        "restricted": False,
        "scenario_id": found["scenario_id"],
        "name": found["name"],
        "url": found["url"],
        **figures,
        "playable_tests": found["playable_tests"],
        "validation_scenario_id": _other(validation_copy_of(validations), found["scenario_id"]),
        "at": found["at"],
    }


def _other(copied: str | None, own: object) -> str | None:
    return copied if copied and copied != str(own or "") else None


def _plain(text: object) -> str | None:
    """*text* when a person can read it in a sentence, else ``None`` (pure, #2683).

    A raw list (brackets, braces, quotes) or a text holding an id, a key or a
    timestamp is never written on a card: the reader gets plain words.
    """
    from app.services.decision_ask import unreadable_reasons

    value = " ".join(str(text or "").split()).strip(" .;,")
    if not value or _RAW_LIST.search(value) or unreadable_reasons(value):
        return None
    return value


def _tests_phrase(items: list[str]) -> str:
    """``N tests: a, b and K more``: whole items only, never a cut string (pure, #4842)."""
    shown: list[str] = []
    for item in items[:_LINE_TESTS]:
        if len(", ".join([*shown, item])) > _LINE_TESTS_CHARS:
            break
        shown.append(item)
    count = f"{len(items)} test{'' if len(items) == 1 else 's'}"
    rest = len(items) - len(shown)
    if not shown:
        return count
    if rest:
        return f"{count}: {', '.join(shown)} and {rest} more"
    if len(shown) == 1:
        return f"{count}: {shown[0]}"
    return f"{count}: {', '.join(shown[:-1])} and {shown[-1]}"


def not_playable_line(
    found: Mapping[str, Any], threat: str | None, *, checks_ran: int = 0, package: bool = True
) -> str:
    """The card line of a scenario that is not playable, in plain words (pure, #2683).

    *checks_ran*: the checks the case records as executed (:func:`case_checks`). When one ran, the line
    never says that no inject can run: it names the checks that ran outside the scenario (#4590).
    The playable tests are counted and named whole, at most a few then "and K more"; the threat
    stands in its own sentence, never after the list (#4842). *package*: *threat* names the threat
    package (else the scenario itself).
    """
    disabled = int(found.get("techniques_disabled") or 0)
    # #5093: an inject disabled for safety carries a payload: never counted as one without.
    missing = max(int(found.get("techniques_missing") or 0) - disabled, 0)
    total = found.get("techniques_total") or 0
    line = f"{NOT_PLAYABLE_LEAD} {missing} of {total} techniques have no payload"
    if disabled:
        line += f"; {disabled} {'is' if disabled == 1 else 'are'} disabled for safety"
    items = [item for item in playable_items(found.get("playable_tests")) if _plain(item)]
    if items:
        name = _plain(threat)
        named = f"the threat package {name}" if name and package else f"the threat {name}" if name else "the threat"
        subject = "It does not test" if len(items) == 1 else "None of them tests"
        return f"{line}; the playable injects run {_tests_phrase(items)}. {subject} {named}."
    if checks_ran > 0:
        line += f"; {checks_ran} check{'' if checks_ran == 1 else 's'} recorded on this case ran outside the scenario"
    elif not found.get("techniques_playable"):
        line += "; no inject of the scenario can run"
    return line + "."


def _ids_text(ids: list[str], count: int) -> str:
    """*count* techniques named by their ids when known, at most six, the rest counted (pure, #4817)."""
    shown = [i for i in ids if _TECHNIQUE.match(i)][:6]
    if not shown:
        return ""
    more = count - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def is_partial(found: Mapping[str, Any] | None) -> bool:
    """Whether *found* plays part of the threat: some techniques playable, some untested (pure, #4817)."""
    if not found or found.get("techniques_total") is None:
        return False
    return bool(found.get("techniques_playable")) and bool(found.get("techniques_missing"))


def untested(found: Mapping[str, Any]) -> dict[str, Any]:
    """What a run of *found* does not test (pure, #4817): ``{count, ids, emulable, incompatible, text}``.

    *emulable*: the untested techniques a scoped platform could run (no payload yet); *incompatible*: those
    no scoped platform can run. *text* names them in plain words, ids and reason included when recorded.
    """
    incompatible = int(found.get("techniques_incompatible") or 0)
    disabled = int(found.get("techniques_disabled") or 0)
    emulable = found.get("techniques_missing_emulable")
    emulable = (
        max(int(found.get("techniques_missing") or 0) - incompatible - disabled, 0)
        if emulable is None
        else int(emulable)
    )
    missing_ids = list(found.get("missing_ids") or [])
    incompatible_ids = list(found.get("incompatible_ids") or [])
    disabled_ids = list(found.get("disabled_ids") or [])
    parts = []
    if emulable:
        named = _ids_text(missing_ids, emulable)
        parts.append(f"{emulable} without a payload" + (f" ({named})" if named else ""))
    if disabled:
        # #5093: a payload disabled for safety is never counted as no payload.
        parts.extend(_disabled_parts(found, disabled, disabled_ids))
    if incompatible:
        parts.extend(_incompatible_parts(found, incompatible, incompatible_ids))
    return {
        "count": emulable + disabled + incompatible,
        "ids": missing_ids + disabled_ids + incompatible_ids,
        "emulable": emulable,
        "disabled": disabled,
        "incompatible": incompatible,
        "text": "; ".join(parts),
        "brief": "; ".join(_without_reasons(found, emulable, disabled, incompatible)),
    }


def _without_reasons(found: Mapping[str, Any], emulable: int, disabled: int, incompatible: int) -> list[str]:
    """The phrases of :func:`untested` with the counts and the ids only (pure, #6185).

    A recorded reason is free text and a scenario can hold one per technique: the card counts and names the
    techniques, the reasons are read under Full context (:func:`untested_detail`).
    """
    explained = bool(_incompatible_groups(found, list(found.get("incompatible_ids") or [])))
    groups = (
        (emulable, "without a payload", "missing_ids"),
        (disabled, "disabled for safety", "disabled_ids"),
        (incompatible, "not runnable" if explained else "not runnable on the scoped platforms", "incompatible_ids"),
    )
    parts: list[str] = []
    for count, words, field in groups:
        named = _ids_text(list(found.get(field) or []), count)
        if count:
            parts.append(f"{count} {words}" + (f" ({named})" if named else ""))
    return parts


def untested_detail(found: Mapping[str, Any]) -> str:
    """Why each technique is not tested, for Full context, ``""`` when the card line says it all (pure, #6185)."""
    gap = untested(found)
    return f"not tested: {gap['text']}." if gap["text"] != gap["brief"] else ""


def _disabled_parts(found: Mapping[str, Any], count: int, ids: list[str]) -> list[str]:
    """The phrases of the *count* techniques disabled for safety, one per recorded reason (pure, #5093)."""
    parts: list[str] = []
    grouped: list[str] = []
    for group in found.get("disabled_reasons") or []:
        why = _plain(group.get("reason")) if isinstance(group, Mapping) else None
        if not why:
            continue
        techniques = [t for t in (group.get("ids") or []) if t in ids]
        if not techniques:
            # No id was recorded: the reason speaks for every one of them.
            return [*parts, f"{count - len(grouped)} disabled for safety: {why}"] if count > len(grouped) else parts
        parts.append(f"{len(techniques)} disabled for safety ({_ids_text(techniques, len(techniques))}): {why}")
        grouped.extend(techniques)
    left = count - len(grouped)
    if left > 0:
        named = _ids_text([technique for technique in ids if technique not in grouped], left)
        parts.append(f"{left} disabled for safety" + (f" ({named})" if named else ""))
    return parts


def unsafe_steps(found: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """The steps of *found* judged unsafe as built, ``[{step, reason}]`` (pure, #5091)."""
    steps = (found or {}).get("unsafe_steps") or []
    return [dict(s) for s in steps if isinstance(s, Mapping) and s.get("step")]


def runnable_unsafe_steps(found: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """The unsafe steps of *found* that would run: those not recorded disabled for safety (pure, #5162).

    Only the :data:`_DISABLED_SUFFIX` :func:`_unsafe_steps` writes from the structured flag marks a step
    disabled; free text in the step name never does.
    """
    return [s for s in unsafe_steps(found) if not str(s["step"]).endswith(_DISABLED_SUFFIX)]


def _unsafe_head(steps: list[dict[str, str]]) -> str:
    """``N steps judged unsafe as built``: the start of every unsafe-step warning (pure, #5104)."""
    noun = "step" if len(steps) == 1 else "steps"
    return f"{len(steps)} {noun} judged unsafe as built"


def _unsafe_phrase(steps: list[dict[str, str]], named: int = _LINE_UNSAFE) -> str:
    """``N steps judged unsafe as built (a, b and K more)``, at most *named* steps named (pure, #5091, #5104).

    With *named* 0 the steps are counted only, for a card too short to name them.
    """
    shown = [s["step"] for s in steps[: min(named, _LINE_UNSAFE)]]
    if not shown:
        return _unsafe_head(steps)
    rest = len(steps) - len(shown)
    listed = ", ".join(shown) + (f" and {rest} more" if rest else "")
    return f"{_unsafe_head(steps)} ({listed})"


def _completion_parts(found: Mapping[str, Any], gap: Mapping[str, Any]) -> tuple[str, str]:
    """``(build, disabled)``: what a scoped completion builds and the disabled ids it names (pure, #5093)."""
    missing = _ids_text(list(found.get("missing_ids") or []), gap["emulable"])
    disabled = _ids_text(list(found.get("disabled_ids") or []), gap["disabled"])
    build = (
        f"builds payloads for the {gap['emulable']} techniques that have none" + (f" ({missing})" if missing else "")
        if gap["emulable"]
        else "builds no new payload"
    )
    return build, disabled


def completion_option(found: Mapping[str, Any] | None) -> dict[str, str]:
    """The stock completion, scoped to the techniques of *found* that have no payload (pure, #5093, #6026).

    When techniques are disabled for safety, the completion builds the missing ones and rebuilds each disabled
    technique as a new safe-by-design payload; the disabled inject itself stays disabled, and without a rebuild
    the technique is kept disabled and not tested. It never re-enables a disabled inject with a cleanup command
    added (#6026: a cleanup cannot undo exposed credentials or a fetched binary). Otherwise the stock option as is.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    stock = NOT_PLAYABLE_OPTIONS[0]
    gap = untested(found) if found else None
    if not found or not gap or not gap["disabled"]:
        return dict(stock)
    build, disabled = _completion_parts(found, gap)
    named = f" ({disabled})" if disabled else ""
    effect = (
        f"The OpenAEV Payload Creator {build}, and rebuilds the {gap['disabled']} techniques disabled for safety"
        f"{named} as new safe-by-design payloads (rebuilt as safe payloads); their injects stay disabled and one "
        "not rebuilt is kept disabled, not tested. A new validation gate follows."
    )
    return {**stock, "effect": fit(effect, MAX_EFFECT_CHARS)}


def _legacy_completion_effect(found: Mapping[str, Any] | None) -> str | None:
    """The completion effect a card filed before #6026 carries, so a later pass never keeps it (pure).

    That text re-enabled the disabled injects with a cleanup command added; it is recognised as the platform's
    own stock option and replaced by :func:`completion_option`, never kept as an agent option.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    gap = untested(found) if found else None
    if not found or not gap or not gap["disabled"]:
        return None
    build, disabled = _completion_parts(found, gap)
    effect = (
        f"The OpenAEV Payload Creator {build}, and adds a cleanup command to the {gap['disabled']} injects "
        f"disabled for safety" + (f" ({disabled})" if disabled else "") + ", re-enabled once the healthcheck "
        "passes, never rebuilding their payloads; a new validation gate follows with the completed scenario."
    )
    return fit(effect, MAX_EFFECT_CHARS)


def _incompatible_groups(found: Mapping[str, Any], ids: list[str]) -> list[tuple[str, list[str]]]:
    """The readable ``(reason, ids)`` groups of the techniques no scoped platform can run (pure, #5075).

    The groups recorded since #5075, else the one reason an older event kept for all of them.
    """
    recorded = found.get("incompatible_reasons")
    if isinstance(recorded, list):
        raw = [(str(g.get("reason") or ""), list(g.get("ids") or [])) for g in recorded if isinstance(g, Mapping)]
    else:
        raw = [(str(found.get("incompatible_reason") or ""), list(ids))]
    return [(why, techniques) for reason, techniques in raw if (why := _plain(reason))]


def _incompatible_parts(found: Mapping[str, Any], count: int, ids: list[str]) -> list[str]:
    """The phrases of the *count* techniques no scoped platform can run, one per reason (pure, #5075).

    Each technique is named with its own reason; "on the scoped platforms" is said only of the techniques
    no reason was recorded for, never of one whose reason says otherwise.
    """
    parts: list[str] = []
    grouped: list[str] = []
    for why, techniques in _incompatible_groups(found, ids):
        if not techniques:
            # No id was recorded: the reason speaks for every one of them.
            return [*parts, f"{count} not runnable: {why}"] if not grouped else [*parts, why]
        parts.append(f"{len(techniques)} not runnable ({_ids_text(techniques, len(techniques))}): {why}")
        grouped.extend(techniques)
    left = count - len(grouped)
    if left > 0:
        named = _ids_text([technique for technique in ids if technique not in grouped], left)
        parts.append(f"{left} not runnable on the scoped platforms" + (f" ({named})" if named else ""))
    return parts


def partial_line(found: Mapping[str, Any]) -> str:
    """The card line of a scenario playable in part, from its figures (pure, #4817).

    #6211: the line states the figures once; :data:`PARTIAL_RUN` closes each launch effect only, never this line
    too, so the card does not repeat it.
    """
    playable = found.get("techniques_playable") or 0
    total = found.get("techniques_total") or 0
    gap = untested(found)
    line = f"{PARTIAL_LEAD} {playable} of {total} techniques are playable"
    if gap["count"]:
        line += f"; {gap['count']} will not be tested: {gap['brief']}"
    return f"{line}."


def _coverage(found: Mapping[str, Any]) -> str:
    """What a partial launch plays and leaves untested, for its label (pure, #4817)."""
    gap = untested(found)
    named = _ids_text(gap["ids"], gap["count"])
    return f"{gap['count']} not tested" + (f": {named}" if named else "")


def partial_launch_option(found: Mapping[str, Any]) -> dict[str, str]:
    """The stock launch of the playable part of *found* (pure, #4817)."""
    from app.services.decision_ask import MAX_LABEL_CHARS, fit

    playable = found.get("techniques_playable") or 0
    noun = "technique" if playable == 1 else "techniques"
    label = f"Play the {playable} playable {noun} ({_coverage(found)})"
    if len(label) > MAX_LABEL_CHARS:
        label = f"Play the {playable} playable {noun} ({untested(found)['count']} not tested)"
    return {
        "key": "L",
        "label": fit(label, MAX_LABEL_CHARS),
        "effect": _launch_effect(_STOCK_LAUNCH_BASE["L"], found),
    }


def run_as_is_option(found: Mapping[str, Any]) -> dict[str, str]:
    """The stock run of a scenario that is not playable, as it stands (pure, #5322).

    Offered on every not-playable card: after a completion pass that left placeholders, or once the
    operator completed the scenario by hand in OpenAEV, a run is never out of reach. Its effect names
    what it does not test (:func:`_launch_effect`).
    """
    return {"key": "R", "label": RUN_AS_IS_LABEL, "effect": _launch_effect(RUN_AS_IS_EFFECT, found)}


#: The base effect of each stock launch, before the untested part :func:`_launch_effect` adds (#4817, #5322).
_STOCK_LAUNCH_BASE = {"L": "Launch the scenario as it is.", "R": RUN_AS_IS_EFFECT}


def _launch_effect(effect: str, found: Mapping[str, Any]) -> str:
    """*effect* of a launch option, then what it does not test, said once (pure, #4817)."""
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    if PARTIAL_RUN in effect:
        return effect
    effect = effect.strip()
    gap = untested(found)
    # #5075: the option's own effect is never cut to fit the list: the suffix is shortened first, the full
    # list staying in the card's context.
    named = _ids_text(gap["ids"], gap["count"])
    noun = "technique" if gap["count"] == 1 else "techniques"
    suffixes = [f" Not tested: {gap['text']}. {PARTIAL_RUN}"] if gap["text"] else []
    if gap["count"]:
        if named:
            suffixes.append(f" Not tested: {named} (see the context). {PARTIAL_RUN}")
        suffixes.append(f" Not tested: {gap['count']} {noun} (see the context). {PARTIAL_RUN}")
    suffixes.append(f" {PARTIAL_RUN}")
    suffix = next((s for s in suffixes if len(effect) + len(s) <= MAX_EFFECT_CHARS), suffixes[-1])
    if len(effect) + len(suffix) <= MAX_EFFECT_CHARS:
        return f"{effect}{suffix}".strip()
    # Even the shortest suffix leaves too little room: the effect keeps its whole sentences first.
    return _with_outcome(effect, suffix) or fit(effect, MAX_EFFECT_CHARS)


def runs_scenario(provider: str | None) -> bool:
    """Whether a validation of *provider* runs the case scenario, so its untested part applies (pure, #4817)."""
    return (provider or "").strip().lower() == SCENARIO_PROVIDER


#: The case history kind of a declared launch window (``ctem_validation_window.HISTORY_KIND``, #3620).
_LAUNCH_KIND = "validation_window"
#: The issue prefix a launch window carries before its simulation id.
_LAUNCH_ISSUE = "openaev:"


def launch_of(events: list[Any], ref: str | None = None) -> dict[str, Any] | None:
    """The launch a validation refers to, as its window recorded it (pure, #5432); ``None`` when none.

    #5574: the window whose simulation id is *ref*, else the newest one whose launched scenario is *ref*;
    with a *ref* that matches no window, ``None`` (the played set is unknown), never the newest window of
    another launch. Without a *ref*, the newest window. ``{simulation_id, techniques, plan_techniques,
    injects}``; ``techniques`` is ``None`` when the launch did not record what it ran (a window written
    before #5432, or the simulation's injects not read).
    """
    import json

    parsed: list[tuple[Any, dict[str, Any]]] = []
    for row in events:
        if row.kind != _LAUNCH_KIND or row.at is None:
            continue
        try:
            data = json.loads(row.evidence or "{}")
        except (TypeError, ValueError):
            data = {}
        parsed.append((row, data if isinstance(data, dict) else {}))

    def simulation_of(row: Any, data: Mapping[str, Any]) -> str:
        return str(data.get("simulation_id") or str(row.issue or "").removeprefix(_LAUNCH_ISSUE)).strip()

    wanted = (ref or "").strip().lower()
    if wanted:
        parsed = [p for p in parsed if simulation_of(*p).lower() == wanted] or [
            p for p in parsed if str(p[1].get("launched_scenario_id") or "").strip().lower() == wanted
        ]
    if not parsed:
        return None
    newest, data = max(parsed, key=lambda p: p[0].at)
    ran = data.get("techniques")
    plan = data.get("plan_techniques")
    return {
        "simulation_id": simulation_of(newest, data) or None,
        "techniques": [str(t).upper() for t in ran] if isinstance(ran, list) else None,
        "plan_techniques": [str(t).upper() for t in plan] if isinstance(plan, list) else [],
        "injects": data.get("injects") if isinstance(data.get("injects"), list) else [],
    }


def _mapped_untested(ids: list[Any] | None, launch: Mapping[str, Any] | None) -> list[str]:
    """*ids* a caller lists as not tested, as technique ids (pure, #5574).

    A technique id is kept (upper case); an inject id of the launch, matched case-insensitively, stands
    for its techniques; a CVE id (a requested CVE with no template, #1458) is kept; any other id is
    dropped, never stored raw next to the techniques.
    """
    techniques_of: dict[str, list[str]] = {}
    for inject in (launch or {}).get("injects") or []:
        if isinstance(inject, Mapping) and str(inject.get("id") or "").strip():
            techniques_of[str(inject["id"]).strip().lower()] = [
                str(t).upper() for t in inject.get("techniques") or [] if _TECHNIQUE.match(str(t).upper())
            ]
    out: list[str] = []
    for raw in ids or []:
        value = str(raw).strip()
        if _TECHNIQUE.match(value.upper()):
            out.append(value.upper())
        elif value.lower() in techniques_of:
            out.extend(techniques_of[value.lower()])
        elif _CVE.match(value):
            out.append(value.upper())
    return list(dict.fromkeys(out))


def untested_of(events: list[Any], ref: str | None, ids: list[Any] | None) -> list[str]:
    """The caller's untested *ids* of a scenario validation of *ref*, inject ids mapped (pure, #5574)."""
    return _mapped_untested(ids, launch_of(events, ref))


def unmapped_count(events: list[Any], ref: str | None, ids: list[Any] | None) -> int:
    """How many of the caller's untested *ids* match nothing for *ref* and are dropped (pure, #5574).

    A dropped id was still listed as not tested: the caller keeps the validation non-conclusive and the
    answer names the count (no recorded window, or a window with no injects, maps no inject id). #6590: the
    id of an inject of the launch that carries no technique did match one, so it is not counted.
    """
    launch = launch_of(events, ref)
    known = {step["id"].lower() for step in _launch_steps(launch)}
    listed = [str(raw).strip() for raw in ids or []]
    return sum(1 for i in listed if i and i.lower() not in known and not _mapped_untested([i], launch))


def _launch_steps(launch: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """``{id, techniques}`` of each inject the launch recorded, its ATT&CK ids only (pure, #6590)."""
    return [
        {
            "id": str(inject.get("id") or "").strip(),
            "techniques": list(
                dict.fromkeys(
                    str(t).upper() for t in inject.get("techniques") or [] if _TECHNIQUE.match(str(t).upper())
                )
            ),
        }
        for inject in (launch or {}).get("injects") or []
        if isinstance(inject, Mapping)
    ]


def _launch_statuses(
    launch: Mapping[str, Any] | None, executions: Mapping[str, Mapping[str, Any]] | None, unread: bool = False
) -> Mapping[str, Mapping[str, Any]] | None:
    """*executions* when they tell what the launch's steps did, else ``None`` (pure, #6590).

    ``None`` when the statuses were not read, no launch matches or it recorded no injects, and when they
    name none of its injects: a window kept from the approval holds the scenario's inject ids, and the
    simulation runs its own copies, so nothing there says that a step did not start.
    """
    steps = _launch_steps(launch)
    if unread or executions is None or not steps:
        return None
    if executions and not any(step["id"].lower() in executions for step in steps):
        return None
    return executions


def _not_executed(
    launch: Mapping[str, Any], executions: Mapping[str, Mapping[str, Any]]
) -> tuple[set[str], list[dict[str, Any]]]:
    """#5720: the techniques the launch's injects executed, and the steps that did not execute (pure).

    *executions* maps an inject id (lower case) to ``{status, played, title, cves}`` as
    :func:`app.services.ctem_validation_window.execution_of` reads it. An inject of the launch with no row
    there never started (``NOT_STARTED``).

    #6590: one row ``{technique, status, inject_id, title}`` per failed step and technique, ``technique``
    absent when the step has none and ``title`` when the read carries none. ``technique_played`` marks a
    technique another step executed: it counts as played, the row only names the failed step.
    """
    steps = [(step, executions.get(step["id"].lower()) or {}) for step in _launch_steps(launch)]
    played = {t for step, execution in steps if execution.get("played") for t in step["techniques"]}
    rows: list[dict[str, Any]] = []
    for step, execution in steps:
        if execution.get("played"):
            continue
        named: dict[str, Any] = {"status": str(execution.get("status") or "").strip().upper() or "NOT_STARTED"}
        if step["id"]:
            named["inject_id"] = step["id"]
        if execution.get("title"):
            named["title"] = str(execution["title"])
        rows += [
            {"technique": t, **named, **({"technique_played": True} if t in played else {})} for t in step["techniques"]
        ] or [named]
    return played, rows


def _step_labels(rows: list[dict[str, Any]], aliases: Mapping[str, list[str]] | None = None) -> list[str]:
    """``name (STATUS)`` of each step that did not execute, said once (pure, #6590).

    The name is the technique, else the step's title or inject id; a technique another step executed is
    named with its step, so it never reads as untested. *aliases* maps an inject id (lower case) to the ids a
    caller listed that only the step's own title or contract names: they name it as the caller did.
    """
    labels: list[str] = []
    for row in rows:
        listed = (aliases or {}).get(str(row.get("inject_id") or "").lower()) or []
        step = str(row.get("title") or row.get("inject_id") or "unnamed step")
        step = step if len(step) <= _STEP_NAME_CHARS else step[: _STEP_NAME_CHARS - 3].rstrip() + "..."
        names = list(listed)
        if row.get("technique_played"):
            names.append(f"{row['technique']} step {step}")
        elif row.get("technique"):
            names.append(row["technique"])
        elif not listed:
            names.append(step)
        labels += [f"{name} ({row['status']})" for name in names]
    return list(dict.fromkeys(labels))


def _named_ids(execution: Mapping[str, Any] | None) -> set[str]:
    """The technique and CVE ids a step names itself: its title, and the CVEs its contract names (pure, #6590)."""
    found = execution or {}
    return {*(found.get("cves") or []), *_TECHNIQUE_IN_TEXT.findall(str(found.get("title") or "").upper())}


def coverage_parts(
    events: list[Any],
    ref: str | None,
    ids: list[Any] | None,
    *,
    executions: Mapping[str, Mapping[str, Any]] | None = None,
    executions_unread: bool = False,
) -> list[tuple[str, list[str]]]:
    """The ``(prefix, names)`` note parts of what a scenario validation did not test (pure, #6590).

    ``not executed``: every launched step that did not complete, with its status, listed by the caller or
    not. ``not tested (no template)``: a listed id that has no step. ``not tested``, with no reason: a listed
    id when the platform does not know whether it had a step (:func:`_launch_statuses`), when its step did
    execute, when the scenario holds a step the launch did not run, and when a listed CVE matches no step
    while a failed step names no technique: which of the two it is would be a guess. An id matches a step by
    its inject id, its techniques, or the ids the step's own title (or contract, for a CVE) names.
    """
    launch = launch_of(events, ref)
    statuses = _launch_statuses(launch, executions, executions_unread)
    known = statuses or {}
    rows = _not_executed(launch, statuses)[1] if launch is not None and statuses is not None else []
    failed = {str(row.get("inject_id") or "").lower() for row in rows}
    unmapped = any(not row.get("technique") for row in rows)
    steps = _launch_steps(launch)
    # A technique the scenario carries but this launch left out has a payload, unless it is a placeholder.
    missing = {str(t).upper() for t in (scenario_of(events) or {}).get("missing_ids") or []}
    left_out = set((launch or {}).get("plan_techniques") or []) - missing
    aliases: dict[str, list[str]] = {}
    no_template: list[str] = []
    no_reason: list[str] = []
    for raw in ids or []:
        value = str(raw).strip()
        name = value.upper()
        own = [step for step in steps if value and step["id"].lower() == value.lower()]
        names = [name]
        if _TECHNIQUE.match(name) or (_CVE.match(value) and not own):
            by_text = [
                s for s in steps if name not in s["techniques"] and name in _named_ids(known.get(s["id"].lower()))
            ]
            for step in by_text:
                aliases.setdefault(step["id"].lower(), []).append(name)
            matched = [s for s in steps if name in s["techniques"]] + by_text
        elif own:
            title = (known.get(value.lower()) or {}).get("title")
            matched, names = own, own[0]["techniques"] or [str(title or value)]
        else:
            continue
        if any(step["id"].lower() in failed for step in matched):
            continue
        guess = name in left_out or (unmapped and bool(_CVE.match(value)))
        (no_reason if statuses is None or matched or guess else no_template).extend(names)
    parts = [
        ("not executed", _step_labels(rows, aliases)),
        ("not tested (no template)", list(dict.fromkeys(no_template))),
        ("not tested", list(dict.fromkeys(no_reason))),
    ]
    return [(prefix, names) for prefix, names in parts if names]


def _launched_partial(
    found: Mapping[str, Any],
    launch: Mapping[str, Any],
    executions: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """What the recorded launch did not play of the scenario (pure, #5432); ``None`` when it played it all.

    #5574: played and not tested come from one set: *played* the techniques of the injects the launch ran,
    *not tested* the scenario's techniques (its inline plan, missing, disabled and incompatible ones) minus
    those; the count printed is the length of that list, and the note names the launch.

    #5720: with the simulation's *executions* read at record time, *played* keeps only the techniques of
    the injects whose execution completed; the others are not tested and listed in ``not_executed`` with
    their status (``ERROR``, ``TIMEOUT``, ``NOT_STARTED``...).

    #6590: ``not_executed`` holds every step that did not execute (:func:`_not_executed`). One with no
    technique counts in no figure and makes the result not conclusive; one whose technique another step
    executed changes neither the figures nor the conclusion.
    """
    not_executed: list[dict[str, Any]] = []
    if executions is not None:
        ran, not_executed = _not_executed(launch, executions)
    else:
        ran = {t for t in launch["techniques"] or [] if _TECHNIQUE.match(t)}
    rows = {"not_executed": not_executed} if not_executed else {}
    unmapped = any(not row.get("technique") for row in not_executed)
    failed_techniques = [r["technique"] for r in not_executed if r.get("technique") and not r.get("technique_played")]
    labels = _step_labels(not_executed)
    failed = f"; not executed: {', '.join(labels[:_NOT_EXECUTED_NAMED])}" if labels else ""
    if len(labels) > _NOT_EXECUTED_NAMED:
        failed += f" and {len(labels) - _NOT_EXECUTED_NAMED} more"
    incompatible_ids = [str(t).upper() for t in found.get("incompatible_ids") or []]
    scenario = list(
        dict.fromkeys(
            str(t).upper()
            for t in [
                *launch["plan_techniques"],
                *(found.get("missing_ids") or []),
                *(found.get("disabled_ids") or []),
                *incompatible_ids,
                # #5720: a launched technique that did not execute is not tested, plan or not.
                *failed_techniques,
            ]
        )
    )
    ids = [t for t in scenario if _TECHNIQUE.match(t) and t not in ran]
    simulation_id = launch.get("simulation_id")
    of_launch = f" (launch {simulation_id})" if simulation_id else ""
    if not ids:
        reported = int(found.get("techniques_total") or 0)
        if not scenario and reported > len(ran):
            # A window with no scenario plan: what it did not play is not known by id, so no count is printed.
            return {
                "note": f"partial scenario: {len(ran)} of {reported} techniques played{of_launch}; not tested: "
                f"unknown (the launch recorded no scenario plan){failed}.",
                "ids": [],
                "conclusive": False,
                "played": len(ran),
                "total": reported,
                "simulation_id": simulation_id,
                **rows,
            }
        if not not_executed:
            return None
        # #6590: every technique played, yet a launched step did not execute: said, never silent.
        return {
            "note": f"partial scenario: {len(ran)} of {len(ran)} techniques played{of_launch}{failed}.",
            "ids": [],
            "conclusive": False if unmapped else None,
            "played": len(ran),
            "total": len(ran),
            "simulation_id": simulation_id,
            **rows,
        }
    count = len(ids)
    total = len(ran | set(ids))
    incompatible = (
        sum(1 for t in ids if t in set(incompatible_ids))
        if incompatible_ids
        else min(int(found.get("techniques_incompatible") or 0), count)
    )
    named = _ids_text(ids, count)
    note = f"partial scenario: {len(ran)} of {total} techniques played{of_launch}; not tested: {count}"
    note += f" ({named})" if named else ""
    if incompatible:
        note += f", {incompatible} of them no scoped platform can run"
    note += failed
    out: dict[str, Any] = {
        "note": note + ".",
        "ids": ids,
        # An emulable technique of the plan that this launch did not run: the pass is not the threat's.
        # #5720: so is an emulable launched technique that did not execute; #6590: and a step with none.
        "conclusive": False
        if count > incompatible or unmapped or any(t not in incompatible_ids for t in failed_techniques)
        else None,
        "played": len(ran),
        "total": total,
        "simulation_id": simulation_id,
    }
    return {**out, **rows}


def played_run_order(run_order: list[Any] | None, partial: Mapping[str, Any] | None) -> list[str] | None:
    """*run_order* without the steps that did not execute (pure, #5720).

    A step naming an inject id or a technique of :func:`partial_validation`'s ``not_executed`` part is
    dropped (case-insensitive), so the run order lists only what played. #6590: a technique another step
    executed stays, only the failed step's inject id leaves.
    """
    if not isinstance(run_order, list):
        return None
    steps = [str(n) for n in run_order]
    if not partial or not partial.get("not_executed"):
        return steps
    gone = {str(r.get("inject_id") or "").strip().lower() for r in partial["not_executed"]}
    gone |= {
        str(r.get("technique") or "").strip().lower() for r in partial["not_executed"] if not r.get("technique_played")
    }
    gone.discard("")
    return [s for s in steps if s.strip().lower() not in gone]


#: Most not-executed steps the partial-scenario note names with their status (#5720).
_NOT_EXECUTED_NAMED = 10
#: The longest step title a note names a step with (#6590); the row keeps it whole.
_STEP_NAME_CHARS = 80


def partial_validation(
    events: list[Any],
    ref: str | None = None,
    *,
    executions: Mapping[str, Mapping[str, Any]] | None = None,
    executions_unread: bool = False,
) -> dict[str, Any] | None:
    """What a validation run of the case's scenario leaves untested, when it plays part of the threat (pure, #4817).

    ``{note, ids, conclusive, played, total}``: the summary of the untested part (the count, the ids and the
    reason; kept in the entry's ``partial_scenario`` field, never in front of the caller's note, #5154),
    the untested ids, and ``False`` when an untested technique could run on the scoped platforms: such a
    pass never reads as a validation of the threat. Untested techniques no scoped platform can run are
    named but leave the result as it is.

    #5432: *played* counts the techniques of the injects the launch ran (the window of the simulation
    *ref*, else the newest launch), never the scenario's playability: a sample of one inject of a
    playable scenario played one technique. Without a launch record the note says the played set is
    unknown. ``None`` when the launch played every technique of the scenario (or, with no launch record,
    when the scenario plays every technique).

    #5529: with the played set unknown, *played* is ``None`` and the note reads as unknown coverage (what
    the scenario could play), never a played count: the scenario's playability is not what a launch ran.

    #5720: *executions* are the launch's inject executions read at record time (inject id, lower case, to
    ``{status, played}``): only completed executions count as played. *executions_unread* says that read
    failed: the played set is unknown and never the launch-time list.

    #6590: a launched step that did not execute is reported whether or not it has a technique, and one with
    none makes the result not conclusive. Executions that name no inject of the launch are not its statuses.
    """
    found = scenario_of(events)
    launch = launch_of(events, ref)
    statuses = _launch_statuses(launch, executions, executions_unread)
    if found is None or found.get("techniques_total") is None:
        if launch is None or statuses is None or not _not_executed(launch, statuses)[1]:
            return None
        # #6590: with no scenario figures, only the launched steps that did not execute are reported.
        return _launched_partial({}, {**launch, "plan_techniques": []}, statuses)
    if launch is not None and launch["techniques"] is not None:
        if executions_unread or (executions and statuses is None):
            return _executions_unread(found, launch)
        return _launched_partial(found, launch, executions)
    # #5574: a reference that matches no recorded launch never borrows another launch's figures.
    unmatched = launch is None and bool((ref or "").strip()) and launch_of(events) is not None
    if not unmatched and not is_partial(found):
        return None
    gap = untested(found)
    why = f"no launch window matches {str(ref).strip()[:80]}" if unmatched else "the launch recorded no injects"
    note = (
        f"partial scenario: played set unknown ({why}), coverage unknown; the scenario "
        f"could play {found.get('techniques_playable')} of {found.get('techniques_total')} techniques"
    )
    note += f"; not playable: {gap['text'] or gap['count']}." if is_partial(found) else "."
    return {
        "note": note,
        "ids": gap["ids"],
        # #5574: with no launch of this reference, what ran is not known: never a validation of the threat.
        "conclusive": False if unmatched or gap["emulable"] else None,
        "played": None,
        "total": found.get("techniques_total"),
    }


def _executions_unread(found: Mapping[str, Any], launch: Mapping[str, Any]) -> dict[str, Any]:
    """#5720: the launch's inject statuses could not be read at record time (pure).

    What ran is not known: the note reads "played set unknown" (the #5529 wording), never the launch-time
    list as played, and the result is never conclusive.
    """
    gap = untested(found)
    simulation_id = launch.get("simulation_id")
    of_launch = f" of launch {simulation_id}" if simulation_id else ""
    note = (
        f"partial scenario: played set unknown (the inject statuses{of_launch} were not read), coverage "
        f"unknown; the scenario could play {found.get('techniques_playable')} of {found.get('techniques_total')} "
        "techniques"
    )
    note += f"; not playable: {gap['text'] or gap['count']}." if is_partial(found) else "."
    return {
        "note": note,
        "ids": gap["ids"],
        "conclusive": False,
        "played": None,
        "total": found.get("techniques_total"),
        "simulation_id": simulation_id,
    }


def _is_version_check(entry: Mapping[str, Any]) -> bool:
    """Whether a validation entry of the case is a version read: remediation evidence or worded as one (pure)."""
    if entry.get("evidence_type") == "remediation":
        return True
    text = _words(f"{entry.get('kind') or ''} {entry.get('ref') or ''} {entry.get('note') or ''}")
    return bool(_REMEDIATION.search(text))


def _did_not_complete(entry: Mapping[str, Any]) -> bool:
    """Whether an executed check proved nothing: inconclusive, not conclusive, run on no endpoint, or a read
    that reached only part of its scope ("1 of 6 endpoints" in its note, #4908) (pure)."""
    if entry.get("result") == _INCONCLUSIVE_RESULT or entry.get("conclusive") is False or entry.get("asset_count") == 0:
        return True
    partial = _PARTIAL_READ.search(_words(entry.get("note")))
    return partial is not None and int(partial.group(1)) < int(partial.group(2))


def case_checks(validations: object, events: list[Any]) -> tuple[int, bool]:
    """The checks the case records as executed, and whether its last version read did not complete (pure, #4590).

    A validation entry whose result is not ``pending`` ran. The newest version read (remediation
    evidence, or a check worded as a version read) that proved nothing (:func:`_did_not_complete`)
    blocks a new stock version check until a remediation change (an ``applied_change`` event) is
    recorded after it.
    """
    entries = [e for e in (validations if isinstance(validations, list) else []) if isinstance(e, Mapping)]
    ran = [e for e in entries if e.get("result") and e.get("result") != _PENDING_RESULT]
    reads = sorted((e for e in ran if _is_version_check(e)), key=lambda e: str(e.get("at") or ""))
    if not reads or not _did_not_complete(reads[-1]):
        return len(ran), False
    failed_at = str(reads[-1].get("at") or "")
    changed = [
        row.at.isoformat()
        for row in events
        if getattr(row, "kind", None) == "applied_change" and getattr(row, "at", None) is not None
    ]
    return len(ran), not any(at > failed_at for at in changed)


def _keeps_sentence(sentence: str) -> bool:
    return bool(_KEEP_SENTENCE.search(sentence))


def _words(value: object) -> str:
    return " ".join(str(value or "").replace("_", " ").replace("-", " ").split())


def _intent(option: Mapping[str, Any]) -> str | None:
    """``cleanup``, ``manual``, ``complete`` or ``None``: what an option does, from its key and label (pure, #2749).

    A completion that closes the case (a version check built into the scenario)
    is remediation evidence, not the stock completion, so it carries no intent here.
    """
    text = f"{_words(option.get('key'))} {_words(option.get('label'))}"
    if _CLEANUP.search(text):
        return "cleanup"
    if _MANUAL.search(text):
        return "manual"
    if _reads_version(option) or _closes_patch_case(option):
        # #4908: a version or build read is no completion and no plain launch ("Office build check").
        return None
    if _COMPLETE.search(text):
        return "complete"
    if _LAUNCH.match(_label(option)):
        return "launch"
    return None


def _reads_version(option: Mapping[str, Any]) -> bool:
    """Whether an option reads the installed version or build, from its key and label (pure, #4908).

    The version-check intent: such an option performs the stock read-only version check, so the card never
    adds that check beside it, whatever outcome the agent wrote for it.
    """
    head = f"{_words(option.get('key'))} {_words(option.get('label'))}"
    return not _CLEANUP.search(head) and bool(_VERSION_READ.search(head))


def option_intent(option: Mapping[str, Any]) -> str | None:
    """The intent of a gate option (:func:`_intent`), for the cleanup confirmation of #2976 (pure)."""
    return _intent(option)


def _closes_patch_case(option: Mapping[str, Any]) -> bool:
    """Whether an agent option of a patch case brings evidence that closes it (pure, #2683, #2749).

    A cleanup never does, whatever its text says ("closes the case without
    validation"); an option that says its pass does not close the case does not;
    a version read, report or check, or remediation evidence, does, however worded.
    An option that only claims to close the case without bringing remediation
    evidence does not: a patch case closes on remediation evidence only (#4588).
    """
    from app.services.ctem_control_measurement import option_outcome

    head = f"{_words(option.get('key'))} {_words(option.get('label'))}"
    if _CLEANUP.search(head):
        return False
    if option_outcome(option) == "not_closing":
        return False
    return bool(_REMEDIATION.search(f"{head} {option.get('effect') or ''}"))


def _label(option: Mapping[str, Any]) -> str:
    label = str(option.get("label") or "").strip()
    return _LETTER_PREFIX.sub("", label).strip() or label


def _with_outcome(effect: str, suffix: str) -> str:
    """*effect* then *suffix* within the effect cap, the effect shortened at a sentence end (pure, #2749).

    A text a person reads keeps whole sentences, its figures and its requests to
    the reader first; a fragment an earlier cap marked is dropped. When not one
    sentence fits (a single long sentence), the effect keeps a word-boundary
    prefix, marked, rather than leaving the outcome alone on the card.
    """
    from app.services.decision_ask import CUT_MARK, MAX_EFFECT_CHARS, fit, fit_sentences

    effect = effect.strip()
    if effect.endswith(CUT_MARK):
        ends = [i for i, char in enumerate(effect) if char in ".!?"]
        effect = effect[: ends[-1] + 1] if ends else ""
    room = MAX_EFFECT_CHARS - len(suffix)
    # #5104: a patch case rule the effect already carries is kept before the agent's own sentences.
    kept = fit_sentences(effect, room, _keeps_guarded)
    if not kept and effect:
        kept = fit(effect, room)
    return f"{kept}{suffix}".strip()


def _reconciled(effect: str, outcome: str) -> tuple[str, bool]:
    """*effect* without a clause that claims the contrary of *outcome*, and whether one clause states it (pure).

    A patch case closes by its rule, not by the agent's words (#4588): the claim of a clause
    that says the opposite of the option's outcome, in any wording, is dropped and its action
    kept ("Run the scenario and close the case on its pass." keeps "Run the scenario."), so
    the card never says both and never loses what the option does; the outcome sentence is
    then written once.
    """
    from app.services.ctem_control_measurement import clause_outcome, clauses, without_claim

    kept, states = [], False
    for clause in clauses(effect):
        said = clause_outcome(clause)
        if said is not None and said != outcome:
            action = without_claim(clause)
            if action:
                kept.append(action)
            continue
        states = states or said == outcome
        kept.append(clause)
    text = " ".join(kept).strip()
    if text and text[-1] in ";:,":
        text = text[:-1].rstrip() + "."
    return text, states


def _agent_option(option: Mapping[str, Any], key: str) -> dict[str, Any]:
    """An agent option of a patch card: its key by position, its label without a letter, its outcome said once.

    The outcome follows the patch rule (#2683, #4588), never the agent's claim: a cleanup and an option
    without remediation evidence do not close the case, remediation evidence does. A clause of the effect
    that claims the contrary is dropped; the platform sentence is appended only when no clause states it.
    """
    effect = str(option.get("effect") or "").strip()
    if _intent(option) == "cleanup":
        outcome, suffix = "not_closing", PATCH_CLEANUP
    elif _closes_patch_case(option):
        outcome, suffix = "closes", PATCH_CLOSING
    else:
        outcome, suffix = "not_closing", PATCH_AGENT_NOT_CLOSING
    effect, states = _reconciled(effect, outcome)
    effect = _with_outcome(effect, "" if states else suffix)
    return {**dict(option), "key": key, "label": _label(option), "effect": effect}


def _runs(option: Mapping[str, Any]) -> bool:
    """Whether *option* runs the scenario, in any wording, from its label and effect (pure, #5091).

    A plain launch does; a cleanup, a manual validation, a completion or a version read never does; any
    other option does when its label or effect says it launches, runs, plays, validates, executes, swaps or
    replaces steps ("Swap in decoys, then validate", "Validate the 6 safe steps only"). A negated run verb
    never counts (#5162): "Nothing runs", "no test is launched", "does not run".
    """
    intent = _intent(option)
    if intent == "launch":
        return True
    if intent is not None or _reads_version(option) or _closes_patch_case(option):
        return False
    text = f"{_words(option.get('label'))} {_words(option.get('effect'))}"
    return bool(_RUNS.search(_NEGATED_RUN.sub(" ", text)))


def _stock_launch_wanted(given: list[Mapping[str, Any]], ask: Mapping[str, Any], found: Mapping[str, Any]) -> bool:
    """Whether a partial card adds the stock launch of the playable part (pure, #4817, #5091).

    Never when an agent option already runs the scenario in any wording (:func:`_runs`), when the agent
    recommends such an option, or when the scenario records steps judged unsafe as built: a one-click
    "as it is" launch would run them (a step disabled for safety does not run, #5162).
    """
    if runnable_unsafe_steps(found):
        return False
    if any(_runs(o) for o in given):
        return False
    recommended = str(ask.get("recommendation") or "")
    return not any(
        str(o.get("key")) == recommended and _runs(o)
        for o in (ask.get("options") or [])
        # #5322: the stock run an earlier pass wrote and recommended is the platform's, never the agent's.
        if isinstance(o, Mapping) and recommended and not _is_stock_launch(o)
    )


def _guard_unsafe(option: dict[str, Any], source: Mapping[str, Any], found: Mapping[str, Any]) -> dict[str, Any]:
    """*option* naming the unsafe steps and asking a confirmation when it runs the scenario (pure, #5091).

    Every kept option that runs the scenario (:func:`_runs`) names the steps judged unsafe as built first and
    asks the person to confirm it, whatever its wording: whether an option leaves those steps out is never
    inferred from its free text ("without decoys", "the safe sandbox group" do not leave them out), so the
    person reads the steps and confirms the option replaces or skips them before it runs. Only the steps that
    would run are named: a step disabled for safety in the scenario is left out, and with none left the option
    is unchanged (#5162).
    """
    option = _guard_reenable(option, source, found)
    steps = runnable_unsafe_steps(found)
    if not steps or not _runs(source):
        return option
    effect = str(option.get("effect") or "").strip()
    if not effect.startswith(f"Confirm: {_unsafe_head(steps)}"):
        effect = _guarded_effect(steps, effect)
    return {**option, "effect": effect, "confirm": True}


#: An option that enables an inject again in any wording (#6026): "re-enable", "enabled again", "turn back on".
_REENABLES = re.compile(
    r"\bre-?enabl\w*|\benabl\w*\s+(?:\w+\s+){0,3}again\b|\bturn\w*\s+(?:\w+\s+){0,3}back\s+on\b", re.I
)
#: The first words of the warning an option re-enabling injects disabled for safety leads with (#6026).
REENABLE_LEAD = "Confirm: re-enables injects disabled for safety"
#: A re-enable a negation turns off: "never re-enabled", "not enabled again", "without re-enabling".
_NEGATED_REENABLE = re.compile(r"\b(?:never|not|no|without|nor)\s+(?:be\s+|being\s+)?(?:re-?enabl\w*|enabl\w*)", re.I)


def _guard_reenable(option: dict[str, Any], source: Mapping[str, Any], found: Mapping[str, Any]) -> dict[str, Any]:
    """*option* naming the injects disabled for safety with their reason and asking a confirmation when it
    enables them again (pure, #6026, like the unsafe-step guard of #5091).

    A disabled-for-safety inject is never made safe by a cleanup command added alone: an option that still
    re-enables one says which and why it was disabled, then the person confirms it.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    gap = untested(found) if found else None
    text = f"{source.get('label') or ''} {source.get('effect') or ''}"
    if not gap or not gap["disabled"] or not _REENABLES.search(_NEGATED_REENABLE.sub(" ", text)):
        return option
    effect = str(option.get("effect") or "").strip()
    if effect.startswith(REENABLE_LEAD):
        return {**option, "confirm": True}
    named = "; ".join(_disabled_parts(found, gap["disabled"], list(found.get("disabled_ids") or [])))
    lead = f"{REENABLE_LEAD}, a cleanup command does not make them safe ({named})."
    return {**option, "effect": fit(f"{lead} {effect}", MAX_EFFECT_CHARS), "confirm": True}


def _closing_tails(effect: str) -> list[str]:
    """The platform's closing sentences *effect* ends with, longest first (pure, #5104).

    A launch ends with what it does not test then :data:`PARTIAL_RUN` (#4817, #5075); an agent option of a
    patch case with its case-closing rule (#2683, #4588). ``[""]`` when the platform wrote no closing.
    """
    if effect.endswith(PARTIAL_RUN):
        tails = [PARTIAL_RUN]
        at = effect.rfind("Not tested: ")
        if at >= 0:
            tails.insert(0, effect[at:])
        return tails
    return next(([rule] for rule in sorted(_PATCH_RULES, key=len, reverse=True) if effect.endswith(rule)), [""])


#: The case-closing rules of a patch case: a guarded launch keeps them before the agent's own sentences (#5104).
_PATCH_RULES = frozenset(s.strip() for s in (PATCH_AGENT_NOT_CLOSING, PATCH_CLOSING, PATCH_CLEANUP))


def _keeps_guarded(sentence: str) -> bool:
    """Whether a guarded effect keeps *sentence* first: a patch case rule, a figure or a request (pure, #5104)."""
    return sentence in _PATCH_RULES or _keeps_sentence(sentence)


def _guarded_effect(steps: list[dict[str, str]], effect: str) -> str:
    """*effect* led by the unsafe-step warning, within the effect cap, its closing sentence kept (pure, #5104).

    The warning comes first and the platform's closing sentence (:func:`_closing_tails`) last; the option's
    own text between them is shortened at a sentence end first, then the warning names fewer steps, and only
    then is the closing sentence shortened to its shortest form. A text that fits is the warning then the
    effect, as before.
    """
    from app.services.decision_ask import CUT_MARK, MAX_EFFECT_CHARS, fit, fit_sentences

    warnings = [
        f"Confirm: {_unsafe_phrase(steps, named)}, run unless this option replaces them."
        for named in range(min(len(steps), _LINE_UNSAFE), -1, -1)
    ]
    whole = f"{warnings[0]} {effect}".strip()
    if len(whole) <= MAX_EFFECT_CHARS:
        return whole
    fallback: str | None = None
    for tail in _closing_tails(effect):
        body = effect[: len(effect) - len(tail)].strip() if tail else effect
        if body.endswith(CUT_MARK):
            ends = [i for i, char in enumerate(body) if char in ".!?"]
            body = body[: ends[-1] + 1] if ends else ""
        rooms = [
            (warning, room)
            for warning in warnings
            if (room := MAX_EFFECT_CHARS - len(warning) - len(tail) - (2 if tail else 1)) >= 0
        ]
        # Whole sentences under any warning first: a warning naming fewer steps wins over a cut prefix.
        for warning, room in rooms:
            kept = fit_sentences(body, room, _keeps_guarded)
            text = " ".join(part for part in (warning, kept, tail) if part)
            if kept or not body:
                return text
            fallback = fallback or text
        for warning, room in rooms:
            if room >= _MIN_GUARDED_BODY:
                return " ".join(part for part in (warning, fit(body, room), tail) if part)
    return fallback or fit(whole, MAX_EFFECT_CHARS)


def _is_stock_launch(option: Mapping[str, Any]) -> bool:
    """Whether *option* is a stock launch the platform wrote on an earlier pass (pure, #4817, #5322)."""
    label = str(option.get("label") or "")
    return (label.startswith("Play the ") or label == RUN_AS_IS_LABEL) and PARTIAL_RUN in str(
        option.get("effect") or ""
    )


def can_complete(found: Mapping[str, Any] | None) -> bool:
    """Whether a completion can still add a payload to *found* (pure, #4817).

    Never once a completion ran (the scenario records it) or when every untested technique is one no
    scoped platform can run: "Complete the scenario" is then never offered again, so the gate never loops.
    """
    if not found or found.get("completion_ran"):
        return False
    gap = untested(found)
    # #5093: a disabled inject is completed by its cleanup command, never by a new payload.
    return bool(gap["emulable"] or gap["disabled"])


def _agent_given(options: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The agent options a validation card keeps (pure, #4817, #5322): every one but a stock launch an earlier
    pass wrote. The agent's launches and its own completion stay whatever the scenario records: only the
    stock completion depends on :func:`can_complete`, so the gate never loops by itself."""
    return [o for o in options if not _is_stock_launch(o)]


def _fallback(options: list[dict[str, Any]], scenario: Mapping[str, Any] | None) -> str | None:
    """The recommendation when the agent's is not on the card: never the cleanup (pure, #4817, #5322).

    While a completion can still add a payload (:func:`can_complete`), the completion first (advice:
    complete first), then the run, then the manual validation; after a completion pass, the run of the
    scenario as it is first. Else the first option that is no cleanup.
    """
    completable = scenario is None or can_complete(scenario)
    order = ["complete", "launch", "manual"] if completable else ["launch", "manual", "complete"]
    for intent in order:
        found = next((str(o["key"]) for o in options if _intent(o) == intent), None)
        if found is not None:
            return found
    kept = next((str(o["key"]) for o in options if _intent(o) != "cleanup"), None)
    return kept or (str(options[0]["key"]) if options else None)


def _fit_stock(wanted: list[dict[str, str]], room: int) -> list[dict[str, str]]:
    """The stock options of *wanted* that fit in *room*, chosen by need and shown in *wanted*'s order (pure).

    A card short of room drops the completion first and keeps the reject and clean-up exit (#4587): the
    version check (when wanted), then the cleanup, then the manual validation, then the completion.
    """
    kept = sorted(wanted, key=lambda o: _STOCK_NEED.get(o["key"], len(_STOCK_NEED)))[: max(room, 0)]
    return [o for o in wanted if any(o is k for k in kept)]


def _completion_effects(scenario: Mapping[str, Any] | None) -> set[tuple[str, str]]:
    """The ``(label, effect)`` of the scoped completion the platform writes for *scenario* (pure, #5093)."""
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    option = completion_option(scenario)
    effects = [option["effect"]]
    legacy = _legacy_completion_effect(scenario)
    if legacy:
        # #6026: the re-enabling text an older pass wrote is the platform's, never the agent's.
        effects.append(legacy)
    return {(option["label"], e) for e in effects} | {
        (option["label"], fit(e.rstrip(".") + PATCH_NOT_CLOSING, MAX_EFFECT_CHARS)) for e in effects
    }


def _patch_options(
    ask: Mapping[str, Any],
    *,
    version_check_failed: bool = False,
    partial: Mapping[str, Any] | None = None,
    scenario: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """The options of a not-playable card of a patch case and its recommendation.

    Pure (#2683, #2749). Every agent option, its launches included (#5322), is kept, in its order, its key
    rewritten A, B, C..., a letter prefix of its label dropped, and its effect
    saying whether its pass closes the case (remediation evidence such as a
    version read closes it; a cleanup or a validation does not). A stock
    not-playable option is added only when no agent option carries its intent
    (completion, manual validation, cleanup), and only within
    :data:`~app.services.decision_ask.MAX_OPTIONS`: the agent's set is never cut, and a card short of
    room keeps the reject and clean-up exit before the completion (:func:`_fit_stock`, #4587); the card
    never names what it left out (an internal cap is no reader's business).
    When no agent option closes the case, :data:`VERSION_CHECK_OPTION` comes first among the added options (#2970).
    A recommendation on an option of the card is the agent's and never moved (#6474); without one, the first agent
    option that closes the case, else the version check, else :func:`_fallback`. *version_check_failed* (#4590,
    :func:`case_checks`): the case records that its last version read did not complete, so the version check is
    offered with its blocker named and is no fallback.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, MAX_OPTIONS, fit

    # A stock option the platform wrote on an earlier pass (its label and its effect) is not the agent's:
    # an agent option with the same label and its own effect stays (#2749).
    standard = {(o["label"], o["effect"]) for o in NOT_PLAYABLE_OPTIONS} | {
        (o["label"], fit(o["effect"].rstrip(".") + PATCH_NOT_CLOSING, MAX_EFFECT_CHARS)) for o in NOT_PLAYABLE_OPTIONS
    }
    standard.add((VERSION_CHECK_OPTION["label"], VERSION_CHECK_OPTION["effect"]))
    standard.add((VERSION_CHECK_OPTION["label"], VERSION_CHECK_FAILED_EFFECT))
    scenario = partial if partial is not None else scenario
    standard |= _completion_effects(scenario)
    given = [
        o
        for o in (ask.get("options") or [])
        if isinstance(o, Mapping) and (o.get("label"), o.get("effect")) not in standard
    ]
    # #4817, #5322: every agent option stays, its launches included, partial or not playable alike.
    given = _agent_given(given)[:MAX_OPTIONS]
    covered = {_intent(o) for o in given}
    closing = any(_closes_patch_case(o) for o in given)
    # #4908: an agent option that already reads the installed version or build is the version check: the stock
    # one is never added beside it with the opposite outcome.
    reads = any(_reads_version(o) for o in given)
    run = _stock_run(given, ask, scenario, partial)
    wanted = (
        (run if partial is not None else [])
        + ([] if closing or reads else [VERSION_CHECK_OPTION])
        + _with_run(_stock_set(covered, scenario), [] if partial is not None else run)
    )
    stock = _fit_stock(wanted, MAX_OPTIONS - len(given))
    keys = iter("ABCDEFGH")
    options = [_agent_option(option, next(keys)) for option in given]
    if scenario is not None:
        options = [
            {**o, "effect": _launch_effect(o["effect"], scenario)} if _intent(o) == "launch" else o for o in options
        ]
        options = [_guard_unsafe(o, source, scenario) for source, o in zip(given, options, strict=True)]
    version: str | None = None
    for option in stock:
        key = next(keys)
        effect = option["effect"]
        if option is VERSION_CHECK_OPTION:
            if version_check_failed:
                effect = VERSION_CHECK_FAILED_EFFECT
            else:
                version = key
        elif _STOCK_INTENT[option["key"]] == "launch" and scenario is not None:
            # #5322 review: the case-closing rule comes first and the untested part is fitted after it, so the
            # cap never cuts the "Not tested" and PARTIAL_RUN sentences of a launch.
            effect = _launch_effect(f"{PATCH_AGENT_NOT_CLOSING.strip()} {_STOCK_LAUNCH_BASE[option['key']]}", scenario)
        elif _STOCK_INTENT[option["key"]] == "launch":
            effect = f"{PATCH_AGENT_NOT_CLOSING.strip()} {effect}"
        elif _STOCK_INTENT[option["key"]] != "cleanup":
            effect = fit(effect.rstrip(".") + PATCH_NOT_CLOSING, MAX_EFFECT_CHARS)
        options.append({**option, "key": key, "effect": effect})
    closing_key = next((o["key"] for s, o in zip(given, options, strict=False) if _closes_patch_case(s)), None)
    return options, _agent_choice(ask, given, options) or closing_key or version or _fallback(options, scenario)


def _agent_choice(ask: Mapping[str, Any], given: list[Mapping[str, Any]], options: list[dict[str, Any]]) -> str | None:
    """The key *options* gives the option *ask* recommends, else ``None`` (pure, #6474: never moved)."""
    wanted = str(ask.get("recommendation") or "")
    asked = [o for o in (ask.get("options") or []) if isinstance(o, Mapping)]
    chosen = next((o for o in asked if str(o.get("key")) == wanted), None)
    if chosen is None:
        return None
    kept = next((str(o["key"]) for s, o in zip(given, options, strict=False) if s is chosen), None)
    # A stock option an earlier pass wrote is written again under the same label.
    return kept or next((str(o["key"]) for o in options if o["label"] == chosen.get("label")), None)


def _stock_set(covered: set[str | None], scenario: Mapping[str, Any] | None) -> list[dict[str, str]]:
    """The stock not-playable options no agent option covers, the completion only while it can add (pure)."""
    return [
        completion_option(scenario) if _STOCK_INTENT[o["key"]] == "complete" else dict(o)
        for o in NOT_PLAYABLE_OPTIONS
        if _STOCK_INTENT[o["key"]] not in covered
        and (scenario is None or _STOCK_INTENT[o["key"]] != "complete" or can_complete(scenario))
    ]


def _with_run(stock: list[dict[str, str]], run: list[dict[str, str]]) -> list[dict[str, str]]:
    """*stock* with the run as it is right after the completion, else first (pure, #5322): complete first."""
    at = next((i + 1 for i, o in enumerate(stock) if _STOCK_INTENT.get(o["key"]) == "complete"), 0)
    return stock[:at] + run + stock[at:]


def _stock_run(
    given: list[Mapping[str, Any]],
    ask: Mapping[str, Any],
    scenario: Mapping[str, Any] | None,
    partial: Mapping[str, Any] | None,
) -> list[dict[str, str]]:
    """The stock run a validation card adds, as a one-item list, else ``[]`` (pure, #4817, #5322).

    The launch of the playable part on a partial card, the run of the scenario as it is on a not-playable
    one; never beside an agent option that runs the scenario, nor on a scenario with unsafe steps that
    would run (:func:`_stock_launch_wanted`, #5091).
    """
    if scenario is None or not _stock_launch_wanted(given, ask, scenario):
        return []
    return [partial_launch_option(partial) if partial is not None else run_as_is_option(scenario)]


def _threat_options(
    ask: Mapping[str, Any], partial: Mapping[str, Any] | None = None, *, scenario: Mapping[str, Any] | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """The options of a not-playable card of a case that is no patch case and its recommendation (pure,
    #2970).

    Every agent option that says what it does (an effect) is kept, its launches included (#5322), in its
    order, its key rewritten A, B, C... and a letter prefix of its label dropped; a stock not-playable
    option is added only when no agent option carries its intent, within
    :data:`~app.services.decision_ask.MAX_OPTIONS`, the reject and clean-up exit kept first when room is short
    (:func:`_fit_stock`, #4587). A recommendation on an option of the card is the agent's and never moved (#6474);
    without one, :func:`_fallback`, never the cleanup (#4817).

    *partial* (#4817): the scenario plays part of the threat. The agent's launches are kept, each saying
    what it does not test, and the stock launch of the playable part is added when the agent wrote none;
    the completion is offered only while one can still add a payload (:func:`can_complete`).
    """
    from app.services.decision_ask import MAX_OPTIONS

    scenario = partial if partial is not None else scenario
    standard = {(o["label"], o["effect"]) for o in NOT_PLAYABLE_OPTIONS} | _completion_effects(scenario)
    given = [
        o
        for o in (ask.get("options") or [])
        if isinstance(o, Mapping)
        and (o.get("label"), o.get("effect")) not in standard
        and str(o.get("effect") or "").strip()
    ]
    # #4817, #5322: every agent option stays, its launches included, partial or not playable alike.
    given = _agent_given(given)[:MAX_OPTIONS]
    covered = {_intent(o) for o in given}
    # #5091: the stock run is never added beside an agent option that runs the scenario in any wording,
    # nor on a scenario with steps judged unsafe as built.
    run = _stock_run(given, ask, scenario, partial)
    stock_set = _stock_set(covered, scenario)
    wanted = run + stock_set if partial is not None else _with_run(stock_set, run)
    stock = _fit_stock(wanted, MAX_OPTIONS - len(given))
    keys = iter("ABCDEFGH")
    options = [{**dict(o), "key": next(keys), "label": _label(o)} for o in given]
    if scenario is not None:
        options = [
            {**o, "effect": _launch_effect(str(o.get("effect") or ""), scenario)} if _intent(o) == "launch" else o
            for o in options
        ]
        options = [_guard_unsafe(o, source, scenario) for source, o in zip(given, options, strict=True)]
    options.extend({**dict(o), "key": next(keys)} for o in stock)
    return options, _agent_choice(ask, given, options) or _fallback(options, scenario)


def is_atomic_gate(payload: object) -> bool:
    """Whether a gate's work item *payload* marks it a re-test of one existing atomic test (pure, #4913)."""
    if not isinstance(payload, Mapping):
        return False
    return str(payload.get(ATOMIC_SCOPE_KEY) or "").strip().casefold() == ATOMIC_SCOPE


def launches_nothing(payload: object, ask: object = None) -> bool:
    """Whether a gate's *payload* declares that its approval launches nothing (pure, #6101).

    ``validation_scope: build`` always does. An ``approved_inject_ids`` present as an empty list does too, unless
    an option of the card *ask* runs the scenario (:func:`_runs`): an agent can send the empty list by default,
    and a person who picks that run is never refused afterwards. A missing or malformed list declares nothing.
    """
    if not isinstance(payload, Mapping):
        return False
    if str(payload.get(ATOMIC_SCOPE_KEY) or "").strip().casefold() == BUILD_SCOPE:
        return True
    raw = payload.get(APPROVED_INJECTS_KEY)
    if not isinstance(raw, list | tuple) or raw:
        return False
    options = ask.get("options") if isinstance(ask, Mapping) else None
    return not any(_runs(o) for o in options or [] if isinstance(o, Mapping))


def is_scoped_gate(payload: object, ask: object = None) -> bool:
    """Whether a gate's work item *payload* scopes it to named steps, re-tests or a build (pure, #6101).

    A declared :data:`SCOPED_SCOPES` value, a non-empty ``planned_steps`` or ``retest_ids`` list, a
    non-empty ``approved_inject_ids`` (:func:`approved_inject_ids`), or an empty one while no option of the
    card *ask* runs the scenario (:func:`launches_nothing`). An atomic gate keeps its own path, read first
    (:func:`is_atomic_gate`, #4913).
    """
    if not isinstance(payload, Mapping):
        return False
    if str(payload.get(ATOMIC_SCOPE_KEY) or "").strip().casefold() in SCOPED_SCOPES:
        return True
    for key in _SCOPING_LISTS:
        value = payload.get(key)
        if isinstance(value, list | tuple) and any(v for v in value if v not in (None, "")):
            return True
    return approved_inject_ids(payload) is not None or launches_nothing(payload, ask)


def keeps_agent_card(ask: Mapping[str, Any] | None, payload: object) -> bool:
    """Whether a validation gate keeps the agent's card (#6101): only a scope its *payload* declares (pure).

    Never inferred from the wording of *ask*: a whole-scenario card whose options read "Build the missing
    payloads" keeps the stock run-as-is option (#5322) and the patch-case handling (:func:`is_scoped_gate`).
    An option of *ask* that runs the scenario only turns off the reading of an empty approved list.
    """
    return is_scoped_gate(payload, ask)


def approved_inject_ids(payload: object) -> list[str] | None:
    """The inject ids a validation gate's *payload* approved, in order, else ``None`` (pure, #5431).

    ``None`` when the payload names no approved set (a gate filed before #5431, or one that passed at the
    fleet's level with no decision); an empty or malformed list is ``None`` too, never an empty approval:
    :func:`launches_nothing` tells an explicit empty list apart.
    """
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get(APPROVED_INJECTS_KEY)
    if not isinstance(raw, list | tuple):
        return None
    ids = [str(i).strip() for i in raw if isinstance(i, str) and i.strip()]
    return list(dict.fromkeys(ids)) or None


def filed_activations_of(payload: object) -> dict[str, bool] | None:
    """``{inject id: enabled}`` a validation gate's *payload* recorded at its filing, else ``None`` (pure, #5482)."""
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get(FILED_ACTIVATIONS_KEY)
    if not isinstance(raw, Mapping):
        return None
    out = {str(k).strip(): v for k, v in raw.items() if isinstance(k, str) and k.strip() and isinstance(v, bool)}
    return out or None


def gate_scenario_id(payload: object) -> str | None:
    """The scenario id a validation gate's *payload* names in :data:`SCENARIO_ID_KEY`, else ``None`` (pure, #5639)."""
    if not isinstance(payload, Mapping):
        return None
    raw = payload.get(SCENARIO_ID_KEY)
    if not isinstance(raw, str):
        return None
    return raw.strip() or None


def gate_scenario(events: list[Any], payload: object) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """``(the scenario the gate re-tests, the case's newest scenario when it is another one)`` (pure, #5639).

    The gate's scenario is the newest ``scenario`` event of the id its *payload* names; a payload naming
    none (a gate filed before #5639), or an id the case never recorded, reads the case's newest scenario
    as before, and the second value is then ``None``.
    """
    newest = scenario_of(events)
    wanted = gate_scenario_id(payload)
    if not wanted or newest is None or str(newest.get("scenario_id") or "").casefold() == wanted.casefold():
        return newest, None
    rows = [
        row
        for row in events
        if getattr(row, "kind", None) == SCENARIO_KIND
        and str(row.to_value or "").strip().casefold() == wanted.casefold()
    ]
    own = scenario_of(rows) if rows else None
    return (own, newest) if own is not None else (newest, None)


def _scenario_ids(events: list[Any]) -> set[str]:
    """The distinct scenario ids the case's ``scenario`` events record (pure, #5639)."""
    return {
        str(row.to_value).strip().casefold()
        for row in events
        if getattr(row, "kind", None) == SCENARIO_KIND and getattr(row, "to_value", None)
    }


def gate_package(events: list[Any], found: Mapping[str, Any] | None, latest: Mapping[str, Any] | None) -> Any:
    """The threat package of the gate's scenario *found* (pure, #5639).

    When the gate re-tests a scenario other than the case's newest (*latest* set), the threat package
    recorded with it is the newest ``threat_package`` event at or before that scenario; else, or when
    none precedes it, the case's newest package as before.
    """
    from app.services import ctem_cases_view as view_of

    at = str((found or {}).get("at") or "")
    if latest is None or not at:
        return view_of.threat_package_of(events)
    try:
        cutoff = datetime.fromisoformat(at)
    except ValueError:
        return view_of.threat_package_of(events)
    earlier = [row for row in events if getattr(row, "kind", None) == "threat_package" and row.at and row.at <= cutoff]
    return view_of.threat_package_of(earlier) or view_of.threat_package_of(events)


def other_scenario_line(found: Mapping[str, Any], latest: Mapping[str, Any]) -> str:
    """The card line naming the re-tested scenario and the case's newest one (pure, #5639)."""
    own = found.get("name") or found.get("scenario_id")
    newest = latest.get("name") or latest.get("scenario_id")
    return f"{OTHER_SCENARIO_LEAD} {own}, not the case's latest scenario {newest}."


def _with_other_scenario(
    ask: dict[str, Any], found: Mapping[str, Any] | None, latest: Mapping[str, Any] | None
) -> dict[str, Any]:
    """*ask* with :func:`other_scenario_line` when the gate re-tests another scenario, once (pure, #5639)."""
    from app.services.decision_ask import full_context, lead_full_context

    if not found or not latest:
        return ask
    rest = full_context(ask)
    if has_lead(rest, OTHER_SCENARIO_LEAD):
        return ask
    return lead_full_context(dict(ask), other_scenario_line(found, latest), rest, _MAX_CONTEXT_CHARS)


def inject_fingerprint(row: object) -> dict[str, str | None]:
    """``{contract, content}``: the payload an inject runs, for the safety guard of #6026 (pure).

    *contract* is its injector contract id (the payload id); *content* a hash of ``inject_content`` when the
    row carries it, else ``None``. A rebuilt payload is a new contract; a cleanup command added to the same
    payload keeps both.
    """
    import hashlib
    import json

    if not isinstance(row, Mapping):
        return {"contract": None, "content": None}
    raw = row.get("inject_injector_contract")
    contract = raw.get("injector_contract_id") if isinstance(raw, Mapping) else raw
    content = None
    if "inject_content" in row:
        dumped = json.dumps(row.get("inject_content"), sort_keys=True, default=str)
        content = hashlib.sha256(dumped.encode()).hexdigest()
    return {"contract": str(contract) if contract else None, "content": content}


def same_payload(filed: object, row: object) -> bool:
    """Whether *row* still runs the payload a :data:`SAFETY_FINGERPRINTS_KEY` entry *filed* recorded (pure, #6026).

    Same contract, and same content when both sides carry a content hash. An entry without a contract
    matches nothing.
    """
    if not isinstance(filed, Mapping) or not filed.get("contract"):
        return False
    now = inject_fingerprint(row)
    if now["contract"] != filed.get("contract"):
        return False
    return filed.get("content") is None or now["content"] is None or now["content"] == filed.get("content")


def safety_fingerprints_of(payload: object) -> dict[str, dict[str, Any]] | None:
    """``{inject id: {contract, content, reason}}`` a validation gate's *payload* recorded (pure, #6026)."""
    raw = payload.get(SAFETY_FINGERPRINTS_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    out = {
        str(k).strip(): dict(v)
        for k, v in raw.items()
        if isinstance(k, str) and k.strip() and isinstance(v, Mapping) and v.get("contract")
    }
    return out or None


def safety_disabled_fingerprints(rows: object, found: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The :data:`SAFETY_FINGERPRINTS_KEY` entries of the disabled injects of *rows* (pure, #6026).

    An inject counts as disabled for safety when it is disabled and runs a technique *found* records under
    ``disabled_techniques``; each entry carries the recorded reason when one names the technique.
    """
    from app.integrations.providers.openaev._common import inject_technique_ids

    disabled = {str(t).upper() for t in (found or {}).get("disabled_ids") or []}
    items = rows.get("content") if isinstance(rows, Mapping) else rows
    if not disabled or not isinstance(items, list):
        return {}
    reasons: dict[str, str] = {}
    shared: str | None = None
    for group in (found or {}).get("disabled_reasons") or []:
        why = _plain(group.get("reason")) if isinstance(group, Mapping) else None
        if not why:
            continue
        ids = [str(t).upper() for t in group.get("ids") or []]
        if not ids:
            shared = shared or why
        for technique in ids:
            reasons.setdefault(technique, why)
    out: dict[str, dict[str, Any]] = {}
    for row in items:
        if not isinstance(row, Mapping) or not row.get("inject_id") or row.get("inject_enabled") is not False:
            continue
        techniques = [t.upper() for t in inject_technique_ids(dict(row)) if t.upper() in disabled]
        fingerprint = inject_fingerprint(row)
        if not techniques or not fingerprint["contract"]:
            continue
        why = next((reasons[t] for t in techniques if t in reasons), shared)
        out[str(row["inject_id"])] = {**fingerprint, "techniques": techniques, "reason": why}
    return out


def carried_safety_fingerprints(
    earlier: Mapping[str, Any] | None, fresh: Mapping[str, Any] | None
) -> dict[str, dict[str, Any]]:
    """The :data:`SAFETY_FINGERPRINTS_KEY` entries a gate filed again records (pure, #6026).

    An inject an earlier gate of the case fingerprinted keeps that entry: the payload judged unsafe is the
    one a launch compares with, so a rebuilt payload (new contract) runs. Only an inject no earlier gate
    recorded takes its *fresh* entry.
    """
    out = {str(k): dict(v) for k, v in (fresh or {}).items() if isinstance(v, Mapping)}
    out.update({str(k): dict(v) for k, v in (earlier or {}).items() if isinstance(v, Mapping)})
    return out


async def _earlier_safety_fingerprints(db: AsyncSession, case_id: object) -> dict[str, dict[str, Any]] | None:
    """The :data:`SAFETY_FINGERPRINTS_KEY` entries of the newest validation gate filed for *case_id* (#6026).

    ``None`` when no gate recorded any or the database cannot be read; never raises.
    """
    from sqlalchemy import select

    from app.models.work_item import WorkItem
    from app.services.ctem_case_gate_records import GATE_ITEM_PREFIXES

    keys = [prefix + str(case_id) for prefix in GATE_ITEM_PREFIXES["ctem.validation.non_readonly"]]
    try:
        found = (
            await db.execute(
                select(WorkItem.payload)
                .where(WorkItem.correlation_key.in_(keys))
                .order_by(WorkItem.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    except Exception:
        logger.info("CTEM validation: earlier safety fingerprints of case %s not read", case_id, exc_info=True)
        return None
    return safety_fingerprints_of(found)


def activations_of(rows: object) -> dict[str, bool]:
    """``{inject id: enabled}`` of a GET /api/scenarios/{id}/injects answer, list or page (pure, #5482)."""
    items = rows.get("content") if isinstance(rows, Mapping) else rows
    if not isinstance(items, list):
        return {}
    return {
        str(r["inject_id"]): r.get("inject_enabled") is not False
        for r in items
        if isinstance(r, Mapping) and r.get("inject_id")
    }


async def with_filed_activations(
    db: AsyncSession, correlation_key: object, payload: dict[str, Any] | None, user_id: object = None
) -> Any:
    """*payload* with :data:`FILED_ACTIVATIONS_KEY` for a validation gate whose case names a scenario (#5482).

    The activations of the case scenario's injects, read in OpenAEV as *user_id* when the gate is filed, are
    the state the launch it approves restores. Any other key, a payload that already carries them, a case
    with no scenario or an OpenAEV that does not answer: *payload* as given. Never fails the filing.
    """
    given = payload if isinstance(payload, dict) else {}
    if FILED_ACTIVATIONS_KEY in given or not user_id:
        return payload
    from app.services import ctem_control_measurement as measurement

    case_id = measurement.case_id_of(correlation_key)
    if case_id is None or is_atomic_gate(given):
        return payload
    from app.services import ctem_cases_store as store

    try:
        events = (await store.events_of(db, [case_id])).get(case_id, [])
        # #5639: the scenario the gate names, not the case's newest on a merged case.
        found, _latest = gate_scenario(events, given)
        scenario_id = (found or {}).get("scenario_id")
        if not scenario_id:
            return payload
        if not gate_scenario_id(given) and len(_scenario_ids(events)) == 1:
            # A one-scenario case: the gate records it, so a later merge never moves its card (#5639).
            given = {**given, SCENARIO_ID_KEY: str(scenario_id)}
            payload = given
        from app.integrations.providers.openaev import scenario_reads
        from app.services.ctem.core.product_credentials import user_creds

        # release False: the work item write's transaction stays open under this read.
        cred = await user_creds(db, str(user_id), SCENARIO_PROVIDER, release=False)
        if cred is None:
            return payload
        base_url, headers = cred
        resp, err = await scenario_reads.scenario_injects(
            base_url, headers, scenario_id, "inject activations at gate filing"
        )
        if err or resp is None or not resp.content:
            return payload
        rows = resp.json()
        activations = activations_of(rows)
        # #6026: the payload each inject disabled for safety carries now; a launch never enables it unchanged.
        safety = safety_disabled_fingerprints(rows, found)
    except Exception:  # the gate is filed whatever OpenAEV answers
        logger.info("CTEM validation: activations of case %s not recorded at filing", case_id, exc_info=True)
        return payload
    # A gate filed again after a rebuild keeps the payload judged unsafe, never the rebuilt one (#6026).
    safety = carried_safety_fingerprints(await _earlier_safety_fingerprints(db, case_id), safety)
    if not activations:
        return payload
    return {**given, FILED_ACTIVATIONS_KEY: activations, **({SAFETY_FINGERPRINTS_KEY: safety} if safety else {})}


def _with_agent_question(ask: Mapping[str, Any], context: str) -> str:
    """*context* with the agent's own question first, when the platform replaces it on the card (pure, #5507).

    The partial and not-playable cards ask their stock question; the agent's, where it often states the
    blocker, is kept first in the context (so in ``context_full``) and on the card when it fits. A stock
    question, or one the context already holds on a line, adds nothing.
    """
    question = " ".join(str(ask.get("question") or "").split())
    if not question or question in {PARTIAL_QUESTION, NOT_PLAYABLE_QUESTION}:
        return context
    if any(line.strip() == question for line in str(context or "").splitlines()):
        return context
    return f"{question}\n{context}" if context else question


def complete_ask(
    ask: Mapping[str, Any],
    found: Mapping[str, Any] | None,
    package: Mapping[str, Any] | None,
    threat: str | None,
    *,
    patch_case: bool = False,
    checks_ran: int = 0,
    version_check_failed: bool = False,
    atomic: bool = False,
    scoped: bool = False,
    approved: int = 0,
) -> dict[str, Any]:
    """*ask* with the scenario and the threat package in ``links`` and, when the scenario is not
    playable, the not-playable line and the options of :func:`_threat_options` (pure).

    On a patch case (*patch_case*), every agent option is kept and the read-only version check added when
    none closes the case (:func:`_patch_options`, #2683, #2749, #2970). The agent's context keeps its figures and requests first
    when it does not fit after the platform line (#2749). *checks_ran* and *version_check_failed* come from
    the case (:func:`case_checks`, #4590). An *atomic* gate (:func:`is_atomic_gate`) gains the links only (#4913).
    A *scoped* gate (:func:`keeps_agent_card`, #6101) keeps the agent's question, options and recommendation:
    it gains the links and the partial or not-playable line in its context, never a stock option; *approved*
    is how many injects its payload approved (:func:`approved_inject_ids`, #6110).
    """
    from app.services.decision_ask import full_context, lead_full_context

    out = dict(ask)
    links = [dict(link) for link in (out.get("links") or []) if isinstance(link, Mapping)]
    known = {str(link.get("url") or "") for link in links}
    wanted: list[dict[str, str]] = []
    if found and found.get("url"):
        wanted.append({"label": f"Scenario: {found.get('name') or 'OpenAEV'}"[:120], "url": str(found["url"])})
    if package and package.get("url"):
        wanted.append(
            {"label": f"Threat package: {package.get('name') or 'OpenCTI'}"[:120], "url": str(package["url"])}
        )
    for link in wanted:
        if link["url"] not in known:
            links.append(link)
            known.add(link["url"])
    if links:
        out["links"] = links[:5]
    if atomic:
        # #4913: a re-test of one atomic test runs no scenario; the agent's card describes the decision.
        return out
    if scoped:
        return _scoped_card(out, found, threat, checks_ran=checks_ran, package=package, approved=approved)
    if found is not None and is_partial(found):
        # #4817: at least one inject plays: the launch of the playable part is always kept, the card says
        # what will not be tested, and the completion is offered only while it can still add a payload.
        head = partial_line(found)
        rest = full_context(out)
        if not has_lead(rest, PARTIAL_LEAD):
            # #5507: the agent's question, where it states the blocker, is never lost to the stock one.
            rest = _with_agent_question(ask, rest)
        out["question"] = PARTIAL_QUESTION
        if patch_case:
            out["options"], out["recommendation"] = _patch_options(
                ask, version_check_failed=version_check_failed, partial=found
            )
        else:
            out["options"], out["recommendation"] = _threat_options(ask, found)
        if not has_lead(rest, PARTIAL_LEAD):
            out = lead_full_context(
                out, head, rest, _MAX_CONTEXT_CHARS, keep=_keeps_sentence, detail=untested_detail(found)
            )
    elif found and found.get("techniques_total") is not None and not found.get("playable"):
        named_package = bool(package and package.get("name") and package.get("name") == threat)
        head = not_playable_line(found, threat, checks_ran=checks_ran, package=named_package)
        # The agent's whole context, its part the card cut included (#2800).
        rest = full_context(out)
        if not has_lead(rest, NOT_PLAYABLE_LEAD):
            rest = _with_agent_question(ask, rest)
        out["question"] = NOT_PLAYABLE_QUESTION
        if patch_case:
            out["options"], out["recommendation"] = _patch_options(
                ask, version_check_failed=version_check_failed, scenario=found
            )
        else:
            out["options"], out["recommendation"] = _threat_options(ask, scenario=found)
        if not has_lead(rest, NOT_PLAYABLE_LEAD):
            keep = _keeps_sentence if patch_case else None
            out = lead_full_context(out, head, rest, _MAX_CONTEXT_CHARS, keep=keep)
    return out


def _scoped_card(
    out: dict[str, Any],
    found: Mapping[str, Any] | None,
    threat: str | None,
    *,
    checks_ran: int = 0,
    package: Mapping[str, Any] | None = None,
    approved: int = 0,
) -> dict[str, Any]:
    """*out* of a scoped gate with the scenario line in its context (pure, #6101).

    #6110: a launch of *approved* injects gets :func:`scoped_partial_line`, and an agent count of untested
    techniques that differs from the scenario record is followed by the record's count.

    A step re-test or a build step is no whole-threat decision: the agent's question, options, keys and
    recommendation stay as written; the partial or not-playable line says what the scenario misses. An
    option that runs injects of the scenario keeps the unsafe-step and re-enable confirmations
    (:func:`_guard_unsafe`, #5091, #6026): a step re-test or an approved-inject launch runs scenario injects.
    """
    from app.services.decision_ask import full_context, lead_full_context

    if found is not None and isinstance(out.get("options"), list):
        out["options"] = [_guard_unsafe(dict(o), o, found) if isinstance(o, Mapping) else o for o in out["options"]]
    detail = ""
    if found is not None and is_partial(found):
        detail = untested_detail(found)
        head = scoped_partial_line(found, approved) if approved else partial_line(found)
        lead = PARTIAL_LEAD
        # #6110: an agent count of untested techniques that differs from the scenario record names it.
        out = _reconciled_counts(out, untested(found)["count"])
    elif found and found.get("techniques_total") is not None and not found.get("playable"):
        named_package = bool(package and package.get("name") and package.get("name") == threat)
        head = not_playable_line(found, threat, checks_ran=checks_ran, package=named_package)
        lead = NOT_PLAYABLE_LEAD
    else:
        return out
    rest = full_context(out)
    if has_lead(rest, lead):
        return out
    return lead_full_context(out, head, rest, _MAX_CONTEXT_CHARS, keep=_keeps_sentence, detail=detail)


#: #6110: the number words an agent writes a technique count with, up to twenty.
_NUMBER_WORDS: dict[str, int] = {
    word: value
    for value, word in enumerate(
        re.findall(
            r"\w+",
            "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
            "sixteen seventeen eighteen nineteen twenty",
        )
    )
}
#: #6110: a count (digits or a number word), at most four words, then "untested" or "not (be) tested". #6185:
#: only a count of techniques: the word "technique(s)" follows the count among those words, so a count of
#: devices, assets or steps is never read.
_UNTESTED_COUNT = re.compile(
    r"\b(\d{1,3}|" + "|".join(_NUMBER_WORDS) + r")\b(?=(?:[ \t]+[A-Za-z][A-Za-z'&-]*){0,3}?[ \t]+techniques?\b"
    r"(?:[ \t]+[A-Za-z][A-Za-z'&-]*){0,3}?[ \t]+(?:untested|not[ \t]+(?:be[ \t]+)?tested)\b)",
    re.I,
)
#: #6185: the separate sentence that follows the sentence holding an agent count the scenario record does not
#: carry, with the record's count; the agent's sentence itself is never edited.
_COUNT_SENTENCE = "The scenario record counts {count} technique{plural} untested by any launch."
#: The parenthetical an earlier build inserted after the agent's count (#6110), removed on the next completion.
_LEGACY_COUNT_NOTE = re.compile(r" \(scenario record: \d+ untested by any launch\)")


def reconciled_count_text(text: str, platform: int) -> str:
    """*text* with the scenario record's count said after a differing count of untested techniques (pure, #6110).

    A count is digits or a number word up to twenty, followed within a few words by "technique(s)" then
    "untested" or "not (be) tested" (#6185: a count of devices, assets or steps is never read). The agent's
    sentence is kept as written; one separate sentence (:data:`_COUNT_SENTENCE`) follows the first sentence
    whose count differs from *platform*, never an insertion inside it. A text already carrying that sentence,
    or whose counts all match, is unchanged.
    """
    text = _LEGACY_COUNT_NOTE.sub("", str(text or ""))
    sentence = _COUNT_SENTENCE.format(count=platform, plural="" if platform == 1 else "s")
    if sentence in text:
        return text
    for match in _UNTESTED_COUNT.finditer(text):
        raw = match.group(1)
        value = int(raw) if raw.isdigit() else _NUMBER_WORDS[raw.lower()]
        if value == platform:
            continue
        end = re.search(r"[.!?](?=\s|$)", text[match.end() :])
        at = match.end() + end.end() if end else len(text)
        head, tail = text[:at].rstrip(), text[at:]
        joined = head if head.endswith((".", "!", "?")) else f"{head}."
        return f"{joined} {sentence}{tail}"
    return text


def _reconciled_counts(out: dict[str, Any], platform: int) -> dict[str, Any]:
    """*out* with the agent counts of untested techniques reconciled in its effects and context (pure, #6110)."""
    from app.services.decision_ask import FULL_CONTEXT_FIELD, MAX_EFFECT_CHARS, fit

    if isinstance(out.get("options"), list):
        options: list[Any] = []
        for option in out["options"]:
            if isinstance(option, Mapping) and isinstance(option.get("effect"), str):
                effect = reconciled_count_text(option["effect"], platform)
                if effect != option["effect"]:
                    option = {**option, "effect": fit(effect, MAX_EFFECT_CHARS)}
            options.append(option)
        out["options"] = options
    for field in ("context", FULL_CONTEXT_FIELD):
        if isinstance(out.get(field), str):
            out[field] = reconciled_count_text(out[field], platform)
    return out


def scoped_partial_line(found: Mapping[str, Any], approved: int) -> str:
    """The card line of a launch of *approved* injects of a scenario playable in part (pure, #6110).

    The scenario record holds no technique per inject: the line names the approved steps the launch plays and
    says plainly that the technique figures after them are the whole scenario's, never the launch's.
    """
    playable = found.get("techniques_playable") or 0
    total = found.get("techniques_total") or 0
    gap = untested(found)
    noun = "step" if approved == 1 else "steps"
    line = (
        f"{PARTIAL_LEAD} this launch plays the {approved} approved {noun} only. Whole scenario, not this launch: "
        f"{playable} of {total} techniques are playable"
    )
    if gap["count"]:
        line += f"; {gap['count']} will not be tested by any launch: {gap['brief']}"
    return f"{line}. {SCOPED_PARTIAL_RUN}"


#: #6110: the closing sentence of :func:`scoped_partial_line`.
SCOPED_PARTIAL_RUN = "This run validates the approved steps only, never the whole threat."


async def complete_gate_ask(
    db: AsyncSession,
    correlation_key: object,
    ask: Mapping[str, Any] | None,
    *,
    payload: object = None,
    user_id: object = None,
) -> Mapping[str, Any] | None:
    """*ask* completed from its case when it is a validation card, else as given (#2468).

    Never fails a work item write: a case that cannot be read leaves the ask as given. The item's
    *payload* says whether the gate re-tests one atomic test (:func:`is_atomic_gate`, #4913). The scenario's
    OpenAEV healthcheck, read as *user_id* (the item's user), is said first when it reports an error
    (:mod:`ctem_validation_healthcheck`, #5302); a healthcheck that could not be read says so too, with the
    precondition recorded on *payload* (#5507). The recommendation stays the agent's (#7190). Every run
    option carries an unscored sentence while a check fails under OpenAEV scoring (#6091).
    """
    if not ask:
        return ask
    from app.services import ctem_control_measurement as measurement
    from app.services import ctem_validation_healthcheck as healthcheck

    # #6091: the card is completed from the agent's own effects; the unscored sentence is written again below.
    ask = healthcheck.without_unscored(ask)

    case_id = measurement.case_id_of(correlation_key)
    if case_id is None:
        return ask
    from app.models.ctem_case import CtemCase
    from app.services import ctem_cases_store as store

    try:
        case = await db.get(CtemCase, case_id)
        if case is None:
            return ask
        events = (await store.events_of(db, [case.id])).get(case.id, [])
    except Exception:  # the card is written whatever the case answers
        logger.info("CTEM validation scenario unavailable for %s", case_id, exc_info=True)
        return ask
    # #5639: the scenario the gate re-tests (named on its payload) and the package recorded with it; on a
    # merged case the newest scenario event may be another threat's.
    found, latest = gate_scenario(events, payload)
    package = gate_package(events, found, latest)
    if found is None and package is None:
        return ask
    atomic = is_atomic_gate(payload)
    # #6101: a step re-test or a build-only gate keeps the agent's card; only the links and the line are added.
    scoped = not atomic and keeps_agent_card(ask, payload)
    if found is None and not atomic and not scoped and package and package.get("coverage_id"):
        # #4964: the coverage built no scenario yet: never a launch card on a test nobody can open.
        from app.services import ctem_coverage_watchdog as watchdog

        return complete_ask(watchdog.scenario_missing_ask(ask, package), None, package, package.get("name"))
    # The threat is what the scenario emulates: the threat package, else the scenario itself; never
    # the case title, which names the remediation (UX round 1 of #2485).
    threat = (package or {}).get("name") or (found or {}).get("name") or None
    checks_ran, version_check_failed = case_checks(getattr(case, "validations", None), events)
    out = complete_ask(
        ask,
        found,
        package,
        threat,
        patch_case=getattr(case, "remediation_kind", None) in PATCH_KINDS,
        checks_ran=checks_ran,
        version_check_failed=version_check_failed,
        atomic=atomic,
        scoped=scoped,
        approved=len(approved_inject_ids(payload) or []) if scoped else 0,
    )
    if atomic or not found or not found.get("scenario_id"):
        return out
    out = _with_other_scenario(out, found, latest)
    errors = await healthcheck.scenario_errors(db, user_id, found["scenario_id"])
    # #6665: read whatever the healthcheck answers: a step with no expectation fails no check and is not run.
    rows = (
        None
        if launches_nothing(payload, ask)
        else await healthcheck.scenario_injects(db, user_id, found["scenario_id"])
    )
    left_out = healthcheck.steps_left_out(rows, out.get("options"), payload)
    if errors is not None:
        # #6171: a collector error is judged per inject, against the injects each option plays.
        coverage = (
            await healthcheck.scenario_coverage(db, user_id, rows) if healthcheck.COLLECTOR_CHECK in errors else None
        )
        return healthcheck.apply_errors(out, errors, payload=payload, coverage=coverage, left_out=left_out)
    # #5552: the platform could not read it; a healthcheck the filing agent read and recorded leads instead.
    recorded = healthcheck.recorded_healthcheck(payload)
    if recorded is not None:
        failed, warned = recorded
        return healthcheck.apply_errors(out, failed, payload=payload, warnings=warned, left_out=left_out)
    reason = healthcheck.last_unread_reason()
    return healthcheck.apply_errors(out, None, payload=payload, reason=reason, left_out=left_out)
