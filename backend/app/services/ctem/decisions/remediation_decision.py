# SPDX-License-Identifier: Apache-2.0

"""The remediation decision of a CTEM case (CTEM-17, gate B): decided by policy, or one decision of the unified system.

No decision structure lives on the case (KB 34 s.6.1): the decision is the
gate ``ctem.remediation.decision`` of the fleet's approval catalog (CTEM-34).
This module holds the rules, no model call:

- :func:`parse_options`: the options the fleet built (each with its cost,
  expected loss before and after, residual risk, time to apply, and the
  pre-approved runbook it matches, when any), figures read from OpenCRQ by the
  run with its own user's identity. Each figure names the source it was read
  from (``sources``); a figure with none is refused, never stored (#2935).
- :func:`decide`: whether the decision waits for a person. The gate waits when
  the fleet's level or pin says so; else, only when the organization set an
  approval threshold (``risk_appetite.approval_threshold``) and the case's
  expected loss is above it (or unknown), and the recommended option is not a
  pre-approved runbook. With no threshold set it is decided by policy. An
  option whose effect reaches past the case (``tenant_wide``: an OpenCRQ
  control capability rating applies to every scenario linked to the
  capability) always waits, whatever the pin and the threshold (#2937): the
  case's expected loss does not measure it. An option that is irreversible
  (archive, decommission, delete: declared, or read from its label) or carries
  owner ``preconditions`` waits for a person whatever the threshold, a ``run``
  pin or a pre-approved runbook; only the Full autonomous level lets it through
  (#2947).
- :func:`decision_ask`: the ask of the unified decision system
  (``services/decision_ask.py``: question, options with their effect, the
  recommendation) when it waits. Figures are left out for a user who cannot
  read OpenCRQ.

The case keeps the outcome in its event trail (``threat_package.record_gate``
plus one ``note`` naming the option). Every viewer of the case reads that
trail, so it never carries an OpenCRQ figure (cost, expected loss, threshold).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.services.ctem.cases import case_severity, decision_notes
from app.services.ctem.decisions import card_quality, gate_answer

MAX_OPTIONS = 6
#: The room of each option text on the card (#2174): a longer text is refused, never cut,
#: so the decider reads what the agent meant and the agent rewrites it shorter.
TEXT_LIMITS: dict[str, int] = {
    "label": 120,
    "residual_risk": 160,
    "time_to_apply": 60,
    "runbook": 120,
    "not_priced_reason": 120,
}
#: The room of one precondition on the card and the ticket, and how many an option holds (#2947).
PRECONDITION_LIMIT = 120
MAX_PRECONDITIONS = 3
#: The words that make an option irreversible whatever the agent declared (#2947): an archive,
#: a decommission or a deletion is not undone by reopening the case.
_IRREVERSIBLE = re.compile(
    r"\b(archiv(?:e|es|ed|ing)|decommission(?:s|ed|ing)?|delet(?:e|es|ed|ing|ion)|destroy(?:s|ed|ing)?|"
    r"wip(?:e|es|ed|ing)|purg(?:e|es|ed|ing)|eras(?:e|es|ed|ing))\b",
    re.IGNORECASE,
)
#: How the card states the flag (#3062): true of an archive an owner can lift on the target system too.
NOT_UNDONE_BY_REOPENING = "not undone by reopening the case"
#: The autonomy level that lets an irreversible option or one with preconditions pass by policy (#2947).
FULLY_AUTONOMOUS = "autonomous"
#: What an option without figures reads when the agent gave no reason (#2174).
NOT_PRICED_DEFAULT = "no risk figures given"
#: What an unpriced option reads when risk figures were readable but no risk read was recorded on the case
#: (#5564): the Risk step was skipped, which is allowed, and the card says so instead of implying no figure.
RISK_STEP_SKIPPED = "risk step skipped"
#: The figures of an option; each one names its source in ``sources`` (#2935).
FIGURES: tuple[str, ...] = ("cost", "expected_loss_before", "expected_loss_after")
#: The expected loss of an option counts only as this pair, read from one what-if or treatment plan (#4791).
LOSS_PAIR: tuple[str, str] = ("expected_loss_before", "expected_loss_after")
#: The one ``sources`` key that names the what-if or treatment plan both figures of the pair come from (#4791).
LOSS_PAIR_SOURCE = "expected_loss"
#: The room of one figure source (a scenario, what-if or treatment plan reference).
SOURCE_LIMIT = 200
#: The widest currency an effect line names: an ISO 4217 code is three letters (#2179).
_WIDEST_CURRENCY = "XXX"
#: The room of the case summary that leads the card's context (#4793): what was observed, what
#: validation proved and how, why the decision is needed now. Refused when longer, never cut.
SUMMARY_LIMIT = 600
#: The waiting reason a card states when the fleet's gate waits (#4793): never the level or fleet name.
GATE_WAITS_PLAIN = "Your fleet's settings ask a person to choose."


class DecisionInputError(ValueError):
    """The options or the recommendation are not usable; nothing is decided."""


@dataclass(frozen=True)
class RemediationOption:
    key: str
    label: str
    cost: float | None = None
    expected_loss_before: float | None = None
    expected_loss_after: float | None = None
    residual_risk: str = ""
    time_to_apply: str = ""
    runbook: str = ""
    preapproved: bool = False
    not_priced_reason: str = ""
    #: An effect past the case (an OpenCRQ control capability rating), declared or read from the label (#2937).
    tenant_wide: bool = False
    #: Not undone by reopening the case (archive, decommission, delete), declared or read from the label (#2947).
    irreversible: bool = False
    #: What the organization requires before the option is applied, in plain words (#2947).
    preconditions: tuple[str, ...] = ()
    #: The end date of the option that accepts the risk: a day, ``none`` for no end date (#7270).
    accepted_until: str = ""

    @property
    def accepts_risk(self) -> bool:
        """Whether choosing this option accepts the risk on the card, as the answer reads it."""
        return gate_answer.option_accepts(gate_answer.REMEDIATION_GATE, self.key, self.label)

    @property
    def needs_person(self) -> bool:
        """Whether only a person (or the Full autonomous level) may choose this option (#2947)."""
        return self.irreversible or bool(self.preconditions)

    @property
    def priced(self) -> bool:
        """Whether the option carries a cost or an expected loss pair (each sourced, ``parse_options``)."""
        return self.cost is not None or self.loss_paired

    @property
    def loss_paired(self) -> bool:
        """Whether both figures of the expected loss pair are given (#4791): a lone figure never prices the option."""
        return self.expected_loss_before is not None and self.expected_loss_after is not None


@dataclass(frozen=True)
class Decision:
    """What the rule decided: ``waits`` for a person, or ``chosen`` by policy, with the reason."""

    waits: bool
    reason: str
    chosen: str = ""
    figures_shown: bool = True
    notes: list[str] = field(default_factory=list)
    trail_reason: str = ""
    #: The waiting reason the decision card states, in plain words, when it differs from ``reason`` (#4793).
    card_reason: str = ""

    @property
    def case_reason(self) -> str:
        """The reason written on the case trail, which every viewer of the case reads: never an OpenCRQ figure."""
        return self.trail_reason or self.reason

    @property
    def ask_reason(self) -> str:
        """The reason the decision card states (#4793): the gate's internals stay in ``reason`` and the trail."""
        return self.card_reason or self.reason


def case_summary(value: Any) -> str:
    """The case facts that lead the decision card (#4793), whitespace collapsed; refused when missing or unreadable.

    Refused, never cut (#3609): the decider reads what the agent meant, and the
    agent rewrites it shorter or in plain words.
    """
    from app.services.decision_ask import unreadable_reasons

    text = " ".join(str(value or "").split())
    if not text:
        raise DecisionInputError(
            "summary is required: the case facts the person decides on, in plain words (what was observed, "
            "from which source, passive or active, and when; what validation proved and how; why the decision "
            f"is needed now), at most {SUMMARY_LIMIT} characters"
        )
    if len(text) > SUMMARY_LIMIT:
        raise DecisionInputError(
            f"summary is {len(text)} characters, the card holds {SUMMARY_LIMIT}: write it shorter and put "
            "the detail in the case notes"
        )
    reasons = unreadable_reasons(text)
    if reasons:
        raise DecisionInputError(
            f"summary is read by a person on the decision card and holds {'; '.join(reasons)}. "
            "Write it in plain words and put the id in the case notes"
        )
    return text


def _number(value: Any, name: str) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise DecisionInputError(f"{name} must be a number") from exc
    if number < 0:
        raise DecisionInputError(f"{name} cannot be negative")
    return number


def _text(value: Any, limit: int) -> str:
    from app.services.decision_ask import fit

    return fit(" ".join(str(value or "").split()), limit)


def _field(item: dict[str, Any], name: str, key: str, problems: list[str]) -> str:
    """An option text, whitespace collapsed; one over its room is added to *problems* with its length (#2174, #3609).

    The text is kept whole so every other length of the call is measured too: the
    caller refuses all of them in one answer, never one per call.
    """
    text = " ".join(str(item.get(name) or "").split())
    limit = TEXT_LIMITS[name]
    if len(text) > limit:
        problems.append(f"option {key or '?'} {name} is {len(text)} characters, the card holds {limit}")
    return text


def _sources(item: dict[str, Any], key: str, problems: list[str]) -> dict[str, str]:
    """The figures of *item* that name a source (#2935): ``sources`` maps a figure name to its reference.

    ``sources.expected_loss`` names the one what-if or treatment plan both figures of the
    expected loss pair were read from (#4791). A reference over its room is added to
    *problems* (#3609).
    """
    raw = item.get("sources")
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, dict):
        raise DecisionInputError(f"option {key or '?'} sources must be an object keyed by figure name")
    named: dict[str, str] = {}
    for name, value in raw.items():
        text = " ".join(str(value or "").split())
        if len(text) > SOURCE_LIMIT:
            problems.append(f"option {key or '?'} sources.{name} is {len(text)} characters, at most {SOURCE_LIMIT}")
        if text:
            named[str(name)] = text
    shared = named.pop(LOSS_PAIR_SOURCE, "")
    if shared:
        for name in LOSS_PAIR:
            named.setdefault(name, shared)
    return named


