"""What a knowledge base sync keeps when an item, or the database connection, fails.

Against a real PostgreSQL, through each source's own reader with its HTTP calls
faked. A lost connection is a real one: ``pg_terminate_backend`` on the
connection that is saving a page.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, text

import app.models  # noqa: F401 - registers every table on Base.metadata
from app.core.db_availability import session_needs_rollback
from app.models.knowledge_base import KBSyncSource, KnowledgeBase, KnowledgeDocument
from app.models.user import User
from app.services import (
    kb_helpers,
    kb_source_drata,
    kb_source_github,
    kb_source_google_drive,
    kb_source_microsoft_drive,
    kb_source_notion,
    kb_sync,
)
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_BODY = "a paragraph long enough to be stored as a knowledge document."

#: What the fake source answers for one item: its text, a status, or an error to raise.
Answer = str | int | Exception


def _scratch():
    return scratch_database(
        "kbsyncwriter",
        tables=ALL_TABLES,
        extensions=("vector",),
        skip_without_extensions=True,
        refuse_other_databases=True,
    )


@pytest.fixture(autouse=True)
def enqueued(monkeypatch) -> list[list[str]]:
    """The batches queued for embedding; the queue, the tokens and the pauses are faked."""
    batches: list[list[str]] = []

    async def _enqueue(doc_ids: list[str]) -> None:
        batches.append(list(doc_ids))

    async def _no_wait(*_args) -> None:
        return None

    monkeypatch.setattr(kb_sync, "enqueue_documents", _enqueue)
    monkeypatch.setattr(kb_helpers, "cancel_document_processing_jobs", AsyncMock(return_value=0))
    for module in (
        kb_source_drata,
        kb_source_github,
        kb_source_google_drive,
        kb_source_microsoft_drive,
        kb_source_notion,
    ):
        monkeypatch.setattr(module, "_get_integration_token", AsyncMock(return_value="test-token"))
    monkeypatch.setattr(kb_source_drata, "_get_drata_integration", AsyncMock(return_value=None))
    monkeypatch.setattr(kb_source_github, "_GITHUB_FILE_FETCH_DELAY", 0)
    monkeypatch.setattr(kb_source_github, "_GITHUB_FILE_RETRY_BASE_DELAY", 0)
    monkeypatch.setattr(kb_source_notion, "_NOTION_RETRY_BASE_DELAY", 0)
    return batches


async def _seed(sessions, source_type: str) -> tuple[User, KnowledgeBase, KBSyncSource]:
    async with sessions() as db:
        user = User(
            email=f"kbsync-{uuid.uuid4().hex[:8]}@example.com", hashed_password="x", full_name="Owner", role="admin"
        )
        db.add(user)
        await db.flush()
        kb = KnowledgeBase(name=f"kb-{uuid.uuid4().hex[:8]}", user_id=user.id)
        db.add(kb)
        await db.flush()
        source = KBSyncSource(knowledge_base_id=kb.id, user_id=user.id, source_type=source_type, config={})
        db.add(source)
        await db.commit()
    return user, kb, source


async def _documents(sessions, kb: KnowledgeBase) -> dict[str, str]:
    """Document id -> content."""
    async with sessions() as db:
        rows = await db.execute(
            select(KnowledgeDocument.id, KnowledgeDocument.content).where(KnowledgeDocument.knowledge_base_id == kb.id)
        )
        return {str(doc_id): content for doc_id, content in rows}


# ── The five sources, each behind a fake API ─────────────────────────────────


def _answer(request: httpx.Request, answer: Answer, **ok) -> httpx.Response:
    if isinstance(answer, Exception):
        raise answer
    if isinstance(answer, int):
        # As long as a document: an error body must never be stored as one.
        return httpx.Response(answer, text=f"The service answered {answer}, please try again later.", request=request)
    return httpx.Response(200, request=request, **(ok or {"text": answer}))


def _github(items: dict[str, Answer], request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if "/git/trees/" in path:
        tree = [{"type": "blob", "path": f"{name}.md", "size": 10} for name in items]
        return httpx.Response(200, json={"tree": tree}, request=request)
    return _answer(request, items[path.rsplit("/", 1)[-1].removesuffix(".md")])


def _drata(items: dict[str, Answer], request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/policies"):
        policies = [{"id": name, "name": name, "currentVersionId": f"v-{name}"} for name in items]
        return httpx.Response(200, json={"data": policies}, request=request)
    answer = items[path.rsplit("/", 1)[-1].removeprefix("v-")]
    return _answer(request, answer, html=f"<p>{answer}</p>")


def _google_drive(items: dict[str, Answer], request: httpx.Request) -> httpx.Response:
    name = request.url.path.rsplit("/", 1)[-1]
    if name == "files":
        files = [
            {"id": name, "name": f"{name}.txt", "mimeType": "text/plain", "webViewLink": f"https://drive/{name}"}
            for name in items
        ]
        return httpx.Response(200, json={"files": files}, request=request)
    return _answer(request, items[name])


def _microsoft_drive(items: dict[str, Answer], request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/children"):
        files = [{"id": name, "name": f"{name}.txt", "size": 10, "webUrl": f"https://sp/{name}"} for name in items]
        return httpx.Response(200, json={"value": files}, request=request)
    return _answer(request, items[request.url.path.split("/")[-2]])


def _notion_id(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


def _notion(items: dict[str, Answer], request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith("/search"):
        return httpx.Response(200, json={"results": [{"id": _notion_id(name)} for name in items]}, request=request)
    name = next(name for name in items if _notion_id(name) in path)
    if path.endswith("/children"):
        block = {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": str(items[name])}]}}
        return httpx.Response(200, json={"results": [block], "has_more": False}, request=request)
    page = {
        # The title is in the URL, as Notion writes it.
        "url": f"https://www.notion.so/{name}-{_notion_id(name).replace('-', '')}",
        "properties": {"title": {"type": "title", "title": [{"plain_text": name}]}},
    }
    return _answer(request, items[name], json=page)


@dataclass(frozen=True)
class Source:
    module: object
    source_type: str
    api: Callable[[dict[str, Answer], httpx.Request], httpx.Response]
    sync: Callable

    async def run(self, monkeypatch, sessions, world, items: dict[str, Answer]) -> list[str]:
        """One sync of a source that lists *items*, in a session of its own."""
        user, kb, source = world
        transport = httpx.MockTransport(lambda request: self.api(items, request))
        monkeypatch.setattr(self.module, "egress_client", lambda **_kw: httpx.AsyncClient(transport=transport))
        async with sessions() as db:
            loaded = await db.get(KnowledgeBase, kb.id)
            return await self.sync(db, loaded, str(user.id), str(source.id))


SOURCES = {
    "github": Source(
        kb_source_github,
        "github",
        _github,
        lambda db, kb, user, source: kb_source_github.sync_github_repo(db, kb, user, "acme/docs", source_id=source),
    ),
    "drata": Source(
        kb_source_drata,
        "drata",
        _drata,
        lambda db, kb, user, source: kb_source_drata.sync_drata_policies(db, kb, user, sync_source_id=source),
    ),
    "google-drive": Source(
        kb_source_google_drive,
        "google-drive",
        _google_drive,
        lambda db, kb, user, source: kb_source_google_drive.sync_google_drive(db, kb, user, sync_source_id=source),
    ),
    "microsoft-drive": Source(
        kb_source_microsoft_drive,
        "microsoft-drive",
        _microsoft_drive,
        lambda db, kb, user, source: kb_source_microsoft_drive.sync_microsoft_drive(
            db, kb, user, sync_source_id=source
        ),
    ),
    "notion": Source(
        kb_source_notion,
        "notion",
        _notion,
        lambda db, kb, user, source: kb_source_notion.sync_notion_pages(
            db, kb, user, sync_source_id=source, statement_timeout_secs=1800
        ),
    ),
}

every_source = pytest.mark.parametrize("name", sorted(SOURCES))


# ── An item that fails keeps its document ────────────────────────────────────


@every_source
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rate-limited", "timeout"])
async def test_an_item_that_fails_on_a_transient_error_keeps_its_document(monkeypatch, name, failure):
    source = SOURCES[name]
    broken: Answer = 429 if failure == "rate-limited" else httpx.ReadTimeout("timed out")
    items: dict[str, Answer] = {item: f"{item}: {_BODY}" for item in ("alpha", "bravo", "charlie")}
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, source.source_type)
        first = await source.run(monkeypatch, scratch.sessions, world, items)
        before = await _documents(scratch.sessions, world[1])
        # "charlie" left the source for good: the run that cannot read "bravo" still removes it.
        second = await source.run(monkeypatch, scratch.sessions, world, {"alpha": items["alpha"], "bravo": broken})
        after = await _documents(scratch.sessions, world[1])

    assert set(first) == set(before)
    assert len(before) == 3
    assert after == {doc_id: content for doc_id, content in before.items() if "charlie" not in content}
    # Only what was read counts as synced.
    assert [after[doc_id] for doc_id in second] == [content for content in after.values() if "alpha" in content]


@pytest.mark.parametrize("name", ["drata", "github", "google-drive", "microsoft-drive"])
@pytest.mark.asyncio
async def test_a_source_that_lists_its_items_but_serves_none_loses_nothing(monkeypatch, name):
    source = SOURCES[name]
    items: dict[str, Answer] = {item: f"{item}: {_BODY}" for item in ("alpha", "bravo")}
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, source.source_type)
        await source.run(monkeypatch, scratch.sessions, world, items)
        before = await _documents(scratch.sessions, world[1])
        assert await source.run(monkeypatch, scratch.sessions, world, dict.fromkeys(items, 503)) == []
        after = await _documents(scratch.sessions, world[1])

    assert len(before) == 2
    assert after == before


@pytest.mark.parametrize("name", ["github", "google-drive", "microsoft-drive", "notion"])
@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.asyncio
async def test_an_item_the_source_says_is_gone_loses_its_document(monkeypatch, name, status):
    source = SOURCES[name]
    items: dict[str, Answer] = {item: f"{item}: {_BODY}" for item in ("alpha", "bravo")}
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, source.source_type)
        await source.run(monkeypatch, scratch.sessions, world, items)
        kept = await source.run(monkeypatch, scratch.sessions, world, {**items, "bravo": status})
        after = await _documents(scratch.sessions, world[1])

    assert set(after) == set(kept)
    [content] = after.values()
    assert "alpha" in content


@every_source
@pytest.mark.asyncio
async def test_a_source_that_is_empty_now_is_emptied(monkeypatch, name):
    source = SOURCES[name]
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, source.source_type)
        await source.run(monkeypatch, scratch.sessions, world, {"alpha": f"alpha: {_BODY}"})
        assert await source.run(monkeypatch, scratch.sessions, world, {}) == []
        assert await _documents(scratch.sessions, world[1]) == {}


@pytest.mark.asyncio
async def test_a_notion_page_renamed_since_keeps_its_document_when_it_cannot_be_read(monkeypatch):
    """A page's URL carries its title: the page is recognised by the id the URL ends with."""
    source = SOURCES["notion"]
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, "notion")
        items: dict[str, Answer] = {"alpha": f"alpha: {_BODY}", "bravo": f"bravo: {_BODY}"}
        await source.run(monkeypatch, scratch.sessions, world, items)
        async with scratch.sessions() as db:
            await db.execute(
                text("UPDATE knowledge_documents SET source_url = replace(source_url, 'bravo-', 'Old-title-')")
            )
            await db.commit()
        await source.run(monkeypatch, scratch.sessions, world, {**items, "bravo": 500})
        after = await _documents(scratch.sessions, world[1])

    assert len(after) == 2


