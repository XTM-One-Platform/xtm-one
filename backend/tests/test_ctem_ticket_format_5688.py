"""CTEM ticket bodies with real links, the right case URL, formatting and no raw IDs (#5688).

- The case link is ``<FRONTEND_URL><BASE_PATH>/ctem/cases/<id>``: no literal ``/xtm-one``, the
  deployment's base path added once when set.
- One Markdown body, rendered per tracker: Markdown on GitHub, ADF (headings, lists, link marks) on
  Jira, plain text on ServiceNow.
- Machine values read in words, the correlation is a footer line, never the "keep it" sentence; the
  comments link the case by its title, no bare case UUID.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.core.base_path import public_url
from app.integrations.providers.jira._common import markdown_to_adf
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
BASE = "https://ctem.example"


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Restore the Defender for Endpoint sensor on PC-1",
        remediation_kind="restore_control",
        keys=["restore_control:asset/PC-1"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="control_decay",
        risk_scenario_ids=[],
        severity="P3",
        sla_due_at=NOW + timedelta(days=7),
        sla_breached_at=None,
        tickets=[],
        validations=[],
        validation_plan=True,
        resolution_kind=None,
        fixed_version=None,
    )
    base.update(kw)
    return CtemCase(**base)


def _draft(case: CtemCase, provider: str = "jira", **kw: Any) -> tk.TicketDraft:
    return tk.draft_of(case, TicketingSync(), provider=provider, base_url=BASE, now=NOW, **kw)


# --- The case URL ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("origin", "base_path", "expected"),
    [
        ("https://ctem.example", "", "https://ctem.example/ctem/cases/X"),
        ("https://ctem.example/", "", "https://ctem.example/ctem/cases/X"),
        ("https://intra.example", "/xtm-one", "https://intra.example/xtm-one/ctem/cases/X"),
        ("https://intra.example/xtm-one", "/xtm-one", "https://intra.example/xtm-one/ctem/cases/X"),
        ("https://intra.example/xtm-one/", "/xtm-one", "https://intra.example/xtm-one/ctem/cases/X"),
        ("", "/xtm-one", ""),
    ],
)
def test_public_url_adds_the_base_path_once(origin: str, base_path: str, expected: str) -> None:
    assert public_url(origin, "/ctem/cases/X", base_path) == expected


def test_case_url_has_no_literal_xtm_one_without_a_base_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    case_id = uuid.uuid4()
    monkeypatch.setattr(settings, "base_path", "")
    assert tk.case_url(BASE, case_id) == f"{BASE}/ctem/cases/{case_id}"
    monkeypatch.setattr(settings, "base_path", "/xtm-one")
    assert tk.case_url(BASE, case_id) == f"{BASE}/xtm-one/ctem/cases/{case_id}"
    assert tk.case_url("", case_id) == ""


# --- The body ----------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["jira", "servicenow", "github"])
def test_the_body_has_words_not_codes_and_a_linked_case(provider: str) -> None:
    case = _case()
    body = _draft(case, provider, assets=(["PC-1", "PC-2"], 3), steps=["Reinstall the sensor"]).description
    for raw in ("restore_control", "control_decay", "keep it", "Correlation:"):
        assert raw not in body
    lines = body.split("\n")
    assert lines[0].startswith("**Severity:** P3") and "**Trigger:** Control decay" in lines[0]
    # #6608: the approved steps are the only instruction, the trigger's fix is not repeated above them.
    assert "1. Reinstall the sensor" in lines and "Fix:" not in body
    assert "**Fix:** Restore the control" in _draft(case, provider).description.split("\n")
    start = lines.index(tk.ASSETS_SECTION_HEADING) + 2
    assert lines[start : start + 3] == ["- PC-1", "- PC-2", "- and 3 more (listed on the case)"]
    assert f"- [{tk.CASE_LINK_TEXT}]({BASE}/ctem/cases/{case.id})" in lines
    assert lines[-2:] == ["---", f"XTM One reference: `{tk.correlation_of(case)}`"]
    # The case UUID appears only inside the link's URL, never as text.
    assert body.count(str(case.id)) == 1


def test_steps_are_cut_and_the_case_link_kept_within_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract.ticketing_provider("servicenow"), "description_limit", 1500)
    case = _case()
    draft = _draft(case, "servicenow", steps=[f"step {n} " + "x" * 400 for n in range(10)])
    assert len(draft.description) <= 1500
    assert tk.STEPS_CUT_LINE in draft.description and tk.CASE_LINK_TEXT in draft.description
    assert len(contract.markdown_to_plain(draft.description)) <= len(draft.description)


# --- Rendered per tracker ------------------------------------------------------------


def _nodes(doc: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        if node.get("type") == kind:
            found.append(node)
        for child in node.get("content") or []:
            walk(child)

    walk(doc)
    return found


def test_jira_gets_headings_lists_and_link_marks() -> None:
    case = _case()
    draft = _draft(case, assets=(["PC-1", "PC-2"], 0), steps=["Reinstall the sensor", "Reboot"])
    doc = markdown_to_adf(draft.description)
    headings = [h["content"][0]["text"] for h in _nodes(doc, "heading")]
    assert headings[:3] == ["Why", "Steps", "Remediation steps (approved at Mobilize)"]
    assert "Links" in headings
    ordered = _nodes(doc, "orderedList")
    assert len(ordered) == 1 and len(ordered[0]["content"]) == 2
    assert len(_nodes(doc, "bulletList")) == 2  # the assets, the links
    links = [
        mark["attrs"]["href"]
        for text in _nodes(doc, "text")
        for mark in text.get("marks", [])
        if mark["type"] == "link"
    ]
    assert links == [f"{BASE}/ctem/cases/{case.id}"]
    assert _nodes(doc, "rule")
    code = [t["text"] for t in _nodes(doc, "text") if {"type": "code"} in t.get("marks", [])]
    assert code == [tk.correlation_of(case)]
    strong = [t["text"] for t in _nodes(doc, "text") if {"type": "strong"} in t.get("marks", [])]
    assert strong == ["Severity:", "Trigger:"]


def test_markdown_to_adf_keeps_mentions_bare_urls_and_code_blocks() -> None:
    doc = markdown_to_adf("Hi [~accountid:abc], see https://x.example/a.\n\n```csv\na,b\n```")
    assert _nodes(doc, "mention")[0]["attrs"]["id"] == "abc"
    link = next(t for t in _nodes(doc, "text") if t.get("marks"))
    assert link["text"] == "https://x.example/a" and link["marks"][0]["attrs"]["href"] == "https://x.example/a"
    block = _nodes(doc, "codeBlock")[0]
    assert block["attrs"] == {"language": "csv"} and block["content"][0]["text"] == "a,b"
    assert markdown_to_adf("") == {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": []}]}


def test_servicenow_gets_clean_plain_text() -> None:
    case = _case()
    plain = contract.markdown_to_plain(_draft(case, "servicenow", steps=["Reinstall the sensor"]).description)
    assert "WHY" in plain.split("\n") and "STEPS" in plain.split("\n")
    assert f"{tk.CASE_LINK_TEXT}: {BASE}/ctem/cases/{case.id}" in plain
    assert "**" not in plain and "`" not in plain and "](" not in plain and "##" not in plain
    assert "1. Reinstall the sensor" in plain


def test_servicenow_adapter_sends_the_plain_body() -> None:
    adapter = sn_tk.ServiceNowAdapter.__new__(sn_tk.ServiceNowAdapter)
    adapter.table = "incident"
    adapter.group = ""
    case = _case()
    body = adapter._body(_draft(case, "servicenow"))
    assert "**" not in body["description"] and f"{BASE}/ctem/cases/{case.id}" in body["description"]


def test_github_gets_the_markdown_body_and_routed_assets_section() -> None:
    case = _case()
    lines, _csv = tt.assets_block([tt.AssetFacts("PC-1", owner_label="Ops")])
    draft = tk.targeted_draft(case, _draft(case, "github"), target="infra", asset_lines=lines)
    assert "## Affected assets, by owner\n\n- **Ops** (1): PC-1\n" in draft.description
    assert draft.description.endswith(tk.reference_line(draft.correlation))


# --- Comments ----------------------------------------------------------------------


def test_comments_link_the_case_by_its_title_never_a_bare_uuid() -> None:
    case = _case(state="remediating")
    text = tk.reopen_comment(case, base_url=BASE)
    assert f"[{case.title}]({BASE}/ctem/cases/{case.id})" in text
    assert text.count(str(case.id)) == 1 and "/xtm-one/" not in text
    assert str(case.id) not in tk.reopen_comment(case)
