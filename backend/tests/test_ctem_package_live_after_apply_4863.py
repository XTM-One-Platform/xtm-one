"""The approved package is still recognised once its draft is applied (#4863).

A Grouping created in an OpenCTI draft can get another internal id when the
draft is validated; its standard id (``grouping--<uuid5>``) survives. The
analyst review is bound to ``package:<draft internal id>@<draft id>``, so the
live Grouping page recorded after ``apply_opencti_draft`` was refused with
``NOT_THE_APPROVED_PACKAGE`` every time. ``verify_package`` now reads the
standard ids in OpenCTI:

- same standard id: the live Grouping is the approved package, accepted;
- another standard id, or a package recorded in another draft: refused (#4177);
- standard ids unread: accepted only when the previous package sat in the
  approved draft and that draft is no longer open.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from app.integrations.providers.opencti import _common as opencti_common
from app.integrations.providers.opencti import package_reads
from app.services.ctem.cases import cases as rules
from app.services.ctem.validation import threat_package_live as package_live

GROUPING_A = "8b4ea2a5-1c2d-4e3f-9a0b-1c2d3e4f5a6b"  # internal id inside the draft
GROUPING_B = "0b36e2c1-7d8e-4f90-a1b2-c3d4e5f6a7b8"  # internal id once live
GROUPING_C = "5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e8f"  # another package
DRAFT_D = "c47347ef-2b3c-4d5e-8f60-718293a4b5c6"
DRAFT_E = "e1f2a3b4-c5d6-4e7f-8091-a2b3c4d5e6f7"
STANDARD = "grouping--5bbfb0a3-6c7d-5e8f-9a0b-1c2d3e4f5a6b"
OTHER_STANDARD = "grouping--99999999-6c7d-5e8f-9a0b-1c2d3e4f5a6b"
BASE = "https://cti.example.test"
APPROVED = f"package:{GROUPING_A}@{DRAFT_D}"


def _draft(grouping: str, draft: str) -> dict[str, Any]:
    return {"grouping_id": grouping, "name": "CVE-2026-1234", "url": f"{BASE}/dashboard/data/import/draft/{draft}"}


def _live(grouping: str) -> dict[str, Any]:
    return {"grouping_id": grouping, "name": "CVE-2026-1234", "url": f"{BASE}/dashboard/analyses/groupings/{grouping}"}


def _opencti(
    monkeypatch: pytest.MonkeyPatch,
    *,
    standard: dict[tuple[str, str], str],
    drafts: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """OpenCTI as read by the user: Groupings live, standard ids by (grouping, draft), draft statuses."""
    reads: list[tuple[str, str]] = []

    async def placed(db: Any, user_id: str, grouping_id: str, *, draft_first: bool = False) -> Any:
        return package_live.Placement(package_live.LIVE, BASE)

    async def creds(db: Any, user_id: str, provider: str, **_: Any) -> Any:
        return BASE, {"Authorization": "Bearer t"}

    async def graphql(client: Any, base_url: str, headers: dict[str, str], query: str, variables: dict, **_: Any):
        draft = headers.get(opencti_common._DRAFT_HEADER, "")
        if "draftWorkspace(" in query:
            reads.append(("draft", variables["id"]))
            status = (drafts or {}).get(variables["id"])
            return ({"draftWorkspace": {"id": variables["id"], "draft_status": status}} if status else {}), None
        reads.append(("standard_id", f"{variables['id']}@{draft}"))
        found = standard.get((variables["id"], draft))
        if found is None:
            return None, "not found"
        return {"grouping": {"id": variables["id"], "standard_id": found}}, None

    monkeypatch.setattr(package_live, "grouping_placement", placed)
    monkeypatch.setattr(package_live, "user_creds", creds)
    monkeypatch.setattr(opencti_common, "_graphql", graphql)
    monkeypatch.setattr(package_reads, "attach_probe", lambda headers, base_url: headers)
    return reads


@pytest.mark.asyncio
async def test_live_grouping_with_the_approved_standard_id_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 1: gate bound to A@D, previous on D's page, D validated, live B shares A's standard id."""
    _opencti(
        monkeypatch,
        standard={(GROUPING_A, DRAFT_D): STANDARD, (GROUPING_B, ""): STANDARD},
        drafts={DRAFT_D: "validated"},
    )
    live = {**_live(GROUPING_B), "coverage_requested": True}
    checked = await package_live.verify_package(
        cast(Any, None), "u-1", live, "approved", approved=APPROVED, previous=_draft(GROUPING_A, DRAFT_D)
    )
    assert checked == live
    assert checked["url"].endswith(f"/analyses/groupings/{GROUPING_B}") and checked["coverage_requested"] is True