@pytest.mark.parametrize("status, swept", [(503, False), (403, True)])
@pytest.mark.asyncio
async def test_a_recursive_sync_keeps_the_pages_under_one_it_could_not_read(monkeypatch, status, swept):
    """The children of an unread page are unknown to the run. A refusal that will not
    pass hides them for ever: those are swept, or no stale page ever would be."""
    root, parent, child = (_notion_id(name) for name in ("root", "parent", "child"))
    parent_answer = [200]

    async def _request(_controller, _client, method, url, **_kwargs):
        request = httpx.Request(method, url)
        page_id = next(page_id for page_id in (root, parent, child) if page_id in url)
        if "/blocks/" in url:
            below = {root: parent, parent: child}.get(page_id)
            blocks = [{"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": f"{page_id} {_BODY}"}]}}]
            if below:
                blocks.append({"id": below, "type": "child_page", "child_page": {"title": "below"}})
            return httpx.Response(200, json={"results": blocks, "has_more": False}, request=request)
        if page_id == parent and parent_answer[0] != 200:
            return httpx.Response(parent_answer[0], json={}, request=request)
        url = f"https://www.notion.so/{page_id.replace('-', '')}"
        title = {"type": "title", "title": [{"plain_text": page_id}]}
        return httpx.Response(200, json={"url": url, "properties": {"title": title}}, request=request)

    monkeypatch.setattr(kb_source_notion._NotionRequestController, "request", _request)
    async with _scratch() as scratch:
        user, kb, source = await _seed(scratch.sessions, "notion")

        async def _sync() -> None:
            async with scratch.sessions() as db:
                loaded = await db.get(KnowledgeBase, kb.id)
                await kb_source_notion.sync_notion_pages(
                    db, loaded, str(user.id), page_id=root, recursive=True, sync_source_id=str(source.id)
                )

        await _sync()
        before = await _documents(scratch.sessions, kb)
        parent_answer[0] = status
        await _sync()
        after = await _documents(scratch.sessions, kb)

    assert len(before) == 3
    assert set(before.values()) - set(after.values()) == (
        {content for content in before.values() if content.startswith(f"# {child}")} if swept else set()
    )


