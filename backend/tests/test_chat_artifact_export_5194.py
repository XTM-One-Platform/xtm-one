"""A document artifact exported as PDF or DOCX (xtm-one #5194, slice 6).

``GET /api/v1/chat/files/{id}/export?format=pdf|docx`` renders a stored
Markdown or HTML artifact with the renderers ``generate_file`` uses; any other
artifact is 422, a text past the cap is 413, a file the caller may not read is
the unknown-file 404 of ``load_readable_file``.
"""

from __future__ import annotations

import types
import uuid

import pytest
from fastapi import HTTPException

from app.api.v1 import chat_export
from app.tools.artifact_stream import ARTIFACT_MAX_CHARS


class _Db:
    pass


def _file(filename: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=uuid.uuid4(), filename=filename, s3_object_name="obj", deleted_at=None, retention_deleted_at=None
    )


def _user() -> types.SimpleNamespace:
    return types.SimpleNamespace(id=uuid.uuid4())


@pytest.fixture
def wired(monkeypatch):
    calls: dict[str, object] = {}
    state: dict[str, object] = {"file": _file("rule.md"), "data": b"# Title\n\nBody"}

    async def load_readable_file(db, file_id, user):
        if state["file"] is None:
            raise HTTPException(status_code=404, detail="File not found")
        return state["file"]

    async def download(name):
        return state["data"]

    async def no_limit(user_id):
        calls["limited"] = True

    async def no_release(db):
        return None

    async def pdf(text, *, title=None):
        calls["pdf"] = (text, title)
        return b"%PDF-1.7"

    async def docx(text, *, title=None):
        calls["docx"] = (text, title)
        return b"PK\x03\x04"

    import app.services.docx_render as docx_render
    import app.services.file_access as file_access
    import app.services.file_retention as file_retention
    import app.services.file_storage as file_storage
    import app.services.pdf_render as pdf_render
    import app.services.presentation_export as presentation_export

    monkeypatch.setattr(file_access, "load_readable_file", load_readable_file)
    monkeypatch.setattr(file_retention, "raise_if_deleted", lambda row: None)
    monkeypatch.setattr(file_storage.file_storage, "download", download)
    monkeypatch.setattr(presentation_export, "enforce_export_rate_limit", no_limit)
    monkeypatch.setattr(chat_export, "release_db_connection_before_loop", no_release)
    monkeypatch.setattr(pdf_render, "render_text_to_pdf", pdf)
    monkeypatch.setattr(docx_render, "render_text_to_docx", docx)
    return state, calls


async def test_markdown_artifact_renders_as_pdf_with_its_name(wired):
    state, calls = wired
    res = await chat_export.export_artifact(str(state["file"].id), format="pdf", user=_user(), db=_Db())
    assert res.media_type == "application/pdf"
    assert res.body == b"%PDF-1.7"
    assert calls["pdf"] == ("# Title\n\nBody", "rule")
    assert calls["limited"] is True
    assert "rule.pdf" in res.headers["content-disposition"]


async def test_html_artifact_renders_as_docx(wired):
    state, calls = wired
    state["file"] = _file("report.html")
    state["data"] = b"<h1>Report</h1>"
    res = await chat_export.export_artifact(str(state["file"].id), format="docx", user=_user(), db=_Db())
    assert res.media_type.endswith("wordprocessingml.document")
    assert calls["docx"] == ("<h1>Report</h1>", "report")
    assert "report.docx" in res.headers["content-disposition"]


async def test_a_code_artifact_is_not_rendered(wired):
    state, calls = wired
    state["file"] = _file("detection.sigma")
    with pytest.raises(HTTPException) as err:
        await chat_export.export_artifact(str(state["file"].id), format="pdf", user=_user(), db=_Db())
    assert err.value.status_code == 422
    assert "pdf" not in calls and "limited" not in calls


async def test_an_unreadable_file_is_the_unknown_file(wired):
    state, _calls = wired
    state["file"] = None
    with pytest.raises(HTTPException) as err:
        await chat_export.export_artifact(str(uuid.uuid4()), format="pdf", user=_user(), db=_Db())
    assert err.value.status_code == 404


async def test_a_text_past_the_cap_is_refused(wired):
    state, calls = wired
    state["data"] = b"x" * (ARTIFACT_MAX_CHARS + 1)
    with pytest.raises(HTTPException) as err:
        await chat_export.export_artifact(str(state["file"].id), format="pdf", user=_user(), db=_Db())
    assert err.value.status_code == 413
    assert "pdf" not in calls


def test_export_filename_swaps_the_extension():
    assert chat_export.artifact_export_filename("notes.v2.md", "docx") == "notes.v2.docx"
    assert chat_export.artifact_export_filename("README", "pdf") == "README.pdf"
    assert chat_export.artifact_export_filename(".md", "pdf") == "artifact.pdf"