def _length_refusal(problems: list[str]) -> DecisionInputError:
    """One refusal naming every text over its room, with its length and its limit (#3609)."""
    if len(problems) == 1:
        return DecisionInputError(f"{problems[0]}: write it shorter and put the detail in the case notes")
    listed = "; ".join(problems)
    return DecisionInputError(
        f"{len(problems)} texts are over their room: {listed}. Write each shorter and put the detail in the case notes"
    )


def _check_sourced(option: RemediationOption, sourced: dict[str, str]) -> None:
    """Refuse a figure no source backs (#2935), before any gate or threshold is read.

    A cost or an expected loss is what a risk quantification tool returned for this
    option (a scenario run, a what-if, a treatment plan). An estimate would be
    recorded as priced, could decide the case by policy under the approval
    threshold and would show a risk reduction nobody computed.
    """
    missing = [name for name in FIGURES if getattr(option, name) is not None and name not in sourced]
    if missing:
        raise DecisionInputError(
            f"option {option.key} gives {', '.join(missing)} with no source. Name the risk quantification "
            f"scenario, what-if or treatment plan each figure was read from in sources (sources.{missing[0]}), "
            "or leave the figure out and say why in not_priced_reason: the card then shows it as not priced. "
            "Never estimate a cost or an expected loss"
        )
    _check_loss_pair(option, sourced)