@pytest.mark.asyncio
async def test_the_approved_standard_id_is_read_live_once_the_draft_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    _opencti(monkeypatch, standard={(GROUPING_A, ""): STANDARD, (GROUPING_B, ""): STANDARD})
    live = _live(GROUPING_B)
    assert (
        await package_live.verify_package(
            cast(Any, None), "u-1", live, "approved", approved=APPROVED, previous=_draft(GROUPING_A, DRAFT_D)
        )
        == live
    )


@pytest.mark.asyncio
async def test_another_standard_id_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 2a: the #4177 guarantee: a live Grouping of another package is refused."""
    _opencti(
        monkeypatch,
        standard={(GROUPING_A, DRAFT_D): STANDARD, (GROUPING_C, ""): OTHER_STANDARD},
        drafts={DRAFT_D: "validated"},
    )
    with pytest.raises(rules.CaseRuleError, match="covers only the package it was filed for"):
        await package_live.verify_package(
            cast(Any, None),
            "u-1",
            _live(GROUPING_C),
            "approved",
            approved=APPROVED,
            previous=_draft(GROUPING_A, DRAFT_D),
        )


@pytest.mark.asyncio
async def test_a_grouping_rebuilt_in_another_draft_is_still_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Acceptance 2b: rebuilt in draft E (same standard id), then applied: never the approved package."""
    reads = _opencti(
        monkeypatch,
        standard={(GROUPING_A, DRAFT_D): STANDARD, (GROUPING_B, ""): STANDARD},
        drafts={DRAFT_D: "validated", DRAFT_E: "validated"},
    )
    with pytest.raises(rules.CaseRuleError, match="covers only the package it was filed for"):
        await package_live.verify_package(
            cast(Any, None),
            "u-1",
            _live(GROUPING_B),
            "approved",
            approved=APPROVED,
            previous=_draft(GROUPING_B, DRAFT_E),
        )
    # Refused before any OpenCTI read: the other draft decides it.
    assert reads == []
    # The same Grouping id rebuilt in another draft keeps the former refusal.
    with pytest.raises(rules.CaseRuleError, match=f"draft {DRAFT_E}"):
        await package_live.verify_package(
            cast(Any, None),
            "u-1",
            _live(GROUPING_A),
            "approved",
            approved=APPROVED,
            previous=_draft(GROUPING_A, DRAFT_E),
        )


@pytest.mark.asyncio
async def test_unread_standard_ids_fall_back_on_the_validated_approved_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    _opencti(monkeypatch, standard={}, drafts={DRAFT_D: "validated"})
    live = _live(GROUPING_B)
    assert (
        await package_live.verify_package(
            cast(Any, None), "u-1", live, "approved", approved=APPROVED, previous=_draft(GROUPING_A, DRAFT_D)
        )
        == live
    )


@pytest.mark.asyncio
async def test_the_fallback_refuses_an_open_draft_or_no_previous_package(monkeypatch: pytest.MonkeyPatch) -> None:
    _opencti(monkeypatch, standard={}, drafts={DRAFT_D: "open"})
    with pytest.raises(rules.CaseRuleError, match="covers only the package it was filed for"):
        await package_live.verify_package(
            cast(Any, None),
            "u-1",
            _live(GROUPING_B),
            "approved",
            approved=APPROVED,
            previous=_draft(GROUPING_A, DRAFT_D),
        )
    _opencti(monkeypatch, standard={}, drafts={DRAFT_D: "validated"})
    with pytest.raises(rules.CaseRuleError, match="covers only the package it was filed for"):
        await package_live.verify_package(
            cast(Any, None), "u-1", _live(GROUPING_B), "approved", approved=APPROVED, previous=None
        )


@pytest.mark.asyncio
async def test_no_opencti_access_keeps_the_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    _opencti(monkeypatch, standard={(GROUPING_A, DRAFT_D): STANDARD, (GROUPING_B, ""): STANDARD})

    async def no_creds(db: Any, user_id: str, provider: str, **_: Any) -> Any:
        return None

    monkeypatch.setattr(package_live, "user_creds", no_creds)
    with pytest.raises(rules.CaseRuleError, match="covers only the package it was filed for"):
        await package_live.verify_package(
            cast(Any, None),
            "u-1",
            _live(GROUPING_B),
            "approved",
            approved=APPROVED,
            previous=_draft(GROUPING_A, DRAFT_D),
        )
