"""The gate decision records of one CTEM case, for ``[service.lab-ctem-screens]`` (#1628).

Started by ``lab.py`` (``seed_ctem_gates``) with the backend's interpreter, from ``backend/``
and with the backend's environment, once ``seed_ctem_screens`` has read the cases back. The case
page's gate cards (``GET /ctem-cases/{id}`` ``gates``, #1518) join each gate's work item, its
``decisions`` row and the case's ``gate`` events; the recompute writes none of them and no API
writes a decision row in a chosen state, so a UX round seeded them by hand through lab-sql. This
writes them through the platform's own models on the first case, one gate per record status:

* ``ctem.analyst_review`` answered from a Teams card (option, comment, the case's next step);
* ``ctem.validation.non_readonly`` waiting for the administrator, with a deadline (the item
  turns ``needs_human`` on, so the platform's own hook opens its decision);
* ``ctem.remediation.decision`` expired at its deadline;
* ``ctem.mobilize`` cancelled;
* ``ctem.accept_risk`` passed automatically by a pre-approved runbook (an event, no decision).

On a second case when ``lab.py`` passes one (#4133), :data:`SECOND_GATES`: the remediation decision
waiting with remediation options (effect lines as ``ctem_remediation_decision.option_effect`` writes
them, :data:`REMEDIATION_OPTIONS`) and the analyst review answered in free text (no option).

Plus one drafted threat package (``threat_package.record_threat_package``, :data:`PACKAGE`), recorded
after the review answer so the package card reads ``drafted`` with its coverage drafted (gap
lab-ctem-screens-no-threat-package: a UX round no longer overrides ``window.fetch`` for it).

The ``gate`` events go through ``threat_package.record_gate``, the loop's own writer. A restart
finds the gate work items by their correlation keys and writes only the rows it has not written. Arguments: the
administrator's id, the case id, the JSON file the answer is written to (gate key -> status) and,
optionally, a second case id (its gates are answered under ``<case id>:<gate key>``).

dev-docs/reference/agentic-labs.md, "The xtm-one lab". Lab-only.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

#: The orchestrator the gate items are asked by (``asked_by_agent`` on the card), when seeded.
ASKED_BY_SLUG = "ctem-vuln-prioritization-orchestrator"
#: (gate key, correlation key prefix, record status) of every gate this seeds with a work item.
GATES: tuple[tuple[str, str, str], ...] = (
    ("ctem.analyst_review", "ctem:review:", "answered"),
    ("ctem.validation.non_readonly", "ctem:validation:", "waiting"),
    ("ctem.remediation.decision", "ctem:remediation:", "expired"),
    ("ctem.mobilize", "ctem:f1:case-mobilize:", "cancelled"),
)
#: The gate passed automatically (no work item, no decision): the policy card.
POLICY_GATE = ("ctem.accept_risk", "pre-approved runbook Accept low residual risk (lab)")
#: The threat package the review step drafted (#1115): an OpenCTI Grouping inside a draft (#1453), its
#: coverage requested in the draft. Lab ids only: the page links to the lab's OpenCTI address.
PACKAGE = {
    "grouping_id": "grouping--5f1c3a2e-8b4d-4c6e-9a7f-2d3b4c5e6f70",
    "name": "Lab sample: FortiOS exposure package",
    "url": "http://localhost:8080/dashboard/data/import/draft/7a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d",
    "coverage_id": "security-coverage--0c9d8e7f-6a5b-4c3d-9e2f-1a0b9c8d7e6f",
}
OPTIONS = [
    {"key": "A", "label": "Confirm the case and continue", "effect": "the loop moves to validation"},
    {"key": "B", "label": "Send it back to triage", "effect": "the case returns to analysis"},
]
#: The remediation options of the waiting remediation decision (#4133): every head the effect line carries.
REMEDIATION_OPTIONS = [
    {
        "key": "A",
        "label": "Patch FortiOS to 7.4.5 on the edge firewalls",
        "effect": "residual risk: low; time to apply 2 days; not priced: no OpenCRQ scenario on this asset; "
        "pre-approved runbook Patch edge firewall (lab)",
    },
    {
        "key": "B",
        "label": "Disable the SSL VPN portal until the patch",
        "effect": "residual risk: medium; time to apply 1 hour; applies beyond this case; "
        "before applying: tell the remote staff; plan a maintenance window",
    },
    {
        "key": "C",
        "label": "Accept the risk until the next maintenance window",
        "effect": "residual risk: high; time to apply immediate; not undone by reopening the case",
    },
    {
        "key": "D",
        "label": "Accept the risk: the firewall is retired",
        "effect": "accepted with no end date; residual risk: high",
        "accepted_until": "none",
    },
]
#: How far ahead the option C of the remediation decision ends (#7270): past the 90 days of the default.
ACCEPT_DAYS = 120


def remediation_options(now: datetime) -> list[dict]:
    """The remediation options, option C with its end date as data and in its effect, as the platform files it."""
    until = (now + timedelta(days=ACCEPT_DAYS)).date().isoformat()
    return [
        {**o, "effect": f"accepted until {until}; {o['effect']}", "accepted_until": until} if o["key"] == "C" else o
        for o in REMEDIATION_OPTIONS
    ]


#: (gate key, correlation key prefix, record status) of the second case (#4133).
SECOND_GATES: tuple[tuple[str, str, str], ...] = (
    ("ctem.remediation.decision", "ctem:remediation:", "waiting"),
    ("ctem.analyst_review", "ctem:review:", "answered_free_text"),
)
#: The free-text answer of the second case's analyst review (no option chosen).
FREE_TEXT = "Keep it open: the edge firewalls are behind the new WAF since Friday, check them first."


def ask(gate: str, deadline: datetime | None) -> dict:
    """The structured ask of the gate's work item (``work_item.ask``)."""
    remediation = gate == "ctem.remediation.decision"
    body = {
        "question": f"Lab sample: decide gate {gate} for this case?",
        "context": "Seeded by the lab so the case page renders every gate record state.",
        "options": remediation_options(datetime.now(UTC)) if remediation else OPTIONS,
        "recommendation": "A",
    }
    if deadline is not None:
        body["deadline"] = deadline.isoformat()
    return body


