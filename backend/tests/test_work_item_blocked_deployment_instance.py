"""A deployment reference that waits for another instance's build (#4285).

``blocked_on_refs`` kind ``deployment`` with ``instance`` releases only when
that instance's ``/api/openapi.json`` ``info.version`` names a build carrying
the merge commit; the platform's own builds no longer release it. Unit level:
the normaliser, the label and the notes, the selection by instance, the
release and the hold against the instance's build, and an unreachable instance
that keeps the item blocked with a note.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from app.integrations import reference_state
from app.services import work_item_blocked_refs as refs_mod
from app.services.work_item_blocked_refs import (BlockedRefError, blocked_why,
                                                 deployed_note,
                                                 normalize_blocked_on_refs,
                                                 normalize_instance,
                                                 pending_deployments,
                                                 pending_instances,
                                                 schema_version)

REPO = "xtm-one-platform/xtm-one"
NOW = datetime(2026, 12, 8, 13, 0, tzinfo=UTC)
MERGE = "bb8c14f7aaaabbbbccccddddeeeeffff00001111"
OLD = "2c50f02"
NEW = "bb8c14f"
CTEM = "https://ctem.one.filigran.io"


def _dep(number: int = 4278, **extra) -> dict:
    return {"repo": REPO, "kind": "deployment", "number": number, "release_on": "deployed", **extra}


# -- the normaliser -------------------------------------------------------------------


def test_an_instance_is_normalised_to_its_base_url():
    refs = normalize_blocked_on_refs(
        [
            {
                "repo": "XTM-One-Platform/xtm-one",
                "kind": "deployment",
                "number": 4278,
                "instance": "HTTPS://CTEM.one.Filigran.io/",
            }
        ]
    )
    assert refs == [_dep(instance=CTEM)]
    assert normalize_instance(f"{CTEM}/api/openapi.json") == CTEM
    assert normalize_instance("https://host:8443/base/") == "https://host:8443/base"


@pytest.mark.parametrize(
    "bad",
    ["ctem.one.filigran.io", "ftp://host", "https://user:pw@host", "https://host/?q=1", "https://host/#x", 12],
)
def test_an_instance_that_is_not_an_http_url_is_refused(bad):
    with pytest.raises(BlockedRefError, match="instance must be"):
        normalize_blocked_on_refs([_dep(instance=bad)])


def test_without_instance_the_reference_is_unchanged():
    assert normalize_blocked_on_refs([_dep()]) == [_dep()]
    assert normalize_blocked_on_refs([_dep(instance="")]) == [_dep()]


def test_the_same_change_on_two_instances_is_two_references():
    refs = normalize_blocked_on_refs([_dep(), _dep(instance=CTEM), _dep(instance=CTEM)])
    assert [r.get("instance") for r in refs] == [None, CTEM]


def test_the_recorded_stages_survive_a_rewrite():
    stored = _dep(instance=CTEM, merge_sha=MERGE, state="merged", build="1.261208.0-dev.2c50f02")
    assert normalize_blocked_on_refs([stored])[0]["build"] == "1.261208.0-dev.2c50f02"


# -- selection, labels and notes -------------------------------------------------------


def test_the_platform_builds_never_check_an_instance_reference():
    refs = [_dep(merge_sha=MERGE), _dep(9, instance=CTEM, merge_sha=MERGE), _dep(10, instance=CTEM)]
    assert [r["number"] for r in pending_deployments(refs)] == [4278]
    assert [r["number"] for r in pending_deployments(refs, CTEM)] == [9]
    # Not merged yet: no instance to read.
    assert pending_instances(refs) == [CTEM]
    assert pending_instances([_dep(instance=CTEM)]) == []


def test_the_note_names_the_instance_and_the_build_read():
    note = deployed_note(_dep(instance=CTEM, merge_sha=MERGE), "1.261208.0-dev.bb8c14f", None, NOW)
    assert note.startswith(
        f"released: deployment of {REPO}#4278 on {CTEM} (merged bb8c14f) in build 1.261208.0-dev.bb8c14f served by {CTEM}"
    )


def test_the_schema_version_is_read_from_info():
    assert schema_version({"info": {"version": " 1.261208.0-dev.2c50f02 "}}) == "1.261208.0-dev.2c50f02"
    assert schema_version({"info": {}}) == "" and schema_version([]) == ""


# -- the deploy stage on the instance ---------------------------------------------------


class _Result:
    def __init__(self, row=None, item=None):
        self._row, self._item = row, item

    def one_or_none(self):
        return self._row

    def scalar_one_or_none(self):
        return self._item


class _Session:
    def __init__(self, store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement):
        item = self.store["item"]
        return _Result(row=(item.user_id, list(item.blocked_on_refs or [])), item=item)

    async def commit(self):
        self.store["commits"] += 1


@pytest.fixture
def instance(monkeypatch):
    item = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        status="blocked",
        blocked_on=None,
        blocked_on_refs=[_dep(instance=CTEM, merge_sha=MERGE)],
        blocked_reason=None,
        needs_human=None,
        claim_notes=[],
        description="brief",
        due_at=None,
        not_before=None,
        claimed_by_agent_id=uuid.uuid4(),
        claimed_by_run_id=None,
        claimed_at=None,
        last_activity_at=NOW - timedelta(hours=1),
    )
    store: dict = {"item": item, "commits": 0, "contains": {}, "served": f"1.261208.0-dev.{OLD}", "reads": []}

    async def token(db, provider, user_id):
        return "tok"

    async def containment(repo, commit, build, tok):
        return store["contains"].get(build, False)

    async def version(url):
        store["reads"].append(url)
        served = store["served"]
        if isinstance(served, Exception):
            raise served
        return served

    async def published(item_id, note, release, deployed):
        store["published"] = note

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _Session(store))
    monkeypatch.setattr(refs_mod, "reference_token", token)
    monkeypatch.setattr(refs_mod, "read_instance_version", version)
    monkeypatch.setattr(refs_mod, "_publish_deployed", published)
    monkeypatch.setattr(refs_mod, "_containment", {})
    monkeypatch.setattr(reference_state, "_CONTAINMENT_READERS", {"github": containment})
    return store


async def test_the_platform_release_leaves_an_instance_reference_blocked(instance):
    item = instance["item"]
    # This platform now runs the merge itself: the instance still serves the old build.
    release = {"version": f"1.261208.0-dev.{NEW}", "git_sha": MERGE, "first_seen_at": None}
    assert await refs_mod._apply_deployment(item.id, release, NOW) is None
    assert item.status == "blocked"


async def test_an_instance_on_an_older_build_keeps_the_item_blocked(instance):
    item = instance["item"]
    assert await refs_mod._check_item_instances(item.id, {}, {}) == "noted"
    assert item.status == "blocked" and item.blocked_on_refs[0]["build"] == f"1.261208.0-dev.{OLD}"
    assert instance["reads"] == [CTEM]
    assert f"not in build 1.261208.0-dev.{OLD}" in blocked_why(item)["text"]


async def test_the_instance_on_a_build_carrying_the_merge_releases_the_item(instance):
    instance["served"] = f"1.261208.0-dev.{NEW}"
    item = instance["item"]
    # The build is the merge commit itself: released without a containment read.
    assert await refs_mod._check_item_instances(item.id, {}, {}) == "released"
    assert item.status == "open" and item.blocked_on_refs is None
    assert f"served by {CTEM}" in item.description and "1.261208.0-dev.bb8c14f" in item.description


async def test_a_later_build_is_checked_by_ancestry(instance):
    instance["served"] = "1.261209.0-dev.abcdef1"
    instance["contains"] = {"abcdef1": True}
    item = instance["item"]
    assert await refs_mod._check_item_instances(item.id, {}, {}) == "released"


async def test_an_unreachable_instance_keeps_it_blocked_and_says_why(instance):
    instance["served"] = ValueError(f"{CTEM} unreachable: timed out")
    item = instance["item"]
    unread: dict = {}
    assert await refs_mod._check_item_instances(item.id, {}, unread) is None
    assert item.status == "blocked"
    assert unread[item.id] == [f"build of {CTEM}: {CTEM} unreachable: timed out"]


async def test_one_read_per_instance_per_pass(instance):
    cache: dict = {}
    item = instance["item"]
    await refs_mod._check_item_instances(item.id, cache, {})
    await refs_mod._check_item_instances(item.id, cache, {})
    assert instance["reads"] == [CTEM]


async def test_the_poll_stops_at_its_deadline_and_reads_nothing(instance, monkeypatch):
    import time

    class _Rows:
        def all(self):
            item = instance["item"]
            return [(item.id, item.blocked_on_refs)]

    class _S(_Session):
        async def execute(self, statement):
            return _Rows()

    import app.core.database as database

    monkeypatch.setattr(database, "async_session", lambda: _S(instance))
    assert await refs_mod.poll_instance_deployments(NOW, deadline=time.monotonic() - 1) == 0
    assert instance["reads"] == [] and instance["item"].status == "blocked"


async def test_a_trickling_instance_is_cut_by_the_whole_read_bound(monkeypatch):
    import asyncio

    import app.services.web_fetch as web_fetch

    async def admitted(url, *, allow_private=False):
        return url

    class _Response:
        status_code = 200

        async def aiter_bytes(self):
            while True:
                await asyncio.sleep(0.02)
                yield b" "

    class _Stream:
        async def __aenter__(self):
            return _Response()

        async def __aexit__(self, *exc):
            return False

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, *a, **k):
            return _Stream()

    import app.core.egress as egress

    monkeypatch.setattr(web_fetch, "validate_outbound_url_async", admitted)
    monkeypatch.setattr(web_fetch, "guarded_client_options", lambda **k: {})
    monkeypatch.setattr(egress, "egress_client", lambda **k: _Client())
    monkeypatch.setattr(refs_mod, "INSTANCE_READ_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(ValueError, match="nothing whole within"):
        await refs_mod.read_instance_version(CTEM)


async def test_a_build_naming_no_commit_is_unread(instance):
    instance["served"] = "1.261208.0"
    unread: dict = {}
    item = instance["item"]
    assert await refs_mod._check_item_instances(item.id, {}, unread) is None
    assert "names no commit" in unread[item.id][0]
