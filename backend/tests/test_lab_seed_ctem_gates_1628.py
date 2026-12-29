"""The gate decision records ``[service.lab-ctem-screens]`` seeds on its first case (#1628).

``seed_ctem_gates.py`` is loaded by path and its plan checked against the case page's record statuses
(``ctem_case_gate_records``); ``lab.py`` is read from its syntax tree. dev-docs/reference/agentic-labs.md,
"The xtm-one lab".
"""

from __future__ import annotations

import ast
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LAB_DIR = ROOT / ".xtm-one" / "lab"
LAB = LAB_DIR / "lab.py"
SEED = LAB_DIR / "seed_ctem_gates.py"
DOCS = ROOT / "dev-docs" / "reference" / "agentic-labs.md"

pytestmark = pytest.mark.skipif(not LAB.is_file() or not SEED.is_file(), reason="no .xtm-one next to the backend")


def _seed():
    spec = importlib.util.spec_from_file_location("lab_seed_ctem_gates_under_test", SEED)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_seed_covers_every_record_status_on_known_gate_keys():
    from app.agents.builtin_fleet_docs import CTEM_GATE_KEYS
    from app.services.ctem.cases import gate_keys
    from app.services.ctem.decisions import case_gate_records as records

    module = _seed()
    statuses = {status for _, _, status in module.GATES} | {"passed_automatically"}
    assert statuses == set(records.STATUSES)
    gates = [gate for gate, _, _ in module.GATES] + [module.POLICY_GATE[0]]
    assert len(set(gates)) == len(gates) and set(gates) <= set(CTEM_GATE_KEYS)
    for gate, prefix, _ in module.GATES:
        # The case page finds the item by the same key the personas file it under.
        assert gate_keys.item_keys("c")[prefix + "c"] == gate
    reason = records.reason_kind(module.POLICY_GATE[1], "passed_automatically")
    assert reason and reason["kind"] == "runbook"


def test_the_plan_resolves_to_the_records_the_cards_draw():
    from app.services.ctem.decisions import case_gate_records as records

    module = _seed()
    now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    rows = module.plan("case-1", now)
    history = []
    decisions = []
    for row in rows:
        for outcome, at, by, option in row["events"]:
            history.append(
                {
                    "kind": "gate",
                    "from": row["gate"],
                    "to": outcome,
                    "at": at.isoformat(),
                    "reason": by.replace("{admin}", "admin"),
                    "evidence": option,
                }
            )
        status = {"waiting": "open"}.get(row["record"], row["record"])
        decision = {
            "status": status,
            "created_at": row["asked_at"],
            "deadline": row["deadline"],
            "ask": module.ask(row["gate"], row["deadline"]),
        }
        if row["record"] == "answered":
            decision.update(answer={"option": "A"}, answered_by="admin", answered_at=row["answered_at"])
        decisions.append({"gate": row["gate"], "work_item_id": row["key"], "decision": decision})
    history.append(
        {
            "kind": "gate",
            "from": module.POLICY_GATE[0],
            "to": "passed_automatically",
            "at": now.isoformat(),
            "reason": module.POLICY_GATE[1],
        }
    )
    resolved = {r["key"]: r for r in records.resolve(history, decisions, now=now)}
    assert {k: r["status"] for k, r in resolved.items()} == {
        "ctem.analyst_review": "answered",
        "ctem.validation.non_readonly": "waiting",
        "ctem.remediation.decision": "expired",
        "ctem.mobilize": "cancelled",
        "ctem.accept_risk": "passed_automatically",
    }
    answered = resolved["ctem.analyst_review"]
    assert answered["option"] == {"key": "A", "label": module.OPTIONS[0]["label"]}
    assert answered["wait_seconds"] == 42 * 60
    assert resolved["ctem.validation.non_readonly"]["deadline"]