def _check_loss_pair(option: RemediationOption, sourced: dict[str, str]) -> None:
    """Refuse an expected loss that is not a before/after pair from one what-if or treatment plan (#4791).

    A lone ``expected_loss_before`` is a figure the option does not change: most often a
    scenario figure held as context. Shown as the option's price, it reads as a risk the
    fix removes, and through :func:`case_expected_loss` it would decide the threshold.
    """
    given = [name for name in LOSS_PAIR if getattr(option, name) is not None]
    if not given:
        return
    rule = (
        "an expected loss counts only as a pair, expected_loss_before and expected_loss_after read from the "
        "same what-if or treatment plan of this option (one source, sources.expected_loss)"
    )
    fix = (
        "Leave both out and say why in not_priced_reason, or run the what-if for this option and give both. "
        "A scenario figure held as context is never an option figure"
    )
    if len(given) == 1:
        missing = next(name for name in LOSS_PAIR if name not in given)
        raise DecisionInputError(f"option {option.key} gives {given[0]} without {missing}: {rule}. {fix}")
    before, after = (sourced.get(name, "").casefold() for name in LOSS_PAIR)
    if before != after:
        raise DecisionInputError(
            f"option {option.key} reads expected_loss_before and expected_loss_after from two sources: {rule}. {fix}"
        )


def is_irreversible_text(text: str) -> bool:
    """Whether *text* names an archive, a decommission or a deletion (#2947), whatever the agent declared."""
    return bool(_IRREVERSIBLE.search(text or ""))


def _preconditions(item: dict[str, Any], key: str, problems: list[str]) -> tuple[str, ...]:
    """The owner preconditions of an option (#2947): each within its room, at most three.

    A precondition over its room, or one too many, is added to *problems* (#3609);
    the plain-words check runs once every length fits (:func:`_check_readable`).
    """
    raw = item.get("preconditions")
    if raw is None or raw == "" or raw == []:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise DecisionInputError(f"option {key or '?'} preconditions must be a list of plain sentences")
    out: list[str] = []
    for value in raw:
        text = " ".join(str(value or "").split())
        if not text:
            continue
        if len(text) > PRECONDITION_LIMIT:
            problems.append(
                f"option {key or '?'} precondition is {len(text)} characters, the card holds {PRECONDITION_LIMIT}"
            )
        if text not in out:
            out.append(text)
    if len(out) > MAX_PRECONDITIONS:
        problems.append(f"option {key or '?'} gives {len(out)} preconditions, at most {MAX_PRECONDITIONS}")
    return tuple(out)


def _accepted_until(item: dict[str, Any], key: str) -> str:
    """The end date the option carries (#7270): a day, ``none``, or empty when it gives none."""
    from app.services.decision_ask import accept_until

    try:
        return accept_until(item.get("accepted_until"))
    except ValueError as exc:
        raise DecisionInputError(
            f"option {key or '?'} accepted_until is a day (YYYY-MM-DD), or none for no end date"
        ) from exc


def with_accept_dates(options: list[RemediationOption], *, now: datetime) -> list[RemediationOption]:
    """*options* whose accept option carries its end date, the default when it gave none (#7270).

    Called when the decision is filed, so the card and the case note show the day that will be stored. A date
    that has passed is refused.
    """
    out: list[RemediationOption] = []
    for option in options:
        if option.accepts_risk and not option.accepted_until:
            day = gate_answer.default_accept_day({"key": option.key, "label": option.label}, now)
            option = replace(option, accepted_until=day.isoformat())
        until = gate_answer.option_until({"accepted_until": option.accepted_until})
        if until is not None and until <= now:
            raise DecisionInputError(
                f"option {option.key} accepted_until {option.accepted_until} has passed: give a date to come"
            )
        out.append(option)
    return out


def dated_as_card(options: list[RemediationOption], ask: Any) -> list[RemediationOption]:
    """*options* with the end dates of the card the person reads (#7270): an open card keeps its own."""
    offered = (ask or {}).get("options") if isinstance(ask, dict) else None
    dates = {str(o.get("key") or "").casefold(): str(o.get("accepted_until") or "") for o in offered or []}
    return [
        replace(o, accepted_until=dates[o.key.casefold()]) if o.accepts_risk and dates.get(o.key.casefold()) else o
        for o in options
    ]


def parse_options(raw: Any) -> list[RemediationOption]:
    """The options as given, checked: 1 to 6, unique keys, a label each, figures as sourced numbers.

    Every text over its room, in every option, the composed effect line included,
    is refused in ONE answer naming each field, its length and its limit (#3609):
    an agent never learns the limits one refusal at a time.
    """
    if not isinstance(raw, list) or not raw:
        raise DecisionInputError("options must list at least one remediation option")
    if len(raw) > MAX_OPTIONS:
        raise DecisionInputError(f"at most {MAX_OPTIONS} options")
    parsed: list[tuple[RemediationOption, set[str]]] = []
    problems: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise DecisionInputError("each option is an object with key and label")
        key = _text(item.get("key"), 40)
        label = _field(item, "label", key, problems)
        if not key or not label:
            raise DecisionInputError("each option needs a key and a label")
        if key.casefold() in seen:
            raise DecisionInputError(f"option key {key!r} is given twice")
        seen.add(key.casefold())
        runbook = _field(item, "runbook", key, problems)
        option = RemediationOption(
            key=key,
            label=label,
            cost=_number(item.get("cost"), f"{key}.cost"),
            expected_loss_before=_number(item.get("expected_loss_before"), f"{key}.expected_loss_before"),
            expected_loss_after=_number(item.get("expected_loss_after"), f"{key}.expected_loss_after"),
            residual_risk=_field(item, "residual_risk", key, problems),
            time_to_apply=_field(item, "time_to_apply", key, problems),
            runbook=runbook,
            preapproved=bool(item.get("preapproved")) and bool(runbook),
            not_priced_reason=_field(item, "not_priced_reason", key, problems),
            tenant_wide=bool(item.get("tenant_wide")),
            irreversible=bool(item.get("irreversible")),
            preconditions=_preconditions(item, key, problems),
            accepted_until=_accepted_until(item, key),
        )
        sourced = _sources(item, key, problems)
        # Measured with the end date the filing writes on an accept option that gives none (#7270).
        dated = option.accepted_until or not option.accepts_risk
        _check_effect_room(option if dated else replace(option, accepted_until="2000-01-01"), problems)
        parsed.append((option, sourced))
    if problems:
        raise _length_refusal(problems)
    out: list[RemediationOption] = []
    for option, sourced in parsed:
        _check_sourced(option, sourced)
        _check_declared_reach(option)
        _check_readable(option)
        out.append(option)
    return out


