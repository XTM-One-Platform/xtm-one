"""A person's usual presentation template and theme, against PostgreSQL (#7413).

Through the real routes and the real visibility predicate: the person saves a
template they can see and a theme it supports (``PUT /settings/preferences``),
``/auth/me`` carries both, a template of somebody else reads as gone, and the
agent tool ``save_presentation_preference`` writes the same two columns with
the same refusals.

``integration``-marked; the temporary database is ``tests/scratch_database.py``.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database as database
import app.models  # noqa: F401 - registers every table on Base.metadata
from app.api import deps
from app.api.v1 import auth, settings
from app.core.database import get_db
from app.models.template_container import TemplateContainer
from app.models.user import User
from app.services.builtin_tools import build_presentation_tools
from app.services.presentation_preference import PresentationPreference, load_preference
from app.tools.base import ToolCall
from tests.scratch_database import ALL_TABLES, scratch_database

pytestmark = pytest.mark.integration

_PREFERENCES = "/api/v1/settings/preferences"
_DARK = {"background": "#0a0f1c", "accent": "#00b4ff"}
_LIGHT = {"theme_variants": {"light": {"background": "#ffffff"}}}


@asynccontextmanager
async def _client(session_factory, user_id: uuid.UUID) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    app.include_router(settings.router, prefix="/api/v1/settings")
    app.include_router(auth.router, prefix="/api/v1/auth")

    async def _get_db():
        async with session_factory() as db:
            yield db
            await db.commit()

    async def _signed_in(db: AsyncSession = Depends(get_db)) -> User:
        return await db.get(User, user_id)

    for dependency in (deps.get_current_user, deps.get_current_user_ungated):
        app.dependency_overrides[dependency] = _signed_in
    app.dependency_overrides[get_db] = _get_db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


@asynccontextmanager
async def _world():
    async with scratch_database(
        "presentation_preference", tables=ALL_TABLES, extensions=("vector",), skip_without_extensions=True
    ) as scratch:
        async with scratch.sessions() as db:
            person = User(email="person@example.com", hashed_password="x", full_name="Person", role="user")
            other = User(email="other@example.com", hashed_password="x", full_name="Other", role="user")
            db.add_all([person, other])
            await db.flush()
            both = TemplateContainer(
                user_id=person.id, name="Both", kind="presentation", theme_config=_DARK, extra_metadata=_LIGHT
            )
            dark = TemplateContainer(user_id=person.id, name="Dark only", kind="presentation", theme_config=_DARK)
            report = TemplateContainer(user_id=person.id, name="Report", kind="report", theme_config={})
            theirs = TemplateContainer(user_id=other.id, name="Theirs", kind="presentation", theme_config=_DARK)
            db.add_all([both, dark, report, theirs])
            await db.commit()
            ids = {row.name: row.id for row in (both, dark, report, theirs)}
        yield scratch, person.id, ids


async def _saved(scratch, user_id: uuid.UUID) -> PresentationPreference:
    async with scratch.sessions() as db:
        return await load_preference(db, user_id)


async def test_the_person_saves_changes_and_clears_their_usual_template_and_theme() -> None:
    async with _world() as (scratch, person, ids), _client(scratch.sessions, person) as client:
        body = {"preferred_presentation_template_id": str(ids["Both"]), "preferred_presentation_theme": "light"}
        assert (await client.put(_PREFERENCES, json=body)).status_code == 200
        me = (await client.get("/api/v1/auth/me")).json()
        assert {key: me[key] for key in body} == body

        # Another preference leaves both; one of the two sent alone keeps the other.
        assert (await client.put(_PREFERENCES, json={"theme": "light"})).status_code == 200
        assert (await client.put(_PREFERENCES, json={"preferred_presentation_theme": "dark"})).status_code == 200
        assert await _saved(scratch, person) == PresentationPreference(ids["Both"], "dark")

        cleared = dict.fromkeys(body)
        assert (await client.put(_PREFERENCES, json=cleared)).status_code == 200
        assert await _saved(scratch, person) == PresentationPreference()


async def test_what_the_person_cannot_use_is_refused_and_writes_nothing() -> None:
    async with _world() as (scratch, person, ids), _client(scratch.sessions, person) as client:
        for template, theme, said in (
            (ids["Theirs"], None, "not shared with you"),
            (uuid.uuid4(), None, "no longer exists"),
            (ids["Report"], None, "no longer exists"),
            (ids["Dark only"], "light", "does not support the light theme"),
            (ids["Both"], "sepia", "must be one of"),
        ):
            refused = await client.put(
                _PREFERENCES,
                json={"preferred_presentation_template_id": str(template), "preferred_presentation_theme": theme},
            )
            assert refused.status_code == 422 and said in refused.json()["detail"], refused.text
        assert await _saved(scratch, person) == PresentationPreference()


async def test_a_deleted_template_stays_readable_as_saved_and_gone() -> None:
    async with _world() as (scratch, person, ids), _client(scratch.sessions, person) as client:
        body = {"preferred_presentation_template_id": str(ids["Both"])}
        assert (await client.put(_PREFERENCES, json=body)).status_code == 200
        async with scratch.sessions() as db:
            await db.delete(await db.get(TemplateContainer, ids["Both"]))
            await db.commit()
        assert (await _saved(scratch, person)).template_id == ids["Both"]


async def test_an_agent_saves_it_with_the_same_rules(monkeypatch) -> None:
    async with _world() as (scratch, person, ids):
        monkeypatch.setattr(database, "async_session", scratch.sessions)
        _defs, executor = build_presentation_tools(db=None, user_id=str(person), conversation_id=None)  # type: ignore[arg-type]

        async def save(**arguments):
            name = "save_presentation_preference"
            return await executor.execute_tool(ToolCall(id="save", name=name, arguments=arguments))

        done = await save(template_id=str(ids["Both"]), theme="light")
        assert not done.is_error and "**Both**" in done.content and "light" in done.content
        assert await _saved(scratch, person) == PresentationPreference(ids["Both"], "light")

        for arguments, said in (
            ({}, "Pass template_id, theme, or both"),
            ({"template_id": "Both"}, "must be the UUID"),
            ({"template_id": str(ids["Theirs"])}, "Nothing was saved"),
            ({"template_id": str(ids["Dark only"])}, "does not support the light theme"),
        ):
            refused = await save(**arguments)
            assert refused.is_error and said in refused.content
        assert await _saved(scratch, person) == PresentationPreference(ids["Both"], "light")

        assert not (await save(template_id="none", theme="none")).is_error
        assert await _saved(scratch, person) == PresentationPreference()
