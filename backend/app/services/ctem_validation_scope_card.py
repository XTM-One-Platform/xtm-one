# SPDX-License-Identifier: Apache-2.0
"""The validation card offers every scope the case serves (#6272, ``dev-docs/ctem-cases.md``).

A bounded case (at most 50 assets) used to reach its validation gate
(``ctem.validation.non_readonly``) with the case's own assets as the only run: the
organization's validation sample group (``validation_sample_groups``) was never offered,
and the only way to refuse the proposed scope was "reject and close", which closes a
relevant case ``not_relevant`` and cleans up its threat package. This module completes
the card from ``ctem_validation_scopes.for_assets``:

- :func:`complete_gate_ask` adds "Run on the sample (<group>, N devices)" when the case
  serves a sample scope and no option already runs on a sample, and a "Run on another
  scope" option (the person types the scope; the gate is filed again, the case stays
  open) beside the agent's options, within ``decision_ask.MAX_OPTIONS``. The sample is
  recommended only when the agent recommends nothing, or when no person holds the launch
  (:func:`compose`). A sample group left
  out and a case asset whose OpenAEV executor is inactive are each named on the card,
  never silently omitted. The scope an added option runs is read back from its label and
  stamped on the answer (:func:`answer_scope`: ``scope``, ``scope_label``, ``asset_count``).
- :func:`rescope_close`: a close answered with words asking for another scope is
  recorded, never applied, until a person confirms it by answering the same close again
  (the threat package is never cleaned up on a misread close).

Never fails the write it rides on: an unreadable case or profile leaves the card as given.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: The option key of the sample run the platform adds.
SAMPLE_KEY = "SAMPLE"
#: The option key of the re-scope the platform adds.
RESCOPE_KEY = "RESCOPE"
RESCOPE_LABEL = "Run on another scope"
RESCOPE_EFFECT = (
    "Type the assets, the group or the sample to run on: the validation gate is filed again with that scope and "
    "the case stays open. Nothing is closed and the threat package is kept."
)
#: The label of the sample run the platform adds: ``Run on the sample (<groups>, N device(s))``.
SAMPLE_LABEL = re.compile(r"^Run on the sample \((?P<names>.+), (?P<count>\d+) devices?\)$")
#: The ``payload.answer`` ``not_applied`` value of a close whose words ask for another scope.
NOT_APPLIED_RESCOPE = "rescope_requested"
RESCOPE_NOTE = (
    "not applied: the answer closes the case but its words ask for another scope; choose "
    f"'{RESCOPE_LABEL}', or answer the same close again to confirm it"
)
#: The leads of the platform lines this module writes, removed before each re-write.
SCOPE_LEAD = "Validation scope:"
LEFT_OUT_LEAD = "Sample group not offered:"
INACTIVE_LEAD = "Executor inactive:"
_LEADS = (SCOPE_LEAD, LEFT_OUT_LEAD, INACTIVE_LEAD)
#: Words of a free text that ask for another scope rather than a close.
_RESCOPE_WORDS = re.compile(
    r"\b(?:sample|scope|another\s+(?:asset|group|host|device)s?|other\s+(?:asset|group|host|device)s?|run\s+(?:it\s+)?on)\b",
    re.I,
)


def _gate_case(correlation_key: object) -> uuid.UUID | None:
    from app.services.ctem_gate_order import gate_of
    from app.services.ctem_validation_targets import GATE

    found = gate_of(correlation_key)
    if found is None or found[0] != GATE:
        return None
    try:
        return uuid.UUID(found[1])
    except ValueError:
        return None


def _sample_label(sample: Mapping[str, Any]) -> tuple[str, int]:
    groups = list(sample.get("groups") or [])
    names = ", ".join(str(g.get("name") or g.get("asset_group_id")) for g in groups)
    count = int(sample.get("asset_count") or 0)
    return names, count


def _devices(count: int) -> str:
    return f"{count} device" if count == 1 else f"{count} devices"


#: The longest option label a card carries (``decision_ask`` option label bound).
MAX_LABEL_CHARS = 120


def sample_option_label(names: str, count: int) -> str:
    """The sample run's label, the group names trimmed so the whole label fits (pure).

    Only the names are cut, never the ``, N devices)`` end :data:`SAMPLE_LABEL` reads back, so
    :func:`answer_scope` recovers the scope of a sample run of many groups too.
    """
    head, tail = "Run on the sample (", f", {_devices(count)})"
    room = MAX_LABEL_CHARS - len(head) - len(tail)
    if len(names) > room:
        names = names[: max(room - 3, 1)].rstrip(", ") + "..."
    return f"{head}{names}{tail}"


def _strip_leads(context: str) -> str:
    return "\n".join(line for line in str(context or "").splitlines() if not line.strip().startswith(_LEADS))


def scope_lines(scopes: Mapping[str, Any]) -> list[str]:
    """The plain lines the card states for *scopes* (pure): the suggestion, each group left out, each inactive asset."""
    lines: list[str] = []
    recommended = next((s for s in scopes.get("scopes") or [] if s.get("recommended")), None)
    because = str(scopes.get("recommended_because") or "").strip()
    if recommended is not None and because:
        kind = recommended.get("kind")
        if kind == "sample":
            names, count = _sample_label(recommended)
            what = f"the sample ({names}, {_devices(count)})"
        elif kind == "case_assets":
            what = f"the case's own assets ({_devices(int(recommended.get('asset_count') or 0))})"
        else:
            what = "a set you name"
        lines.append(f"{SCOPE_LEAD} the platform suggests a run on {what} because {because}.")
    for group in scopes.get("left_out") or []:
        lines.append(f"{LEFT_OUT_LEAD} {group.get('name')} ({group.get('platform')}), {group.get('reason')}.")
    case_scope = next((s for s in scopes.get("scopes") or [] if s.get("kind") == "case_assets"), None)
    inactive = list((case_scope or {}).get("inactive_assets") or [])
    if inactive:
        lines.append(
            f"{INACTIVE_LEAD} {', '.join(inactive)}: OpenAEV last saw its executor too long ago, so a run there tests "
            "nothing until its agent answers again; it is not part of the suggested run."
        )
    return lines


def compose(ask: Mapping[str, Any], scopes: Mapping[str, Any] | None, *, held: bool = True) -> dict[str, Any]:
    """*ask* with the scope options and lines of a bounded case (pure).

    Idempotent: the options and lines this module wrote are replaced, never doubled. A broad case or no
    scopes leaves the ask as given. The agent's recommendation is kept (#6474), except where no person holds the
    launch (*held* False: its gate runs alone): a run on production hosts then gives way to the sample.
    """
    from app.services.ctem_validation_healthcheck import runs_sample
    from app.services.ctem_validation_scenario import _runs
    from app.services.decision_ask import MAX_CONTEXT_CHARS, MAX_OPTIONS, full_context, lead_full_context

    out = dict(ask)
    if not scopes or not scopes.get("bounded"):
        return out
    options = [dict(o) for o in out.get("options") or [] if isinstance(o, Mapping)]
    # Ours are found by label too: a not-playable completion rewrites every option key (A, B, C...).
    options = [o for o in options if str(o.get("key")) not in (SAMPLE_KEY, RESCOPE_KEY) and answer_scope(o) is None]
    sample = next((s for s in scopes.get("scopes") or [] if s.get("kind") == "sample"), None)
    if sample is not None and not any(runs_sample(o) for o in options) and len(options) < MAX_OPTIONS:
        names, count = _sample_label(sample)
        options.append(
            {
                "key": SAMPLE_KEY,
                "label": sample_option_label(names, count),
                "effect": (
                    f"Launch the case scenario on the organization's validation sample ({names}) instead of the "
                    "case's own assets; the validation is recorded with scope sample. Production hosts are not run on."
                )[:400],
            }
        )
    if len(options) < MAX_OPTIONS:
        options.append({"key": RESCOPE_KEY, "label": RESCOPE_LABEL, "effect": RESCOPE_EFFECT, "needs_text": True})
    out["options"] = options
    recommended = next((s for s in scopes.get("scopes") or [] if s.get("recommended")), None)
    current = next((o for o in options if str(o.get("key")) == str(out.get("recommendation") or "")), None)
    if recommended is not None and recommended.get("kind") == "sample":
        sample_option = next((o for o in options if runs_sample(o)), None)
        runs_elsewhere = current is not None and _runs(current) and not runs_sample(current)
        if sample_option is not None and (current is None or (runs_elsewhere and not held)):
            out["recommendation"] = sample_option["key"]
    lines = scope_lines(scopes)
    rest = _strip_leads(full_context(out))
    if lines:
        out = lead_full_context(out, "\n".join(lines), rest, MAX_CONTEXT_CHARS)
    return out


async def complete_gate_ask(
    db: AsyncSession, correlation_key: object, ask: Any, *, payload: object = None, user_id: object = None
) -> Any:
    """*ask* of a validation gate completed with the scopes its case serves (#6272).

    Never fails the write: any other key, an atomic or scoped gate, a case or profile that cannot be read
    leaves the ask as given.
    """
    if not isinstance(ask, Mapping) or not ask:
        return ask
    case_id = _gate_case(correlation_key)
    if case_id is None:
        return ask
    from app.services.ctem_validation_scenario import is_atomic_gate, is_scoped_gate

    if is_atomic_gate(payload) or is_scoped_gate(payload, ask):
        return ask
    from app.models.ctem_case import CtemCase
    from app.services import ctem_case_asset_retire, ctem_validation_scopes, ctem_validation_targets

    try:
        assets = await ctem_validation_targets.case_assets(db, case_id, user_id)
        if not assets:
            return ask
        async with db.begin_nested():
            case = await db.get(CtemCase, case_id)
            if case is None or not isinstance(getattr(case, "organization_id", None), uuid.UUID):
                return ask
            scopes = await ctem_validation_scopes.for_assets(db, case.organization_id, assets)
        held = await ctem_case_asset_retire.autonomy_waits(db, case, ctem_validation_targets.GATE)
    except Exception:  # the card is written whatever the scopes answer
        logger.info("CTEM validation scope card: scopes unreadable for case %s", case_id, exc_info=True)
        return ask
    return compose(ask, scopes, held=held)


def answer_scope(option: object) -> dict[str, Any] | None:
    """The scope an option this module added runs, read from its label, else ``None`` (pure).

    ``{scope: "sample", scope_label, asset_count}`` for the sample run, ``{scope: "custom", rescope: true}``
    for "Run on another scope": the keys ``record_ctem_case_validation`` takes (#3023).
    """
    label = str(option.get("label") or "").strip() if isinstance(option, Mapping) else ""
    if label == RESCOPE_LABEL:
        return {"scope": "custom", "rescope": True}
    found = SAMPLE_LABEL.match(label)
    if found is None:
        return None
    return {"scope": "sample", "scope_label": found["names"], "asset_count": int(found["count"])}


def rescope_close(item: Any, key: str, label: str | None, words: str | None) -> bool:
    """Whether an answer closes a validation gate's case while its words ask for another scope (pure).

    A second answer with the same close, after a first was recorded not applied for that reason, is the
    person's confirmation: it is applied.
    """
    from app.services.ctem_decision_retarget import NOT_APPLIED_KEY, closes_on_answer

    if _gate_case(getattr(item, "correlation_key", None)) is None or not words or not _RESCOPE_WORDS.search(words):
        return False
    if not (closes_on_answer(key) or closes_on_answer(label)):
        return False
    previous = (getattr(item, "payload", None) or {}).get("answer")
    if isinstance(previous, Mapping) and previous.get(NOT_APPLIED_KEY) == NOT_APPLIED_RESCOPE:
        return str(previous.get("option") or "") != str(key or "")
    return True


__all__ = [
    "MAX_LABEL_CHARS",
    "NOT_APPLIED_RESCOPE",
    "RESCOPE_KEY",
    "RESCOPE_LABEL",
    "RESCOPE_NOTE",
    "SAMPLE_KEY",
    "SAMPLE_LABEL",
    "answer_scope",
    "complete_gate_ask",
    "compose",
    "rescope_close",
    "sample_option_label",
    "scope_lines",
]
