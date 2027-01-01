# SPDX-License-Identifier: Apache-2.0

"""#6761: what a generic service read from a list of words or a vendor's name, pinned.

Written against the lists first, so the declaration that replaced each one answers
the same: the source links of a decision card, the drafts folded under a decision's
Full context, the desk keys that never fold, the ATT&CK source the extraction reads,
and the names it asks the platform. Pure, no database, no network.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.services import work_item_case_decision_fold as fold
from app.services.decision_ask import card_link_label, link_kind, source_links

# --- The source links of a decision card ---------------------------------------

LINKS = [
    ("https://github.com/acme/web/pull/7", ("pull_request", "7"), "web PR #7", "Open PR #7"),
    ("https://github.com/acme/web/issues/8#note", ("issue", "8"), "web Issue #8", "Open issue #8"),
    ("https://acme.atlassian.net/browse/FIN-796?x=1", ("ticket", "FIN-796"), "FIN-796", "Open FIN-796"),
    ("https://acme.atlassian.net/wiki/spaces/A", ("ticket", ""), "Jira", "Open the ticket"),
    ("https://notion.so/a-page", ("page", ""), "Notion page", "Open the page"),
    ("https://www.notion.so/a-page", ("page", ""), "Notion page", "Open the page"),
    ("https://acme.notion.site/a-page", ("page", ""), "Notion page", "Open the page"),
    ("https://app.concordnow.com/#/x", ("document", ""), "Concord document", "Open the document"),
    ("https://concordnow.com/x", ("document", ""), "Concord document", "Open the document"),
]


@pytest.mark.parametrize(("url", "kind", "label", "button"), LINKS)
def test_a_source_link_keeps_its_kind_its_stored_label_and_its_button(
    url: str, kind: tuple[str, str], label: str, button: str
) -> None:
    assert link_kind(url) == kind
    assert source_links(f"see {url}.") == [{"label": label, "url": url}]
    assert card_link_label({"label": label, "url": url}, "en") == button


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/web",
        "https://github.com/acme/web/actions/runs/1",
        "http://github.com/acme/web/pull/7",
        "https://github.com.evil.example/acme/web/pull/7",
        "https://gitlab.com/acme/web/-/merge_requests/7",
        "https://atlassian.net/browse/FIN-796",
        "https://evilnotion.so/a-page",
        "https://notconcordnow.com/x",
        "https://example.com/browse/FIN-796",
        "https://[broken",
    ],
)
def test_any_other_address_is_no_source_link(url: str) -> None:
    assert link_kind(url) is None
    assert source_links(url) == []
    assert card_link_label({"label": "", "url": url}, "en") == url


# --- The drafts folded under a decision ----------------------------------------

DRAFTS = [
    {"key": "gap:1", "title": "Rule one", "text": "title: one"},
    {"key": "gap:2", "title": "Rule two", "text": "title: two\n\nThe Folded draft words in a text."},
]


@pytest.mark.parametrize("own", ["The case's own context.", "", "First part.\n\nSecond part."])
def test_a_second_fold_rebuilds_the_full_context_from_the_decisions_own_text(own: str) -> None:
    ask = {"question": "Apply it?", "context": own}
    once: Any = fold._with_folded_line(ask, DRAFTS[:1])
    twice: Any = fold._with_folded_line(once, DRAFTS)
    assert twice["context_full"] == fold._with_folded_line(ask, DRAFTS)["context_full"]  # type: ignore[index]
    assert twice["context_full"].count("Folded draft gap:1:") == 1
    assert twice["context_full"].count("Folded draft gap:2:") == 1
    assert all(paragraph in twice["context_full"] for paragraph in own.split("\n\n"))


# --- The desk keys -------------------------------------------------------------


def test_the_desk_keys_keep_their_stored_value() -> None:
    assert fold.never_folded("openaev:detection-desk:execution-failure:inj:case")
    assert fold.never_folded("openaev:detection-desk:execution-repair:abc")
    assert not fold.never_folded("openaev:detection-desk:launch:scenario")
    assert not fold.never_folded("openaev:detection-desk:other:x")
    assert not fold.never_folded(None)


# --- The ATT&CK source of the extraction ---------------------------------------

OFFICIAL = "https://raw.githubusercontent.com/mitre-attack/attack-stix-data/master"


@pytest.mark.parametrize(
    ("row", "extra", "expected"),
    [
        (None, None, None),  # #7563: no integration, no download
        (object(), {}, (OFFICIAL, "", None)),
        (
            object(),
            {"domains": "ics", "version": "v17.1", "source_url": "https://mirror.internal/attack"},
            ("https://mirror.internal/attack", "17.1", None),
        ),
        (object(), {"version": "latest", "source_url": "file:///etc/passwd"}, (OFFICIAL, "", None)),
        (RuntimeError("down"), None, None),
    ],
)
def test_the_attack_source_is_the_one_the_deployment_configures(
    monkeypatch: pytest.MonkeyPatch, row: Any, extra: Any, expected: tuple[str, str, None] | None
) -> None:
    from app.services.stix_extraction import knowledge

    asked: list[str] = []

    class _Db:
        async def execute(self, statement: Any) -> Any:
            if "platform_settings" in str(statement):
                return SimpleNamespace(scalar_one_or_none=lambda: [])
            asked.extend(str(v) for v in statement.compile().params.values())
            if isinstance(row, Exception):
                raise row
            return SimpleNamespace(scalar_one_or_none=lambda: row)

    @asynccontextmanager
    async def session():
        yield _Db()

    async def reveal(_row: Any, column: str) -> Any:
        assert column == "extra_config_enc"
        return extra

    monkeypatch.setattr("app.core.database.async_session", session)

    async def direct(_db: Any, _row: Any) -> None:
        return None

    monkeypatch.setattr("app.services.vault.reveal_json_field", reveal)
    monkeypatch.setattr("app.services.relays.integration_egress_route", direct)
    assert asyncio.run(knowledge._configured_source()) == expected
    assert "mitre_attack" in asked


# --- The names asked of the platform -------------------------------------------


def test_the_names_past_the_lookups_bound_are_counted() -> None:
    from app.services.stix_extraction.pipeline import _Candidate, _platform_names

    objects = [_Candidate(f"E{i}", ["malware"], f"Family{i:03d}", "malware", spans=[(0, 1)]) for i in range(305)]
    pipeline: Any = SimpleNamespace(stats={})
    seen: list[int] = []

    async def lookup(pairs: list[tuple[str, str]]) -> dict:
        seen.append(len(pairs))
        return {}

    asyncio.run(_platform_names(pipeline, objects, lookup))
    assert pipeline.stats["platform_names_not_asked"] == 5
    assert seen == [305]