def test_the_second_case_reads_remediation_options_waiting_and_a_free_text_answer():
    """#4133: every gate state a decision card draws has a case page, free text and remediation options included."""
    from app.services.ctem.decisions import case_gate_records as records

    module = _seed()
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    rows = module.plan("case-2", now, module.SECOND_GATES)
    history, decisions = [], []
    for row in rows:
        for outcome, at, by, option in row["events"]:
            history.append(
                {
                    "kind": "gate",
                    "from": row["gate"],
                    "to": outcome,
                    "at": at.isoformat(),
                    "reason": by.replace("{admin}", "admin"),
                    "evidence": option,
                }
            )
        decision = {
            "status": {"waiting": "open"}.get(row["record"], row["record"]),
            "created_at": row["asked_at"],
            "deadline": row["deadline"],
            "ask": module.ask(row["gate"], row["deadline"]),
        }
        if row["free_text"]:
            decision.update(answer={"text": module.FREE_TEXT}, answered_by="admin", answered_at=row["answered_at"])
        decisions.append({"gate": row["gate"], "work_item_id": row["key"], "decision": decision})
    resolved = {r["key"]: r for r in records.resolve(history, decisions, now=now)}
    remediation, review = resolved["ctem.remediation.decision"], resolved["ctem.analyst_review"]
    assert remediation["status"] == "waiting" and remediation["deadline"]
    assert review["status"] == "answered" and review["option"] is None and review["comment"] == module.FREE_TEXT
    # The remediation options carry every head of ctem_remediation_decision._effect_line.
    effects = "; ".join(o["effect"] for o in module.ask("ctem.remediation.decision", None)["options"])
    for head in (
        "not priced: ",
        "residual risk: ",
        "time to apply ",
        "pre-approved runbook ",
        "applies beyond this case",
        "not undone by reopening the case",
        "before applying: ",
    ):
        assert head in effects, head
    assert module.ask("ctem.analyst_review", None)["options"] == module.OPTIONS


def test_the_case_seed_never_waits_on_the_fleet_optin_and_the_ready_line_names_the_gaps():
    """#4133: the cases and gates seed apart from the opt-in plan; ``lab up`` names what was not seeded."""
    tree = ast.parse(LAB.read_text(encoding="utf-8"))
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    for name in ("seed_ctem_screens", "seed_ctem_gates", "seed_ctem_screens_scope"):
        if name in functions:
            assert "ctem_fleet_optin" not in ast.unparse(functions[name]), name
    gates = ast.unparse(functions["seed_ctem_gates"])
    assert "cases[1]['id']" in gates and "CTEM case review answered in free text" in gates
    summary = ast.unparse(functions["not_seeded_summary"])
    assert "seeded.json" in summary and "not seeded (" in summary
    assert "not_seeded_summary()" in ast.unparse(functions["main"])


def test_the_seeded_threat_package_reads_drafted_after_the_review_answer():
    """Gap lab-ctem-screens-no-threat-package: the package card renders without a fetch override."""
    from types import SimpleNamespace

    from app.services.ctem.cases import threat_package
    from app.services.ctem.reporting import cases_view as view

    module = _seed()
    assert threat_package._GROUPING_ID.match(module.PACKAGE["grouping_id"])
    assert threat_package.DRAFT_URL.match(module.PACKAGE["url"])
    now = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
    events = []
    for row in module.plan("case-1", now):
        for outcome, at, by, option in row["events"]:
            events.append(
                SimpleNamespace(
                    kind="gate", from_value=row["gate"], to_value=outcome, at=at, reason=by, evidence=option
                )
            )
    events.append(
        SimpleNamespace(
            kind="threat_package",
            from_value=module.PACKAGE["coverage_id"],
            to_value=module.PACKAGE["grouping_id"],
            at=now - timedelta(minutes=20),
            reason=module.PACKAGE["name"],
            evidence=module.PACKAGE["url"],
        )
    )
    package = view.threat_package_for(events, SimpleNamespace(opencti=True), now=now)
    assert package["state"] == "drafted" and package["coverage_drafted"] is True
    assert package["restricted"] is False and package["grouping_id"] == module.PACKAGE["grouping_id"]
    source = SEED.read_text(encoding="utf-8")
    assert "record_threat_package(db, case, dict(PACKAGE)" in source
    helper = ast.unparse(ast.parse(LAB.read_text(encoding="utf-8")))
    assert "CTEM case threat package drafted" in helper


def test_lab_runs_it_after_the_cases_and_skips_on_failure():
    source = LAB.read_text(encoding="utf-8")
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    helper = ast.unparse(functions["seed_ctem_gates"])
    assert "seed_ctem_gates.py" in helper and "seed_script_env()" in helper and "/ctem-cases/" in helper
    assert source.index("seed_ctem_screens(token, base))") < source.index("seed_ctem_gates(token, base))")
    assert "skipped['CTEM case gates']" in ast.unparse(tree) or 'skipped["CTEM case gates"]' in source
    docs = DOCS.read_text(encoding="utf-8")
    assert "seed_ctem_gates" in docs and "seeded CTEM case gates" in docs