# ── A lost connection ────────────────────────────────────────────────────────


def _lose_connection_while_saving(monkeypatch, engine, titles: list[str]) -> list[str]:
    """End the connection saving each page of *titles* in turn, once its row is written."""
    upsert = kb_sync._upsert_document
    left = list(titles)

    async def _upsert(db, kb, filename, *args, **kwargs):
        saved = await upsert(db, kb, filename, *args, **kwargs)
        if left and filename == f"{left[0]}.md":
            left.pop(0)
            pid = (await db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            async with engine.connect() as other:
                await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            # The statement that finds the connection gone, inside the page's savepoint.
            await db.execute(text("SELECT 1"))
        return saved

    monkeypatch.setattr(kb_sync, "_upsert_document", _upsert)
    return left


@pytest.mark.asyncio
async def test_a_connection_lost_once_costs_no_page(monkeypatch, enqueued):
    monkeypatch.setattr(kb_sync, "_SYNC_BATCH_DOCUMENTS", 2)
    source = SOURCES["notion"]
    old = {f"old{n}": f"old{n}: {_BODY}" for n in range(2)}
    items: dict[str, Answer] = {**old, **{f"page{n}": f"page{n}: {_BODY}" for n in range(5)}}
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, "notion")
        await source.run(monkeypatch, scratch.sessions, world, dict(old))
        enqueued.clear()
        # "old1" is rewritten in the batch that is lost: its row outlives the rollback.
        items["old1"] = f"old1, rewritten: {_BODY}"
        left = _lose_connection_while_saving(monkeypatch, scratch.engine, ["old1"])
        synced = await source.run(monkeypatch, scratch.sessions, world, items)
        docs = await _documents(scratch.sessions, world[1])
        async with scratch.sessions() as db:
            kb = await db.get(KnowledgeBase, world[1].id)

    assert left == []
    assert sorted(synced) == sorted(docs)
    assert sorted(docs.values()) == sorted(f"# {name}\n\n{body}" for name, body in items.items())
    assert kb.document_count == len(items)
    # Every changed page once, "old0" never.
    queued = [doc_id for batch in enqueued for doc_id in batch]
    assert sorted(queued) == sorted(doc_id for doc_id, content in docs.items() if "# old0" not in content)