def _check_declared_reach(option: RemediationOption) -> None:
    """Refuse an option whose label says more than its flags (#2937, #2947; barrier restored by #3024).

    An end date on an option that does not accept the risk is refused too (#7270): it would be shown, never stored.

    A label that archives, decommissions or deletes, or that records or rates a
    control in OpenCRQ outside the case's scope, tells the person an effect the
    card would not state (``not undone by reopening the case``, ``applies beyond this case``) and the
    policy would not wait for. The option itself stays allowed: the agent declares
    the flag (the decision then waits for a person) or rewords the label. The
    platform never sets the flag in the agent's place.
    """
    if option.accepted_until and not option.accepts_risk:
        raise DecisionInputError(
            f"option {option.key} gives accepted_until, but choosing it does not accept the risk: give the option "
            "that accepts the risk the key accept_risk, or leave accepted_until out"
        )
    if is_irreversible_text(option.label) and not option.irreversible:
        raise DecisionInputError(
            f"option {option.key} label {option.label!r} archives, decommissions or deletes, but the option does "
            "not declare irreversible. Set irreversible: true (the decision then waits for a person and the card "
            "says it), or reword the label if the option undoes nothing. The option itself is allowed"
        )
    if names_capability_write(option.label) and not option.tenant_wide:
        raise DecisionInputError(
            f"option {option.key} label {option.label!r} records or rates a control in OpenCRQ, which applies to "
            "every scenario linked to the capability, but the option does not declare tenant_wide. Set "
            "tenant_wide: true (the decision then waits for a person and the card says it applies beyond this "
            "case), or name the case's own scope in the label. The option itself is allowed"
        )


def _check_readable(option: RemediationOption) -> None:
    """Refuse an option a person could not read on the decision card (#2899).

    The card's guard (``normalize_ask``) refuses a UUID, a hexadecimal id or SHA,
    a machine timestamp and the like in an option's label and effect. Checked
    here on the label and the composed effect line, so the refusal names its
    reason before the case is locked, whether the decision waits or not.
    """
    from app.services.decision_ask import unreadable_reasons

    problem = card_quality.id_label_problem(option.label)
    if problem:
        raise DecisionInputError(
            f"option {option.key} label {problem}: write the button as the action in plain words "
            '("Upgrade the library", "Open a ticket instead"); ids and keys go in the case notes (#3024)'
        )
    for precondition in option.preconditions:
        reasons = unreadable_reasons(precondition)
        if reasons:
            raise DecisionInputError(
                f"option {option.key} precondition is read by a person and holds {'; '.join(reasons)}: "
                "word it in plain words and put the id in the case notes"
            )
    text = f"{option.label} {_effect_line(option, figures=True, currency='')}"
    reasons = unreadable_reasons(text)
    if reasons:
        raise DecisionInputError(
            f"option {option.key} is read by a person on the decision card and holds {'; '.join(reasons)}. "
            "Word the label, residual_risk, time_to_apply, runbook and not_priced_reason in plain words "
            "and put the id in the case notes"
        )


