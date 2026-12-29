"""An archived code repository closes its code_flaw cases and its membership in multi-asset cases (#4330).

Once the stored record of a repository carries the lifecycle tag ``archived`` (#4186):

- a code finding on it (``subject_kind`` ``code``: a Dependabot alert) is retired with it, matched
  on the repository its evidence names, so its case resolves ``not_exposed``;
- an asset it owns (a CI workflow, ``<owner>/<repo>: <workflow>``) is retired with it;
- a multi-asset case (a first-measurement roll-up of control_decay) closes the repository's members
  alone and stays open, its title recounted;
- the daily Dependabot pass closes the members of an archived repository on GitHub's 403
  "not available for archived repositories" instead of counting an error forever.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.integrations.providers.github import dependabot_gone as gone
from app.models.ctem_case import CtemCase, CtemCaseEvent, CtemCaseIssue
from app.models.ctem_signal import CtemSignal
from app.models.organization import Organization
from app.models.organization_asset_record import OrganizationAssetRecord
from app.services.ctem.cases import case_asset_retire as retire
from app.services.ctem.cases import case_publish
from app.services.ctem.risks import close_reasons
from app.services.ctem.scoping import control_signals, pending_events

NOW = datetime(2026, 12, 8, 17, 0, tzinfo=UTC)
REPO = "FiligranHQ/scred-project"
ARCHIVED_403 = {"message": "Dependabot alerts are not available for archived repositories."}


# ── the rule, pure ──────────────────────────────────────────────────────


def test_a_code_finding_is_retired_on_the_repository_its_evidence_names() -> None:
    evidence = {"event": "dependabot_alert.created", "repository": REPO}
    assert retire.signal_key("code", "glob 10.4.5", evidence) == "filigranhq/scred-project"
    assert retire.signal_key("code", "glob", {"repository": ""}) == ""
    assert retire.signal_key("asset", " FiligranHQ/Live ", evidence) == "filigranhq/live"


@pytest.mark.parametrize(
    "key,owner",
    [
        ("filigranhq/scred-project: ci", "filigranhq/scred-project"),
        ("filigranhq/scred-project: ci (ci.yml)", "filigranhq/scred-project"),
        ("group/sub/app: release", "group/sub/app"),
        ("filigranhq/scred-project", ""),
        ("laptop-7", ""),
        ("payments: api", ""),
    ],
)
def test_an_asset_names_the_repository_that_owns_it(key: str, owner: str) -> None:
    assert retire.owning_repository(key) == owner


def test_a_workflow_retires_with_its_archived_repository_and_names_it() -> None:
    owner = retire.Retirement(close_reasons.ARCHIVED, "rec-1", "openaev", "inactive")
    found = retire.owned_retired_of(
        ["filigranhq/scred-project: ci", "acme/live: ci"], {"filigranhq/scred-project": owner}, {}
    )
    assert set(found) == {"filigranhq/scred-project: ci"}
    hit = found["filigranhq/scred-project: ci"]
    assert hit.evidence == close_reasons.ARCHIVED
    assert hit.detail() == "record rec-1, source openaev, status inactive, owned by repository filigranhq/scred-project"


def test_an_asset_of_another_category_named_like_a_repository_keeps_its_lifecycle() -> None:
    owner = retire.Retirement(close_reasons.ARCHIVED, "rec-1", "openaev", "inactive")
    key = "filigranhq/scred-project: ci"
    assert retire.owned_retired_of([key], {"filigranhq/scred-project": owner}, {key: {"host"}}) == {}
    assert set(retire.owned_retired_of([key], {"filigranhq/scred-project": owner}, {key: {"source_code"}})) == {key}


def test_github_403_for_an_archived_repository_is_told_apart() -> None:
    assert gone.archived_refusal(403, ARCHIVED_403) is True
    assert gone.archived_refusal(403, {"message": "Resource not accessible by integration"}) is False
    assert gone.archived_refusal(403, None) is False
    assert gone.archived_refusal(404, ARCHIVED_403) is False


def _member(number: str) -> gone.Member:
    return gone.Member(external_id=f"123:{number}", repository=REPO, number=number, ghsa_id="GHSA-x", package="glob")


def test_an_archived_listing_closes_every_member_when_the_inventory_says_archived() -> None:
    listing = gone.Listing(ok=False, archived=True)
    members = [_member("4"), _member("9")]
    closes, errors = gone.decide(members, listing, {}, "asset archived: FiligranHQ/scred-project (record r)")
    assert errors == 0
    assert [(c.external_id, c.evidence) for c in closes] == [("123:4", "asset archived"), ("123:9", "asset archived")]
    assert closes[0].reason == "asset archived: FiligranHQ/scred-project (record r), alert 4"


def test_an_archived_listing_without_the_inventory_tag_closes_nothing() -> None:
    closes, errors = gone.decide([_member("4")], gone.Listing(ok=False, archived=True), {}, "")
    assert closes == [] and errors == 1


@pytest.mark.asyncio
async def test_the_read_flags_the_archived_refusal_and_reads_no_member() -> None:
    asked: list[str] = []

    async def get(path: str) -> tuple[int, Any]:
        asked.append(path)
        return 403, ARCHIVED_403

    listing, reads = await gone.read_repository(get, REPO, [_member("4")])
    assert listing.ok is False and listing.archived is True and reads == {}
    assert len(asked) == 1


class _Db:
    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_the_pass_closes_an_archived_repository_and_counts_no_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def members(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {REPO: [_member("4")], "acme/live": [_member("5")]}

    async def publish(_pending: Any) -> None:
        return None

    monkeypatch.setattr(gone, "open_members", members)

    async def no_closed(_db: Any, _org: Any) -> dict[str, list[gone.Member]]:
        return {}

    monkeypatch.setattr(gone, "closed_members", no_closed)
    monkeypatch.setattr(case_publish, "publish_pending", publish)
    closed: list[tuple[str, str]] = []

    async def close(_db: Any, *, organization_id: Any, provider: str, external_id: str, events: Any, note: str) -> int:
        closed.append((external_id, note))
        return 1

    async def archived(repository: str) -> str:
        return f"asset archived: {repository} (record r)" if repository == REPO else ""

    async def get(path: str) -> tuple[int, Any]:
        return 403, ARCHIVED_403

    counts = await gone.run_pass(_Db(), uuid.uuid4(), get, close=close, archived=archived)  # type: ignore[arg-type]
    assert closed == [("123:4", f"asset archived: {REPO} (record r), alert 4")]
    # acme/live is archived at GitHub but not in the inventory: nothing closes, one error.
    assert counts["closed"] == 1 and counts["archived"] == 1 and counts["errors"] == 1


# ── the pass, on PostgreSQL ─────────────────────────────────────────────


@asynccontextmanager
async def _database() -> AsyncIterator[async_sessionmaker]:
    from tests.scratch_database import ALL_TABLES, scratch_database

    async with scratch_database("ctemarchivedrepo", tables=ALL_TABLES, extensions=("vector",)) as db:
        yield db.sessions


async def _org(session: Any) -> uuid.UUID:
    org = Organization(id=uuid.uuid4(), name="Org", role="primary")
    session.add(org)
    await session.flush()
    return org.id


def _record(org: uuid.UUID, name: str, external_id: str, *, archived: bool) -> OrganizationAssetRecord:
    status, tags = ("inactive", ["archived"]) if archived else ("active", [])
    return OrganizationAssetRecord(
        organization_id=org,
        source="openaev",
        external_id=external_id,
        name=name,
        name_key=retire.subject_key(name),
        category="source_code",
        fields={"name": name, "category": "source_code", "status": status, "tags": tags},
    )


async def _case(session: Any, org: uuid.UUID, *, path: str, title: str, kind: str) -> CtemCase:
    case = CtemCase(
        organization_id=org,
        vertical="cyber",
        title=title,
        remediation_kind=kind,
        keys=[f"{kind}:{uuid.uuid4().hex}"],
        pinned_issues=[],
        state="remediating",
        trigger_path=path,
        validations=[],
    )
    session.add(case)
    await session.flush()
    return case


async def _signal(
    session: Any, org: uuid.UUID, case: CtemCase, *, kind: str, ref: str, evidence: dict[str, Any] | None = None
) -> CtemSignal:
    signal = CtemSignal(
        organization_id=org,
        trigger_path=case.trigger_path,
        lens="inside",
        source_provider="github" if kind == "code" else "opencrq",
        subject_kind=kind,
        subject_ref=ref,
        evidence=evidence or {},
        dedupe_key=f"d-{uuid.uuid4().hex}",
        state="case_opened",
        case_id=case.id,
        recorded_via="listener",
        recorded_by="system",
    )
    session.add(signal)
    await session.flush()
    session.add(CtemCaseIssue(case_id=case.id, source="signal", external_id=str(signal.id), open=True))
    return signal


@pytest.mark.integration
async def test_a_code_flaw_case_of_an_archived_repository_resolves_not_exposed() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, REPO, "repo-1", archived=True))
            case = await _case(session, org, path="code_flaw", title="Upgrade glob", kind="upgrade_dependency")
            evidence = {"event": "dependabot_alert.created", "repository": REPO, "ghsa_id": "GHSA-x"}
            await _signal(session, org, case, kind="code", ref="glob", evidence=evidence)
            await session.commit()
            case_id = case.id
        async with sessions() as session:
            assert await retire.close_retired_asset_cases(session, now=NOW) == 1
            await session.commit()
        async with sessions() as session:
            stored = await session.get(CtemCase, case_id)
            assert stored.state == "resolved" and stored.resolution_kind == retire.RESOLUTION
            reasons = (
                (
                    await session.execute(
                        select(CtemCaseEvent.reason).where(
                            CtemCaseEvent.case_id == case_id, CtemCaseEvent.kind == "issue_closed"
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(reasons) == 1 and f"glob in {REPO}" in reasons[0]


@pytest.mark.integration
async def test_a_multi_asset_case_closes_the_archived_repository_and_its_workflow_and_stays_open() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, REPO, "repo-1", archived=True))
            session.add(_record(org, "FiligranHQ/live", "repo-2", archived=False))
            case = await _case(
                session,
                org,
                path="control_decay",
                title=control_signals.first_measurement_title("Source code", 3),
                kind="restore_control",
            )
            await _signal(session, org, case, kind="asset", ref=REPO)
            await _signal(session, org, case, kind="asset", ref=f"{REPO}: CI (ci.yml)")
            live = await _signal(session, org, case, kind="asset", ref="FiligranHQ/live")
            await session.commit()
            ids = (case.id, str(live.id))
        async with sessions() as session:
            events = pending_events.PendingEvents()
            assert await retire.close_retired_asset_cases(session, events=events, now=NOW) == 0
            await session.commit()
            assert events.items == []
        async with sessions() as session:
            stored = await session.get(CtemCase, ids[0])
            assert stored.state == "remediating"
            assert stored.title == control_signals.first_measurement_title("Source code", 1)
            still_open = (
                (
                    await session.execute(
                        select(CtemCaseIssue.external_id).where(
                            CtemCaseIssue.case_id == ids[0], CtemCaseIssue.open.is_(True)
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert still_open == [ids[1]]
            closes = (
                await session.execute(
                    select(CtemCaseEvent.evidence, CtemCaseEvent.reason).where(
                        CtemCaseEvent.case_id == ids[0], CtemCaseEvent.kind == "issue_closed"
                    )
                )
            ).all()
            assert len(closes) == 2 and all(e == close_reasons.ARCHIVED for e, _ in closes)
            assert any("owned by repository filigranhq/scred-project" in r for _, r in closes)
            # A second pass finds nothing left to close.
            assert await retire.close_retired_asset_cases(session, now=NOW) == 0


@pytest.mark.integration
async def test_the_dependabot_pass_reads_the_archived_tag_from_the_inventory() -> None:
    async with _database() as sessions:
        async with sessions() as session:
            org = await _org(session)
            session.add(_record(org, REPO, "repo-1", archived=True))
            session.add(_record(org, "FiligranHQ/live", "repo-2", archived=False))
            await session.commit()
        async with sessions() as session:
            reason = await gone.archived_reason(session, org, REPO, NOW)
            assert reason.startswith(f"asset archived: {REPO} (record ") and "read 2026-12-08T17:00:00Z" in reason
            assert await gone.archived_reason(session, org, "FiligranHQ/live", NOW) == ""
            assert await gone.archived_reason(session, org, "acme/unknown", NOW) == ""
