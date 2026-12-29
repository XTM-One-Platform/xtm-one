# SPDX-License-Identifier: Apache-2.0

"""A ticketing system declares itself to the CTEM sync, which names none (#6760).

An invented system, registered the way a provider package does it, gets every treatment
the sync gives a known one, with no change in ``services/ctem/ticketing/ticketing.py``. The second
half pins what the three shipped systems declare, value for value.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from app.integrations import ticketing as registry
from app.services.ctem.ticketing import ticket_contract as contract
from app.services.ctem.ticketing import ticketing as tk
from app.services.ctem.ticketing.ticket_behaviors import TicketBehaviorFields
from app.services.organization.profile import TicketingSync

INTEGRATION = str(uuid.uuid4())
NO_WORKSPACE = "the Acme integration has no workspace"


class AcmeAdapter:
    provider: ClassVar[str] = "acme"

    def __init__(self, repository: str = "") -> None:
        self.repository = repository

    async def check_target(self) -> contract.TargetCheck:
        return contract.TargetCheck(ok=False, problem="the board is archived", fix_code="unlock_acme_board")

    async def allowed_priorities(self, issue_type: str) -> list[str] | None:
        return [f"{issue_type} now", f"{issue_type} later"]

    async def field_options(self, issue_type: str, field_ids: Any = ()) -> dict[str, Any] | None:
        return {"f1": {"name": "Impact", "values": None}}

    async def assignable_users(self, query: str = "", account_id: str = "") -> list[dict[str, str]] | None:
        return [{"account_id": "u-1", "name": "Ada Lovelace"}]


class AcmeTicketing(contract.TicketingProvider):
    key: ClassVar[str] = "acme"
    description_limit = 900
    title_limit = 12
    default_priorities = {"P1": "Now", "P2": "Soon"}
    default_record_type = "Card"
    fix_codes = ("unlock_acme_board",)
    reason_codes = {NO_WORKSPACE: "no_site"}
    takes_mapped_fields = True
    keys_name_repository = True

    async def adapter_of(self, integration: Any, token: str, target: Any, *, repository: str = "") -> Any:
        return AcmeAdapter(repository) if token == "good" else NO_WORKSPACE

    def inbound_status(self, name: str, *, category: str = "", resolution: str = "", sync: Any = None) -> str:
        return contract.map_status(name, states={"77": "done"}, status_map=contract.sync_maps(sync)["status_map"])

    def key_in(self, reference: str) -> str:
        return reference.removeprefix("acme://") if reference.startswith("acme://") else ""

    def repository_of_key(self, key: str) -> str:
        return key.split("!")[0] if "!" in key else ""

    def is_api_link(self, url: str | None) -> bool:
        return str(url or "").startswith("https://api.acme.test/")

    def person_link(self, url: str | None, integration: Any) -> str | None:
        return str(url).replace("api.", "www.") if integration is not None else None


#: Read by the contract, as from the ``ticketing`` module of a provider package.
TICKETING = AcmeTicketing()


class _Db:
    async def get(self, _model: Any, _key: Any) -> Any:
        return SimpleNamespace(provider="acme", user_id=None, id=INTEGRATION)


@pytest.fixture(autouse=True)
def _acme(monkeypatch: pytest.MonkeyPatch) -> None:
    contract.ticketing_providers()  # the shipped ones first
    monkeypatch.setitem(registry._MODULES, "acme", __name__)


def _token(monkeypatch: pytest.MonkeyPatch, token: str) -> None:
    async def _get_token(*_a: Any, **_k: Any) -> str:
        return token

    monkeypatch.setattr("app.services.integration_tools._get_token", _get_token)


def _behavior(**sync: Any) -> TicketBehaviorFields:
    return TicketBehaviorFields(integration=INTEGRATION, project="BOARD", sync=TicketingSync(**sync))


def _case() -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        title="A title longer than twelve characters",
        severity="P1",
        sla_due_at=None,
        tickets=[],
        state="open",
    )


def test_its_limits_priorities_fields_and_fix_codes_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    acme = contract.ticketing_provider("acme")
    assert (acme.description_limit, acme.title_limit) == (900, 12)
    assert "unlock_acme_board" in contract.fix_codes()
    assert contract.TicketingError("no", fix_code="unlock_acme_board").fix_code == "unlock_acme_board"
    assert tk.priority_not_sent(AcmeAdapter(), contract.TicketDraft("t", "d", "c", severity="P3")) != ""


@pytest.mark.asyncio
async def test_its_adapter_is_built_and_its_refusal_keeps_its_code(monkeypatch: pytest.MonkeyPatch) -> None:
    _token(monkeypatch, "good")
    adapter = await tk.adapter_for(_Db(), target=_behavior(), repository=" team/board ")  # type: ignore[arg-type]
    assert isinstance(adapter, AcmeAdapter) and adapter.repository == "team/board"
    _token(monkeypatch, "bad")
    answer = await tk.sync_field_options(_Db(), _behavior())  # type: ignore[arg-type]
    assert answer == {"provider": None, "reason": NO_WORKSPACE, "reason_code": "no_site"}


@pytest.mark.asyncio
async def test_its_project_offers_priorities_fields_and_people(monkeypatch: pytest.MonkeyPatch) -> None:
    _token(monkeypatch, "good")
    options = await tk.priority_options(AcmeAdapter(), TicketingSync())
    assert options["defaults"] == {"P1": "Now", "P2": "Soon"}
    assert options["record_type"] == "Card" and options["allowed"] == ["Card now", "Card later"]
    answer = await tk.sync_field_options(_Db(), _behavior(assignee="u-1"))  # type: ignore[arg-type]
    assert answer["fields"] == {"f1": {"name": "Impact", "values": None}}
    assert answer["assignee_name"] == "Ada Lovelace"


@pytest.mark.asyncio
async def test_a_save_is_refused_on_the_destination_it_declares(monkeypatch: pytest.MonkeyPatch) -> None:
    _token(monkeypatch, "good")
    problem = await tk.target_problem(_Db(), _behavior())  # type: ignore[arg-type]
    assert problem == {
        "field": "project",
        "code": "unlock_acme_board",
        "project": "BOARD",
        "message": "project: the board is archived",
    }


def test_its_keys_and_statuses_are_read() -> None:
    assert tk.ticket_key_of("acme://team!7") == "team!7"
    assert tk.parse_ticket_repository("team!7") == "team"
    acme = contract.ticketing_provider("acme")
    assert acme.inbound_status("77") == "done"
    assert acme.inbound_status("77", sync=TicketingSync(status_map={"77": "in_progress"})) == "in_progress"


@pytest.mark.asyncio
async def test_its_api_link_is_served_as_the_link_a_person_opens() -> None:
    stored = {"key": "team!7", "url": "https://api.acme.test/7", "integration": INTEGRATION}
    lost = {**stored, "integration": "not-an-id"}
    row: dict[str, Any] = {"tickets": [stored, lost]}
    await tk.person_ticket_links(_Db(), [row])  # type: ignore[arg-type]
    assert [t["url"] for t in row["tickets"]] == ["https://www.acme.test/7", None]
    assert stored["url"] == "https://api.acme.test/7"


# --- What the shipped systems declare, unchanged by #6760 ---------------------------


@pytest.mark.parametrize(
    ("key", "description", "title", "priorities", "record_type"),
    [
        ("jira", 32000, 250, {"P1": "Highest", "P2": "High", "P3": "Medium"}, "Task"),
        ("servicenow", 4000, 160, {"P1": "1", "P2": "2", "P3": "3"}, "incident"),
        ("github", 65000, 250, {}, ""),
    ],
)
def test_the_shipped_declarations(
    key: str, description: int, title: int, priorities: dict[str, str], record_type: str
) -> None:
    system = contract.ticketing_providers()[key]
    assert (system.key, system.description_limit, system.title_limit) == (key, description, title)
    # #6870: the three systems take a comment as long as a description.
    assert system.comment_limit == description
    assert dict(system.default_priorities) == priorities
    assert system.default_record_type == record_type
    assert system.has_priority is (key != "github")
    assert system.takes_mapped_fields is (key == "jira")
    assert system.assignee_is_name is (key == "github")


def test_the_fix_codes_are_the_ones_the_screens_word() -> None:
    shipped = {
        code for key, p in contract.ticketing_providers().items() if key != "acme" for code in p.fix_codes
    } | set(contract.SHARED_FIX_CODES)
    assert shipped == {
        "check_integration",
        "relink_case",
        "fix_ticketing_project",
        "fix_ticketing_field",
        "reconnect_jira",
        "map_jira_status",
        "grant_jira_create_permission",
        "choose_servicenow_table",
        "check_servicenow_credentials",
    }


@pytest.mark.parametrize(
    ("reference", "key"),
    [
        ("https://github.com/acme/app/issues/12", "acme/app#12"),
        ("https://github.com/acme/app/pull/12", "acme/app#12"),
        ("https://acme.atlassian.net/browse/ITS-42", "ITS-42"),
        ("ITS-42", "ITS-42"),
        ("INC0010001", "INC0010001"),
        ("see ITS-42", "see ITS-42"),
    ],
)
def test_the_references_of_the_shipped_systems(reference: str, key: str) -> None:
    assert tk.ticket_key_of(reference) == key