def _check_effect_room(option: RemediationOption, problems: list[str]) -> None:
    """Add to *problems* an option whose effect line, once composed, would not fit the card (#2179, #3609).

    Each field fits its own room, but the line joins the figures (or the not-priced
    reason), the residual risk, the time to apply and the runbook: measured with
    figures shown in the widest currency, the longest the card can render, so the
    effect is never cut whoever reads it.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS

    length = len(_effect_line(option, figures=True, currency=_WIDEST_CURRENCY))
    if length > MAX_EFFECT_CHARS:
        problems.append(
            f"option {option.key} effect is {length} characters once its figures, residual risk, time to apply "
            f"and runbook are joined, the card holds {MAX_EFFECT_CHARS} (shorten residual_risk, time_to_apply, "
            "runbook, not_priced_reason or preconditions)"
        )


#: A version an option's text cites: "9.10.0", "v7.2.6" (two dotted numbers at least),
#: also when a sentence ends on it ("Upgrade to 9.10.0.").
_VERSION = re.compile(r"(?<![\w.])v?(\d+(?:\.\d+){1,3})(?!\w|\.\d)")
#: What follows a dotted number that makes it an address, never a version: a CIDR prefix
#: ("10.0.0.0/24") or a port ("10.0.0.5:443") (#2898).
_ADDRESS_TAIL = re.compile(r"[/:]\d")
#: The remediation kinds whose fix is a version, the only ones the version guard reads (#2898):
#: a ``restore_control`` or ``config`` case has no fixed version to compare an option with.
VERSIONED_KINDS: tuple[str, ...] = ("upgrade", "patch")


def _is_address_or_date(token: str, tail: str) -> bool:
    """Whether a dotted number is an IPv4 literal, a CIDR, a host:port or a dd.mm.yyyy date (#2898)."""
    if _ADDRESS_TAIL.match(tail):
        return True
    parts = token.split(".")
    if len(parts) == 4 and all(len(p) <= 3 and int(p) <= 255 for p in parts):
        return True
    if len(parts) == 3:
        day, month, year = (int(p) for p in parts)
        return len(parts[2]) == 4 and 1 <= day <= 31 and 1 <= month <= 12 and 1900 <= year <= 2199
    return False


def checks_versions(remediation_kind: str | None) -> bool:
    """Whether the version guard applies to a case of this remediation kind (#2898)."""
    return (remediation_kind or "") in VERSIONED_KINDS


def unverified_versions(raw: Any, fixed: Iterable[str]) -> list[str]:
    """The versions the options cite that the case's fixed versions do not carry (#2103 family, partner 0ae1fa2e).

    An option whose text names a version the case does not know is a claim no source backs:
    "upgrade to 9.10.0" on a case whose fixed version is unknown. An option that gives
    ``version_source`` (the advisory or release note it read) is taken as backed. An IPv4
    address, a CIDR, a host:port or a dd.mm.yyyy date is not a version (#2898).
    """
    known = {v.strip().lstrip("vV") for v in fixed if v and v.strip()}
    out: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict) or str(item.get("version_source") or "").strip():
            continue
        text = " ".join(str(item.get(k) or "") for k in ("label", "residual_risk", "runbook"))
        for match in _VERSION.finditer(text):
            if _is_address_or_date(match.group(1), text[match.end() : match.end() + 2]):
                continue
            if match.group(1) not in known and match.group(1) not in out:
                out.append(match.group(1))
    return out


#: An option label that records or rates a control in OpenCRQ (#2937): a control capability rating
#: applies to every scenario linked to the capability across the tenant, whatever the agent set
#: ``tenant_wide`` to. A label naming the case's own scope (a scope posture) stays case-bounded.
_OPENCRQ = re.compile(r"\bopencrq\b", re.IGNORECASE)
_CONTROL = re.compile(r"\b(?:control|capabilit\w*)\b", re.IGNORECASE)
_SCOPE = re.compile(r"\bscope\b", re.IGNORECASE)


def names_capability_write(label: str) -> bool:
    """Whether an option's label records or rates a control (capability) in OpenCRQ, not on a scope (#2937)."""
    text = label or ""
    return bool(_OPENCRQ.search(text) and _CONTROL.search(text) and not _SCOPE.search(text))


def recommended(options: list[RemediationOption], recommendation: str) -> RemediationOption:
    wanted = _text(recommendation, 40).casefold()
    for option in options:
        if option.key.casefold() == wanted:
            return option
    raise DecisionInputError(f"recommendation {recommendation!r} is not the key of one of the options")


@dataclass(frozen=True)
class CasePricing:
    """The options after :func:`price_from_case_risk` (#5564), the currency they read in, and why."""

    options: list[RemediationOption]
    currency: str
    #: The recommended option was priced from the case's own risk record.
    priced_from_case: bool = False
    #: No risk read is recorded on the case: the Risk step was skipped (allowed, never refused).
    risk_step_skipped: bool = False


def price_from_case_risk(
    options: list[RemediationOption], recommendation: str, currency: str, risk: dict[str, Any] | None
) -> CasePricing:
    """Price the options from the risk already recorded on the case, never gate on it (#5564).

    *risk* is ``cases_view.risk_of`` of the case events, or ``None`` when no risk read is on the
    case. When the case holds a before and an after on one scenario (a plan's simulated or a
    re-priced figure), in the caller's *currency* or with none given, and no option carries a
    figure, that pair prices the recommended option: the figures are the case's own record, never
    an estimate. When no risk read is on the case at all, the unpriced options read
    :data:`RISK_STEP_SKIPPED` instead of the caller's reason. Nothing is ever refused here.
    """
    if not risk:
        skipped = [o if o.priced else replace(o, not_priced_reason=RISK_STEP_SKIPPED) for o in options]
        return CasePricing(skipped, currency, risk_step_skipped=True)
    before = risk.get("expected_loss_before")
    after = risk.get("expected_loss_after")
    if after is None:
        after = risk.get("expected_loss_planned")
    code = str(risk.get("currency") or "").strip().upper()
    given = str(currency or "").strip().upper()
    if before is None or after is None or any(o.priced for o in options) or (given and given != code):
        return CasePricing(options, currency)
    wanted = recommendation.strip().casefold()
    out: list[RemediationOption] = []
    for option in options:
        if option.key.casefold() == wanted and not option.priced:
            option = replace(
                option,
                expected_loss_before=float(before),
                expected_loss_after=float(after),
                not_priced_reason="",
            )
        out.append(option)
    return CasePricing(out, code or currency, priced_from_case=True)


def case_expected_loss(options: list[RemediationOption]) -> float | None:
    """The case's expected loss before any treatment: the largest paired ``expected_loss_before``, else unknown.

    Only an option carrying both figures of the pair counts (#4791): a lone figure is
    never the case's expected loss, so it never decides the approval threshold.
    """
    known = [o.expected_loss_before for o in options if o.loss_paired and o.expected_loss_before is not None]
    return max(known) if known else None


@dataclass(frozen=True)
class FigureCurrency:
    """The currency the option figures were read in, and how they compare with the profile's threshold (#3068).

    ``code`` is the risk quantification currency (OpenCRQ prices in its tenant currency, USD by
    default); the figures are always shown in it, never relabelled. ``rate`` converts one unit of
    ``code`` into the profile's currency (1 when they are the same); ``None`` when the profile holds
    no reference rate, so a threshold in the profile's currency cannot be compared and the expected
    loss is unknown for it. ``line`` states the rate used, for the card.
    """

    code: str = ""
    rate: float | None = 1.0
    line: str = ""


