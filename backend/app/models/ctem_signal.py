# SPDX-License-Identifier: Apache-2.0

"""CTEM signals: one intake for every trigger path of the CTEM loop (#826).

A signal is a change in exposure seen through one lens: a new vulnerability on
software the organization runs, a relevant threat, a code flaw, a proven
attack path, a new exposure, a stale asset, drift, a regression, a decayed
control, a leaked credential, a third-party event or a blind spot. It is the
first box of the loop (signal, reconcile, scope gate, case); the design is
``dev-docs/ctem-signals.md``.

- One row per ``(organization_id, recorded_by, dedupe_key)``: the same
  recorder recording the same signal again moves ``last_seen_at`` and counts
  it, never a second row. Another recorder's key is never reached (its row is
  neither returned nor updated); the reconcile step merges what several
  recorders saw.
- ``state`` starts at ``new``; the reconcile and scope gate step writes
  ``confirmed``, ``to_validate``, ``discarded`` or ``watchlist`` with its
  ``decision`` record, and the case step ``case_opened`` with ``case_id``.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import ARRAY, JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: The 12 trigger paths, in the order of the CTEM trigger model (path 1 first).
TRIGGER_PATHS: tuple[str, ...] = (
    "new_vulnerability",
    "relevant_threat",
    "code_flaw",
    "proven_exploitable",
    "new_exposure",
    "stale_asset",
    "surface_drift",
    "mitigation_regression",
    "control_decay",
    "credential_leak",
    "third_party_event",
    "blind_spot",
)
#: The three points of view a signal is seen through.
LENSES: tuple[str, ...] = ("inside", "outside", "world")
#: What a signal is about.
SUBJECT_KINDS: tuple[str, ...] = ("asset", "software", "identity", "third_party", "vulnerability", "threat", "code")
#: The signal's place in the loop.
SIGNAL_STATES: tuple[str, ...] = ("new", "confirmed", "to_validate", "discarded", "watchlist", "case_opened")
#: How it came in.
INTAKES: tuple[str, ...] = ("api", "tool", "listener")


def _now() -> datetime:
    return datetime.now(UTC)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


#: #6539: the decision key of a signal that kept its scored verdict and whose scores are due to be read again.
SCORES_DUE_KEY = "scores_due_since"
#: #6320: the rows of ``ix_ctem_signals_score_recheck``. The score recheck selects with this very text: a bound
#: parameter in its place would keep the planner from proving the index's predicate.
SCORE_RECHECK_WHERE = (
    "((state = 'watchlist' AND (decision ->> 'reason_code') = 'score_missing')"
    f" OR (state <> 'case_opened' AND (decision ->> '{SCORES_DUE_KEY}') IS NOT NULL))"
)
#: #6628: the rows of ``ix_ctem_signals_parked``, the signals a profile change decides again: the unmatched ones and
#: the discards whose proof holds only for the inventory read then (#5238, #5777), never a rolled back one (#6360).
#: The parked recheck selects with this very text, as the score recheck does with its own.
PARKED_WHERE = (
    "((state = 'to_validate' OR (state = 'discarded'"
    " AND (decision ->> 'reason_code') IN ('version_not_affected', 'asset_not_seen')))"
    " AND (evidence ->> 'rolled_back') IS NULL)"
)
#: #6628: when the profile a signal's decision was taken on was read, else when it was decided: UTC ISO texts, which
#: sort as their times in the ``C`` collation. Empty (owed) for a decision that says neither.
PARKED_PROOF = "(coalesce(decision ->> 'profile_read_at', decision ->> 'decided_at', '') COLLATE \"C\")"


#: #6685: the decision key naming the rule a settled hold was decided on (``new_facts.HOLD_RULE``).
HOLD_RULE_KEY = "hold_rule"
#: #6685, #6703: the rows of ``ix_ctem_signals_case_hold``: the signals held on a closed or accepted case before the
#: devices were compared. An acceptance of the policy names no case. Every hold written since names its rule, so the
#: index only empties.
CASE_HOLD_WHERE = (
    "(state = 'watchlist' AND ((decision ->> 'reason_code') IN ('settled_not_relevant', 'decided_no_new_fact')"
    " OR ((decision ->> 'reason_code') = 'accepted_risk' AND (decision -> 'reason_params' ->> 'case_id') IS NOT NULL))"
    f" AND (decision ->> '{HOLD_RULE_KEY}') IS NULL)"
)

#: #7583: the rule a code finding is held on once its advisory was compared with those its closed case covered.
FLAW_HOLD_RULE = "flaws"
#: #7583: the rows of ``ix_ctem_signals_flaw_hold``: the code findings held on a closed case before that. Every hold of
#: one written since names the rule, so the index only empties.
FLAW_HOLD_WHERE = (
    "(state = 'watchlist' AND subject_kind = 'code' AND (decision ->> 'reason_code')"
    " IN ('settled_not_relevant', 'not_relevant_same_devices', 'decided_no_new_fact')"
    f" AND (decision ->> '{HOLD_RULE_KEY}') IS DISTINCT FROM '{FLAW_HOLD_RULE}')"
)

#: #6744: the rows of ``ix_ctem_signals_accepted_hold``: the signals an accepted risk holds.
ACCEPTED_HOLD_WHERE = (
    "(state = 'watchlist' AND (decision ->> 'reason_code')"
    " IN ('accepted_risk', 'accepted_same_devices', 'accepted_no_new_fact'))"
)

#: #7355: the rows of ``ix_ctem_signals_held_assets``: the signals held for their scope, by the assets they name.
HELD_SCOPE_WHERE = (
    "(state = 'watchlist'"
    " AND reason_code IN ('primary_asset_below_policy', 'criticality_unknown', 'below_scope_threshold'))"
)
#: #7355: the names of the assets the gate matched the signal to, as the index holds them.
MATCHED_ASSETS = "((decision -> 'reconcile' -> 'assets')::jsonb)"


class CtemSignal(Base):
    __tablename__ = "ctem_signals"
    __table_args__ = (
        UniqueConstraint("organization_id", "recorded_by", "dedupe_key", name="uq_ctem_signals_org_recorder_dedupe"),
        CheckConstraint(_in("trigger_path", TRIGGER_PATHS), name="ck_ctem_signals_path_valid"),
        CheckConstraint(_in("lens", LENSES), name="ck_ctem_signals_lens_valid"),
        CheckConstraint(_in("state", SIGNAL_STATES), name="ck_ctem_signals_state_valid"),
        CheckConstraint("state <> 'case_opened' OR case_id IS NOT NULL", name="ck_ctem_signals_case_opened_has_case"),
        Index("ix_ctem_signals_org_state", "organization_id", "state"),
        Index("ix_ctem_signals_org_path", "organization_id", "trigger_path"),
        # #3158: the list order (newest sighting first, read backward), the first-seen sort, and the
        # source and case filters of the Signals page (migration u3158sigidx1).
        Index("ix_ctem_signals_org_last_seen", "organization_id", "last_seen_at", "id"),
        Index("ix_ctem_signals_org_first_seen", "organization_id", "first_seen_at", "id"),
        Index("ix_ctem_signals_org_source", "organization_id", "source_provider"),
        Index("ix_ctem_signals_org_case", "organization_id", "case_id"),
        # #4524 slice 5: the related signals of a subject, read once per decided row (migration u4524sigsubj1).
        # #6359: ``id`` last, so the batch's read of a subject (``ORDER BY id LIMIT``) stops at its limit instead of
        # sorting every signal of the subject (migration f6359relidx01, which replaced ix_ctem_signals_org_subject).
        Index("ix_ctem_signals_org_subject_id", "organization_id", "subject_kind", text("lower(subject_ref)"), "id"),
        # #6010 reopen: the lookup retry's selection (``to_validate`` rows, oldest ``updated_at`` first, a LIMIT)
        # walks this index instead of sorting every to_validate row's decision (migration s6010retryidx1).
        Index("ix_ctem_signals_state_updated", "state", "updated_at"),
        # #6320: the score recheck's selection, oldest first, without reading the decision of every other watchlist
        # row (129,500 of 189,000 on ctem.one are ``score_below_policy``, never moved by it). #6539: on the recheck
        # clock, which a re-sighting never moves, and with the rows marked due (migration s6539scorei1, which
        # replaced ix_ctem_signals_score_missing).
        Index(
            "ix_ctem_signals_score_recheck",
            text("coalesce(gate_attempted_at, updated_at)"),
            postgresql_where=text(SCORE_RECHECK_WHERE),
        ),
        # #6628: the parked recheck's selection, oldest attempt first, and its count: the proof is a key of the index,
        # so neither a settled row nor an owed one has its decision read (migration p6628parked1).
        Index(
            "ix_ctem_signals_parked",
            "organization_id",
            text("coalesce(gate_attempted_at, updated_at)"),
            text(PARKED_PROOF),
            postgresql_where=text(PARKED_WHERE),
        ),
        # #6685: the settled holds read again once, without reading the decision of every watchlist row
        # (migration a6703casehold1).
        Index(
            "ix_ctem_signals_case_hold",
            text("coalesce(gate_attempted_at, updated_at)"),
            postgresql_where=text(CASE_HOLD_WHERE),
        ),
        # #7583: the code findings held before their advisory was compared, read again once (migration f7583flawhold1).
        Index(
            "ix_ctem_signals_flaw_hold",
            text("coalesce(gate_attempted_at, updated_at)"),
            postgresql_where=text(FLAW_HOLD_WHERE),
        ),
        # #6744: what the accepted risks hold: read again when one ends, and counted on its page.
        Index(
            "ix_ctem_signals_accepted_hold",
            "organization_id",
            text("coalesce(gate_attempted_at, updated_at)"),
            postgresql_where=text(ACCEPTED_HOLD_WHERE),
        ),
        # #7355: what is held on one asset, without reading the decision of every held signal (168,666 on one
        # platform): counted when a person changes its level, then decided again (migration h7355heldlvl1).
        Index(
            "ix_ctem_signals_held_assets",
            text(MATCHED_ASSETS),
            postgresql_using="gin",
            postgresql_where=text(HELD_SCOPE_WHERE),
        ),
        # #7344: the cases of a page of findings, matched on the source's own id (migration s7344caseext1).
        Index(
            "ix_ctem_signals_case_external",
            "organization_id",
            "source_external_id",
            postgresql_where=text("case_id IS NOT NULL"),
        ),
        # #6880: the reason code and CVE filters, and the rows whose keys are not filled yet (migration r6880sigkeys1).
        Index("ix_ctem_signals_org_reason", "organization_id", "reason_code"),
        Index("ix_ctem_signals_named_cves", "named_cves", postgresql_using="gin"),
        Index("ix_ctem_signals_keys_unfilled", "id", postgresql_where=text("named_cves IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    trigger_path: Mapped[str] = mapped_column(String(30), nullable=False)
    lens: Mapped[str] = mapped_column(String(10), nullable=False)
    #: The product or integration that saw it (``opencti``, ``openaev``, ``aikido``, ``manual``...).
    source_provider: Mapped[str] = mapped_column(String(40), nullable=False)
    #: The object's id in that product, when it has one.
    source_external_id: Mapped[str | None] = mapped_column(String(300), nullable=True)
    subject_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: A stable reference: hostname, IP, URL, CPE, CVE id, account, organization name...
    subject_ref: Mapped[str] = mapped_column(String(300), nullable=False)
    subject_label: Mapped[str | None] = mapped_column(String(300), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    seen_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    #: What was seen, with a ``link`` to it in its product when there is one.
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="new")
    #: The reconcile and scope gate decision: its inputs, outcome and reason.
    decision: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    #: #6880: the decision's reason code and every CVE id the subject, the label or the evidence names, for the SQL
    #: filters. A trigger derives both (``services/ctem/signals/signal_filter_keys``): never set them, and read them in SQL,
    #: since a flushed object does not see the values. ``named_cves`` NULL: a row written before the trigger.
    reason_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    named_cves: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    #: #6303: the sources that saw the signal, derived by the same trigger under the same rules, for the activity per
    #: source. NULL: a row written before the trigger derived it.
    source_keys: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    case_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ctem_cases.id", ondelete="SET NULL"), nullable=True
    )
    #: ``api``, ``tool`` or ``listener``.
    recorded_via: Mapped[str] = mapped_column(String(10), nullable=False)
    #: The user the signal was recorded for, or ``system`` for a listener.
    recorded_by: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The agent and the run that recorded it through a tool (#2971); null for a listener or an API call.
    recorded_by_agent_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recorded_by_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    #: #4972: the clock of the ``new`` recheck: set at the first sighting and moved only by a gate decision
    #: attempt (a decision, a deferred row rotated, a row that failed), never by a re-sighting, which moves
    #: ``updated_at``. Null on a row an older build wrote: the recheck then reads ``updated_at``. #6539: the clock
    #: of the score recheck too; a sighting that makes the scores of a kept verdict due sets it back.
    gate_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=_now)