@pytest.mark.asyncio
async def test_a_second_lost_connection_stops_the_run_and_keeps_the_committed_batches(monkeypatch, enqueued):
    monkeypatch.setattr(kb_sync, "_SYNC_BATCH_DOCUMENTS", 2)
    sweep = AsyncMock(return_value=0)
    source = SOURCES["notion"]
    items: dict[str, Answer] = {f"page{n}": f"page{n}: {_BODY}" for n in range(8)}
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, "notion")
        await source.run(monkeypatch, scratch.sessions, world, {"stale": f"stale: {_BODY}"})
        enqueued.clear()
        monkeypatch.setattr(kb_sync, "_delete_stale_documents", sweep)
        left = _lose_connection_while_saving(monkeypatch, scratch.engine, ["page3", "page5"])
        with pytest.raises(Exception) as stopped:
            await source.run(monkeypatch, scratch.sessions, world, items)
        docs = await _documents(scratch.sessions, world[1])

    assert left == []
    assert session_needs_rollback(stopped.value)
    assert "invalid transaction" not in str(stopped.value)
    sweep.assert_not_awaited()
    assert sorted(content.split("\n")[0] for content in docs.values()) == [
        "# page0",
        "# page1",
        "# page2",
        "# page3",
        "# stale",
    ]
    queued = {doc_id for batch in enqueued for doc_id in batch}
    assert queued == {doc_id for doc_id, content in docs.items() if "stale" not in content}


