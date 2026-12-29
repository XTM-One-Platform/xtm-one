"""CTEM ticket bodies, slice 2 (#5688): escaped link text, the cut sentence as its own paragraph,
asset page links, and the one-time rewrite of the open tickets the loop created.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.integrations.providers.github import ticketing as gh_tk
from app.integrations.providers.jira import ticketing as jira_tk
from app.integrations.providers.jira._common import markdown_to_adf
from app.integrations.providers.servicenow import ticketing as sn_tk
from app.models.ctem_case import CtemCase
from app.services.ctem.cases import remediation_preconditions
from app.services.ctem.ticketing import links
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticket_ownership as ownership
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing import ticketing_targets as tt
from app.services.organization.profile import TicketingSync

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=UTC)
BASE = "https://ctem.example"
BRACKETED = "[CVE-2026-1234] Patch OpenSSL on web-1"


def _case(**kw: Any) -> CtemCase:
    base: dict[str, Any] = dict(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title=BRACKETED,
        remediation_kind="patch",
        keys=["patch:asset/web-1"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        trigger_path="new_exposure",
        risk_scenario_ids=[],
        severity="P2",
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


def _link_texts(doc: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    def walk(node: dict[str, Any]) -> None:
        for mark in node.get("marks") or []:
            if mark.get("type") == "link":
                out.append((node["text"], mark["attrs"]["href"]))
        for child in node.get("content") or []:
            walk(child)

    walk(doc)
    return out


# --- Link text with brackets ---------------------------------------------------------


def test_md_link_escapes_brackets_and_keeps_a_bare_name_without_url() -> None:
    assert links.md_link("[a] b", "https://x.example/1") == "[\\[a\\] b](https://x.example/1)"
    assert links.md_link("[a] b", "") == "[a] b"


def test_a_bracketed_case_title_keeps_its_link_on_every_tracker() -> None:
    case = _case()
    url = f"{BASE}/ctem/cases/{case.id}"
    text = tk.reopen_comment(case, base_url=BASE)
    # GitHub: the escaped brackets render as text, the link stays one link.
    assert f"[\\[CVE-2026-1234\\] Patch OpenSSL on web-1]({url})" in text
    # Jira: one link mark whose text is the title as written.
    assert (BRACKETED, url) in _link_texts(markdown_to_adf(text))
    # ServiceNow: the title then the URL, no escape left.
    plain = contract.markdown_to_plain(text)
    assert f"{BRACKETED}: {url}" in plain and "\\[" not in plain


def _paragraph_text(doc: dict[str, Any]) -> str:
    return "".join(node.get("text", "") for node in doc["content"][0]["content"])


def test_the_text_around_and_between_links_survives_in_adf() -> None:
    line = (
        "the CTEM case [\\[a\\] b](https://x.example/1) was reopened, "
        "see [web-1](https://x.example/2), [web-2](https://x.example/3)."
    )
    doc = markdown_to_adf(line)
    assert _paragraph_text(doc) == "the CTEM case [a] b was reopened, see web-1, web-2."
    assert _link_texts(doc) == [
        ("[a] b", "https://x.example/1"),
        ("web-1", "https://x.example/2"),
        ("web-2", "https://x.example/3"),
    ]


# --- The cut sentence ------------------------------------------------------------------


def test_the_cut_sentence_is_its_own_paragraph(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract.ticketing_provider("jira"), "description_limit", 1500)
    case = _case()
    draft = tk.draft_of(
        case,
        TicketingSync(),
        provider="jira",
        base_url=BASE,
        now=NOW,
        steps=[f"step {n} " + "x" * 400 for n in range(10)],
    )
    assert len(draft.description) <= 1500
    lines = draft.description.split("\n")
    at = lines.index(tk.STEPS_CUT_LINE)
    assert lines[at - 1] == ""
    doc = markdown_to_adf(draft.description)
    paragraphs = [n for n in doc["content"] if n["type"] == "paragraph"]
    assert any([c.get("text") for c in p["content"]] == [tk.STEPS_CUT_LINE] for p in paragraphs)


# --- Asset page links ------------------------------------------------------------------


def test_assets_link_their_inventory_page_when_known() -> None:
    lines, _csv = tt.assets_block(
        [tt.AssetFacts("web-1", owner_label="Ops", asset_id="a1"), tt.AssetFacts("[lab] box")], base_url=BASE
    )
    assert "- **No owner** (1): [lab] box" in lines
    assert f"- **Ops** (1): [web-1]({BASE}/ctem/inventory/assets/a1)" in lines
    without, _ = tt.assets_block([tt.AssetFacts("web-1", owner_label="Ops", asset_id="a1")])
    assert "- **Ops** (1): web-1" in without


def test_asset_url_takes_the_base_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "base_path", "/xtm-one")
    assert links.asset_url(BASE, "a1") == f"{BASE}/xtm-one/ctem/inventory/assets/a1"
    monkeypatch.setattr(settings, "base_path", "")
    assert links.asset_url(BASE, "a1") == f"{BASE}/ctem/inventory/assets/a1"
    assert links.asset_url("", "a1") == "" and links.asset_url(BASE, "") == ""


# --- One-time rewrite of the open tickets ----------------------------------------------


def _ticket(**sync: Any) -> dict[str, Any]:
    return {
        "integration": "jira",
        "key": "ITS-582",
        "url": "https://x.atlassian.net/browse/ITS-582",
        "status": "open",
        "sync": {"state": "in_sync", "provider": "jira", "correlation": "xtm-ctem-abc", **sync},
    }


@pytest.mark.parametrize(
    ("ticket", "due"),
    [
        (_ticket(), True),
        (_ticket(body_format=tk.BODY_FORMAT), False),
        (_ticket(adopted=True), False),
        (_ticket(adopted_from="ITS-1"), False),
        ({**_ticket(), "status": "done"}, False),
        ({"integration": "jira", "key": "ITS-9", "status": "open"}, False),
    ],
)
def test_body_rewrite_is_due_once_on_open_loop_tickets(ticket: dict[str, Any], due: bool) -> None:
    assert tk.body_rewrite_due(ticket) is due


class _Adapter:
    provider = "jira"

    def __init__(self, fail: bool = False) -> None:
        self.written: list[tuple[str, tk.TicketDraft]] = []
        self.fail = fail
        self.body = (
            "Why:\nCTEM case: " + BRACKETED + "\nCorrelation: xtm-ctem-abc (keep it: XTM One finds this ticket by it)"
        )

    async def rewrite_body(self, key: str, draft: tk.TicketDraft) -> None:
        if self.fail:
            raise tk.TicketingError("Jira refused")
        self.written.append((key, draft))
        self.body = draft.description

    async def read_body(self, key: str) -> ownership.RemoteBody:
        return ownership.RemoteBody(self.body, stamped=True)


@pytest.fixture
def _no_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.ctem.assets import case_versions as ctem_case_versions

    async def _scope(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"names": ["web-1"], "more": 0}

    async def _empty(*_a: Any, **_k: Any) -> list[str]:
        return []

    async def _steps(*_a: Any, **_k: Any) -> list[str]:
        return ["Patch OpenSSL"]

    monkeypatch.setattr(ctem_case_versions, "ticket_scope", _scope)
    monkeypatch.setattr(remediation_preconditions, "remediation_preconditions", _empty)
    monkeypatch.setattr(tk, "approved_steps", _steps)
    monkeypatch.setattr(tk, "unapproved_steps", _empty)


class _Db:
    def add(self, _obj: Any) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_reads")
async def test_the_rewrite_writes_once_and_keeps_the_correlation() -> None:
    case = _case(tickets=[_ticket()])
    adapter = _Adapter()
    assert await tk.rewrite_body_once(_Db(), case, adapter, TicketingSync(), base_url=BASE, now=NOW)  # type: ignore[arg-type]
    key, draft = adapter.written[0]
    assert key == "ITS-582" and draft.correlation == "xtm-ctem-abc"
    assert draft.description.endswith(tk.reference_line("xtm-ctem-abc"))
    assert f"{BASE}/ctem/cases/{case.id}" in draft.description and "1. Patch OpenSSL" in draft.description
    assert (case.tickets[0]["sync"] or {})["body_format"] == tk.BODY_FORMAT
    # A second sync writes nothing.
    assert not await tk.rewrite_body_once(_Db(), case, adapter, TicketingSync(), base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert len(adapter.written) == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("_no_reads")
async def test_a_failed_rewrite_is_retried_at_the_next_sync() -> None:
    case = _case(tickets=[_ticket()])
    assert not await tk.rewrite_body_once(_Db(), case, _Adapter(fail=True), TicketingSync(), base_url=BASE, now=NOW)  # type: ignore[arg-type]
    assert "body_format" not in case.tickets[0]["sync"]


@pytest.mark.asyncio
async def test_an_adapter_without_rewrite_is_left_as_it_is() -> None:
    case = _case(tickets=[_ticket()])
    assert not await tk.rewrite_body_once(_Db(), case, object(), TicketingSync(), base_url=BASE, now=NOW)  # type: ignore[arg-type]


def test_every_tracker_adapter_can_rewrite_the_body() -> None:
    assert callable(getattr(jira_tk.JiraAdapter, "rewrite_body", None))
    assert callable(getattr(sn_tk.ServiceNowAdapter, "rewrite_body", None))
    assert callable(getattr(gh_tk.GitHubIssuesAdapter, "rewrite_body", None))
