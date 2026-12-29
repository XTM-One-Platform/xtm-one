# SPDX-License-Identifier: Apache-2.0

"""The CTEM owner (routing) is apart from the asset owner and the device user (#5583).

- an endpoint source's person is the device user, any other source's the asset owner;
- a row on the retired ``owner`` text lands on the new fields;
- the asset owner and the device user merge with their own precedence, a person's
  asset owner wins over every source;
- OpenCRQ is sent the asset owner, never a device user;
- a name OpenCRQ or OpenAEV answers that maps to nobody is never a CTEM owner
  suggestion (the echo of a pushed device user);
- the people fields link to the inventory identity of the same name;
- routing reads the CTEM owner alone (no reader of the asset owner or the device
  user in the case owner resolver).
"""

from __future__ import annotations

import inspect
from pathlib import Path

from app.services.inventory import asset_identity as identity
from app.services.inventory import asset_owners as owners
from app.services.inventory import asset_people as people
from app.services.inventory import outbound_opencrq
from app.services.organization.profile import AssetEntry, AssetIdentity, upgrade_legacy_owner


def test_the_retired_owner_lands_on_the_asset_owner_or_the_device_user_by_source() -> None:
    assert upgrade_legacy_owner({"name": "srv", "owner": "IT Ops", "source": "servicenow"}) == {
        "name": "srv",
        "source": "servicenow",
        "asset_owner": "IT Ops",
    }
    assert upgrade_legacy_owner({"name": "lt-1", "owner": "alice", "source": "Intune"}) == {
        "name": "lt-1",
        "source": "Intune",
        "device_user": "alice",
    }
    # A row already on the new field keeps it; the retired text is dropped either way.
    kept = upgrade_legacy_owner({"name": "x", "owner": "old", "asset_owner": "new", "source": "manual"})
    assert kept == {"name": "x", "asset_owner": "new", "source": "manual"}
    entry = AssetEntry.model_validate({"name": "lt-2", "owner": "bob", "source": "defender"})
    assert entry.device_user == "bob" and entry.asset_owner == ""
    assert "owner" not in entry.model_dump()


def test_a_stored_owner_precedence_rule_is_the_asset_owners() -> None:
    settings = AssetIdentity.model_validate({"precedence": {"owner": ["opencrq", "hand"]}})
    assert settings.precedence == {"asset_owner": ["opencrq", "hand"]}


def test_the_asset_owner_and_the_device_user_merge_apart() -> None:
    records = [
        identity.section_record("assets", {"name": "lt-1", "source": "intune", "external_id": "i", "owner": "alice"}),
        identity.section_record("assets", {"name": "lt-1", "source": "opencrq", "external_id": "o", "owner": "alice"}),
        identity.section_record(
            "assets", {"name": "lt-1", "source": "servicenow", "external_id": "s", "owner": "IT Ops"}
        ),
    ]
    merged = identity.resolve_fields(records)
    assert merged["device_user"].value == "alice"
    assert merged["asset_owner"].value == "alice"  # OpenCRQ before any other source, as before #5583
    assert "owner" not in merged
    hand = identity.section_record(
        "assets", {"name": "lt-1", "source": "manual", "external_id": "", "asset_owner": "SOC"}
    )
    assert identity.resolve_fields([*records, hand])["asset_owner"].value == "SOC"


def test_opencrq_is_sent_the_asset_owner_never_a_device_user() -> None:
    source = inspect.getsource(outbound_opencrq.push_body)
    assert '"asset_owner"' in source and '_first(own, "owner")' not in source


def test_an_echo_source_is_named_and_the_endpoint_sources_are_device_users() -> None:
    assert frozenset({"opencrq", "openaev"}) == owners.ECHO_SOURCES
    assert {"intune", "defender"} <= owners.DEVICE_USER_SOURCES
    assert owners.text_key({"value": "  Alice  MARTIN "}) == "alice martin"
    source = inspect.getsource(owners.suggest_owners)
    assert "ECHO_SOURCES" in source and "await db.delete(row)" in source


def test_a_person_links_to_the_identity_of_the_same_name_else_stays_text() -> None:
    found = {"alice martin": {"id": "i-1", "name": "Alice Martin", "status": "active", "subcategory": "user"}}
    assert people.link(" Alice  Martin", found)["identity"]["id"] == "i-1"
    assert people.link("IT Ops", found) == {"name": "IT Ops", "identity": None}
    assert people.people_of({"asset_owner": {"value": "IT Ops"}, "device_user": {"value": ""}}) == {
        "asset_owner": "IT Ops"
    }
    assert people.account_active({"status": "inactive"}) is False
    assert people.account_active({"status": "active"}) is True
    assert people.account_active(None) is None


def test_routing_never_reads_the_asset_owner_or_the_device_user() -> None:
    import app.services.ctem.cases.case_owner as case_owner

    text = Path(case_owner.__file__).read_text(encoding="utf-8")
    assert 'asset_owner"' not in text.replace("organization_asset_owners", "")
    assert "device_user" not in text
    assert "asset_people" not in text