def figure_currency(figures: str, profile: str, rate: Any = None) -> FigureCurrency:
    """How option figures read in *figures* compare with a threshold in the *profile* currency (#3068).

    *rate* is the profile's reference rate (``organization_context.reference_rate``: ``rate``,
    ``as_of``, ``source``) from *figures* into *profile*, or ``None``. No figure currency given:
    the figures are taken in the profile's currency, as before.
    """
    code = str(figures or "").strip().upper()
    target = str(profile or "").strip().upper()
    if code and not re.fullmatch(r"[A-Z]{3}", code):
        raise DecisionInputError(f"currency {figures!r} is not an ISO 4217 code (e.g. USD, EUR)")
    if not code or not target or code == target:
        return FigureCurrency(code=code or target)
    if rate is None:
        return FigureCurrency(
            code=code,
            rate=None,
            line=f"Figures in {code}; the organization profile holds no reference rate into {target}.",
        )
    value = float(rate.rate)
    return FigureCurrency(
        code=code,
        rate=value,
        line=f"Figures in {code}; 1 {code} = {value:g} {target} ({rate.source}, {rate.as_of}).",
    )


def decide(
    options: list[RemediationOption],
    recommendation: str,
    *,
    gate_waits: bool,
    gate_by: str,
    approval_threshold: float | None,
    figures_visible: bool = True,
    level: str | None = None,
    threshold_rate: float | None = 1.0,
) -> Decision:
    """Whether the remediation decision waits for a person, and why.

    *gate_waits* and *gate_by* come from the fleet's effective catalog (level
    and pin of ``ctem.remediation.decision``). A pin or level that waits always
    wins. Otherwise the threshold rule applies only when *approval_threshold*
    is set: an expected loss above it, or unknown to this user, waits unless
    the recommended option is a pre-approved runbook. No threshold: decided by
    policy. A recommended option whose effect reaches past the case
    (``tenant_wide``) always waits, whatever the pin, level and threshold
    (#2937): the case's expected loss does not measure a tenant-wide write.

    A recommended option that is irreversible or carries preconditions
    (:attr:`RemediationOption.needs_person`) waits whatever the threshold, a
    ``run`` pin or a pre-approved runbook, unless the fleet's *level* is Full
    autonomous (#2947): the expected loss measures the case, never the nature of
    the action.

    *threshold_rate* converts the option figures into the threshold's currency
    (:class:`FigureCurrency`); ``None`` (no reference rate) makes the expected
    loss unknown for the threshold, never compared across two currencies (#3068).
    """
    choice = recommended(options, recommendation)
    if gate_waits:
        return Decision(
            True, f"the gate waits ({gate_by})", figures_shown=figures_visible, card_reason=GATE_WAITS_PLAIN
        )
    if choice.tenant_wide:
        return Decision(
            True,
            "the recommended option changes a rating beyond this case (an OpenCRQ control capability "
            "applies to every scenario linked to it): a person decides it, whatever the threshold",
            figures_shown=figures_visible,
        )
    if choice.needs_person and level != FULLY_AUTONOMOUS:
        why = _needs_person_reason(choice)
        return Decision(True, why, figures_shown=figures_visible, trail_reason=why)
    if approval_threshold is not None:
        loss = case_expected_loss(options) if figures_visible else None
        loss = None if loss is None or threshold_rate is None else loss * threshold_rate
        if choice.preapproved:
            return Decision(
                False,
                f"decided by policy: pre-approved runbook {choice.runbook} ({gate_by})",
                chosen=choice.key,
                figures_shown=figures_visible,
            )
        if loss is None:
            return Decision(
                True,
                "an approval threshold is set and the expected loss is unknown",
                figures_shown=figures_visible,
            )
        if loss > approval_threshold:
            return Decision(
                True,
                f"expected loss {loss:g} is above the approval threshold {approval_threshold:g}",
                figures_shown=figures_visible,
                trail_reason="the expected loss is above the approval threshold",
            )
        return Decision(
            False,
            f"decided by policy: expected loss {loss:g} within the approval threshold {approval_threshold:g} ({gate_by})",
            chosen=choice.key,
            figures_shown=figures_visible,
            trail_reason=f"decided by policy: expected loss within the approval threshold ({gate_by})",
        )
    return Decision(False, f"decided by policy ({gate_by})", chosen=choice.key, figures_shown=figures_visible)


def _needs_person_reason(option: RemediationOption) -> str:
    """Why an option waits for a person whatever the policy (#2947), in plain words, no figure."""
    if option.irreversible and option.preconditions:
        return (
            f"option {option.key} archives, decommissions or deletes (reopening the case does not undo it) "
            "and has preconditions the organization requires"
        )
    if option.irreversible:
        # The flag means "not undone by reopening the case" (#2947), never "cannot be undone on the
        # target system": an archive an owner can lift stays flagged, and the card must not contradict it (#3062).
        return (
            f"option {option.key} archives, decommissions or deletes: reopening the case does not undo it, "
            "a person decides"
        )
    return f"option {option.key} has preconditions the organization requires"


def _money(value: float | None, currency: str = "") -> str:
    """A figure in words, with the organization's currency when the profile names one (#1598)."""
    if value is None:
        return "not priced"
    return f"{value:,.0f} {currency}" if currency else f"{value:,.0f}"


def option_effect(option: RemediationOption, *, figures: bool, currency: str = "") -> str:
    """One line per option: what it costs, the risk it leaves, how long it takes (figures only when readable).

    ``parse_options`` refuses an option whose line would exceed the card's room (#2179),
    so ``fit`` here never cuts a parsed option.
    """
    from app.services.decision_ask import MAX_EFFECT_CHARS, fit

    # *figures* false: OpenCRQ is not there or not readable, so nothing says a price is missing (#7339).
    return fit(_effect_line(option, figures=figures, currency=currency), MAX_EFFECT_CHARS) or "no details given"


