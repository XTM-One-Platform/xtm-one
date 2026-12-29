"""Post-quantum readiness: the migrate cryptography remediation and the CTEM playbook (#3824).

A signal whose evidence flags quantum-vulnerable cryptography opens one
``migrate_cryptography`` case per subject, with a validation plan so it closes
only on a passing retest; any other signal keeps its trigger path's own fix. The
playbook skill is seeded for XTM One and bound to the CTEM Assistant.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.agents.builtin_agents import BUILTIN_SKILLS
from app.agents.seed import seed_matches_platform
from app.models.ctem_case import REMEDIATION_KINDS
from app.services.ctem.cases import case_open
from app.services.ctem.cases import cases as rules
from app.services.ctem.scoping import finding_families, fix_resolution
from tests.test_ctem_case_loop import NOW, FakeSession, _signal

_SKILL_DIR = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "skill_content"


def _pqc_signal(**kw: Any) -> Any:
    evidence: dict[str, Any] = {"quantum_vulnerable": True, "algorithm": "ECDSA P-256"}
    evidence.update(kw.pop("evidence", {}))
    return _signal(evidence=evidence, **kw)


def _plain(**kw: Any) -> Any:
    signal: SimpleNamespace = _signal(**kw)
    return signal


def test_migrate_cryptography_is_a_remediation_kind_that_fits_its_column() -> None:
    assert "migrate_cryptography" in REMEDIATION_KINDS
    assert len("migrate_cryptography") <= 20  # ctem_cases.remediation_kind is String(20)


@pytest.mark.parametrize(
    "flag,expected",
    [(True, True), ("true", True), ("Yes", True), (False, False), ("no", False), (None, False), (1, False)],
)
def test_only_an_explicit_flag_reads_as_quantum_vulnerable(flag: object, expected: bool) -> None:
    assert finding_families.quantum_vulnerable({"quantum_vulnerable": flag}) is expected
    assert finding_families.quantum_vulnerable(None) is False


@pytest.mark.parametrize("path", ["new_exposure", "proven_exploitable", "third_party_event", "blind_spot"])
def test_a_quantum_vulnerable_signal_asks_for_a_migration_whatever_its_path(path: str) -> None:
    fix = fix_resolution.fix_of(_pqc_signal(trigger_path=path))
    assert fix.kind == "migrate_cryptography"
    assert fix.key == "migrate_cryptography:asset/admin.example.com"
    assert fix.title == "Migrate the cryptography of admin.example.com"


def test_the_certificate_and_the_tls_test_of_one_host_meet_on_one_key() -> None:
    from_cti = fix_resolution.fix_of(_pqc_signal(trigger_path="new_exposure"))
    from_aev = fix_resolution.fix_of(_pqc_signal(trigger_path="proven_exploitable", evidence={"group": "X25519"}))
    assert from_cti.key == from_aev.key


def test_a_signal_without_the_flag_keeps_its_own_fix() -> None:
    assert fix_resolution.fix_of(_plain(evidence={"quantum_vulnerable": False})).kind == "close_exposure"
    assert fix_resolution.fix_of(_plain(trigger_path="blind_spot")).kind == "restore_coverage"


def test_a_source_named_fix_wins_over_the_flag() -> None:
    evidence = {
        "quantum_vulnerable": True,
        "case_fix": {"key": "upgrade:-/openssl@3.5.0", "kind": "upgrade", "title": "Upgrade openssl to 3.5.0"},
    }
    assert fix_resolution.fix_of(_plain(evidence=evidence)).kind == "upgrade"


@pytest.mark.asyncio
async def test_a_migration_case_opens_with_a_validation_plan() -> None:
    case = await case_open.open_from_signal(cast(Any, FakeSession()), _pqc_signal(), now=NOW)
    assert case is not None
    assert case.remediation_kind == "migrate_cryptography"
    assert case.validation_plan is True
    assert case.title == "Migrate the cryptography of admin.example.com"


def test_an_agent_cannot_resolve_a_migration_case_without_a_passing_retest() -> None:
    with pytest.raises(rules.CaseRuleError, match="validation plan"):
        rules.check_transition(
            current="remediating",
            target="resolved",
            actor_kind="agent",
            owner_user_id=None,
            evidence="certificate reissued (ticket CHG-1)",
            now=NOW,
            validation_plan=True,
            validations=[],
        )


def _skill() -> dict[str, Any]:
    return next(s for s in BUILTIN_SKILLS if s["slug"] == "post-quantum-readiness")


def test_the_playbook_is_seeded_for_xtm_one_and_bound_to_the_ctem_assistant() -> None:
    skill = _skill()
    assert seed_matches_platform(skill, "xtm_one") and not seed_matches_platform(skill, "copilot")
    assert skill["bind_to_agent_slugs"] == ["ctem-assistant"]
    assert (_SKILL_DIR / f"{skill['content']}.md").is_file()


def test_the_playbook_runs_the_six_steps_and_treats_an_absent_module_as_a_blind_spot() -> None:
    text = (_SKILL_DIR / "post-quantum-readiness.md").read_text(encoding="utf-8")
    for step in (
        "1. **Inventory",
        "2. **TLS upgrades",
        "3. **Trust modernization",
        "4. **Certificates and signing",
        "5. **Software and firmware",
        "6. **Contain and monitor",
    ):
        assert step in text
    for fact in ("blind_spot", "quantum_vulnerable: true", "migrate_cryptography", "record_ctem_case_validation"):
        assert fact in text
    assert "never an error" in text


def test_the_inventory_is_owned_endpoints_and_opencti_is_context() -> None:
    text = (_SKILL_DIR / "post-quantum-readiness.md").read_text(encoding="utf-8")
    assert "1. **Inventory (OpenAEV and the outside lens)" in text
    assert "Inventory (OpenCTI)" not in text
    assert "context, not the inventory" in text


def test_the_intelligence_requirement_keeps_own_exposure_first_and_reads_pirs_from_opencti() -> None:
    text = (_SKILL_DIR / "post-quantum-readiness.md").read_text(encoding="utf-8")
    section = text.split("## Intelligence requirement: quantum-vulnerable certificates", 1)[1].split("\n## ", 1)[0]
    assert "not a PIR of its own" in section
    assert section.index("own exposure (the inventory)") < section.index(
        "hunting and third parties (context from OpenCTI)"
    )
    assert "`quantum-vulnerable`" in section
    assert "x509-quantum-readiness" in section
    assert "ecdsa-p256-ca" not in text
    assert "blind spot" in section
