# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: the quality barriers of a decision card an agent writes (#3024).

A CTEM gate card (a work item ask keyed by a gate, ``ctem_gate_order.gate_of``)
is how a person decides a case: it must be understood on its own, with no
useless line. The barriers here refuse what lowers the quality of that
decision, each with a message saying how to rewrite the card. They never read
what an option does: reject and clean up, skip the validation, a ticket
instead and do not run stay legitimate options (#3015); only how the card
words them is checked.

Checked on the ask as the agent wrote it, before the platform completes it
(version match, assets, scenario lines), on an agent's tool write
(``require_person_ask``), next to :func:`ctem_gate_order.refuse_run_pointer`:

- an option label made of ids or keys (``do_not_run``, ``CVE-2024-1234``)
  instead of words;
- an internal field, tool or key name (``snake_case``, a code span) in the
  question, the context, a label or an effect;
- an option with no effect, or an effect that only repeats its label;
- two options with the same or near-identical labels or effects;
- options with no recommendation;
- a context that repeats the question;
- filler and plumbing text (``please note``, ``work item``, ``tool call``);
- an acronym outside the common security vocabulary that the card never
  spells out, unless the question or a name the case already carries (its
  title, product, threat package or scenario, #5356) holds it;
- a visible card that leaves one of the five answers out (#6185 fix 5): what
  this is about, why now, what exactly fails and who fixes it, what each
  option does, what happens if nobody answers (:func:`missing_answers`).

The readability guard of every card (``decision_ask.unreadable_reasons``:
UUIDs, hashes, timestamps, keys) and the run pointer refusal hold as before.
Pure; no model call.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from difflib import SequenceMatcher
from typing import Any

#: Two labels or effects at least this similar (normalized) are one option written twice.
NEAR_DUPLICATE_RATIO = 0.9
#: A context this similar to the question repeats it.
REPEATED_CONTEXT_RATIO = 0.85

_REFUSAL_TAIL = "nothing was written"

#: A label token that is an id or a key rather than a word: it holds a digit, an
#: underscore, a colon or a slash, or it is a dotted or dashed code.
_ID_TOKEN = re.compile(r"^(?=.*[\d_:/])[\w.:/#-]+$|^[A-Za-z]+(?:[._][A-Za-z0-9]+)+$")
#: An internal field, tool or key name: ``snake_case`` (two parts at least) or a code span.
_SNAKE = re.compile(r"(?<![\w/.@-])[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?![\w/@-])")
_CODE_SPAN = re.compile(r"`[^`]+`")
#: Filler a person skips and plumbing only the agent reads.
_FILLER = re.compile(
    r"\b(?:please note|note that|it is worth noting|it should be noted|as an ai|as a language model|"
    r"work item|tool call|tool result|tool output|correlation key|"
    r"this card (?:was|is) (?:generated|created|filed|sent))\b",
    re.IGNORECASE,
)
#: An acronym: 3 to 6 capital letters standing alone. A dotted product name (``.NET``, ``ASP.NET``) is one
#: word, never its capital runs (#5356); a full stop that ends a sentence still ends the acronym.
_ACRONYM = re.compile(r"(?<![\w&.-])([A-Z]{3,6})(?![\w&-]|\.\w)")
#: The words a security decision maker reads without a definition, and capitalised words that are not acronyms.
_KNOWN_ACRONYM_WORDS = (
    # vulnerability and threat vocabulary
    "CVE CVSS EPSS KEV CWE CPE NVD CISA CTEM MITRE TTP TTPS IOC IOCS RCE SQL XSS CSRF SSRF LFI DOS DDOS APT "
    "EDR XDR MDR SIEM SOAR SOC CERT CSIRT WAF IDS IPS DLP PAM IAM MFA SSO OTP PKI OWASP SBOM SAST DAST SCA "
    "CIS PII RBAC ACL ACLS NTLM AES RSA SHA GPO XTM "
    # infrastructure
    "DNS TLS SSL HTTP HTTPS URL API APIS VPN SSH RDP SMB LDAP SAML TCP UDP ICMP NAT LAN WAN AWS GCP VM VMS "
    "CPU RAM USB PDF CSV SAAS IAAS PAAS OS IOT OT ICS SCADA GPU SDK CLI UI SMS "
    # governance, organisation, time
    "SLA SLAS KPI ROI GDPR ISO NIST PCI DSS SOX HIPAA NIS DORA CEO CISO CIO CTO CFO COO RSSI HR IT ASAP FAQ "
    "UTC GMT CET EST PST "
    # currencies (ISO 4217, the ones a profile names most)
    "EUR USD GBP CHF JPY AUD CAD SGD SAR AED CNY INR "
    # capitalised words that are words
    "NOT AND THE FOR ANY ALL YES OFF NEW NOW ONLY NEVER BEFORE AFTER LOW HIGH MEDIUM NONE DONE OPEN"
)
KNOWN_ACRONYMS: frozenset[str] = frozenset(_KNOWN_ACRONYM_WORDS.split())
_PUNCT = re.compile(r"[^\w\s]")


def _norm(text: object) -> str:
    return " ".join(_PUNCT.sub(" ", str(text or "")).split()).casefold()


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def _options(ask: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [o for o in ask.get("options") or [] if isinstance(o, Mapping)]


def _texts(ask: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    """``(field, text)`` of every text a person reads on the card."""
    for field in ("question", "context"):
        if isinstance(ask.get(field), str) and ask[field].strip():
            yield field, ask[field]
    for option in _options(ask):
        key = option.get("key")
        for field in ("label", "effect"):
            if isinstance(option.get(field), str) and option[field].strip():
                yield f"options[{key}].{field}", option[field]


def _without_addresses(text: str) -> str:
    from app.services.decision_ask import _ADDRESS

    return _ADDRESS.sub(" ", text)


def _refuse(field: str, problem: str, fix: str) -> None:
    raise ValueError(
        f"a CTEM decision card is read by a person: ask.{field} {problem}. {fix}. Every option kind stays "
        f"allowed; only its wording is refused; {_REFUSAL_TAIL}"
    )


def id_label_problem(label: object) -> str:
    """What is wrong with *label* when it is made of ids or keys only, else ``""``. Pure."""
    text = str(label or "").strip()
    tokens = [t.strip("()[],;") for t in text.split()]
    tokens = [t for t in tokens if t]
    if tokens and all(_ID_TOKEN.match(t) for t in tokens):
        return f"is {text!r}, an id or a key, not words"
    return ""


def _check_labels(ask: Mapping[str, Any]) -> None:
    for option in _options(ask):
        problem = id_label_problem(option.get("label"))
        if problem:
            _refuse(
                f"options[{option.get('key')}].label",
                problem,
                'Write the button as the action in plain words ("Run the validation now", "Open a ticket '
                'instead"); ids and keys go in blocked_reason',
            )


def _platform_leads() -> tuple[str, ...]:
    """How the lines the platform writes on a gate card begin (version match, proofs, assets, measurement)."""
    from app.services import ctem_case_assets, ctem_control_measurement, ctem_validation_scenario
    from app.services import ctem_version_match as vm

    return (
        vm.LINE_LEAD,
        vm.BLIND_LEAD,
        vm.BELOW_FIXED_LEAD,
        vm.NONE_BELOW_FIXED_LEAD,
        vm.EXPOSURE_LEAD,
        ctem_case_assets.LINE_LEAD,
        ctem_control_measurement.LINE_LEAD,
        ctem_validation_scenario.NOT_PLAYABLE_LEAD,
        ctem_validation_scenario.PARTIAL_LEAD,
    )


def _is_platform_line(line: str) -> bool:
    leads = tuple(lead.casefold() for lead in _platform_leads())
    return line.strip().casefold().startswith(leads)


def _platform_line_of(text: str, name: str) -> str:
    """The line of *text* holding *name* when that line is one the platform writes, else ``""`` (#4818)."""
    for line in text.splitlines():
        if name in line and _is_platform_line(line):
            return line.strip()
    return ""


def _without_platform_lines(text: str) -> str:
    """*text* without the lines the platform writes on a gate card (#5469): the agent's own text only."""
    return "\n".join(line for line in text.splitlines() if not _is_platform_line(line))


def _check_internal_names(ask: Mapping[str, Any]) -> None:
    # The question often carries the case's title as its source named it (a package
    # such as python_dateutil): a name the question holds is the matter, not plumbing.
    question = str(ask.get("question") or "")
    for field, text in _texts(ask):
        plain = _without_addresses(text)
        found = _CODE_SPAN.search(plain) or next(
            (m for m in _SNAKE.finditer(plain) if field == "question" or m.group(0) not in question), None
        )
        if field == "question" and found is not None and not found.group(0).startswith("`"):
            found = None
        if not found:
            continue
        platform_line = _platform_line_of(text, found.group(0))
        if platform_line:
            # #4818: a line the platform writes, copied into the ask (a card filed again from the stored one).
            _refuse(
                field,
                f"holds {found.group(0)!r}, an internal name, in a line the platform writes on the card "
                f"({platform_line[:80]!r})",
                "Leave that line out of your ask: the platform writes it on the card itself, in the reader's words",
            )
        _refuse(
            field,
            f"holds {found.group(0)!r}, an internal field, tool or key name",
            "Say what it means in the reader's words; internal names go in blocked_reason",
        )


def internal_name_check(correlation_key: object, written: object) -> Callable[[str], list[str]] | None:
    """What :func:`decision_ask.keep_composed_ask_readable` also cleans off a CTEM gate card's platform lines.

    ``None`` off a gate. On a gate, a check naming the internal field, tool or key name a
    platform text holds (``snake_case``, a code span), one reason, else ``[]``: the line is
    left off with a warning, never refused, since the agent did not write it (#3262, #4818).
    A name the agent's own ask holds (a package named in the question) is the matter. Pure.
    """
    from app.services.ctem_gate_order import gate_of

    if gate_of(correlation_key) is None:
        return None
    allowed = " ".join(t for _, t in _texts(written)) if isinstance(written, Mapping) else ""

    def check(text: str) -> list[str]:
        plain = _without_addresses(text or "")
        found = _CODE_SPAN.search(plain) or next((m for m in _SNAKE.finditer(plain) if m.group(0) not in allowed), None)
        return [f"{found.group(0)!r}, an internal field, tool or key name"] if found else []

    return check


def _check_effects(ask: Mapping[str, Any]) -> None:
    for option in _options(ask):
        key = option.get("key")
        effect = _norm(option.get("effect"))
        if not effect:
            _refuse(
                f"options[{key}].effect",
                "is missing",
                "State what choosing the option does, concretely (what runs, what is written, what stays open)",
            )
        if effect == _norm(option.get("label")):
            _refuse(
                f"options[{key}].effect",
                "repeats its label",
                "State the concrete result of the option, not its name again",
            )


def _check_duplicates(ask: Mapping[str, Any]) -> None:
    options = _options(ask)
    for i, first in enumerate(options):
        for second in options[i + 1 :]:
            for field in ("label", "effect"):
                a, b = _norm(first.get(field)), _norm(second.get(field))
                if a and b and (a == b or _similar(a, b) >= NEAR_DUPLICATE_RATIO):
                    _refuse(
                        f"options[{second.get('key')}].{field}",
                        f"is the same as option {first.get('key')}'s",
                        "Merge the two options, or say in each what makes it a different choice",
                    )


def _check_recommendation(ask: Mapping[str, Any], dropped: str | None = None) -> None:
    from app.services.decision_ask import is_attestation

    if is_attestation(dict(ask)):
        # An attestation recommends no option: the person attests a fact the agent does not know (#5396).
        return
    if len(_options(ask)) >= 2 and not str(ask.get("recommendation") or "").strip():
        if dropped:
            # #5306: the platform left the recommended option off the card; the refusal says so.
            _refuse(
                "recommendation",
                f"names an option the platform left off the card ({dropped})",
                "Reword that option so its text names no step, tool or key, or recommend another option",
            )
        _refuse(
            "recommendation",
            "is missing",
            "Set ask.recommendation to the key of the one option you recommend and say why in its effect",
        )


def _check_context(ask: Mapping[str, Any]) -> None:
    question, context = _norm(ask.get("question")), _norm(ask.get("context"))
    if question and context and (context == question or _similar(question, context) >= REPEATED_CONTEXT_RATIO):
        _refuse(
            "context",
            "repeats the question",
            "Give what the reader needs to decide (what was found, on what, what each answer leads to), "
            "or leave the context out",
        )


def _check_filler(ask: Mapping[str, Any]) -> None:
    for field, text in _texts(ask):
        found = _FILLER.search(_without_addresses(text))
        if found:
            _refuse(
                field,
                f"holds {found.group(0)!r}, filler or internal plumbing",
                "Drop it: the card states the decision, the evidence and the effects only",
            )


def _sentence_of(text: str, start: int, end: int) -> str:
    """The sentence of *text* around ``text[start:end]``, so a refusal quotes what the agent wrote (#5469)."""
    from app.services.decision_ask import _SENTENCE_END

    begin = max((m.end() for m in _SENTENCE_END.finditer(text, 0, start)), default=0)
    stop = next((m.end() for m in _SENTENCE_END.finditer(text, end)), len(text))
    return " ".join(text[begin:stop].split())[:160]


def _spelled_out_texts(*asks: object) -> str:
    """Every text of *asks* a definition may sit in: the card, the agent's written ask and their full context."""
    from app.services.decision_ask import FULL_CONTEXT_FIELD

    parts: list[str] = []
    for ask in asks:
        if not isinstance(ask, Mapping):
            continue
        parts.extend(t for _, t in _texts(ask))
        if isinstance(ask.get(FULL_CONTEXT_FIELD), str):
            parts.append(ask[FULL_CONTEXT_FIELD])
    return _without_addresses(" ".join(parts))


def _check_acronyms(
    ask: Mapping[str, Any], case_names: Iterable[str], written: Mapping[str, Any] | None = None
) -> None:
    # #5469: the check reads what the agent wrote (its written ask when the platform composed the card), never
    # the lines the platform writes on it (a partial or not-playable scenario line carries the recorded reasons
    # word for word), and a definition the agent gave counts even when the card's fit dropped it.
    source = written if isinstance(written, Mapping) else ask
    texts = [(f, _without_addresses(_without_platform_lines(t))) for f, t in _texts(source)]
    whole = _spelled_out_texts(ask, written)
    # The question names the case as its source did (a product, a vendor): checked from the context on.
    # A name the case already carries (an all-caps threat, #5356) is the matter, not an acronym, the same way.
    question = " ".join(
        [
            str(ask.get("question") or ""),
            str(source.get("question") or ""),
            *(n for n in case_names if isinstance(n, str)),
        ]
    )
    for field, text in texts:
        if field == "question":
            continue
        for match in _ACRONYM.finditer(text):
            acronym = match.group(1)
            if acronym in KNOWN_ACRONYMS or re.search(rf"\b{acronym}\b", question):
                continue
            if re.search(rf"\(\s*{acronym}\s*\)|\b{acronym}\s*\(", whole):
                continue
            _refuse(
                field,
                f"uses {acronym!r}, an acronym the card never spells out "
                f"(in {_sentence_of(text, match.start(1), match.end(1))!r})",
                f'Spell it out once on the card ("the full words ({acronym})") or use plain words',
            )


#: The five answers the visible part of a gate card gives (#6185 fix 5), in the order a refusal names them.
ABOUT = "what this decision is about"
WHY_NOW = "why it is asked now"
WHO_FIXES = "what exactly fails and who fixes it"
OPTION_EFFECTS = "what each option does"
IF_UNANSWERED = "what happens if nobody answers"
FIVE_ANSWERS = (ABOUT, WHY_NOW, WHO_FIXES, OPTION_EFFECTS, IF_UNANSWERED)
#: A visible context that opens on a pronoun has lost its subject (the sentence naming it fell under Full context).
_PRONOUN_START = re.compile(r"^\W*(?:it|its|they|their|them|he|she|this|these|that|those)\b", re.I)
#: Words that say why the decision is asked now: a date, a change, a cause, a deadline.
_WHY_NOW = re.compile(
    r"\b(?:now|today|yesterday|tonight|since|because|after|new(?:ly)?|recent(?:ly)?|latest|this\s+(?:week|month|morning)|"
    r"last\s+(?:week|month|night|run)|deadline|due|before|until|SLA|exploited|published|released|detected|found|"
    r"match(?:es)?|reported|changed|appeared|confirmed|so\s+that|in\s+order\s+to|to\s+(?:close|confirm|check|measure|test|"
    r"prove|validate|fix|remediate))\b|\b(?:reach(?:es|ed)?|runs?|exposed|affected|missing|open(?:ed)?)\b"
    # Change verbs in the past tense, listed: a generic "-ed" suffix also matched "speed", "embed", "based".
    r"|\b(?:scanned|flagged|added|removed|updated|raised|closed|failed|triggered|discovered|identified|observed|"
    r"expired|escalated|requested|blocked|completed|finished|started|ended|stopped|dropped|rose|fell)\b"
    # A date: "12 March", "3 Dec" (month names listed, the pattern is case-insensitive) or ISO 8601.
    r"|\b\d{1,2}\s+(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b|\b\d{4}-\d{2}-\d{2}\b",
    re.I,
)
#: A card that says something is failing must say who repairs it.
_FAILS = re.compile(r"\b(?:fail(?:s|ed|ing|ure)?|errors?|offline|broken|unreachable|disconnected)\b", re.I)
_FIXER = re.compile(
    r"\b(?:administrators?|admins?|owners?|teams?|operators?|engineers?|vendors?|providers?|support|analysts?|"
    r"on-call|the\s+platform|the\s+agent|(?:IT|SOC|security)\s+(?:team|staff|desk))\b",
    re.I,
)
#: What happens when the decision gets no answer.
_IF_UNANSWERED = re.compile(
    r"\b(?:if|when|until|while|as\s+long\s+as)\s+(?:nobody|no\s+one|no-one|no\s+person)\b|\bnobody\s+answers\b"
    r"|\bwithout\s+an?\s+(?:answer|decision|choice|reply)\b|\bunanswered\b|\bno\s+answer\b|\bno\s+decision\b",
    re.I,
)


def _visible_text(ask: Mapping[str, Any]) -> str:
    """What a person reads on the card without opening Full context: question, context, labels, effects."""
    return _without_addresses("\n".join(t for _, t in _texts(ask)))


def missing_answers(ask: Mapping[str, Any]) -> list[str]:
    """The answers of :data:`FIVE_ANSWERS` the visible part of *ask* leaves out, in order (pure, #6185 fix 5).

    Read on the card as composed (the platform lines count: a failing check's line names who repairs it), never
    on Full context: what the reader must open to find is missing from the card.
    """
    context = str(ask.get("context") or "").strip()
    visible = _visible_text(ask)
    missing: list[str] = []
    if not str(ask.get("question") or "").strip() or not context or _PRONOUN_START.match(context):
        missing.append(ABOUT)
    if not _WHY_NOW.search(_without_addresses(f"{ask.get('question') or ''}\n{context}")):
        missing.append(WHY_NOW)
    if _FAILS.search(visible) and not _FIXER.search(visible):
        missing.append(WHO_FIXES)
    options = _options(ask)
    if not options or any(not _norm(o.get("effect")) for o in options):
        missing.append(OPTION_EFFECTS)
    if not _IF_UNANSWERED.search(visible):
        missing.append(IF_UNANSWERED)
    return missing


def _check_answers(ask: Mapping[str, Any]) -> None:
    from app.services.decision_ask import is_attestation

    if is_attestation(dict(ask)):
        # An attestation asks a fact only the person knows; it has no options to weigh (#5396).
        return
    # What happens without an answer is the platform's to say (:func:`with_unanswered_line`), never a refusal.
    missing = [m for m in missing_answers(ask) if m != IF_UNANSWERED]
    if missing:
        where = "context" if missing[0] != OPTION_EFFECTS else "options"
        _refuse(
            where,
            f"leaves out {', '.join(missing)}; the visible card answers {', '.join(FIVE_ANSWERS)}",
            "Write each missing answer in plain words in the context: the first sentence names the subject "
            '(never "it"), one sentence says why the decision is asked now, and a failing check names who '
            "repairs it",
        )


#: The line the platform writes on a gate card that does not say what happens without an answer (#6185 fix 5).
UNANSWERED_LINE = "If nobody answers, nothing runs and the case waits for this decision."


def with_unanswered_line(correlation_key: object, ask: Any) -> Any:
    """*ask* whose visible context says what happens if nobody answers, on a CTEM gate card (pure, #6185 fix 5).

    A gate waits for its person: the platform states it once, after the agent's text, when the card does not
    already say it. Off a gate, an attestation or a card that says it, *ask* is returned as is.
    """
    from app.services.ctem_gate_order import gate_of
    from app.services.decision_ask import (
        MAX_CONTEXT_CHARS,
        fit_sentences,
        full_context,
        is_attestation,
        lead_full_context,
        with_full_context,
    )

    if gate_of(correlation_key) is None or not isinstance(ask, Mapping) or not ask.get("options"):
        return ask
    if is_attestation(dict(ask)) or IF_UNANSWERED not in missing_answers(ask):
        return ask
    context = str(ask.get("context") or "").strip()
    if len(context) + 1 + len(UNANSWERED_LINE) <= MAX_CONTEXT_CHARS:
        out = dict(ask)
        out["context"] = f"{context}\n{UNANSWERED_LINE}" if context else UNANSWERED_LINE
        full = full_context(ask)
        if full and full != context:
            out["context_full"] = f"{full}\n{UNANSWERED_LINE}"
        return out
    # No room left: the agent's opening lines keep their place (subject and why-now first, #6217), its last
    # sentences move under Full context, and the line still closes the card.
    whole = full_context(ask) or context
    kept = fit_sentences(context, MAX_CONTEXT_CHARS - 1 - len(UNANSWERED_LINE), lambda _sentence: False)
    if kept:
        out = dict(ask)
        out["context"] = f"{kept}\n{UNANSWERED_LINE}"
        return with_full_context(out, f"{whole}\n{UNANSWERED_LINE}")
    # Not even the agent's first sentence fits beside it: the line leads, the agent's text is fitted after it.
    return lead_full_context(dict(ask), UNANSWERED_LINE, whole, MAX_CONTEXT_CHARS)


def refuse_low_quality(
    correlation_key: object,
    ask: object,
    *,
    dropped_recommendation: str | None = None,
    case_names: Iterable[str] = (),
    written: object = None,
) -> None:
    """``ValueError`` naming the field and the fix when a CTEM gate card would lower the decision's quality. Pure.

    *dropped_recommendation*: why the platform left the recommended option off a composed card (#5306), so a
    card with no recommendation left names that cause instead of a missing recommendation. *case_names*: the
    names the gate's case already carries (``ctem_gate_order.case_names``, #5356); an all-caps token one of them
    holds is the case's own name, never an acronym to spell out. *written*: the ask as the agent wrote it, before
    the platform composed *ask* (#5469): the acronym check reads that text, so a line the platform adds (a
    partial or not-playable scenario line) never refuses the agent's card, and a definition the agent gave counts
    even when the composed card's fit dropped its sentence.
    """
    from app.services.ctem_gate_order import gate_of

    if gate_of(correlation_key) is None or not isinstance(ask, Mapping):
        return
    _check_labels(ask)
    _check_internal_names(ask)
    _check_effects(ask)
    _check_duplicates(ask)
    _check_recommendation(ask, dropped_recommendation)
    _check_context(ask)
    _check_filler(ask)
    _check_acronyms(ask, case_names, written if isinstance(written, Mapping) else None)
    _check_answers(ask)


__all__ = [
    "FIVE_ANSWERS",
    "KNOWN_ACRONYMS",
    "NEAR_DUPLICATE_RATIO",
    "REPEATED_CONTEXT_RATIO",
    "id_label_problem",
    "internal_name_check",
    "missing_answers",
    "refuse_low_quality",
    "with_unanswered_line",
]