def _effect_line(option: RemediationOption, *, figures: bool, currency: str) -> str:
    """The effect line of *option*, whole, before any room is applied."""
    parts: list[str] = []
    if option.accepted_until:
        # First, so no channel cuts it: the date shown is the date stored (#7270).
        parts.append(gate_answer.accept_date_words(option.accepted_until))
    # Nothing to print as figures: what the option leaves and takes leads, and "not priced" with its
    # reason follows them, never "cost unknown" three times (#2174, #4793).
    unpriced = figures and not option.priced
    if figures and not unpriced:
        # Per figure (#2935): a figure left out reads "not priced", never an invented reduction.
        parts.append(f"cost {_money(option.cost, currency)}")
        if option.loss_paired:
            parts.append(
                f"expected loss {_money(option.expected_loss_before, currency)} before, "
                f"{_money(option.expected_loss_after, currency)} after"
            )
        else:
            # Never a lone "before" amount (#4791): it would read as the price of the fix.
            parts.append("expected loss not priced")
        if option.not_priced_reason and (option.cost is None or not option.loss_paired):
            parts.append(f"not priced: {option.not_priced_reason}")
    if option.residual_risk:
        # A separator after the label: the caller's text reads as its own phrase (#4793).
        parts.append(f"residual risk: {option.residual_risk}")
    if option.time_to_apply:
        parts.append(f"time to apply {option.time_to_apply}")
    if unpriced:
        parts.append(f"not priced: {option.not_priced_reason or NOT_PRICED_DEFAULT}")
    if option.runbook:
        # Always read by the person who decides (#7187): only the head says whether it is pre-approved.
        parts.append(f"{'pre-approved runbook' if option.preapproved else 'how:'} {option.runbook}")
    if option.tenant_wide:
        parts.append("applies beyond this case")
    if option.irreversible:
        # True of every member of the class, an archive reversible on the target system included (#3062).
        parts.append(NOT_UNDONE_BY_REOPENING)
    if option.preconditions:
        parts.append(f"before applying: {'; '.join(option.preconditions)}")
    return "; ".join(parts)


#: Words left dangling at the end of a case title once its ids are taken out ("Weak key on <id>").
_TRAILING_CONNECTORS = frozenset({"on", "for", "of", "at", "in", "from", "to", "by", "with", "-", ":", "/"})


def readable_case_question(case_title: object) -> str:
    """The card question naming the case, with no id a person cannot read (#4484).

    The title is platform-derived (a signal label, an asset id when the asset
    has no name), so the calling agent cannot reword it. Each word the card's
    guard refuses is left out, with the connector it leaves dangling; when
    nothing readable remains, the question names "this CTEM case". The full
    title stays in the work item's title and description, where ids belong.
    """
    from app.services.decision_ask import unreadable_reasons

    words = [w for w in str(case_title or "").split() if not unreadable_reasons(w)]
    while words and words[-1].lower().strip(",;") in _TRAILING_CONNECTORS:
        words.pop()
    title = " ".join(words).strip(" ,;:-")
    question = f"Which remediation do we apply to the case {title}?"
    if not title or unreadable_reasons(question):
        return "Which remediation do we apply to this CTEM case?"
    return question