@pytest.mark.asyncio
async def test_a_commit_that_went_through_before_the_connection_was_lost_is_still_embedded(monkeypatch, enqueued):
    """The second save finds the documents unchanged: they were never queued."""
    source = SOURCES["notion"]
    commit_once = kb_sync.SyncWriter._commit_once
    lost = [False]

    async def _commit(self, work):
        result = await commit_once(self, work)
        if not lost[0]:
            lost[0] = True
            # The answer to the COMMIT never came back.
            pid = (await self._db.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            async with scratch.engine.connect() as other:
                await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            await self._db.execute(text("SELECT 1"))
        return result

    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, "notion")
        monkeypatch.setattr(kb_sync.SyncWriter, "_commit_once", _commit)
        synced = await source.run(monkeypatch, scratch.sessions, world, {"alpha": f"alpha: {_BODY}"})
        docs = await _documents(scratch.sessions, world[1])

    assert synced == list(docs)
    assert enqueued == [synced]


@pytest.mark.asyncio
async def test_a_page_that_cannot_be_saved_is_skipped_alone(monkeypatch, enqueued):
    """An ordinary error is rolled back with its savepoint: the page keeps its document, the others are saved."""
    source = SOURCES["notion"]
    items: dict[str, Answer] = {name: f"{name}: {_BODY}" for name in ("alpha", "bravo", "charlie")}
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, "notion")
        await source.run(monkeypatch, scratch.sessions, world, items)
        before = await _documents(scratch.sessions, world[1])
        upsert = kb_sync._upsert_document

        async def _upsert(db, kb, filename, *args, **kwargs):
            if filename == "bravo.md":
                await db.execute(text("SELECT 1 / 0"))
            return await upsert(db, kb, filename, *args, **kwargs)

        monkeypatch.setattr(kb_sync, "_upsert_document", _upsert)
        errors: list[tuple[str, str]] = []
        transport = httpx.MockTransport(
            lambda request: _notion({name: f"{body} v2" for name, body in items.items()}, request)
        )
        monkeypatch.setattr(kb_source_notion, "egress_client", lambda **_kw: httpx.AsyncClient(transport=transport))
        async with scratch.sessions() as db:
            kb = await db.get(KnowledgeBase, world[1].id)
            synced = await kb_source_notion.sync_notion_pages(
                db, kb, str(world[0].id), sync_source_id=str(world[2].id), _error_collector=errors
            )
        after = await _documents(scratch.sessions, world[1])

    assert set(after) == set(before)
    assert len(synced) == 2
    [bravo] = set(after) - set(synced)
    assert after[bravo] == before[bravo]
    assert [page_id for page_id, _ in errors] == [_notion_id("bravo")]


