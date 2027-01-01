# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: open exposures grouped by the one remediation that closes them (#11545).

A case is one fix (upgrade a product to a fixed version, apply a course of
action) and the open issues it closes, read from OpenCTI (vulnerabilities on
the organization's software) and OpenAEV (CVE findings on its assets). The
grouping and the state rules live in ``services/ctem/cases/cases.py``; the design is
``dev-docs/ctem-cases.md``.

- ``ctem_cases``: the case, its fix (kind, title, product, fixed version),
  its status (new, analyzing, waiting for decision, remediating, validating,
  mitigated watching, resolved, accepted risk; #1503), owner,
  due date, the accepted-risk reason and expiry. Shared by the organization.
- ``ctem_case_issues``: one row per member issue, its source id and whether it
  is still open; ``open`` false once a source read confirmed it closed.
- ``ctem_case_events``: the workflow history; an event about one issue names
  its member id only.

No source content is stored (#11613): the name, CVE, scores, KEV, assets,
primary assets, priority and counts of a case are read at display time from the
viewer's own source read (``services/ctem/reporting/cases_view.py``), so each viewer
sees exactly what the source products show them, and an issue they cannot see
is a "Restricted" row.

One exception, bounded (#936): ``exploitation`` keeps the OpenCRQ reading the
triage step wrote (techniques, exposure class, reading, and the OpenCRQ asset
name and scenario id). The view serves the asset name and scenario id only to
a viewer who reads OpenCRQ; anyone else gets the techniques and a
"Restricted" asset. ``attack_path`` (#1289) is bounded the same way: the
attack-path reach of the affected asset, its asset names shown only to a
viewer who reads OpenCRQ.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSON, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: The statuses of a case, in lifecycle (board) order (#1503). The loop moves a case through
#: them itself (``services/ctem/cases/case_status.py``): ``new`` (opened, triage not started),
#: ``analyzing`` (agents scope, enrich, prioritize), ``waiting_decision`` (a gate waits on a
#: person), ``remediating`` (fix decided, ticket or change in flight), ``validating`` (re-test
#: pending). ``mitigated_watching``: the exposure is mitigated and proven so, the permanent fix
#: is not in yet; the re-test stays on (#857).
CASE_STATES: tuple[str, ...] = (
    "new",
    "analyzing",
    "waiting_decision",
    "remediating",
    "validating",
    "mitigated_watching",
    "resolved",
    "accepted_risk",
)
#: The statuses a case is still worked in (an SLA runs, a new signal joins it).
OPEN_STATES: tuple[str, ...] = ("new", "analyzing", "waiting_decision", "remediating", "validating")
#: The statuses a case is closed in (a re-test or a source read may reopen it).
CLOSED_STATES: tuple[str, ...] = ("mitigated_watching", "resolved", "accepted_risk")
#: What the fix is. ``close_exposure`` to ``restore_coverage`` are the fixes of the paths that carry no CVE (#857);
#: ``migrate_cryptography`` moves an asset off quantum-vulnerable cryptography, closed on a retest (#3824).
REMEDIATION_KINDS: tuple[str, ...] = (
    "upgrade",
    "patch",
    "config",
    "course_of_action",
    "manual",
    "close_exposure",
    "decommission",
    "rotate_credential",
    "restore_control",
    "supplier_action",
    "restore_coverage",
    "migrate_cryptography",
)
CASE_PRIORITIES: tuple[str, ...] = ("critical", "high", "medium", "low")
#: How a resolved case was closed. ``dismissed``: a person answered a gate "reject and close" (#2252).
#: ``not_relevant``: an agent closed it as out of scope (#2675). ``closed_by_decision``: resolved with
#: no kind given and no passing validation, the default (#2675): a resolved case never has none.
#: ``closed_at_source``: the source recompute closed it, every member closed at source (#3979).
#: ``retired``: every member was retired by a source re-key, nothing left to act on (#3979).
RESOLUTION_KINDS: tuple[str, ...] = (
    "not_exposed",
    "mitigated",
    "fixed",
    "accepted_risk",
    "dismissed",
    "not_relevant",
    "closed_by_decision",
    "closed_at_source",
    "retired",
)
#: The kind of a case resolved with none given and no passing validation reference (#2675).
DEFAULT_RESOLUTION_KIND = "closed_by_decision"
#: Severity from the scope gate (P1 most urgent).
CASE_SEVERITIES: tuple[str, ...] = ("P1", "P2", "P3")
#: What a validation reference says.
VALIDATION_RESULTS: tuple[str, ...] = ("passed", "not_exposed", "failed", "pending")
#: The stored result of a pass that proves nothing (``conclusive`` false, #1458): never shown or counted as passed.
INCONCLUSIVE_RESULT = "inconclusive"


def _now() -> datetime:
    return datetime.now(UTC)


#: #6728: the rows of ``ix_ctem_case_events_covered_waiting``: the records of a closed case one of whose signals names
#: devices not compared yet. The settled recheck selects with this very text. Each is read once, so the index empties.
COVERED_WAITING_WHERE = "ctem_case_events.kind = 'covered_devices' AND ctem_case_events.to_value IS NULL"


class CtemCase(Base):
    __tablename__ = "ctem_cases"
    __table_args__ = (
        CheckConstraint(
            "state IN ('new', 'analyzing', 'waiting_decision', 'remediating', 'validating',"
            " 'mitigated_watching', 'resolved', 'accepted_risk')",
            name="ck_ctem_cases_state_valid",
        ),
        CheckConstraint(
            "state <> 'accepted_risk' OR ((owner_user_id IS NOT NULL OR owner_group_id IS NOT NULL)"
            " AND accepted_reason IS NOT NULL)",
            name="ck_ctem_cases_accepted_risk_complete",
        ),
        # One owner (#5271): a team or a person, never both.
        CheckConstraint("owner_user_id IS NULL OR owner_group_id IS NULL", name="ck_ctem_cases_one_owner"),
        Index("ix_ctem_cases_org_vertical_state", "organization_id", "vertical", "state"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    vertical: Mapped[str] = mapped_column(String(20), nullable=False, default="cyber")
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    remediation_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    product_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: ``None`` when the data names the product but no fixed version.
    fixed_version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    #: ``{platform: version}`` when the remediation names the fix of each platform (#1572), else ``{}``:
    #: each asset is then compared with the fix of its own platform (``ctem_case_versions``). A CVE case
    #: holds ``{product: version}`` (#2883), or ``{product: [version, ...]}`` for a product fixed on
    #: several release lines (#3954); a value stored as a string stays readable as is.
    fixed_versions: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: Every remediation key mapped to this case (several after a manual merge).
    keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: ``source:external_id`` of the issues a manual split or a manual case owns.
    pinned_issues: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="new")
    state_since: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: The platform group owning the case as a team (#2577); ``owner_user_id`` is then ``None`` (#5271,
    #: ``ck_ctem_cases_one_owner``). ``None`` when a person owns it.
    owner_group_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("groups.id", ondelete="SET NULL"), nullable=True
    )
    #: What the owner routing last saw (``case_owner.routed_mark``): the routing version, and for a case
    #: routed to a fallback the fingerprint of its organization's owner texts. The sweep routes the case again
    #: only when the mark no longer matches; ``None`` before the first routing.
    owner_routed: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: The SLA until a person or an agent chooses another date (#6869); read it with ``case_due.due_of``.
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Who chose ``due_at`` (the actor of the ``due`` event); ``None`` while it follows the SLA.
    due_set_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    accepted_reason: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    accepted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # -- The loop (#857): where the case came from, how urgent, how it is proven.
    #: The trigger path of the signal that opened it (``new_vulnerability`` for a reader case).
    trigger_path: Mapped[str] = mapped_column(String(30), nullable=False, default="new_vulnerability")
    #: OpenCRQ risk scenario ids the scope gate found holding the subject.
    risk_scenario_ids: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    #: The expected loss OpenCRQ returned once the owner confirmed the data context (#3879),
    #: in ``risk_currency``; orders the post-quantum cases. NULL: not priced.
    risk_expected_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    risk_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    severity: Mapped[str | None] = mapped_column(String(2), nullable=True)
    sla_due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Set once per SLA, when it was first found breached; cleared when the SLA moves (``ctem_case_due``).
    sla_breached_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: The SLA is indicative only (#4312): the newest scoping verdict of the case is ``unproven``, so the
    #: sweep raises no breach and the case shows its due date without a countdown or an escalated mark.
    #: Set and cleared by the scoping verdict note (``cases_store.update_case``).
    sla_provisional: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    #: ``[{integration, key, url, status, at}]``.
    tickets: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    #: ``[{provider, kind, ref, result, at, mitigation_only, note}]``, newest last; one entry per
    #: ``(provider, ref)`` while it is pending or repeats its outcome; ``result`` ``inconclusive``
    #: (with ``reported_result``) for a pass that proves nothing; ``source_mode`` (active | passive),
    #: ``observed_at`` (the source's own observation) and ``not_conclusive_reason`` (#4303); ``control``
    #: ``{target, answered, source}`` of a port check, ``answered`` null while it is pending (#4772).
    validations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    #: True: the case resolves only on a passing validation reference.
    validation_plan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    resolution_kind: Mapped[str | None] = mapped_column(String(20), nullable=True)
    #: How the CVE would be exploited on the scenario's assets (CTEM-24, #936), written by the
    #: triage step from OpenCRQ: ``[{risk_scenario_id, asset, exposure, techniques, reading, at}]``,
    #: one entry per supporting asset, replaced whole by each write.
    exploitation: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    #: What a finding on the affected asset reaches along the OpenAEV attack paths (CTEM-23, #1289),
    #: written by the triage step from OpenCRQ: ``{origin, hops, reached, primary, at}``, replaced
    #: whole by each write; ``{}`` until the first read.
    attack_path: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    #: A demo copy (#3475): made by ``clone_ctem_case`` from another case, admin only. The loop,
    #: its events, tickets, SLA, stall, counts and the default list skip it; a gate answer on it
    #: is recorded and nothing runs; deleting it never sends signals back to the gate.
    demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    #: A demo copy reset to a gate whose card was answered (#3528): from then on its own steps run
    #: as in production (case runs, case events, OpenCTI and OpenAEV objects, validation results),
    #: keyed by the copy alone. The sweeps, counts, signal matching and tickets still skip it.
    demo_live: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class CtemCaseIssue(Base):
    __tablename__ = "ctem_case_issues"
    __table_args__ = (
        UniqueConstraint("case_id", "source", "external_id", name="uq_ctem_case_issues_member"),
        # #6283: the case members of a source (``signal``) by id, without the case: the view build reads
        # the signal members here first, then the signals by primary key.
        Index("ix_ctem_case_issues_source_external", "source", "external_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ctem_cases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: The product the issue was read in (its id), or ``signal``: a CTEM signal attached to the case (``external_id`` is its id).
    source: Mapped[str] = mapped_column(String(10), nullable=False)
    external_id: Mapped[str] = mapped_column(String(200), nullable=False)
    open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class CtemCaseEvent(Base):
    __tablename__ = "ctem_case_events"
    # The merged-away case ids (#2289): a read of a merged id finds the survivor by
    # one probe of the ``merge`` rows, by full id or by an 8+ character prefix.
    __table_args__ = (
        Index(
            "ix_ctem_case_events_merged_from",
            "from_value",
            postgresql_where=text("kind = 'merge'"),
            postgresql_ops={"from_value": "varchar_pattern_ops"},
        ),
        # #6728 (migration a6728waiting1).
        Index("ix_ctem_case_events_covered_waiting", "case_id", postgresql_where=text(COVERED_WAITING_WHERE)),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    case_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ctem_cases.id", ondelete="CASCADE"), nullable=False, index=True
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    #: A user id, an agent id, or ``system``.
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    #: created | state | owner | due | issue_added | issue_closed | issue_reopened | merge | split | note
    #: | retargeted (a folded upgrade target moved, CTEM-11)
    #: | signal (to ``held_closed`` or ``held_accepted`` when the case only held it, #6714, else it joined)
    #: | validation | ticket | sla_breached (#857)
    #: | exploitation (the OpenCRQ reading written by triage, #936)
    #: | attack_path (the OpenCRQ attack-path reach written by triage, #1289)
    #: | gate (a loop gate passed automatically, waited or answered, CTEM-34 #916)
    #: | treatment_plan (the OpenCRQ plan of the decision: to the id, reason the name, evidence the link, #1068)
    #: | versions (the per-device running versions moved: to the summary, reason the lines, evidence the snapshot, #1694)
    #: | stalled (the case waited on nobody past the stall window: to ``nobody``, reason since when, #1736)
    #: | applied_change (a fix applied through an integration under ctem.production_change: from the
    #:   integration, to the kind, reason what was pushed, evidence ``{ids, rollback}`` as JSON, #2061)
    #: | evidence_request (a fact scoping could not read: to ``open`` or ``answered``, reason what to
    #:   confirm, evidence the assets, #2798)
    #: | validation_window (a validation or re-test simulation launched: from the start, to the planned
    #:   end, issue ``openaev:<simulation id>``, evidence the window as JSON, #3620)
    #: | accepted_reason (an accepted case's reason edited in a person's words: reason the new words,
    #:   evidence the previous ones and the agent that relayed them, #6126)
    #: | covered_devices (what a signal of a closed case said at the close, written before a later sighting changes
    #:   the devices it names: evidence the record as JSON, with the names compared since, to ``compared`` when none
    #:   is left to compare, never served, #6703, #6728)
    #: | listed_software (which source listed a product of an accepted case on its devices: evidence the entries as
    #:   JSON, never served, #6862)
    #: | fixed_version (the fix a person recorded: from the one held, to the version, reason where they read it,
    #:   evidence the product, #7345)
    #: | signals_set_aside (the signals of its cause that waited for a case, set aside with the close a person
    #:   decided: from the cause ``provider/state``, to how many, #7548)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The member id (``source:external_id``) an issue event is about, else ``None``.
    issue: Mapped[str | None] = mapped_column(String(220), nullable=True)
    from_value: Mapped[str | None] = mapped_column(String(300), nullable=True)
    to_value: Mapped[str | None] = mapped_column(String(300), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The decision work item a ``gate`` event was waited or answered for (#6055), else ``None``: several
    #: gates of one key on one case (re-tests, a refiled gate) are paired and deduplicated per item.
    #: No foreign key: the history outlives the item. Older events carry none (matched on the key).
    work_item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
