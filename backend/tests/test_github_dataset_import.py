"""GitHub dataset import (#3420): a repository's files, a sandboxed conversion script,
and the package the dataset import validates and stores.

GitHub is never called: ``fetch_url_bytes`` is replaced by a fake answering from a
dict. The conversion runs for real in the code interpreter's local sandbox. The import
test runs against a throwaway PostgreSQL database and skips when none is reachable.
"""

from __future__ import annotations

import contextlib
import io
import json
import uuid
import zipfile

import app.models  # noqa: F401 - register model metadata
import httpx
import pytest
from app.api.v1 import datasets as datasets_api
from app.api.v1.schemas.dataset import (GitHubConversionPreviewRequest,
                                        GitHubImportRequest)
from app.models.dataset import Dataset, DatasetEntry, EvaluationDataset
from app.models.dataset_trajectory import DatasetTrajectory
from app.models.dataset_version import DatasetVersion, DatasetVersionEntry
from app.models.evaluation import Evaluation
from app.models.group import Group
from app.models.user import User
from app.services.evaluation import github_dataset_import as gh
from app.services.web_fetch import FetchedBytes, FetchResult
from fastapi import HTTPException

COMMIT = "a" * 40
REPO = gh.Repository("Mhackiori", "STIXnet")

#: A two-report LabelStudio export, as STIXnet's ``Dataset/Annotations.json`` holds them.
ANNOTATIONS = [
    {
        "file_upload": "0a-APT1.txt",
        "data": {"text": "APT1 uses Mimikatz."},
        "annotations": [
            {
                "result": [
                    {"id": "e1", "type": "labels", "value": {"start": 0, "end": 4, "labels": ["intrusion-set"]}},
                    {"id": "e2", "type": "labels", "value": {"start": 10, "end": 18, "labels": ["tool"]}},
                    {"type": "relation", "from_id": "e1", "to_id": "e2", "labels": ["uses"]},
                ]
            }
        ],
    },
    {
        "file_upload": "0b-FIN7.txt",
        "data": {"text": "FIN7 targets retailers."},
        "annotations": [
            {
                "result": [
                    {"id": "e1", "type": "labels", "value": {"start": 0, "end": 4, "labels": ["intrusion-set"]}},
                ]
            }
        ],
    },
]

#: The conversion a person or an agent writes for that export.
SCRIPT = """
tasks = read_json("Dataset/Annotations.json")
entries = []
for task in tasks:
    text = task["data"]["text"]
    objects, ids = [], {}
    for r in task["annotations"][0]["result"]:
        if r["type"] == "labels":
            ids[r["id"]] = f"{r['value']['labels'][0]}--{len(ids) + 1:08d}-0000-4000-8000-000000000000"
            objects.append({"type": r["value"]["labels"][0], "spec_version": "2.1", "id": ids[r["id"]],
                            "name": text[r["value"]["start"]:r["value"]["end"]]})
    name = task["file_upload"].split("-", 1)[1]
    entries.append({
        "input_prompt": "Extract the report as a STIX 2.1 bundle.",
        "expected_answer": {"type": "bundle", "id": "bundle--00000000-0000-4000-8000-000000000001",
                            "objects": objects},
        "description": name,
        "files": [{"filename": name, "content": text}],
    })
print(len(entries), "reports")
write_dataset(entries, name="STIXnet", family="STIX_BUNDLE", description="converted")
"""