def plan(case_id: str, now: datetime, gates: tuple[tuple[str, str, str], ...] = GATES) -> list[dict]:
    """One row per gate work item: correlation key, status, times, decision state, events to write.

    ``answered_free_text`` is a record ``answered`` whose answer carries text and no option.
    """
    rows = []
    for index, (gate, prefix, kind) in enumerate(gates):
        free_text = kind == "answered_free_text"
        status = "answered" if free_text else kind
        asked = now - timedelta(hours=6 - index)
        row = {
            "gate": gate, "key": prefix + case_id, "record": status, "asked_at": asked,
            "deadline": None, "events": [("waited", asked, "a person", "")], "free_text": free_text,
        }
        if status == "answered":
            answered = asked + timedelta(minutes=42)
            row["answered_at"] = answered
            row["events"].append(("answered", answered, "{admin}", "" if free_text else "A"))
        elif status == "waiting":
            row["deadline"] = now + timedelta(days=1)
        elif status == "expired":
            row["deadline"] = asked + timedelta(hours=1)
        rows.append(row)
    return rows


async def seed(admin_id: str, case_id: str, second_case_id: str | None = None) -> dict[str, str]:
    """Write the gate items, decisions and events; answer gate key -> record status (empty on a restart)."""
    from sqlalchemy import select

    import app.models  # noqa: F401 - every table, so the rows' foreign keys resolve
    from app.core.database import async_session, engine
    from app.models.agent import Agent
    from app.models.ctem_case import CtemCase
    from app.models.decision import Decision, DecisionEvent
    from app.models.work_item import WorkItem
    from app.services.ctem.cases.threat_package import record_gate
    from app.services.ctem.cases.threat_package import record_threat_package

    admin = uuid.UUID(admin_id)
    now = datetime.now(UTC)
    rows = [(case_id, "", row) for row in plan(case_id, now)]
    if second_case_id:
        rows += [(second_case_id, f"{second_case_id}:", row) for row in plan(second_case_id, now, SECOND_GATES)]
    async with async_session() as db:
        keys = [row["key"] for _, _, row in rows]
        found = set((await db.execute(select(WorkItem.correlation_key).where(WorkItem.correlation_key.in_(keys)))).scalars())
        # A restart writes only the rows it has not written (a lab seeded before the second case gets it, #4133).
        first_new = not any(row["key"] in found for c, _, row in rows if c == case_id)
        rows = [r for r in rows if r[2]["key"] not in found]
        if not rows:
            await engine.dispose()
            return {}
        cases = {}
        for wanted in dict.fromkeys(c for c, _, _ in rows):
            cases[wanted] = await db.get(CtemCase, uuid.UUID(wanted))
            if cases[wanted] is None:
                raise SystemExit(f"case {wanted} not found")
        case = cases.get(case_id)
        agent = (await db.execute(select(Agent.id).where(Agent.slug == ASKED_BY_SLUG))).scalar()
        written: dict[str, str] = {}
        for row_case, label, row in rows:
            status = row["record"]
            waiting = status == "waiting"
            item = WorkItem(
                id=uuid.uuid4(), user_id=admin, owner_agent_id=agent, created_by_agent_id=agent,
                title=f"Lab sample gate {row['gate']}", correlation_key=row["key"], priority="high",
                status={"answered": "done", "waiting": "blocked", "expired": "cancelled"}.get(status, "cancelled"),
                needs_human=waiting, waits_for_user_id=admin if waiting else None,
                blocked_reason="Waits for the administrator's decision" if waiting else None,
                ask=ask(row["gate"], row["deadline"]), payload={"seeded_by": "lab"},
                created_at=row["asked_at"], last_activity_at=row["asked_at"],
            )
            db.add(item)
            if not waiting:
                # A waiting item opens its decision through the platform's hook; the others are past states.
                decision = Decision(
                    id=uuid.uuid4(), source_type="work_item", source_id=item.id, kind="work_item",
                    ask=item.ask, recipient=f"user:{admin}", status=status, deadline=row["deadline"],
                    created_at=row["asked_at"], updated_at=row.get("answered_at") or row["asked_at"],
                )
                if status == "answered" and row["free_text"]:
                    decision.answer = {"text": FREE_TEXT}
                    decision.answered_by = admin
                    decision.answered_at = row["answered_at"]
                    decision.surface = "web"
                elif status == "answered":
                    decision.answer = {"option": "A", "label": OPTIONS[0]["label"],
                                       "text": "Confirmed: the exposed assets match the scope."}
                    decision.answered_by = admin
                    decision.answered_at = row["answered_at"]
                    decision.surface = "teams_card"
                db.add(decision)
                db.add(DecisionEvent(decision_id=decision.id, event="asked", detail={"kind": "work_item"},
                                     created_at=row["asked_at"]))
                db.add(DecisionEvent(
                    decision_id=decision.id, event=status, actor_id=admin if status == "answered" else None,
                    surface=decision.surface, detail=decision.answer,
                    created_at=row.get("answered_at") or row["deadline"] or row["asked_at"],
                ))
            for outcome, at, by, option in row["events"]:
                record_gate(db, cases[row_case], key=row["gate"], outcome=outcome,
                            by=by.replace("{admin}", admin_id), option=option, now=at)
            written[label + row["gate"]] = "answered_free_text" if row["free_text"] else status
        if first_new:
            record_gate(db, case, key=POLICY_GATE[0], outcome="passed_automatically", by=POLICY_GATE[1],
                        now=now - timedelta(minutes=30))
            written[POLICY_GATE[0]] = "passed_automatically"
            # After the review answer, so the review stops nothing and the card reads the package drafted (#1677).
            record_threat_package(db, case, dict(PACKAGE), now=now - timedelta(minutes=20))
            written["threat_package"] = "drafted"
        await db.commit()
    await engine.dispose()
    return written


def main() -> None:
    admin_id, case_id, out = sys.argv[1:4]
    second = sys.argv[4] if len(sys.argv) > 4 else None
    Path(out).write_text(json.dumps(asyncio.run(seed(admin_id, case_id, second))))


if __name__ == "__main__":
    main()