@pytest.mark.asyncio
async def test_every_transaction_of_a_sync_runs_with_the_raised_statement_timeout(monkeypatch):
    monkeypatch.setattr(kb_sync, "_SYNC_BATCH_DOCUMENTS", 1)
    source = SOURCES["notion"]
    seen: list[str] = []

    def _recording(name: str):
        function = getattr(kb_sync, name)

        async def _call(db, *args, **kwargs):
            seen.append((await db.execute(text("SHOW statement_timeout"))).scalar_one())
            return await function(db, *args, **kwargs)

        return _call

    for function in ("_upsert_document", "_delete_stale_documents"):
        monkeypatch.setattr(kb_sync, function, _recording(function))
    async with _scratch() as scratch:
        world = await _seed(scratch.sessions, "notion")
        _lose_connection_while_saving(monkeypatch, scratch.engine, ["bravo"])
        await source.run(
            monkeypatch, scratch.sessions, world, {name: f"{name}: {_BODY}" for name in ("alpha", "bravo")}
        )

    # alpha, bravo, bravo again, the sweep.
    assert seen == ["30min"] * 4


# ── The website crawl ────────────────────────────────────────────────────────


@pytest.mark.parametrize("aborted", [False, True])
@pytest.mark.asyncio
async def test_a_crawl_keeps_the_page_it_could_not_fetch(monkeypatch, aborted):
    """One page that fails, or a crawl given up on a site that stopped answering."""
    site = "https://docs.example.com"
    pages = [f"{site}/{name}" for name in ("alpha", "bravo", "charlie")]
    links = [pages]
    unavailable: set[str] = set()

    async def _fetch(_client, url, **_kwargs):
        if url in unavailable:
            return None, False, True
        html = "".join(f'<a href="{link}">page</a>' for link in links[0]) if url == site else "<p>page</p>"
        headers = {"content-type": "text/html"}
        return httpx.Response(200, request=httpx.Request("GET", url), headers=headers, text=html), False, False

    monkeypatch.setattr(kb_sync.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(kb_sync, "_fetch_with_retry", _fetch)
    monkeypatch.setattr("app.services.web_fetch.extract_from_html", lambda _html, url: (f"{url}: {_BODY}", {}))
    if aborted:
        monkeypatch.setattr(kb_sync, "_WEBSITE_CONSECUTIVE_TRANSIENT_ABORT", 1)
    async with _scratch() as scratch:
        _user, kb, source = await _seed(scratch.sessions, "website")

        async def _crawl() -> set[str]:
            async with scratch.sessions() as db:
                loaded = await db.get(KnowledgeBase, kb.id)
                await kb_sync.sync_website(db, loaded, site, max_depth=1, sync_source_id=str(source.id))
            return {content.split(": ")[0] for content in (await _documents(scratch.sessions, kb)).values()}

        assert await _crawl() == {site, *pages}
        # The site no longer links to "charlie", and "alpha" does not answer.
        links[0] = pages[:2]
        unavailable.add(pages[0])
        assert await _crawl() == {site, *pages[:2]}