@pytest.fixture(autouse=True)
def _local_sandbox(monkeypatch):
    """The conversion runs in the local subprocess sandbox, enabled whatever the
    environment says."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "custom_tool_sandbox", "subprocess")
    monkeypatch.setattr(settings, "disable_code_interpreter", False)


class _Session:
    """The request session of a handler that writes nothing here but commits."""

    async def commit(self) -> None:
        return None


def _response(url: str, status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError("status", request=request, response=httpx.Response(status, request=request))


@pytest.fixture
def github(monkeypatch):
    """GitHub as a dict of URL → body (bytes, JSON-able value, or an HTTP status)."""
    answers: dict[str, object] = {}

    async def fake_fetch(url, *, max_bytes, accept=None, **_kwargs):
        answer = answers.get(url, 404)
        if isinstance(answer, int):
            raise _response(url, answer)
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        if len(body) > max_bytes:
            raise ValueError("Response too large")
        return FetchedBytes(url=url, content=body, content_type="application/json", status_code=200)

    async def fake_stream(url, *, max_bytes, **_kwargs):
        """A raw file streamed under a cap: its start, and whether there was more."""
        answer = answers.get(url, 404)
        if isinstance(answer, int):
            raise _response(url, answer)
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return FetchResult(
            url=url,
            title=None,
            text="",
            content_type="text/plain",
            status_code=200,
            char_count=0,
            body=body[:max_bytes],
            headers={"content-length": str(len(body))},
            body_capped=len(body) > max_bytes,
        )

    monkeypatch.setattr("app.services.web_fetch.fetch_url_bytes", fake_fetch)
    monkeypatch.setattr("app.services.web_fetch.fetch_and_extract", fake_stream)
    return answers


def _repository_answers(github, *, license_id: str | None = "Apache-2.0", ref: str = "main") -> None:
    base = f"{gh.GITHUB_API}/repos/Mhackiori/STIXnet"
    github[base] = {"default_branch": "main", "license": {"spdx_id": license_id} if license_id else None}
    github[f"{base}/commits/{ref}"] = {"sha": COMMIT}
    github[f"{base}/git/trees/{COMMIT}?recursive=1"] = {
        "truncated": False,
        "tree": [
            {"path": "Dataset", "type": "tree"},
            {"path": "Dataset/Annotations.json", "type": "blob", "size": 1000},
            {"path": "README.md", "type": "blob", "size": 10},
        ],
    }
    github[f"{gh.GITHUB_RAW}/Mhackiori/STIXnet/{COMMIT}/Dataset/Annotations.json"] = json.dumps(ANNOTATIONS).encode()


# --- repository names ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Mhackiori/STIXnet",
        "https://github.com/Mhackiori/STIXnet",
        "github.com/Mhackiori/STIXnet.git",
        "https://github.com/Mhackiori/STIXnet/tree/main/Dataset/Data",
    ],
)
def test_a_repository_is_named_by_slug_or_url(text):
    assert gh.parse_repository(text) == REPO


@pytest.mark.parametrize("text", ["", "STIXnet", "a/b/../c", "https://gitlab.com/a/b", "../x", "a b/c"])
def test_anything_else_is_refused(text):
    with pytest.raises(gh.GitHubImportError):
        gh.parse_repository(text)


# --- snapshot and files --------------------------------------------------------


async def test_a_snapshot_pins_the_commit_and_lists_blobs_only(github):
    _repository_answers(github)

    snap = await gh.snapshot(REPO)

    assert snap.ref == "main" and snap.commit == COMMIT and snap.license == "Apache-2.0"
    assert [f.path for f in snap.files] == ["Dataset/Annotations.json", "README.md"]


async def test_a_repository_without_license_says_so(github):
    _repository_answers(github, license_id=None)

    assert (await gh.snapshot(REPO)).license is None


async def test_github_refusals_are_named(github):
    with pytest.raises(gh.GitHubImportError) as missing:
        await gh.snapshot(gh.Repository("nobody", "nothing"))
    assert missing.value.status_code == 404

    github[f"{gh.GITHUB_API}/repos/Mhackiori/STIXnet"] = 403
    with pytest.raises(gh.GitHubImportError) as limited:
        await gh.snapshot(REPO)
    assert limited.value.status_code == 429


async def test_files_are_read_at_the_commit_within_bounds(github, monkeypatch):
    _repository_answers(github)

    files = await gh.read_files(REPO, COMMIT, ["/Dataset/Annotations.json", "Dataset/Annotations.json"])
    assert list(files) == ["Dataset/Annotations.json"]

    with pytest.raises(gh.GitHubImportError):
        await gh.read_files(REPO, COMMIT, ["Dataset/../secrets"])
    with pytest.raises(gh.GitHubImportError):
        await gh.read_files(REPO, "main", ["README.md"])
    monkeypatch.setattr(gh, "MAX_SOURCE_FILES", 1)
    with pytest.raises(gh.GitHubImportError) as too_many:
        await gh.read_files(REPO, COMMIT, ["a", "b"])
    assert too_many.value.status_code == 413


def test_a_preview_tells_text_from_binary():
    assert gh.file_preview("a.txt", b"hello", 5) == {
        "path": "a.txt",
        "size": 5,
        "binary": False,
        "content": "hello",
        "truncated": False,
    }
    assert gh.file_preview("a.bin", b"\x00\x01", 2)["binary"] is True
    assert gh.file_preview("a.txt", b"hel", None, truncated=True)["truncated"] is True


async def test_a_file_larger_than_the_preview_shows_its_start(github):
    raw = f"{gh.GITHUB_RAW}/Mhackiori/STIXnet/{COMMIT}/big.json"
    github[raw] = b"x" * (gh.PREVIEW_BYTES * 3)

    preview = await datasets_api.github_file(repository="Mhackiori/STIXnet", commit=COMMIT, path="big.json", _user=None)

    assert preview["content"] == "x" * gh.PREVIEW_BYTES
    assert (preview["size"], preview["truncated"], preview["binary"]) == (gh.PREVIEW_BYTES * 3, True, False)


async def test_files_over_the_source_budget_are_refused_as_too_large(github, monkeypatch):
    monkeypatch.setattr(gh, "MAX_SOURCE_BYTES", 10)
    github[f"{gh.GITHUB_RAW}/Mhackiori/STIXnet/{COMMIT}/a"] = b"0123456789abc"

    with pytest.raises(gh.GitHubImportError) as too_large:
        await gh.read_files(REPO, COMMIT, ["a"])

    assert too_large.value.status_code == 413


# --- package -------------------------------------------------------------------


def test_a_repository_file_attached_twice_is_stored_once():
    output = {
        "dataset": {"name": "x", "family": "PROSE"},
        "entries": [
            {"input_prompt": "a", "expected_answer": "b", "files": ["docs/r.txt"]},
            {
                "input_prompt": "c",
                "expected_answer": {"k": 1},
                "files": ["docs/r.txt", {"filename": "n.txt", "content": "n"}],
            },
        ],
    }
    manifest, raw = gh.build_package(output, {"docs/r.txt": b"report"}, default_name="d", overrides={"name": "mine"})

    assert manifest["dataset"] == {"name": "mine", "family": "PROSE"}
    assert [e["files"] for e in manifest["entries"]] == [["f0"], ["f0", "f1"]]
    assert manifest["entries"][1]["expected_answer"] == '{"k": 1}'
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert archive.read("files/f0_r.txt") == b"report"
        assert json.loads(archive.read("manifest.json")) == manifest


@pytest.mark.parametrize(
    ("output", "message"),
    [
        ({"entries": []}, "no entries"),
        ({"dataset": {"owner": "x"}, "entries": [{}]}, "Unknown dataset field"),
        ({"entries": [{"answer": "x"}]}, "unknown field"),
        ({"entries": [{"files": ["not/read.txt"]}]}, "did not read"),
        ({"entries": [{"files": [{"filename": "x"}]}]}, "a repository path"),
    ],
)
def test_a_malformed_output_is_refused_with_its_reason(output, message):
    with pytest.raises(gh.GitHubImportError) as refused:
        gh.build_package(output, {}, default_name="d")
    assert message in refused.value.message and refused.value.status_code == 422


# --- conversion in the sandbox -------------------------------------------------


async def test_the_script_reads_the_sources_and_hands_back_the_dataset():
    sources = {"Dataset/Annotations.json": json.dumps(ANNOTATIONS).encode()}

    conversion = await gh.run_conversion(SCRIPT, sources)

    assert conversion.error is None, conversion.error
    assert "2 reports" in conversion.stdout
    manifest, _raw = gh.build_package(conversion.output, sources, default_name="d")
    assert manifest["dataset"]["family"] == "STIX_BUNDLE"
    assert [e["description"] for e in manifest["entries"]] == ["APT1.txt", "FIN7.txt"]
    # What the import would accept, checked by the import's own rules.
    checked = datasets_api.checked_package_manifest(manifest, User(id=uuid.uuid4()))
    assert len(checked.entries_data) == 2


async def test_a_failing_script_returns_its_traceback():
    conversion = await gh.run_conversion("read_text('missing.txt')", {"a.txt": b"a"})

    assert conversion.output is None
    assert "KeyError" in (conversion.error or "")


async def test_a_script_that_fails_after_writing_its_dataset_hands_nothing_back():
    script = SCRIPT + "\nassert False, 'the counts do not add up'\n"

    conversion = await gh.run_conversion(script, {"Dataset/Annotations.json": json.dumps(ANNOTATIONS).encode()})

    assert "the counts do not add up" in (conversion.error or "")
    assert conversion.output is None


async def test_an_import_whose_script_fails_after_writing_creates_nothing(github):
    _repository_answers(github)
    body = GitHubImportRequest(
        repository="Mhackiori/STIXnet",
        commit=COMMIT,
        paths=["Dataset/Annotations.json"],
        code=SCRIPT + "\nraise RuntimeError('a step was skipped')\n",
    )

    with pytest.raises(HTTPException) as refused:
        await datasets_api.github_import_dataset(body=body, user=User(id=uuid.uuid4()), db=_Session(), _ai_gate=None)

    assert refused.value.status_code == 422 and "a step was skipped" in str(refused.value.detail)


async def test_a_script_that_writes_nothing_is_told_how():
    conversion = await gh.run_conversion("print('done')", {"a.txt": b"a"})

    assert conversion.output is None and conversion.error is None
    assert "write_dataset" in conversion.warnings[0]


async def test_a_preview_reports_what_the_import_would_refuse(github):
    _repository_answers(github)
    body = GitHubConversionPreviewRequest(
        repository="Mhackiori/STIXnet",
        commit=COMMIT,
        paths=["Dataset/Annotations.json"],
        code=SCRIPT.replace('family="STIX_BUNDLE"', 'family="NOT_A_FAMILY"'),
    )

    result = await datasets_api.github_preview(body=body, user=User(id=uuid.uuid4()), db=_Session(), _ai_gate=None)

    assert result["error"] is None
    assert "Unknown dataset family" in result["validation_error"]


async def test_a_preview_shows_the_first_entries(github):
    _repository_answers(github)
    body = GitHubConversionPreviewRequest(
        repository="https://github.com/Mhackiori/STIXnet",
        commit=COMMIT,
        paths=["Dataset/Annotations.json"],
        code=SCRIPT,
        preview_entries=1,
    )

    result = await datasets_api.github_preview(body=body, user=User(id=uuid.uuid4()), db=_Session(), _ai_gate=None)

    assert result["validation_error"] is None
    assert result["entry_count"] == 2
    assert [e["files"] for e in result["entries"]] == [["APT1.txt"]]


# --- import --------------------------------------------------------------------

_TABLES = [
    User.__table__,
    Group.__table__,
    Evaluation.__table__,
    Dataset.__table__,
    DatasetTrajectory.__table__,
    DatasetEntry.__table__,
    DatasetVersion.__table__,
    DatasetVersionEntry.__table__,
    EvaluationDataset.__table__,
]


@pytest.mark.integration
async def test_an_import_records_where_the_dataset_came_from(github, monkeypatch):
    from tests.scratch_database import scratch_database

    async def _no_audit(*_a, **_k):
        return None

    monkeypatch.setattr(datasets_api, "log_audit", _no_audit)
    _repository_answers(github, license_id=None)
    # No file attached: this database has no file_attachments table.
    code = SCRIPT.replace('"files": [{"filename": name, "content": text}],', "")
    body = GitHubImportRequest(
        repository="Mhackiori/STIXnet",
        commit=COMMIT,
        ref="main",
        paths=["Dataset/Annotations.json"],
        code=code,
    )
    async with contextlib.AsyncExitStack() as stack:
        db = await stack.enter_async_context(scratch_database("ghds", tables=_TABLES))
        async with db.sessions() as session:
            admin = User(email="a@x.io", full_name="Admin", hashed_password="x", role="admin")
            session.add(admin)
            await session.commit()

            created = await datasets_api.github_import_dataset(body=body, user=admin, db=session, _ai_gate=None)

    assert created["name"] == "STIXnet" and created["family"] == "STIX_BUNDLE"
    assert len(created["entries"]) == 2 and created["current_version"] == 1
    assert created["import_source"] == {
        "kind": "github",
        "repository": "Mhackiori/STIXnet",
        "ref": "main",
        "commit": COMMIT,
        "paths": ["Dataset/Annotations.json"],
        "license": None,
        "script": code,
    }


async def test_an_import_whose_script_fails_creates_nothing(github):
    _repository_answers(github)
    body = GitHubImportRequest(
        repository="Mhackiori/STIXnet",
        commit=COMMIT,
        paths=["Dataset/Annotations.json"],
        code="raise SystemExit(3)",
    )

    with pytest.raises(HTTPException) as refused:
        await datasets_api.github_import_dataset(body=body, user=User(id=uuid.uuid4()), db=_Session(), _ai_gate=None)

    assert refused.value.status_code == 422


async def test_a_conversion_is_refused_before_any_read_while_the_code_interpreter_is_off(github, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "disable_code_interpreter", True)
    # No answer is set up: a read from GitHub would be a 404, not this refusal.
    body = GitHubConversionPreviewRequest(
        repository="Mhackiori/STIXnet", commit=COMMIT, paths=["Dataset/Annotations.json"], code=SCRIPT
    )

    with pytest.raises(HTTPException) as refused:
        await datasets_api.github_preview(body=body, user=User(id=uuid.uuid4()), db=_Session(), _ai_gate=None)

    assert refused.value.status_code == 409 and "code interpreter is off" in str(refused.value.detail)
