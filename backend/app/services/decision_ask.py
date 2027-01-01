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

"""The structured ask of a decision waiting for a person (#9437, #842).

One model and one readability guard for every human gate
(``dev-docs/human-gates.md``): a work item waiting for a person
(``work_items.ask``, re-exported by :mod:`app.services.work_item_ask`) and a run
paused by ``request_human_input`` (:func:`normalize_run_ask`).

An item with ``needs_human`` says in ``blocked_reason`` what it waits for, in
free text; the views had to show that text, or the whole description, and the
person had to find the question in it. ``ask`` carries the decision itself, so
a view renders it as a card with one button per option:

``{"question": str, "context"?: str, "options": [{"key", "label", "effect"?, "keeps_waiting"?, "confirm"?,
"needs_text"?}], "text_label"?: str, "kind"?: "attestation", "recommendation"?: option key, "deadline"?: ISO-8601,
"links"?: [{"label", "url"}]}``

* ``question``: one sentence, required.
* ``context``: 2 to 4 short plain lines for the reader (what the matter is,
  what was found, what each answer leads to) (#776).
* ``options``: up to :data:`MAX_OPTIONS`; ``key`` short and unique (``A``,
  ``merge``), ``label`` the button text, ``effect`` what choosing it does,
  ``keeps_waiting`` true for an option that means "keep waiting": answering
  with it records the answer and leaves the item blocked, never dispatched
  (#1719); ``confirm`` true for a terminal option (cancel, close, discard):
  the card asks the person to confirm it before the answer is sent (#2150);
  ``needs_text`` true for an option whose answer is a value the person types
  (a version read on a device, a ticket number): an answer with it and no
  text is refused, and every card marks its text field required (#4794).
  None at all: the person answers in free text.
* ``text_label``: how the card words its text field for this ask ("Type the
  version you read"), up to :data:`MAX_TEXT_LABEL_CHARS` (#4794).
* ``kind``: ``"attestation"`` for an ask whose answer is a fact only the
  person knows ("Did you send the notice?", a version read on a device):
  the agent does not know the answer, so the ask carries no recommendation,
  a recommendation written on it is refused and no card marks or pre-selects
  an option (#5396). Absent: a decision.
* ``recommendation``: the key of the option the agent recommends; required on
  every decision an agent parks for a person, never on an attestation.
* ``deadline``: when the answer is needed, normalized to ISO-8601 UTC.
* ``links``: the sources the reader opens to decide (a Jira ticket, a pull
  request, a document), http(s) only, up to :data:`MAX_LINKS`; rendered as
  buttons under the question. When the agent gives none, the write path fills
  them from the item's own text (:func:`with_source_links`, #834): no model.

The question, the context and the option texts are read by a person: they
are refused when they carry what only an agent reads (a timestamp, an id, a
message id, a correlation or timer key), with a message saying
how to rewrite them (:func:`unreadable_reasons`, #776). Those details belong
in ``blocked_reason``, which the card shows under "Technical details".

:func:`normalize_ask` validates and trims a written ask (``ValueError`` with
the reason); ``{}`` or ``null`` clears it. Stored in ``work_items.ask``
(JSON, SQL NULL when none, migration ``a9437wiask01``). A legacy item has no
ask: the views show its ``blocked_reason`` as the question.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

from app.integrations.page_links import PageLink, PageLinkReader, page_link_readers, reference_addresses
from app.services.ctem.core.card_leads import ACCEPT_COVERS_LEAD, DETAIL_LEAD, PLATFORM_LEADS, UNANSWERED_LINE

MAX_QUESTION_CHARS = 500
MAX_CONTEXT_CHARS = 800
MAX_OPTIONS = 6
MAX_KEY_CHARS = 40
MAX_LABEL_CHARS = 120
#: ``ask.text_label``: the words of the card's text field (#4794).
MAX_TEXT_LABEL_CHARS = 120
#: The refusal of an answer that picks a ``needs_text`` option with no text (#4794).
NEEDS_TEXT_MESSAGE = "this option needs the value typed in the text field"
MAX_EFFECT_CHARS = 400
MAX_LINKS = 6
MAX_URL_CHARS = 1000
#: A run's context, kept apart from its question (``request_human_input``).
MAX_RUN_CONTEXT_CHARS = 8000
#: The whole context kept beside a card's cut one (``ask.context_full``, #2800): the reader opens it under "Full context".
MAX_FULL_CONTEXT_CHARS = 8000
#: The ask field that keeps the whole context when the card's cap cut it (#2800); written by the platform only.
FULL_CONTEXT_FIELD = "context_full"
#: The ask field that counts how often the platform widened what the card asks (#7131, a re-test joined a launch
#: approval): an answer names the revision it read. Written by the platform only, ignored when an agent sends it.
REVISION_FIELD = "revision"

ASK_FIELDS_MESSAGE = (
    "ask is {question, context?, options?: [{key, label, effect?, needs_text?}], text_label?, "
    'kind?: "attestation", recommendation?: an option key, deadline?: ISO-8601, links?: [{label, url}]}'
)

#: ``ask.kind`` of an ask the person answers with a fact only they know (#5396).
ATTESTATION_KIND = "attestation"
#: The refusal of a recommendation written on an attestation ask (#5396).
ATTESTATION_RECOMMENDATION_MESSAGE = (
    'ask.recommendation is not allowed when ask.kind is "attestation": the person attests a fact you do not '
    "know, so no option is recommended. Drop recommendation and call again"
)

# What a person never reads on a decision card (#776): each pattern with what
# to write instead. Checked on the question, the context and every option text.
_UNREADABLE: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?\b|\b\d{1,2}:\d{2}Z\b"
        ),
        "a machine timestamp: put the time in ask.deadline, the card shows it in the reader's time zone",
    ),
    (
        re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE),
        "a UUID: name the thing in words (its title), ids go in blocked_reason",
    ),
    (
        re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{8,}\b", re.IGNORECASE),
        "a hexadecimal id or SHA: name the thing in words, ids go in blocked_reason",
    ),
    (
        re.compile(r"\b\d{10,}\b"),
        "a message or object id (a long run of digits): say what it is in words, ids go in blocked_reason",
    ),
    (
        re.compile(r"\b[a-z][a-z0-9_]*:[a-z0-9][a-z0-9_.]*-[a-z0-9][a-z0-9_.-]*", re.IGNORECASE),
        "a correlation or timer key: describe the matter in plain words, keys go in blocked_reason",
    ),
)

READABLE_ASK_EXAMPLE = (
    'good: {"question": "Post Legal\'s comment asking the supplier for the 4 missing documents?", '
    '"context": "The contract review found 4 documents missing. Go posts the prepared comment; '
    'Edit lets you change it first; No closes the review as is.", "links": [{"label": "FIN-796", '
    '"url": "https://example.atlassian.net/browse/FIN-796"}]}; bad: {"question": "CARD SENT '
    '2026-11-20T11:43:58Z (msg 1795175038574): waiting for GO / EDIT / NO, timer legal:fin-796-reminder"}'
)


# An action code a person types back to consent to one irreversible action
# (``APPROVE M-1A2B3C4D``, ``hitl_consent.py``): the reader needs it verbatim.
_ACTION_CODE = re.compile(r"\b[A-Z]{1,3}-[0-9A-F]{8}\b")

# An address the reader needs verbatim to tell what the decision covers (#2254):
# an http(s) URL, an email address or a dotted hostname. A hexadecimal DNS label
# (``langfuse-141a8160.example.com``, a preview host) or a number in a link is
# part of the address, not an id, so the hex and long-digit patterns skip them.
_ADDRESS = re.compile(
    r"\bhttps?://\S+"
    r"|[\w.+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+"
    r"|\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\.[a-z]{2,}\b",
    re.IGNORECASE,
)

# The patterns of ``_UNREADABLE`` matched on the text without its addresses:
# the hexadecimal id and the long run of digits.
_ADDRESS_BLIND = frozenset({_UNREADABLE[2][0], _UNREADABLE[3][0]})


def unreadable_reasons(text: str) -> list[str]:
    """What in *text* a person should not have to read, one reason per pattern found.

    A hexadecimal id or a long run of digits inside a URL, an email address or a
    hostname is not reported (#2254); a bare one next to an address still is.
    """
    return _unreadable_reasons(text)


def _unreadable_reasons(text: str) -> list[str]:
    """The reasons of :func:`unreadable_reasons`.

    A hexadecimal id or a long run of digits inside a URL, an email address or a
    hostname is not reported (#2254); a bare one next to an address still is.
    """
    readable = _ACTION_CODE.sub("", text or "")
    without_addresses = _ADDRESS.sub(" ", readable)
    return [
        reason
        for pattern, reason in _UNREADABLE
        if pattern.search(without_addresses if pattern in _ADDRESS_BLIND else readable)
    ]


def _option_text(option: dict[str, Any]) -> str:
    return f"{option.get('label') or ''} {option.get('effect') or ''}"


def keep_composed_ask_readable(
    composed: Any, written: Any, also: Callable[[str], list[str]] | None = None
) -> tuple[Any, list[str]]:
    """*composed* without the platform text a person cannot read, and one warning per text removed (#3262).

    *written* is the ask the agent gave, already refused by :func:`normalize_ask`
    when its own text is unreadable; *composed* is that ask after the platform
    completed it (a CTEM gate's version match, assets or scenario lines). What the
    readability rule finds in *composed* is a platform line, which the agent cannot
    fix: a context line is left off the card and off its full context, a question
    goes back to the agent's, an option text to the agent's option of the same key
    or the option is dropped. Never an unreadable card stored silently. *also* is a further
    check of the same kind on the platform's text (a CTEM gate's internal names,
    ``card_quality.internal_name_check``, #4818): what it finds is cleaned the same way,
    never refused. Pure.
    """
    if not isinstance(composed, dict) or composed is written:
        return composed, []

    def unreadable_reasons(text: str) -> list[str]:
        return _unreadable_reasons(text) + (also(text) if also is not None else [])

    out = dict(composed)
    given = written if isinstance(written, dict) else {}
    warnings: list[str] = []

    def _said(where: str, text: str, reasons: list[str], fix: str) -> None:
        warnings.append(
            f"A line the platform added to ask.{where} held {'; '.join(reasons)}; it was {fix} so the card stays "
            f"readable: '{fit(text, 80)}'"
        )

    question = str(out.get("question") or "")
    reasons = unreadable_reasons(question)
    if reasons and given.get("question"):
        _said("question", question, reasons, "replaced by the question you wrote")
        out["question"] = given["question"]
    context = str(out.get("context") or "")
    removed: set[str] = set()
    if context:
        kept: list[str] = []
        for line in context.splitlines():
            found = unreadable_reasons(line)
            if found:
                _said("context", line, found, "left off the card")
                removed.add(line.strip())
            else:
                kept.append(line)
        if len(kept) != len(context.splitlines()):
            joined = "\n".join(kept).strip()
            if joined:
                out["context"] = joined
            else:
                out.pop("context", None)
    full = str(out.get(FULL_CONTEXT_FIELD) or "")
    if full and removed:
        # The same lines go from the text the reader opens under "Full context" (#2800).
        readable_full = "\n".join(line for line in full.splitlines() if line.strip() not in removed).strip()
        out = with_full_context(out, readable_full)
    options = out.get("options")
    if isinstance(options, list):
        theirs = [o for o in given.get("options") or [] if isinstance(o, dict)]
        kept_options: list[Any] = []
        dropped: dict[str, str] = {}
        for option in options:
            if not isinstance(option, dict):
                kept_options.append(option)
                continue
            found = unreadable_reasons(_option_text(option))
            if not found:
                kept_options.append(option)
                continue
            own = _own_option(option, theirs)
            if own is not None and not unreadable_reasons(_option_text(own)):
                _said("options", _option_text(option), found, "replaced by the option you wrote")
                kept_options.append({**option, "label": own.get("label"), "effect": own.get("effect")})
            else:
                _said("options", _option_text(option), found, "dropped")
                dropped[str(option.get("key"))] = f"'{fit(_option_text(option), 80)}' held {'; '.join(found)}"
        out["options"] = kept_options
        keys = {str(o.get("key")) for o in kept_options if isinstance(o, dict)}
        recommended = out.get("recommendation")
        if recommended is not None and str(recommended) not in keys:
            out.pop("recommendation", None)
            if str(recommended) in dropped:
                # The refusal that follows names this cause, never a missing recommendation (#5306).
                warnings.append(f"{RECOMMENDATION_DROPPED_LEAD}: {dropped[str(recommended)]}")
    return out, warnings


#: The warning :func:`keep_composed_ask_readable` writes when the option the ask recommends is left off the card.
RECOMMENDATION_DROPPED_LEAD = "The recommended option was left off the card because the platform text it carried"

_KEY_PREFIX = re.compile(r"^\s*\(?[A-Ha-h1-8][.):]\s+")


def _label_key(value: object) -> str:
    return " ".join(_KEY_PREFIX.sub("", str(value or "")).split()).casefold()


def _own_option(option: dict[str, Any], theirs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The agent's option a composed *option* was built from: same label, else same key (#5306).

    A composer may rewrite the keys (a CTEM validation card renames them A, B, C...), so the key
    alone finds the wrong option or none; the label survives the rewrite (a letter prefix dropped).
    """
    label = _label_key(option.get("label"))
    same_label = [o for o in theirs if label and _label_key(o.get("label")) == label]
    if len(same_label) == 1:
        return same_label[0]
    key = str(option.get("key"))
    return next((o for o in theirs if str(o.get("key")) == key), None)


def _refuse_unreadable(field: str, text: str) -> None:
    reasons = unreadable_reasons(text)
    if reasons:
        raise ValueError(
            f"ask.{field} is read by a person and holds {'; '.join(reasons)}. Rewrite it as the decision in "
            f"the reader's terms; technical details go in blocked_reason ({READABLE_ASK_EXAMPLE})"
        )


#: The mark a text cut at its cap ends with, so the reader knows words are missing (#1598).
CUT_MARK = "…"


def fit(text: str, limit: int) -> str:
    """*text* within *limit* characters: cut on the last word boundary and marked, never mid-word (#1598).

    A text that fits is returned as is. A single word longer than the room
    left is cut at the room (a URL, an identifier), still marked.
    """
    if len(text) <= limit:
        return text
    room = max(limit - len(CUT_MARK), 0)
    head = text[:room]
    space = max(head.rfind(" "), head.rfind("\n"))
    if space > room // 2:
        head = head[:space]
    return head.rstrip(" \n,;:.") + CUT_MARK


#: The end of a sentence or a line: where a context given the room left on a card is cut (#2683).
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")


def _sentences(text: str) -> list[tuple[str, str]]:
    """*text* as ``(sentence, separator after it)`` pairs, split at sentence and line ends (pure).

    A sentence followed by a line break keeps ``"\n"`` as its separator, whether the break ends its piece or
    follows its full stop (#6211): a platform line is never joined to the agent's next line.
    """
    parts: list[tuple[str, str]] = []
    start = 0
    for found in _SENTENCE_END.finditer(text):
        piece = text[start : found.end()]
        start = found.end()
        if piece.strip():
            gap = text[start : len(text) - len(text[start:].lstrip())]
            parts.append((piece.strip(), "\n" if piece.endswith("\n") or "\n" in gap else " "))
    tail = text[start:].strip()
    if tail:
        parts.append((tail, " "))
    return parts


def _joined(parts: list[tuple[str, str]]) -> str:
    out = ""
    for index, (sentence, _) in enumerate(parts):
        out = sentence if index == 0 else f"{out}{parts[index - 1][1]}{sentence}"
    return out


def fit_sentences(text: str, limit: int, keep: Callable[[str], bool]) -> str:
    """*text* within *limit* in whole sentences: those *keep* names first, then the opening ones (#2749).

    A text that fits is returned as is. Otherwise the sentences *keep* accepts
    (a figure, a request to the reader) are taken from the last one back while
    they fit, then the text's first sentences in order until one does not fit;
    the result keeps the text's order. Nothing fits whole: an empty text.
    """
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    parts = _sentences(text)
    chosen: set[int] = set()

    def fits(extra: int) -> bool:
        return len(_joined([parts[i] for i in sorted(chosen | {extra})])) <= limit

    for index in reversed(range(len(parts))):
        if keep(parts[index][0]) and fits(index):
            chosen.add(index)
    for index in range(len(parts)):
        if index in chosen:
            continue
        if not fits(index):
            break
        chosen.add(index)
    return _joined([parts[i] for i in sorted(chosen)])


def lead_then_fit(head: str, rest: str, limit: int, *, keep: Callable[[str], bool] | None = None) -> str:
    """*head* whole, then as much of *rest* as fits in *limit*, cut at a sentence end or dropped (#2683).

    What leads is never cut by the text it leads; the text after it keeps its
    whole sentences and lines in the room left, so the reader never gets a
    sentence that stops mid-way. A head
    longer than *limit* alone is cut by :func:`fit`. With *keep*, the sentences
    it accepts are kept before the opening ones (:func:`fit_sentences`, #2749).
    """
    head = fit(str(head or "").strip(), limit)
    rest = str(rest or "").strip()
    if not rest:
        return head
    joined = f"{head}\n{rest}"
    if len(joined) <= limit:
        return joined
    room = limit - len(head) - 1
    if room <= 0:
        return head
    if keep is not None:
        kept_sentences = fit_sentences(rest, room, keep)
        return f"{head}\n{kept_sentences}" if kept_sentences else head
    window = rest[: room + 1]
    ends = [found.end() for found in _SENTENCE_END.finditer(window) if found.end() <= room]
    kept = rest[: ends[-1]].rstrip() if ends else ""
    return f"{head}\n{kept}" if kept else head


def _text(value: object, limit: int) -> str:
    return fit(" ".join(str(value).split()), limit) if value is not None else ""


def _deadline(value: object) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"ask.deadline is not an ISO-8601 date or time: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def ask_with_due_deadline(
    ask: Any, due_at: datetime | None, *, deadline_written: bool = False
) -> tuple[Any, str | None]:
    """The ask whose deadline is the item's due date when that is earlier, and a warning (#2924).

    One deadline per decision work item: a due date set before the ask's deadline
    (a margin before a CTEM case SLA) becomes the deadline the decision row and
    every card surface show. A later due date leaves the ask's deadline, and the
    warning says so to the writer instead of dropping it silently. An ask with no
    deadline is returned as is: the waiting list falls back to the due date (#2453).
    deadline_written: the write sets ask.deadline and not due_at, so a deadline
    brought back to the stored earlier due date is said to the writer too.
    """
    if due_at is None or not isinstance(ask, dict) or not ask.get("deadline"):
        return ask, None
    try:
        stored = _deadline(ask["deadline"])
        due = _deadline(due_at)
    except ValueError:
        return ask, None
    if stored is None or due is None or due == stored:
        return ask, None
    if datetime.fromisoformat(due) < datetime.fromisoformat(stored):
        if deadline_written:
            return {**ask, "deadline": due}, (
                f"ask.deadline {stored} is later than the item's due_at {due}: the card keeps due_at as the "
                "decision's deadline; write a later due_at with the ask to extend it"
            )
        return {**ask, "deadline": due}, None
    return ask, (
        f"due_at {due} is later than the decision's deadline {stored} (ask.deadline, the case SLA on a CTEM gate): "
        "the card keeps that deadline; give an earlier due_at, or write ask.deadline with this due_at to move it"
    )


def _context_text(value: object) -> str:
    """The context as written, before any cut: Markdown kept (#5742). Pure.

    Each line keeps its leading indentation and in-line spacing (a nested list
    item, a line of a fenced block); only trailing whitespace is trimmed. A run
    of blank lines collapses to one (the paragraph break stays), and blank
    lines at the start and the end go.
    """
    if value in (None, ""):
        return ""
    if isinstance(value, list):
        value = "\n".join(str(line) for line in value)
    kept: list[str] = []
    for line in str(value).splitlines():
        line = line.rstrip()
        if line or (kept and kept[-1]):
            kept.append(line)
    while kept and not kept[-1]:
        kept.pop()
    return "\n".join(kept)


def _context(value: object) -> str:
    """The context as stored: :func:`_context_text` within :data:`MAX_CONTEXT_CHARS`."""
    return fit(_context_text(value), MAX_CONTEXT_CHARS)


def with_full_context(ask: dict[str, Any], full: str) -> dict[str, Any]:
    """*ask* keeping *full* as ``context_full`` when its card context does not show it whole (#2800). Pure.

    The card keeps its cap; the text the cap left out stays with the ask, so
    the decider opens it under "Full context" instead of losing it. A context
    shown whole carries no ``context_full``.
    """
    out = dict(ask)
    full = str(full or "").strip()[:MAX_FULL_CONTEXT_CHARS]
    shown = str(out.get("context") or "").strip()
    if full and full != shown:
        out[FULL_CONTEXT_FIELD] = full
    else:
        out.pop(FULL_CONTEXT_FIELD, None)
    return out


def card_revision(ask: Any) -> int:
    """How often the platform widened what *ask* asks since it was filed, 0 for a card never widened (#7131). Pure."""
    value = ask.get(REVISION_FIELD) if isinstance(ask, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def full_context(ask: Any) -> str:
    """The whole context of *ask*: its ``context_full`` when the card cut it, else its ``context`` (#2800)."""
    if not isinstance(ask, dict):
        return ""
    return str(ask.get(FULL_CONTEXT_FIELD) or ask.get("context") or "").strip()


#: The agent's first sentence on a line, its subject (#6185).
_SUBJECT_SENTENCE = re.compile(r"^.*?[.!?](?=\s|$)")


@dataclass(frozen=True)
class _CardLines:
    """A card context by author: the agent's text, the platform's lines, their details, the closing line."""

    agent: str
    platform: list[str]
    details: list[str]
    closing: str


def _card_lines(text: str) -> _CardLines:
    """*text* sorted by who wrote each line, read from how the line begins (pure, #6185)."""
    agent: list[str] = []
    platform: list[str] = []
    details: list[str] = []
    closing = ""
    for line in str(text or "").splitlines():
        words = line.strip()
        if words == UNANSWERED_LINE:
            closing = words
        elif words.startswith(DETAIL_LEAD):
            details.append(words)
        elif words.startswith(PLATFORM_LEADS):
            platform.append(words)
        else:
            agent.append(line)
    return _CardLines("\n".join(agent).strip(), platform, details, closing)


def shown_text(text: str) -> str:
    """*text* without the details the platform keeps under Full context only (pure, #6185)."""
    return "\n".join(line for line in str(text or "").splitlines() if not line.strip().startswith(DETAIL_LEAD)).strip()


def split_subject(text: str) -> tuple[str, str]:
    """``(subject, remainder)``: the first sentence of the agent's *text*, and the text without it (pure, #6185).

    When that sentence is a question (the agent's own question, moved into the context when the platform asks
    its stock one, #5507), the first sentence of the next line (why the decision is needed now) is part of the
    subject too, on its own line (#6211), so the cut of the card never drops it.
    """
    lines = str(text or "").strip().splitlines()
    subject: list[str] = []
    while lines and len(subject) < 2:
        line = lines.pop(0).strip()
        if not line:
            continue
        found = _SUBJECT_SENTENCE.match(line)
        sentence = found.group(0).strip() if found else line
        remainder = line[len(sentence) :].strip()
        subject.append(sentence)
        if remainder:
            lines.insert(0, remainder)
        if remainder or not sentence.endswith("?"):
            break
    return "\n".join(subject), "\n".join(lines).strip()


def _whole_sentences(text: str, limit: int) -> str:
    """The opening sentences of *text* that fit *limit*, or its first one cut and marked."""
    return fit_sentences(text, limit, lambda _sentence: False) or fit(text, limit)


def compose_context(
    line: str, rest: str, limit: int, *, keep: Callable[[str], bool] | None = None, detail: str = ""
) -> tuple[str, str]:
    """``(card context, whole context)`` of *rest* with the platform *line* added: the one order of a card (#6185). Pure.

    The agent's subject opens the card, then the platform's lines, the new one first (after what accepting covers, #7282), then the rest of the
    agent's text in the room left, in whole sentences (those *keep* accepts before the opening ones). What
    happens without an answer closes it. No platform line can push the subject off: a line too long for the
    room left is cut, never the subject for a line. *detail* is what the line leaves out: it is read under Full
    context only, as are the details already in *rest*.
    """
    given = _card_lines(rest)
    lines = [part.rstrip() for part in str(line or "").splitlines() if part.strip()]
    ordered = [*lines, *(old for old in given.platform if old not in lines)]
    block = "\n".join(sorted(ordered, key=lambda part: not part.strip().startswith(ACCEPT_COVERS_LEAD)))
    added = [f"{DETAIL_LEAD} {part.strip()}" for part in detail.splitlines() if part.strip()]
    details = [*added, *(old for old in given.details if old not in added)]
    subject, remainder = split_subject(given.agent) if block else (given.agent, "")
    whole = "\n".join(part for part in (subject, block, remainder, *details, given.closing) if part)
    room = limit - (len(given.closing) + 1 if given.closing else 0)
    if not block:
        shown = _whole_sentences(subject, room)
    elif not subject:
        shown = _whole_sentences(block, room)
    else:
        # A third of the card at least for the subject, whatever the platform's lines take.
        subject = fit(subject, max(room // 3, room - 1 - len(block)))
        shown = f"{subject}\n{_whole_sentences(block, room - 1 - len(subject))}"
        shown = lead_then_fit(shown, remainder, room, keep=keep)
    return "\n".join(part for part in (shown, given.closing) if part), whole


def lead_full_context(
    ask: dict[str, Any],
    line: str,
    rest: str,
    limit: int,
    *,
    keep: Callable[[str], bool] | None = None,
    detail: str = "",
) -> dict[str, Any]:
    """*ask* whose card context is :func:`compose_context`, the whole text kept (#2800). Pure.

    *rest* is the agent's whole context (its ``context_full`` when the card
    already cut it): the platform line never costs the agent its evidence.
    """
    shown, whole = compose_context(line, rest, limit, keep=keep, detail=detail)
    return with_full_context({**ask, "context": shown}, whole)


#: The agent's own words on what happens without an answer: the platform's closing line says it for them (#7570).
_OWN_UNANSWERED = re.compile(
    r"^\W*(?:(?:if|when|until|while|as\s+long\s+as)\s+(?:nobody|no\s+one|no-one|no\s+person)\s+"
    r"(?:answers|decides|replies|responds|chooses)|without\s+an?\s+(?:answer|decision|choice|reply))\b",
    re.IGNORECASE,
)
#: How many sentences a write warning names, and how much of each: the others are counted (#7570).
_MAX_NAMED_SENTENCES = 8
_MAX_NAMED_CHARS = 80


def _flat_sentences(text: str) -> list[str]:
    """The sentences of *text* in order, each on one line with single spaces (pure)."""
    return [" ".join(sentence.split()) for sentence, _ in _sentences(text)]


def _sentences_left_off(written: dict[str, Any], composed: dict[str, Any]) -> list[str]:
    """The agent's sentences the card had room for as written, now under Full context only (pure, #7570).

    Read from the context as accepted, not from its ``context_full``: what its own length cut is said by
    :func:`cut_warnings`, the sentence that cut falls in included.
    """
    accepted = str(written.get("context") or "")
    own = _flat_sentences(_card_lines(accepted).agent)
    if written.get(FULL_CONTEXT_FIELD) and accepted.endswith(CUT_MARK):
        own = own[:-1]
    card = str(composed.get("context") or "")
    shown = _flat_sentences(card)
    # A long sentence is cut on the card with a visible mark: it is still read there.
    cut = tuple(sentence.removesuffix(CUT_MARK) for sentence in shown if sentence.endswith(CUT_MARK))
    kept = set(_flat_sentences(full_context(composed)))
    closed = bool(_card_lines(card).closing)
    return [
        sentence
        for sentence in dict.fromkeys(own)
        if sentence in kept
        and sentence not in shown
        and not any(sentence.startswith(opening) for opening in cut)
        and not (closed and _OWN_UNANSWERED.match(sentence))
    ]


def hidden_context_warning(written: object, composed: object) -> list[str]:
    """A write warning naming what the platform's lines left off the card of the context the agent wrote (#6185). Pure.

    Never a refusal: the text is kept under Full context, and the agent rewrites it shorter if it matters. A
    card that shows none of it says so; one that shows a part names the sentences left off, in order, the
    first words of each (#7570).
    """
    if not isinstance(written, dict) or not isinstance(composed, dict):
        return []
    own = _flat_sentences(_card_lines(full_context(written)).agent)
    if not own:
        return []
    shown = " ".join(str(composed.get("context") or "").split())
    # The first words of each sentence: a long one is cut on the card and still read.
    if not any(sentence[:60].rstrip() in shown for sentence in own):
        return [
            "The card shows none of the context you wrote: the person sees the platform's lines only and finds your "
            "text under Full context. Rewrite ask.context shorter, with what the decision is about first."
        ]
    left = _sentences_left_off(written, composed)
    if not left:
        return []
    named = [f"'{fit(sentence, _MAX_NAMED_CHARS)}'" for sentence in left[:_MAX_NAMED_SENTENCES]]
    if len(left) > len(named):
        named.append(f"and {len(left) - len(named)} more")
    return [
        f"The platform's own lines left these sentences of your context off the card: {'; '.join(named)}. The person "
        "finds them only under Full context. If one of them changes the decision, rewrite ask.context shorter and put "
        "it second."
    ]


def _cut_warning(field: str, text: str, limit: int) -> str | None:
    if len(text) <= limit:
        return None
    kept = fit(text, limit)[: -len(CUT_MARK)].rstrip()
    tail = " ".join(kept.split()[-6:])
    return (
        f"ask.{field} is {len(text)} characters and the card shows {limit}: it was cut after '{tail}', "
        "so the reader does not see the rest. Rewrite it shorter with the decisive facts first"
        + (
            f"; the whole text is kept as ask.{FULL_CONTEXT_FIELD} (up to {MAX_FULL_CONTEXT_CHARS} characters), "
            "which the reader opens under 'Full context' on the card"
            if field == "context"
            else ""
        )
    )


def cut_warnings(value: object) -> list[str]:
    """What of a written ask its caps cut, one warning per text, for the caller to shorten on purpose (#2778).

    :func:`normalize_ask` cuts the question, the context and the option texts
    to their caps with a visible mark; the person reads the cut text, so the
    writer is told which text lost its end. Pure; an ask it cannot read
    answers no warning (:func:`normalize_ask` refuses it).
    """
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else None
        except json.JSONDecodeError:
            return []
    if not isinstance(value, dict):
        return []
    found: list[str | None] = []
    if value.get("question") is not None:
        found.append(_cut_warning("question", " ".join(str(value["question"]).split()), MAX_QUESTION_CHARS))
    found.append(_cut_warning("context", _context_text(value.get("context")), MAX_CONTEXT_CHARS))
    options = value.get("options")
    for raw in options if isinstance(options, list) else []:
        if not isinstance(raw, dict):
            continue
        key = " ".join(str(raw.get("key") or "").split())
        for name, limit in (("label", MAX_LABEL_CHARS), ("effect", MAX_EFFECT_CHARS)):
            if raw.get(name) is not None:
                text = " ".join(str(raw[name]).split())
                found.append(_cut_warning(f"options[{key}].{name}", text, limit))
    if value.get("text_label") is not None:
        found.append(_cut_warning("text_label", " ".join(str(value["text_label"]).split()), MAX_TEXT_LABEL_CHARS))
    found.append(typed_value_warning(value))
    return [warning for warning in found if warning]


# An ask that tells the person to type or paste a value (#4794): "I read the version and will paste it",
# "type the exact version". The verb followed by its object, so "which type of asset" is not one; English and
# French, the two languages agents write cards in.
_TYPED_VALUE = re.compile(
    r"\b(?:paste|type|enter)\s+(?:it|in|the|a|an|your|its|this|that)\b"
    r"|\b(?:saisi(?:r|ssez)|tape[rz]|colle[rz])\s+(?:la|le|les|l'|votre|sa|son|ses)",
    re.IGNORECASE,
)


def typed_value_warning(value: object) -> str | None:
    """A warning when the ask asks for a typed value and no option sets ``needs_text`` (#4794). Pure.

    The question or an option label asks the person to paste or type a value,
    yet every option can be sent without it: the answer then holds the option
    alone and the value is lost. Said once, in the cut-warning style, so the
    writer sets ``needs_text`` on the option that carries the value.
    """
    if not isinstance(value, dict):
        return None
    options = (
        [o for o in value.get("options") or [] if isinstance(o, dict)] if isinstance(value.get("options"), list) else []
    )
    if not options or any(o.get("needs_text") is True for o in options):
        return None
    asking = ["question"] if _TYPED_VALUE.search(str(value.get("question") or "")) else []
    asking += [
        f"options[{' '.join(str(o.get('key') or '').split())}].label"
        for o in options
        if _TYPED_VALUE.search(str(o.get("label") or ""))
    ]
    if not asking:
        return None
    return (
        f"ask.{asking[0]} asks the person to type or paste a value, but no option sets needs_text: an answer "
        "with the option alone is recorded without the value. Set needs_text true on the option whose answer "
        "is the typed value (the card then requires the text and refuses the option without it)"
    )


def needs_text(option: object) -> bool:
    """Whether *option* is answered only with the value typed in the text field (#4794)."""
    return isinstance(option, dict) and option.get("needs_text") is True


# The card marks the recommended option itself (dev-docs/human-gates.md, J.1),
# from ask.recommendation: a label or an effect that carries the mark too shows
# a second recommendation beside the pill (#2799). A mark is the word as a
# marker: in parentheses or brackets, opening the text, or closing it after a
# separator. The word used in a sentence ("the vendor's recommended patch") is
# not a mark.
_MARK_WORD = r"(?:recommended|recommand[ée]e?s?)"
_RECOMMENDED_MARK = re.compile(
    rf"[(\[]\s*{_MARK_WORD}\s*[)\]]"
    rf"|^\W*{_MARK_WORD}\b\W*"
    rf"|[-\u2013\u2014:,;|/]\s*{_MARK_WORD}\W*$",
    re.IGNORECASE,
)
RECOMMENDED_EFFECT_MESSAGE = (
    "the card marks the recommended option itself: drop 'recommended' from ask.options[].label/effect "
    "and set ask.recommendation"
)


def has_recommended_mark(text: object) -> bool:
    """Whether *text* carries a 'recommended' marker the card would repeat (#2799)."""
    return bool(text) and _RECOMMENDED_MARK.search(str(text)) is not None


def without_recommended_mark(text: object) -> str:
    """*text* without its 'recommended' markers, for an ask stored before the guard (#2799).

    The renderers mark the recommended option from ask.recommendation alone; a
    text that is nothing but the mark is kept as written.
    """
    raw = "" if text is None else str(text)
    if not has_recommended_mark(raw):
        return raw
    cleaned = " ".join(_RECOMMENDED_MARK.sub(" ", raw).split())
    return cleaned or raw


def keeps_waiting(option: object) -> bool:
    """Whether choosing *option* leaves its item waiting, answer recorded, no dispatch (#1719)."""
    return isinstance(option, dict) and option.get("keeps_waiting") is True


def _options(value: object) -> list[dict[str, Any]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list):
        raise ValueError("ask.options must be a list of {key, label, effect?}")
    if len(value) > MAX_OPTIONS:
        raise ValueError(f"ask.options lists at most {MAX_OPTIONS} options ({len(value)} given)")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError("ask.options must be a list of {key, label, effect?}")
        key = _text(raw.get("key"), MAX_KEY_CHARS)
        label = _text(raw.get("label"), MAX_LABEL_CHARS) or key
        if not key:
            raise ValueError("every ask option needs a key")
        if has_recommended_mark(label):
            raise ValueError(f"ask.options[{key}].label carries a 'recommended' mark: {RECOMMENDED_EFFECT_MESSAGE}")
        if key.casefold() in seen:
            raise ValueError(f"ask option key {key!r} is given twice")
        seen.add(key.casefold())
        option: dict[str, Any] = {"key": key, "label": label}
        effect = _text(raw.get("effect"), MAX_EFFECT_CHARS)
        if has_recommended_mark(effect):
            raise ValueError(f"ask.options[{key}].effect carries a 'recommended' mark: {RECOMMENDED_EFFECT_MESSAGE}")
        if effect:
            option["effect"] = effect
        keeps = raw.get("keeps_waiting")
        if keeps not in (None, False, True):
            raise ValueError("ask.options[].keeps_waiting is true or false")
        if keeps:
            # Answering with it records the answer and leaves the item waiting (#1719).
            option["keeps_waiting"] = True
        confirm = raw.get("confirm")
        if confirm not in (None, False, True):
            raise ValueError("ask.options[].confirm is true or false")
        if confirm:
            # The card asks for a second click before sending it (#2150).
            option["confirm"] = True
        typed = raw.get("needs_text")
        if typed not in (None, False, True):
            raise ValueError("ask.options[].needs_text is true or false")
        if typed:
            # The answer is the value typed in the text field: refused without it (#4794).
            option["needs_text"] = True
        if until := accept_until(raw.get("accepted_until")):
            option["accepted_until"] = until
        out.append(option)
    return out


def accept_until(value: object) -> str:
    """The end date an accept option carries (#6744): a day, or ``none`` for no end date; empty when it has none."""
    raw = _text(value, 40)
    if not raw or raw == "none":
        return raw
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError:
        raise ValueError("ask.options[].accepted_until is a date (YYYY-MM-DD), or none for no end date") from None


_URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+")


@functools.cache
def _link_readers() -> tuple[PageLinkReader, ...]:
    """The readers of every provider's own pages (:mod:`app.integrations.page_links`)."""
    from app.services import integration_tools  # noqa: F401  # imports every provider, which registers

    return tuple(page_link_readers().values())


def _page_link(url: str) -> PageLink | None:
    """What *url* opens, told by the provider that serves it; ``None`` when none does."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return None
    if not host:
        return None
    return next((found for read in _link_readers() if (found := read(url, host)) is not None), None)


def link_kind(url: str) -> tuple[str, str] | None:
    """What a source URL opens, ``(kind, value)``; ``None`` for a URL the platform does not recognise.

    ``kind`` is ``pull_request`` or ``issue`` (value: the number), ``ticket``
    (value: its key, ``""`` when the URL names none), ``page`` or ``document``.
    The decision cards word their buttons from it in the reader's language (#1177).
    """
    found = _page_link(url)
    return (found.kind, found.value) if found is not None else None


def _link_label(url: str) -> str | None:
    """The button text of a source URL the write path recognises; ``None`` for any other URL."""
    found = _page_link(url)
    return found.label if found is not None else None


def is_derived_label(link: dict[str, Any]) -> bool:
    """*link* carries the label the platform derived from its URL, not one an agent wrote."""
    url = str(link.get("url") or "")
    return bool(url) and str(link.get("label") or "") == (_link_label(url) or "")


#: The link buttons a decision card shows next to "Open the decision" (#1177).
MAX_CARD_LINKS = 4

_LINK_NOTICE = {
    "pull_request": "card_link_pull_request",
    "issue": "card_link_issue",
    "page": "card_link_page",
    "document": "card_link_document",
}


def card_link_label(link: dict[str, Any], language: str | None = None) -> str:
    """The button text of one ask link on a decision card, in *language* (#1177).

    A label the agent wrote ("Open PR #20153") is kept as written; a label the
    platform derived from the URL (:func:`source_links`) is worded from the
    catalog: "Open PR #N", "Open issue #N", "Open TICKET-1", "Open the ticket",
    "Open the page", "Open the document".
    """
    from app.services.channel_notices import notice

    if link.get("kind") == "ctem_case":
        # The case the item is about, derived by the platform (#2370): worded from the catalog.
        return notice("card_link_ctem_case", language)
    url = str(link.get("url") or "")
    label = str(link.get("label") or "").strip()
    found = link_kind(url) if (not label or is_derived_label(link)) else None
    if found is None:
        return label or url
    kind, value = found
    if kind == "ticket":
        return notice("card_link_ticket_key", language, key=value) if value else notice("card_link_ticket", language)
    if kind in ("pull_request", "issue"):
        return notice(_LINK_NOTICE[kind], language, number=value)
    return notice(_LINK_NOTICE[kind], language)


def reference_links(refs: object, payload: object = None) -> list[dict[str, str]]:
    """The ``{label, url}`` of the pull requests and issues a work item tracks (#1177).

    Read from its ``blocked_on_refs`` (``pull_request`` and ``issue`` kinds, and a
    ``deployment`` ref naming a pull request) and its ``payload.pull_requests``
    (the url each binding records), first seen first, at most :data:`MAX_LINKS`.
    What :func:`with_reference_links` puts in an ask that names no source.
    """
    _link_readers()  # the providers are imported, so their addresses are registered
    address = next(iter(reference_addresses().values()), None)
    urls: list[str] = []
    for ref in refs if isinstance(refs, list) else []:
        if not isinstance(ref, dict) or ref.get("kind", "pull_request") not in ("pull_request", "issue", "deployment"):
            continue
        repo, number = ref.get("repo"), ref.get("number")
        if not isinstance(repo, str) or repo.count("/") != 1 or isinstance(number, bool) or not isinstance(number, int):
            continue
        if address is not None:
            urls.append(address(repo, "issue" if ref.get("kind") == "issue" else "pull_request", number))
    prs = payload.get("pull_requests") if isinstance(payload, dict) else None
    for pr in prs if isinstance(prs, list) else []:
        if isinstance(pr, dict) and isinstance(pr.get("url"), str):
            urls.append(pr["url"])
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for url in urls:
        url = url.strip()[:MAX_URL_CHARS]
        key = url.lower().rstrip("/")
        if key in seen or not re.match(r"^https?://\S+$", url):
            continue
        seen.add(key)
        links.append({"label": _link_label(url) or url.split("/", 3)[2], "url": url})
        if len(links) >= MAX_LINKS:
            break
    return links


def with_reference_links(ask: dict[str, Any] | None, refs: object, payload: object = None) -> dict[str, Any] | None:
    """*ask* with ``links`` from :func:`reference_links` when it has none; *ask* unchanged otherwise."""
    if not isinstance(ask, dict) or ask.get("links"):
        return ask
    links = reference_links(refs, payload)
    return {**ask, "links": links} if links else ask


def card_links(ask: object, language: str | None = None, limit: int = MAX_CARD_LINKS) -> list[dict[str, str]]:
    """The ``{label, url}`` buttons a decision card shows for the objects of its ask (#1177).

    One per ``ask.links`` entry, http(s) only, at most *limit*, in the ask's
    order; each label from :func:`card_link_label`. Every surface (the Teams
    bot and link cards, the decided card, Google Chat, Slack, the email) reads
    this one list, so a person sees the same buttons wherever the card lands.
    """
    if not isinstance(ask, dict):
        return []
    out: list[dict[str, str]] = []
    for link in ask.get("links") or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "")
        if not url.startswith(("https://", "http://")):
            continue
        out.append({"label": card_link_label(link, language), "url": url})
        if len(out) >= limit:
            break
    return out


def _strings(value: object) -> Iterator[str]:
    """Every string of *value*, nested dict values and list items included, decoded (no JSON escapes)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)
    elif value is not None:
        yield str(value)


def source_links(*texts: object) -> list[dict[str, str]]:
    """The links of *texts* a provider recognises as its own pages, first seen first (#834).

    Deterministic, no model: what the write path and the backfill put in
    ``ask.links`` when the agent wrote none. A payload is read string by string,
    so a JSON escape (``\\n``) never runs into a URL.
    """
    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for text in texts:
        for raw in _strings(text):
            for match in _URL.finditer(raw):
                url = match.group(0).rstrip(".,;:!?")[:MAX_URL_CHARS]
                label = _link_label(url)
                if label is None or url in seen:
                    continue
                seen.add(url)
                links.append({"label": label, "url": url})
                if len(links) >= MAX_LINKS:
                    return links
    return links


def with_source_links(ask: dict[str, Any] | None, *texts: object) -> dict[str, Any] | None:
    """*ask* with ``links`` filled from *texts* when it has none; *ask* unchanged otherwise."""
    if not isinstance(ask, dict) or ask.get("links"):
        return ask
    links = source_links(*texts)
    return {**ask, "links": links} if links else ask


def _links(value: object) -> list[dict[str, str]]:
    if value in (None, "", []):
        return []
    if not isinstance(value, list):
        raise ValueError("ask.links must be a list of {label, url}")
    if len(value) > MAX_LINKS:
        raise ValueError(f"ask.links lists at most {MAX_LINKS} links ({len(value)} given)")
    out: list[dict[str, str]] = []
    for raw in value:
        if not isinstance(raw, dict):
            raise ValueError("ask.links must be a list of {label, url}")
        url = str(raw.get("url") or "").strip()[:MAX_URL_CHARS]
        if not re.match(r"^https?://\S+$", url):
            raise ValueError(f"ask.links url {url!r} is not an http(s) address")
        label = _text(raw.get("label"), MAX_LABEL_CHARS) or _link_label(url) or url.split("/", 3)[2]
        out.append({"label": label, "url": url})
    return out


#: An OpenCTI draft page (#1453): ``https://host[/base]/dashboard/data/import/draft/<uuid>``.
_OPENCTI_DRAFT_PAGE = re.compile(r"^(.*?)/dashboard/data/import/draft/[0-9a-fA-F-]{36}(?:[/?#].*)?$")
#: The OpenCTI object pages an object created inside a draft does not have until the draft is
#: validated: the analyses (Grouping, Report, ...) and the id resolver.
_OPENCTI_OBJECT_PAGE = re.compile(r"^(.*?)/dashboard/(?:analyses/[a-z_]+|id)/[^/?#]+")


def drop_links_shadowed_by_drafts(links: list[dict[str, str]]) -> list[dict[str, str]]:
    """*links* without the OpenCTI object pages a draft link of the same platform shadows (#1453).

    An object an agent creates inside an OpenCTI draft (a Grouping, a Report)
    has no live page until a person validates the draft: its page answers
    "not found". When an ask links a draft, it links that draft alone for the
    platform it lives on; an object page of the same platform (same origin and
    base path) next to it is dropped. Other platforms' links are kept. Pure.
    """
    bases = {m.group(1).rstrip("/").lower() for link in links if (m := _OPENCTI_DRAFT_PAGE.match(link["url"]))}
    if not bases:
        return links
    kept: list[dict[str, str]] = []
    for link in links:
        found = _OPENCTI_OBJECT_PAGE.match(link["url"])
        if found and found.group(1).rstrip("/").lower() in bases:
            continue
        kept.append(link)
    return kept


def _kind(value: object) -> str | None:
    """``ask.kind`` as stored: ``"attestation"``, or ``None`` for a decision (#5396)."""
    if value in (None, ""):
        return None
    text = " ".join(str(value).split()).casefold()
    if text == "decision":
        return None
    if text != ATTESTATION_KIND:
        raise ValueError(f'ask.kind is "attestation" or left out (a decision), not {value!r}')
    return ATTESTATION_KIND


def is_attestation(ask: object) -> bool:
    """Whether *ask* asks the person for a fact only they know, so it carries no recommendation (#5396). Pure.

    ``ask.kind`` ``"attestation"``, or an ask whose every option is answered
    with the value the person types (``needs_text``, #4794): a reading.
    """
    if not isinstance(ask, dict):
        return False
    if str(ask.get("kind") or "").strip().casefold() == ATTESTATION_KIND:
        return True
    options = ask.get("options")
    return isinstance(options, list) and bool(options) and all(needs_text(o) for o in options)


def normalize_ask(value: object) -> dict[str, Any] | None:
    """The ask as stored, ``None`` when cleared (``{}``, ``null``, blank text).

    Accepts the object or its JSON text; raises ``ValueError`` naming what is
    wrong. A recommendation that names no option is refused.
    """
    if value is None:
        return None
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"ask is not valid JSON ({exc})") from exc
    if not isinstance(value, dict):
        raise ValueError(ASK_FIELDS_MESSAGE)
    if not value:
        return None
    known = {
        "question",
        "context",
        FULL_CONTEXT_FIELD,
        REVISION_FIELD,
        "options",
        "text_label",
        "kind",
        "recommendation",
        "deadline",
        "links",
    }
    unknown = sorted(set(value) - known)
    if unknown:
        raise ValueError(f"ask has unknown field(s) {', '.join(unknown)}: {ASK_FIELDS_MESSAGE}")
    question = _text(value.get("question"), MAX_QUESTION_CHARS)
    if not question:
        raise ValueError("ask.question is required: the decision in one sentence")
    _refuse_unreadable("question", question)
    ask: dict[str, Any] = {"question": question}
    context_text = _context_text(value.get("context"))
    context = fit(context_text, MAX_CONTEXT_CHARS)
    if context:
        _refuse_unreadable("context", context)
        ask["context"] = context
        # The card keeps its cap; the rest stays reachable under "Full context" (#2800).
        # A stored ask read again (its context_full given back) keeps the whole text it had.
        given_full = _context_text(value.get(FULL_CONTEXT_FIELD))
        ask = with_full_context(ask, given_full if len(given_full) > len(context_text) else context_text)
    options = _options(value.get("options"))
    for option in options:
        _refuse_unreadable("options", f"{option['label']} {option.get('effect', '')}")
    if options:
        ask["options"] = options
    text_label = _text(value.get("text_label"), MAX_TEXT_LABEL_CHARS)
    if text_label:
        _refuse_unreadable("text_label", text_label)
        ask["text_label"] = text_label
    kind = _kind(value.get("kind"))
    if kind:
        ask["kind"] = kind
    recommendation = _text(value.get("recommendation"), MAX_KEY_CHARS)
    if recommendation and kind == ATTESTATION_KIND:
        # A recommended "Sent" is one click from a false attestation (#5396).
        raise ValueError(ATTESTATION_RECOMMENDATION_MESSAGE)
    if recommendation:
        match = next((o["key"] for o in options if o["key"].casefold() == recommendation.casefold()), None)
        if match is None:
            raise ValueError(f"ask.recommendation {recommendation!r} is not the key of one of its options")
        ask["recommendation"] = match
    deadline = _deadline(value.get("deadline"))
    if deadline:
        ask["deadline"] = deadline
    links = drop_links_shadowed_by_drafts(_links(value.get("links")))
    if links:
        ask["links"] = links
    return ask


def normalize_run_ask(
    question: object,
    context: object = "",
    options: object = None,
    recommendation: object = None,
    deadline: object = None,
    links: object = None,
) -> dict[str, Any]:
    """The ask of a run paused by ``request_human_input`` (#842, S1).

    The same model and guard as a work item's ask: the question and the
    options are read by a person on the card and refused when unreadable, so
    the agent rewrites them in the same turn. The context is kept apart and
    left unguarded: a run's context carries what the agent found. A question
    alone, or with a context, is the free-text decision it always was.
    """
    value: dict[str, Any] = {"question": question}
    for name, given in (
        ("options", options),
        ("recommendation", recommendation),
        ("deadline", deadline),
        ("links", links),
    ):
        if given not in (None, "", []):
            value[name] = given
    ask = normalize_ask(value)
    if ask is None:
        raise ValueError("question is required: the decision in one sentence")
    # The question and the context kept as the agent wrote them, as the run always
    # stored them (line breaks and length included): the guard read them, it does not reword.
    if isinstance(context, list):
        context = "\n".join(str(line) for line in context)
    run_ask: dict[str, Any] = {"question": str(question).strip()[:MAX_RUN_CONTEXT_CHARS]}
    run_context = str(context or "").strip()[:MAX_RUN_CONTEXT_CHARS]
    if run_context:
        run_ask["context"] = run_context
    run_ask.update({k: v for k, v in ask.items() if k != "question"})
    return run_ask


def flow_ask(
    question: str, options: object = None, recommendation: object = None, deadline: object = None
) -> dict[str, Any] | None:
    """The ask of a flow Ask-user node (#842, S6), ``None`` for a free-text node.

    A node with no options, recommendation or deadline parks as it always did
    (no ask stored, no guard). Options may come as the list or its JSON text;
    the model and the guard are the work item's, so a bad option list fails
    the node with the reason instead of parking an unanswerable card.
    """
    if isinstance(options, str):
        text = options.strip()
        try:
            options = json.loads(text) if text else None
        except json.JSONDecodeError as exc:
            raise ValueError(f"ask.options is not valid JSON ({exc})") from exc
    given = {
        name: value
        for name, value in (("options", options), ("recommendation", recommendation), ("deadline", deadline))
        if value not in (None, "", [])
    }
    if not given:
        return None
    ask = normalize_ask({"question": question, **given})
    if ask is None:
        return None
    # The question kept as the node rendered it: the guard read it, it does not reword.
    ask["question"] = str(question).strip()[:MAX_RUN_CONTEXT_CHARS]
    return ask


def flow_option(ask: dict[str, Any] | None, response: str) -> str:
    """The option key an answer to a flow park chose, ``""`` for free text.

    The answer is the key or the label of an option (any case), or the key
    followed by ``: <note>`` as the router writes an option with a note.
    """
    options = (ask or {}).get("options")
    text = (response or "").strip()
    head = text.split(":", 1)[0].strip().casefold()
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, dict):
            continue
        key = str(option.get("key") or "").strip()
        label = str(option.get("label") or key).strip()
        if key and (text.casefold() in (key.casefold(), label.casefold()) or head == key.casefold()):
            return key
    return ""


def run_question_text(ask: dict[str, Any]) -> str:
    """The one string legacy readers of ``human_input_question`` show.

    The question, then the context and the options as plain lines, so a
    client that reads the old column alone still has the whole decision.
    """
    parts = [str(ask.get("question") or "")]
    if ask.get("context"):
        parts.append(f"Context: {ask['context']}")
    options = ask.get("options") or []
    if options:
        recommended = ask.get("recommendation")
        lines = []
        for option in options:
            mark = " (recommended)" if option.get("key") == recommended else ""
            effect = f": {without_recommended_mark(option['effect'])}" if option.get("effect") else ""
            lines.append(f"- {option['key']}. {without_recommended_mark(option['label'])}{mark}{effect}")
        parts.append("Options:\n" + "\n".join(lines))
    return "\n\n".join(parts)


def run_answer_text(ask: dict[str, Any] | None, response: str) -> str:
    """The tool result a resumed run reads: the chosen option spelled out, or the free text.

    A reply that is exactly an option key (any case) or its label is that
    option; anything else is the person's own words.
    """
    text = (response or "").strip().casefold()
    options = (ask or {}).get("options")
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, dict) or not str(option.get("key") or "").strip():
            continue
        key = str(option["key"]).strip()
        label = str(option.get("label") or key).strip()
        if text and text in (key.casefold(), label.casefold()):
            return f"Human chose option {key} ({label})"
    return f"Human response: {response}"


def person_ask_missing(ask: object) -> list[str]:
    """What a decision card for a person still lacks in *ask* (#776).

    An agent that parks an item for a person (``needs_human``) writes the card
    the person reads: a question, the context, at least two options and the
    one it recommends (#834), except on an attestation, which recommends none
    (:func:`is_attestation`, #5396). Empty when the ask is complete.
    """
    if not isinstance(ask, dict) or not str(ask.get("question") or "").strip():
        return ["ask.question", "ask.context", "ask.options (at least 2)", "ask.recommendation"]
    missing: list[str] = []
    if not str(ask.get("context") or "").strip():
        missing.append("ask.context")
    if len(ask.get("options") or []) < 2:
        missing.append("ask.options (at least 2)")
    if not str(ask.get("recommendation") or "").strip() and not is_attestation(ask):
        missing.append("ask.recommendation")
    return missing


def refuse_incomplete_person_ask(ask: object) -> None:
    """``ValueError`` naming what an agent's needs_human write must add to its ask."""
    from app.services.work_item_blocked_refs import ASK_REQUIRED_MESSAGE

    missing = person_ask_missing(ask)
    if missing:
        # One message for the rule, whichever check meets it first (#862).
        raise ValueError(
            f"{ASK_REQUIRED_MESSAGE} (missing: {', '.join(missing)}); nothing was written ({READABLE_ASK_EXAMPLE})"
        )


def ask_lines(ask: object) -> list[str]:
    """What a tool result says of an item's ask (nothing when it has none)."""
    if not isinstance(ask, dict) or not ask.get("question"):
        return []
    lines = [f"  - ask: {ask['question']}"]
    if ask.get("context"):
        said = [" ".join(line.split()) for line in str(ask["context"]).splitlines()]
        lines.append(f"    context: {' / '.join(line for line in said if line)}")
    recommended = ask.get("recommendation")
    for option in ask.get("options") or []:
        mark = " (recommended)" if option.get("key") == recommended else ""
        effect = f": {without_recommended_mark(option['effect'])}" if option.get("effect") else ""
        stays = " (keeps it waiting)" if keeps_waiting(option) else ""
        label = without_recommended_mark(option.get("label"))
        lines.append(f"    - [{option.get('key')}] {label}{mark}{stays}{effect}")
    if ask.get("deadline"):
        lines.append(f"    - answer needed by {ask['deadline']}")
    for link in ask.get("links") or []:
        lines.append(f"    - source: {link.get('label')} {link.get('url')}")
    return lines