def decision_ask(
    case_title: str,
    options: list[RemediationOption],
    recommendation: str,
    *,
    figures: bool,
    reason: str,
    case_url: str = "",
    currency: str = "",
    severity: str = "",
    sla_due_at: Any = None,
    rate_line: str = "",
    summary: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """The ask of the unified decision system for a waiting remediation decision, validated by ``normalize_ask``.

    *currency* is the one the figures were read in (ISO 4217, #3068: the risk
    quantification currency, never a relabel); empty when none is known.
    *rate_line* states the reference rate into the profile's currency, when any. *severity* (P1 to P4) opens the context and
    *sla_due_at* is the ask's deadline, which the card shows in the reader's time
    zone (#2174). *case_title* is platform-derived: its ids are kept out of the
    question (#4484); the card's guard still refuses the caller's own text.

    The context leads with the case facts the person decides on (#4793): the
    severity and *summary* (:func:`case_summary`), then why it waits in plain
    words (*reason*: a sentence of its own when it opens with a capital, e.g.
    :data:`GATE_WAITS_PLAIN`), and the reference rate last, once, only when an
    option carries a figure.

    A *sla_due_at* already past at *now* is never the deadline (#4975): the card
    would be born overdue. The deadline is then :func:`decision_deadline` (a
    forward one from the severity's SLA hours) and the context states the breach.
    """
    from app.services.decision_ask import normalize_ask

    choice = recommended(options, recommendation)
    deadline, breached = decision_deadline(sla_due_at, severity, now=now)
    lead = f"{severity.strip()} case. " if severity and severity.strip() else ""
    if breached is not None:
        lead += f"SLA breached on {breached.date().isoformat()}. "
    facts = " ".join(str(summary or "").split())
    if facts and facts[-1] not in ".!?":
        facts += "."
    why = (reason or "").strip()
    if why[:1].isupper():
        waits = why if why[-1:] in ".!?" else f"{why}."
    else:
        waits = f"The remediation decision waits because {why.rstrip('.')}."
    priced = figures and any(o.priced for o in options)
    ask: dict[str, Any] = {
        "question": _text(readable_case_question(case_title), 500),
        "context": _text(
            " ".join(part for part in (f"{lead}{facts}".strip(), waits) if part)
            + (f" {rate_line}" if priced and rate_line else ""),
            800,
        ),
        "options": [
            {
                "key": o.key,
                "label": o.label,
                "effect": option_effect(o, figures=figures, currency=currency),
                "accepted_until": o.accepted_until,
            }
            for o in options
        ],
        "recommendation": choice.key,
    }
    if case_url:
        ask["links"] = [{"label": "The case", "url": case_url}]
    if deadline is not None:
        ask["deadline"] = deadline
    try:
        normalized = normalize_ask(ask)
    except ValueError as exc:
        # The card's own guard: its reason reaches the agent as a refusal, never "an unexpected error" (#2899).
        raise DecisionInputError(str(exc)) from exc
    if normalized is None:  # pragma: no cover - the ask above is never empty
        raise DecisionInputError("the decision could not be built")
    return normalized


def _utc(value: Any) -> datetime | None:
    """*value* (a datetime or an ISO-8601 text) in UTC; ``None`` when absent or unreadable."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def decision_deadline(
    sla_due_at: Any, severity: str = "", *, now: datetime | None = None
) -> tuple[datetime | None, datetime | None]:
    """The remediation decision's deadline and the breached SLA, ``(deadline, breached)`` (#4975).

    A SLA still ahead is the deadline (#2174) and nothing is breached. A SLA
    already past is returned as *breached*, and the deadline is *now* plus the
    severity's SLA hours (``DEFAULT_SLA_HOURS``, the case severity policy), or
    ``None`` for a severity outside it: the waiting list then falls back to the
    item's due date (#2453). Never a deadline in the past.
    """
    sla = _utc(sla_due_at)
    if sla is None:
        return None, None
    current = now or datetime.now(UTC)
    current = current if current.tzinfo else current.replace(tzinfo=UTC)
    if sla > current:
        return sla, None

    hours = case_severity.DEFAULT_SLA_HOURS.get(str(severity or "").strip().upper())
    return (current + timedelta(hours=hours) if hours else None), sla


def decision_due_at(ask: Any) -> datetime | None:
    """The due date of a remediation decision item: its ask's deadline, in UTC (#5115). Pure.

    The ask's deadline alone reaches no staleness rule: the stale flag and the
    ``work_item.past_due`` tick read ``due_at``. ``None`` when the ask has no deadline.
    """
    if not isinstance(ask, dict):
        return None
    return _utc(ask.get("deadline"))


def decision_description(summary: str, case_url: str, case_id: Any, decision: Decision) -> str:
    """The work item description of a waiting remediation decision (#4793).

    The case facts and the case link first, the plain waiting reason after them;
    the gate's internals (its key, the level or pin and the fleet) only in one
    trailing references line, for whoever audits the item.
    """
    facts = " ".join(str(summary or "").split())
    lines = [facts] if facts else []
    lines.append(f"The case: {case_url}" if case_url else f"The case: CTEM case {case_id}")
    if decision.ask_reason != decision.reason:
        lines.append(decision.ask_reason)
    lines.append(f"References: CTEM case {case_id}; gate {decision_notes.GATE_KEY}; {decision.reason}.")
    return "\n\n".join(lines)


def outcome_note(decision: Decision, options: list[RemediationOption]) -> str:
    """The case note of the outcome, in markdown for a person (#4361).

    A bold headline (the option chosen by its label, or the wait), the reason on
    the next line, the chosen option's preconditions, then one bullet per option
    by its label, never its key. The case history is read by every viewer of the
    case, whatever their own OpenCRQ access, so the note never carries a cost or
    an expected loss: the figures stay in the ask and the tool answer of the
    deciding user.
    """
    chosen = next((o for o in options if o.key == decision.chosen), None)
    if decision.chosen:
        head = f"{decision_notes.OUTCOME_DECIDED_HEAD} {chosen.label if chosen is not None else decision.chosen}**"
    else:
        head = f"{OUTCOME_WAITS_HEAD}**"
    lines = [head]
    reason = (decision.case_reason or "").strip().rstrip(".")
    if reason:
        lines.append(reason[:1].upper() + reason[1:] + ".")
    if chosen is not None and chosen.preconditions:
        # Written whoever decided (#2947): the ticket and every viewer read what must be done first.
        lines.append(f"{decision_notes.PRECONDITIONS_NOTE_HEAD} {'; '.join(chosen.preconditions)}")
    lines.append("")
    lines += [f"- **{o.label}:** {option_effect(o, figures=False)}" for o in options]
    return "\n".join(lines)[:2000]


def _card_options(ask: Any) -> list[dict[str, str]]:
    offered = ask.get("options") if isinstance(ask, dict) else None
    return [{"key": str(o.get("key") or ""), "label": str(o.get("label") or "")} for o in offered or []]


def open_card_note(ask: Any) -> str:
    """The case note of a decision already open: the options its card shows, by label (no figure, as above). Pure."""
    return "\n".join([f"{OUTCOME_WAITS_HEAD}**", "", *(f"- **{o['label']}**" for o in _card_options(ask))])[:2000]


def already_open(item: dict[str, Any]) -> dict[str, Any]:
    """The tool answer when the case's decision *item* is already open: nothing was filed or changed (#7462). Pure."""
    options = _card_options(item.get("ask"))
    waits = bool(item.get("needs_human") and options)
    what = (
        "The person reads the options below, not the ones of this call. To correct the card, call update_work_item "
        "on it with a new ask that keeps its question. When the question itself changes, cancel it before anyone "
        "answers, then call this tool again."
        if waits
        else "It asks a person nothing now (answered, or taken back): finish that work item before filing another."
    )
    return {
        "decided": False,
        "filed": False,
        "reason": f"The remediation decision of this case is already open and was not changed. {what}",
        "decision_item_id": item.get("id"),
        "open_card_options": options,
    }


OUTCOME_WAITS_HEAD = "**Remediation decision waits for a person"
