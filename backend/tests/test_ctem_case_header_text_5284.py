# SPDX-License-Identifier: Apache-2.0
"""The case header never serves an id or an internal loop step, and the orchestrator can rewrite it (#5284)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_header_rewrite as header
from app.services.ctem.cases.case_facts import threat_package_of
from app.services.ctem.core.case_header_text import (
    clean_header_text,
    header_text,
    needs_rewrite,
    rewrite_refusal,
)
from app.services.ctem.reporting.cases_view import case_position, open_detection_gap_count

AT = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
UUID = "d5180942-4edf-4ae6-b992-552c967342e8"


def _event(kind: str, at: datetime, **kw: Any) -> SimpleNamespace:
    base = {
        "kind": kind,
        "at": at,
        "from_value": None,
        "to_value": None,
        "reason": None,
        "evidence": None,
        "actor": "a",
    }
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        (f"CTEM threat package - APT28 against Filigran (case {UUID})", "APT28 against Filigran"),
        (
            "CTEM e68b82dc: CVE-2026-124194 classic Outlook NTLM hash leak",
            "CVE-2026-124194 classic Outlook NTLM hash leak",
        ),
        (f"({UUID})", ""),
        ("nginx 1.25.3 on 4f3a9b21c0", "nginx 1.25.3 on"),
    ],
)
def test_clean_header_text_drops_ids_and_internal_leads(raw: str, clean: str) -> None:
    assert clean_header_text(raw) == clean


def test_open_detection_gap_count_counts_unanswered_gaps_only() -> None:
    """Scope addition 4: the why-now reason 'N techniques ran undetected' counts the gaps with no answer."""
    gaps = [{"key": "T1486"}, {"key": "T1070.004"}, {"key": "T1133", "answer": {"outcome": "fixed"}}]
    assert open_detection_gap_count(gaps) == 2
    assert open_detection_gap_count([]) == 0


def test_an_internal_step_is_no_header_text() -> None:
    assert header_text("collect the task result and record it") is None
    assert header_text("call get_ctem_case then rescore") is None
    assert (
        header_text("Re-read the Office build in Microsoft Defender XDR")
        == "Re-read the Office build in Microsoft Defender XDR"
    )


def test_a_long_next_check_is_cleaned_before_the_cap() -> None:
    """A step longer than the cap with an id at its end: the id never survives as a cut fragment (UX r2 self-check)."""
    from app.services.ctem.cases import case_stall as stall

    hosts = ", ".join(f"fs-paris-{i:02d}" for i in range(1, 12))
    action = f"Re-read the SMB build of {hosts} in Microsoft Defender XDR, read-only (case {uuid.uuid4()})"
    assert len(action) > stall.NEXT_CHECK_ACTION_MAX
    check = stall.next_check_of(datetime.now(UTC), {"action": action}, None, header_text)
    assert check is not None
    text = check["action"]
    assert len(text) <= stall.NEXT_CHECK_ACTION_MAX
    assert "(case" not in text
    assert re.search(r"[0-9a-f]{4}-[0-9a-f]{4}", text) is None
    assert stall.reminder_action({"action": "collect the task result"}, header_text) is None


def test_needs_rewrite_and_refusal() -> None:
    assert needs_rewrite(f"APT28 (case {UUID})")
    assert not needs_rewrite("APT28 against Filigran")
    assert not needs_rewrite(None)
    assert rewrite_refusal("product_label", "Outlook NTLM hash leak") is None
    assert "no id" in (rewrite_refusal("product_label", "CTEM e68b82dc: leak") or "")
    assert "at most" in (rewrite_refusal("product_label", "x" * 201) or "")
    assert "empty" in (rewrite_refusal("product_label", "  ") or "")


def test_the_threat_package_name_is_served_clean() -> None:
    events = [
        _event(
            "threat_package", AT, to_value=UUID, reason=f"CTEM threat package - APT28 against Filigran (case {UUID})"
        )
    ]
    package = threat_package_of(events)  # type: ignore[arg-type]
    assert package is not None
    assert package["name"] == "APT28 against Filigran"


def test_the_agent_read_is_served_clean_and_an_internal_step_is_none() -> None:
    events = [
        _event(
            "evidence_request",
            AT,
            to_value="open",
            from_value="agent|Threat Relevance Analyst|",
            reason="collect the task result",
        )
    ]
    position = case_position(events, SimpleNamespace(), state="analyzing")  # type: ignore[arg-type]
    assert position["evidence_read"]["what"] is None
    assert position["evidence_read"]["agent"] == "Threat Relevance Analyst"


def test_header_texts_flags_the_fields_to_rewrite() -> None:
    case = SimpleNamespace(product_label="CTEM e68b82dc: Outlook NTLM hash leak")
    events = [
        _event("threat_package", AT, to_value=UUID, reason="APT28 against Filigran"),
        _event("evidence_request", AT, to_value="open", from_value="agent|Analyst|", reason=f"Confirm {UUID} runs"),
    ]
    out = header.header_texts(case, events, {"action": "collect the task result and record it"})  # type: ignore[arg-type]
    assert out["texts"]["threat_package_name"] == "APT28 against Filigran"
    assert out["needs_rewrite"] == ["product_label", "evidence_read", "next_check_action"]


def test_refusals() -> None:
    assert header.refusals({})
    assert header.refusals({"title": "x"})
    assert header.refusals({"product_label": f"x {UUID}"})
    assert header.refusals({"product_label": "Outlook NTLM hash leak"}) == []


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


@pytest.mark.asyncio
async def test_rewrite_writes_each_field_with_its_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    timer = SimpleNamespace(payload={"action": "collect the task result and record it"})

    async def _armed(_db: Any, _cid: Any) -> Any:
        return timer

    monkeypatch.setattr(header, "armed_reminder", _armed)
    case = SimpleNamespace(id=uuid.uuid4(), product_label="CTEM e68b82dc: Outlook leak")
    events = [
        _event(
            "threat_package", AT, to_value=UUID, from_value="cov", evidence="https://x/g", reason=f"P (case {UUID})"
        ),
        _event(
            "evidence_request",
            AT,
            to_value="open",
            from_value="agent|Analyst|",
            reason="read 4f3a9b21c0",
            evidence="h1",
        ),
    ]
    db = _Db()
    out = await header.rewrite(
        db,  # type: ignore[arg-type]
        case,  # type: ignore[arg-type]
        events,
        {
            "product_label": "Classic Outlook NTLM hash leak",
            "threat_package_name": "APT28 against Filigran",
            "evidence_read": "Confirm no PlugX-linked product runs on servers",
            "next_check_action": "Re-read the Office build of 4 laptops in Defender",
        },
        actor="agent-1",
        now=AT + timedelta(minutes=1),
    )
    assert out["changed"] == ["product_label", "threat_package_name", "evidence_read", "next_check_action"]
    assert case.product_label == "Classic Outlook NTLM hash leak"
    # #6700: the person's sentence is written, the step the agent carries out stays.
    assert timer.payload["waiting_for"] == "Re-read the Office build of 4 laptops in Defender"
    assert timer.payload["action"] == "collect the task result and record it"
    notes = [r for r in db.added if r.kind == "note"]
    assert len(notes) == 4 and all(n.reason.startswith(header.REWRITE_NOTE) for n in notes)
    package = [r for r in db.added if r.kind == "threat_package"]
    assert package[0].reason == "APT28 against Filigran" and package[0].to_value == UUID
    reads = [r for r in db.added if r.kind == "evidence_request"]
    assert [r.to_value for r in reads] == ["answered", "open"]
    assert reads[1].from_value == "agent|Analyst|" and reads[1].at > reads[0].at


@pytest.mark.asyncio
async def test_rewrite_skips_what_the_case_does_not_carry(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(_db: Any, _cid: Any) -> Any:
        return None

    monkeypatch.setattr(header, "armed_reminder", _none)
    case = SimpleNamespace(id=uuid.uuid4(), product_label="Same")
    out = await header.rewrite(
        _Db(),  # type: ignore[arg-type]
        case,  # type: ignore[arg-type]
        [],
        {"product_label": "Same", "threat_package_name": "A", "evidence_read": "B", "next_check_action": "C"},
        actor="a",
    )
    assert out["changed"] == []
    assert out["unchanged"] == ["product_label"]
    assert set(out["skipped"]) == {"threat_package_name", "evidence_read", "next_check_action"}
