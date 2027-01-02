"""A PIR desk card sent to a group is read from OpenCTI as a member of it, and a refused read is tried again (#7581).

The fold read a card's entity as the person it waits for only. A card addressed to a group had none, so the one
account left was the owner of the company OpenCTI, the seed account, which has no OpenCTI user: the card was marked
as having no case for good.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

import app.models  # noqa: F401 - registers every mapper on Base.metadata
from app.core.config import settings
from app.integrations.providers.opencti import _common
from app.models import decision_hooks
from app.models.ctem_case import CtemCase
from app.models.ctem_signal import CtemSignal
from app.models.group import Group, GroupMember
from app.models.integration import Integration
from app.models.organization import Organization
from app.models.user import User
from app.models.work_item import WorkItem
from app.services import pir_desk_case_fold as pir
from app.services.ctem.core import product_credentials
from tests.scratch_database import ALL_TABLES, scratch_database
from tests.work_item_owner import add_owner

NOW = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
THREAT = "a1b2c3d4-e5f6-4071-8a9b-0c1d2e3f4a5b"
INCIDENT = "c3d4e5f6-a7b8-4293-8cad-2e3f4a5b6c7d"
VULNERABILITY = "d4e5f6a7-b8c9-43a4-8dbe-3f4a5b6c7d8e"
RULE = "e5f6a7b8-c9d0-44b5-8ecf-4a5b6c7d8e9f"
ENTITIES = {
    THREAT: pir.Entity(oid=THREAT, entity_type="intrusion-set", name="APT-Y"),
    INCIDENT: pir.Entity(oid=INCIDENT, entity_type="incident", name="An incident"),
    VULNERABILITY: pir.Entity(oid=VULNERABILITY, entity_type="vulnerability", name="A vulnerability"),
}
AUTH_401 = (
    "entity x unread: GraphQL error in 'PirDeskFoldEntity': You must be logged in to do this. [AUTH_REQUIRED] "
    '{"http_status": 401}: the OpenCTI API token was rejected'
)
OLD_STAMP = f"no reader OpenCTI accepts: OpenCTI refused every reader tried: {AUTH_401}"[:300]


class _World:
    def __init__(self, sessions: Any) -> None:
        self.sessions = sessions
        self.emails: dict[uuid.UUID, str] = {}
        #: The accounts OpenCTI has a user for, and who was asked, in order.
        self.known: set[uuid.UUID] = set()
        self.asked: list[str] = []
        self.created = 0

    async def add(self, *rows: Any) -> None:
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def user(self, name: str, *, role: str = "user", active: bool = True, known: bool = False) -> uuid.UUID:
        uid = uuid.uuid4()
        self.created += 1
        self.emails[uid] = f"{name}@example.com"
        await self.add(
            User(
                id=uid,
                email=self.emails[uid],
                full_name=name,
                hashed_password="x",
                role=role,
                is_active=active,
                created_at=NOW + timedelta(minutes=self.created),
            )
        )
        if known:
            self.known.add(uid)
        return uid

    async def group(self, *members: uuid.UUID) -> str:
        group = Group(id=uuid.uuid4(), name=f"g-{uuid.uuid4().hex[:6]}")
        await self.add(group)
        await self.add(*(GroupMember(group_id=group.id, user_id=uid) for uid in members))
        return str(group.id)

    async def connect(self, owner: uuid.UUID, auth_type: str = "platform_managed") -> None:
        await self.add(
            Integration(
                id=uuid.uuid4(),
                provider="opencti",
                name="OpenCTI",
                auth_type=auth_type,
                status="connected",
                is_company_managed=True,
                user_id=owner,
            )
        )

    async def card(
        self,
        oid: str = THREAT,
        *,
        kind: str = "followup",
        groups: list[str] | None = None,
        person: uuid.UUID | None = None,
        user: uuid.UUID | None = None,
        title: str = "PIR desk card",
        stamp: str = "",
    ) -> uuid.UUID:
        card = WorkItem(
            id=uuid.uuid4(),
            user_id=user,
            title=title,
            description="Follow up.",
            payload={pir.UNRESOLVABLE_KEY: {"version": pir.UPGRADE_REPAIR_VERSION, "reason": stamp}} if stamp else {},
            status="blocked",
            priority="high",
            correlation_key=f"opencti:pir-desk:followup:{'hits:' if kind == 'hits' else ''}{oid}",
            needs_human=True,
            waits_for_user_id=person,
            waits_for_group_ids=groups,
            ask={"question": "Decide?", "options": [{"key": "A", "label": "Yes"}, {"key": "B", "label": "No"}]},
            source="agent",
            last_activity_at=NOW,
        )
        await self.add(card)
        return card.id

    async def _lookup(self, _db: Any, reader: uuid.UUID, oid: str) -> pir.Entity:
        self.asked.append(self.emails[reader].split("@")[0])
        return ENTITIES[oid] if reader in self.known else pir.Entity(oid=oid, error=AUTH_401)

    async def fold(self) -> dict[str, Any]:
        async def read(db: Any, item: Any, card: pir.Card) -> pir.EntityRead:
            return await pir.read_card_entities(db, item, card, lookup=self._lookup)

        self.asked.clear()
        async with self.sessions() as session:
            counts = await pir.fold_pir_desk_cards(session, now=NOW, read=read)
            await session.commit()
            return counts

    async def item(self, card: uuid.UUID) -> WorkItem:
        async with self.sessions() as session:
            found: WorkItem | None = await session.get(WorkItem, card)
            assert found is not None
            return found

    async def payload(self, card: uuid.UUID) -> dict[str, Any]:
        return dict((await self.item(card)).payload or {})

    async def rows(self, model: Any) -> list[Any]:
        async with self.sessions() as session:
            return list((await session.execute(select(model))).scalars())


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    decision_hooks._HAS_TABLE.clear()
    async with scratch_database("pirfold7581", tables=ALL_TABLES, extensions=("vector",)) as db:
        built = _World(db.sessions)
        await built.add(Organization(id=uuid.uuid4(), name="Org", role="primary"))
        seed = await built.user("seed", role="admin")
        monkeypatch.setattr(settings, "admin_email", built.emails[seed])
        await add_owner(db.sessions, seed)
        await built.connect(seed)
        yield built


@pytest.mark.integration
async def test_a_group_card_is_read_as_a_member_and_never_as_the_seed_account(world: _World) -> None:
    gone = await world.user("gone", active=False, known=True)
    member = await world.user("member", known=True)
    card = await world.card(groups=[await world.group(gone, member)])
    counts = await world.fold()
    assert counts["opened"] == 1 and counts["unresolvable"] == 0, counts
    assert world.asked == ["member"]
    (case,) = await world.rows(CtemCase)
    assert case.title == "Respond to APT-Y"
    assert (await world.payload(card)) == {"ctem_case_id": str(case.id)}


@pytest.mark.integration
async def test_a_refused_member_gives_way_to_the_next_one_and_is_asked_once_a_pass(world: _World) -> None:
    first, second = await world.user("first"), await world.user("second", known=True)
    group = await world.group(first, second)
    await world.card(groups=[group])
    await world.card(INCIDENT, groups=[group])
    counts = await world.fold()
    assert counts["opened"] == 1 and counts["unresolvable"] == 1, counts
    assert world.asked == ["first", "second", "second"]


@pytest.mark.integration
async def test_every_account_refused_leaves_the_card_for_the_next_pass(world: _World) -> None:
    member, admin = await world.user("member"), await world.user("admin", role="admin")
    card = await world.card(groups=[await world.group(member)])
    other = await world.card(INCIDENT, groups=[await world.group(member)])
    for _ in range(2):
        counts = await world.fold()
        assert counts["unresolved"] == 2 and counts["unresolvable"] == 0, counts
        assert world.asked == ["member", "admin"]
        # Both cards say who was tried, the second one with no new read; no token is blamed.
        (reason,) = counts["unresolved_reasons"]
        assert "no OpenCTI user" in reason and "token" not in reason
        assert "member@example.com, admin@example.com" in reason
        for left in (card, other):
            item = await world.item(left)
            assert item.payload == {} and item.description == "Follow up."
    world.known.add(member)
    counts = await world.fold()
    assert counts["opened"] == 1 and counts["unresolved"] == 0 and admin not in world.known, counts
    assert (await world.payload(card))["ctem_case_id"]


@pytest.mark.integration
async def test_a_card_stamped_on_a_refused_read_is_tried_again(world: _World) -> None:
    member = await world.user("member")
    card = await world.card(groups=[await world.group(member)], stamp=OLD_STAMP)
    # Still refused: the stamp goes, and one note, never one an hour, says the old one no longer holds.
    for _ in range(2):
        assert (await world.fold())["unresolved"] == 1
    item = await world.item(card)
    assert pir.UNRESOLVABLE_KEY not in (item.payload or {})
    assert (item.description or "").count("#7581") == 1
    world.known.add(member)
    assert (await world.fold())["opened"] == 1
    assert (await world.payload(card)).keys() == {"ctem_case_id"}


@pytest.mark.integration
async def test_a_card_stamped_for_another_reason_stays_as_it_is(world: _World) -> None:
    member = await world.user("member", known=True)
    reason = f"entity {THREAT} is gone or not visible to the card's reader"
    card = await world.card(groups=[await world.group(member)], stamp=reason)
    counts = await world.fold()
    assert counts["unresolvable"] == 1 and world.asked == [], counts
    assert (await world.payload(card))[pir.UNRESOLVABLE_KEY]["reason"] == reason


@pytest.mark.integration
@pytest.mark.parametrize(("oid", "kind"), [(INCIDENT, "incident"), (VULNERABILITY, "vulnerability")])
async def test_a_card_on_no_threat_ends_with_its_real_reason(world: _World, oid: str, kind: str) -> None:
    member = await world.user("member", known=True)
    # Stamped on a refused read before, as the cards of the issue were.
    card = await world.card(oid, groups=[await world.group(member)], stamp=OLD_STAMP)
    counts = await world.fold()
    assert counts["unresolvable"] == 1 and await world.rows(CtemCase) == [], counts
    item = await world.item(card)
    assert (item.payload or {})[pir.UNRESOLVABLE_KEY]["reason"] == f"entity {oid} is a {kind}, not a threat"
    assert f"is a {kind}, not a threat" in (item.description or "")


@pytest.mark.integration
async def test_a_card_sent_to_one_person_is_read_as_that_person_first(world: _World) -> None:
    await world.user("admin", role="admin", known=True)
    person = await world.user("person", known=True)
    await world.card(person=person)
    assert (await world.fold())["opened"] == 1
    assert world.asked == ["person"]
    (case,) = await world.rows(CtemCase)
    assert case.title == "Respond to APT-Y"


@pytest.mark.integration
async def test_a_name_only_an_administrator_could_read_never_reaches_the_group(world: _World) -> None:
    member = await world.user("member")
    await world.user("admin", role="admin", known=True)
    card = await world.card(groups=[await world.group(member)])
    assert (await world.fold())["opened"] == 1
    assert world.asked == ["member", "admin"]
    (case,) = await world.rows(CtemCase)
    (signal,) = await world.rows(CtemSignal)
    item = await world.item(card)
    assert (item.payload or {})["ctem_case_id"] == str(case.id)
    for shown in (case.title, signal.subject_label, signal.evidence, item.title, item.description, item.payload):
        assert "APT-Y" not in str(shown)
    assert "could not read" in signal.evidence["label_unread"]


@pytest.mark.integration
async def test_the_owner_of_a_group_card_is_no_recipient(world: _World) -> None:
    """``waits_for_group_ids`` wins over ``user_id`` (``work_item_recipient.recipient_clause``)."""
    member, owner = await world.user("member", known=True), await world.user("owner", known=True)
    await world.card(groups=[await world.group(member)], user=owner)
    assert (await world.fold())["opened"] == 1
    assert world.asked == ["member"]
    world.known.remove(member)
    await world.card(INCIDENT, groups=[await world.group(member)], user=owner)
    await world.fold()
    assert world.asked == ["member", "owner"]


@pytest.mark.integration
async def test_a_name_the_card_already_shows_titles_the_case_whoever_read_it(world: _World) -> None:
    member = await world.user("member")
    await world.user("admin", role="admin", known=True)
    await world.card(groups=[await world.group(member)], title="Follow up APT-Y")
    assert (await world.fold())["opened"] == 1
    (case,) = await world.rows(CtemCase)
    assert case.title == "Respond to APT-Y"


@pytest.mark.integration
async def test_a_withheld_name_still_finds_the_case_keyed_on_it(world: _World) -> None:
    member = await world.user("member")
    await world.user("admin", role="admin", known=True)
    (org,) = await world.rows(Organization)
    case = CtemCase(
        organization_id=org.id,
        vertical="cyber",
        title="Respond to APT-Y",
        remediation_kind="manual",
        keys=["manual:threat/apt-y"],
        pinned_issues=[],
        state="new",
        state_since=NOW,
    )
    await world.add(case)
    card = await world.card(groups=[await world.group(member)])
    counts = await world.fold()
    assert counts["linked"] == 1 and counts["opened"] == 0, counts
    assert (await world.payload(card))["ctem_case_id"] == str(case.id)


@pytest.mark.integration
async def test_a_hits_card_sent_to_a_group_is_read_the_same_way(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def creds(_db: Any, user_id: Any, _module: str, **_kw: Any) -> tuple[str, dict[str, str]]:
        return "https://opencti.example.com", {"Authorization": str(user_id)}

    async def graphql(_client: Any, _url: str, headers: Any, *_a: Any, **_kw: Any) -> tuple[Any, str | None]:
        reader = uuid.UUID(headers["Authorization"])
        world.asked.append(world.emails[reader].split("@")[0])
        if reader not in world.known:
            return None, AUTH_401
        edge = {"node": {"to": {"id": THREAT, "entity_type": "Intrusion-Set"}}}
        return {"stixCoreRelationships": {"edges": [edge]}}, None

    monkeypatch.setattr(product_credentials, "user_creds", creds)
    monkeypatch.setattr(_common, "_graphql", graphql)
    member = await world.user("member")
    admin = await world.user("admin", role="admin")
    card = await world.card(RULE, kind="hits", groups=[await world.group(member)])
    counts = await world.fold()
    assert counts["unresolved"] == 1 and world.asked == ["member", "admin"], counts
    assert (await world.payload(card)) == {}
    world.known.add(admin)
    assert (await world.fold())["opened"] == 1
    (case,) = await world.rows(CtemCase)
    assert "APT-Y" not in case.title
    assert (await world.payload(card))["ctem_case_id"] == str(case.id)


@pytest.mark.integration
async def test_a_static_key_still_reads_as_the_account_that_holds_it(world: _World) -> None:
    """One shared key calls OpenCTI as itself: the seed account is then a reader like any other, the last one."""
    async with world.sessions() as session:
        (integration,) = (await session.execute(select(Integration))).scalars()
        integration.auth_type = "api_key"
        (seed,) = (await session.execute(select(User))).scalars()
        await session.commit()
    world.known.add(seed.id)
    await world.card()
    assert (await world.fold())["opened"] == 1
    assert world.asked == ["seed"]
    (case,) = await world.rows(CtemCase)
    # Addressed to nobody: the card waits for the administrators, so the name is theirs to read.
    assert case.title == "Respond to APT-Y"
