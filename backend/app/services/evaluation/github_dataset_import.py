# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""Import an evaluation dataset from a GitHub repository (#3420).

A research dataset on GitHub has its own layout and format (LabelStudio, BRAT,
CoNLL, doccano, one text file per document...): no generic parser covers them, and a
converter per repository in the platform is the vendor logic invariant 18 forbids. The
conversion is therefore a script, written for the repository (by a person or an agent)
and run in the code interpreter's sandbox, never in the backend process:

1. :func:`snapshot` reads the repository at one commit: its tree, default branch and
   license, through GitHub's public API. Every later read names that commit, so an
   import can be reproduced.
2. :func:`read_files` reads the files the conversion needs (raw, bounded).
3. :func:`run_conversion` mounts them as one archive and runs the script after
   :data:`PRELUDE`, which gives it ``list_files``, ``read_text``, ``read_json``,
   ``read_bytes`` and ``write_dataset``. The script writes ``dataset.json``:
   ``{"dataset": {...}, "entries": [...]}``.
4. :func:`build_package` turns that output into a ``filigran-dataset-v1`` package,
   which the dataset import validates and stores like any ZIP import: one rule for what
   a dataset may hold, whatever its source.

The dataset keeps where it came from (:func:`import_source`): repository, commit, the
files read and the script, so it can be read, checked and run again.

Every outbound request goes through ``web_fetch.fetch_url_bytes`` (the SSRF policy, a
byte ceiling); the hosts are GitHub's own. Unauthenticated: GitHub allows 60 API requests
an hour per address, and a snapshot costs three.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
import json
import re
import uuid
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"

#: The source files one conversion reads, and their bytes in all: the archive they are
#: mounted as stays under the sandbox's 64 MB of input.
MAX_SOURCE_FILES = 200
MAX_SOURCE_BYTES = 48 * 1024 * 1024
#: The bytes of one API answer (a large repository's tree included).
MAX_API_BYTES = 16 * 1024 * 1024
#: What a file preview shows of a file.
PREVIEW_BYTES = 64 * 1024
#: The conversion's time in the sandbox.
CONVERSION_TIMEOUT = 300
#: The entries one conversion may produce (the Hugging Face import's ceiling).
MAX_ENTRIES = 500_000

#: The tools an agent imports a dataset with, in wiring order: the built-in wiring table
#: (``services/builtin_tool_wiring.py``) and the builder (``github_dataset_tools.py``) read them here.
DATASET_IMPORT_TOOLS: tuple[str, ...] = (
    "inspect_github_repository",
    "read_github_file",
    "preview_github_dataset_conversion",
    "import_github_dataset",
)

SOURCE_ARCHIVE = "source.zip"
DATASET_FILE = "dataset.json"
#: The fields of the script's ``dataset`` and of each entry that reach the package.
DATASET_FIELDS = ("name", "description", "evaluation_instructions", "family", "label_vocabulary", "output_schema")
ENTRY_FIELDS = ("input_prompt", "expected_answer", "evaluation_prompt", "description", "output_schema", "files")

_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_GITHUB_URL = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([^/\s]+)/([^/\s#?]+)", re.IGNORECASE)

#: Run before the conversion script: the source files as a read-only archive, and the one
#: way to hand the dataset back. Kept short: the script's author reads it in the docs.
PRELUDE = f'''\
import json as _xtm_json
import zipfile as _xtm_zipfile

_XTM_SOURCE = _xtm_zipfile.ZipFile("attachments/{SOURCE_ARCHIVE}")


def list_files(prefix=""):
    """The repository paths read for this conversion, under *prefix*."""
    return sorted(name for name in _XTM_SOURCE.namelist() if name.startswith(prefix))


def read_bytes(path):
    return _XTM_SOURCE.read(path)


def read_text(path, encoding="utf-8"):
    return read_bytes(path).decode(encoding)


def read_json(path):
    return _xtm_json.loads(read_text(path))


def write_dataset(entries, **dataset):
    """Hand the dataset back: *entries* (input_prompt, expected_answer, description,
    evaluation_prompt, output_schema, files) and the dataset's own fields (name,
    description, evaluation_instructions, family, label_vocabulary, output_schema)."""
    with open("{DATASET_FILE}", "w", encoding="utf-8") as handle:
        _xtm_json.dump({{"dataset": dataset, "entries": list(entries)}}, handle, ensure_ascii=False)

'''


class GitHubImportError(Exception):
    """A refusal to show the caller: *status_code* is the HTTP status it maps to."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class Repository:
    owner: str
    name: str

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True, slots=True)
class TreeFile:
    path: str
    size: int


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A repository at one commit."""

    repository: Repository
    ref: str
    commit: str
    default_branch: str
    #: The SPDX id GitHub detected, ``None`` when the repository states no license.
    license: str | None
    files: list[TreeFile]
    #: GitHub cut the tree (a very large repository): some files are not listed.
    truncated: bool


@dataclass(slots=True)
class Conversion:
    """One run of a conversion script."""

    stdout: str
    stderr: str
    #: The traceback when the script failed, else ``None``.
    error: str | None
    #: The parsed ``dataset.json``, ``None`` when the script wrote none.
    output: dict[str, Any] | None
    warnings: list[str] = field(default_factory=list)


def parse_repository(text: str) -> Repository:
    """``owner/name`` or a github.com URL (a ``.git`` suffix or a path after it is fine)."""
    value = (text or "").strip()
    match = _GITHUB_URL.match(value)
    owner, name = match.groups() if match else [*value.split("/", 1), ""][:2]
    name = name.removesuffix(".git")
    if not (_NAME.match(owner) and _NAME.match(name)) or owner in {".", ".."} or name in {".", ".."}:
        raise GitHubImportError("Name the repository as owner/name or by its github.com URL.")
    return Repository(owner, name)


def _source_error(exc: Exception, what: str) -> GitHubImportError:
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 404:
            return GitHubImportError(f"GitHub has no {what} (or it is private).", 404)
        if status in (403, 429):
            return GitHubImportError("GitHub refused the request: its rate limit is reached, try again later.", 429)
        return GitHubImportError(f"GitHub answered {status} for the {what}.", 502)
    if isinstance(exc, ValueError):
        return GitHubImportError(f"The {what} could not be read: {exc}", 413 if "large" in str(exc).lower() else 400)
    return GitHubImportError(f"GitHub could not be reached for the {what}.", 502)


async def _get(url: str, *, max_bytes: int, what: str, accept: str | None = None) -> bytes:
    from app.services.web_fetch import fetch_url_bytes

    try:
        return (await fetch_url_bytes(url, max_bytes=max_bytes, accept=accept)).content
    except (httpx.HTTPError, ValueError) as exc:
        raise _source_error(exc, what) from exc


async def _get_json(url: str, *, what: str) -> Any:
    raw = await _get(url, max_bytes=MAX_API_BYTES, what=what, accept="application/vnd.github+json")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise GitHubImportError(f"GitHub's answer for the {what} is not JSON.", 502) from exc


def _api_base(repository: Repository) -> str:
    return f"{GITHUB_API}/repos/{quote(repository.owner)}/{quote(repository.name)}"


async def repository_info(repository: Repository) -> tuple[str, str | None]:
    """The repository's default branch and the SPDX id of the license GitHub detected
    (``None`` when it states none)."""
    info = await _get_json(_api_base(repository), what=f"repository {repository.slug}")
    license_info = info.get("license") or {}
    spdx = license_info.get("spdx_id") if isinstance(license_info, Mapping) else None
    return str(info.get("default_branch") or ""), (spdx if spdx and spdx != "NOASSERTION" else None)


async def snapshot(repository: Repository, ref: str | None = None) -> Snapshot:
    """The repository at *ref* (its default branch when none): commit, license, files."""
    base = _api_base(repository)
    default_branch, license_id = await repository_info(repository)
    target = (ref or "").strip() or default_branch
    if not target:
        raise GitHubImportError("The repository has no default branch: name a branch, tag or commit.")
    commit = await _get_json(f"{base}/commits/{quote(target, safe='')}", what=f"ref {target!r}")
    sha = str(commit.get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise GitHubImportError(f"GitHub gave no commit for {target!r}.", 502)
    tree = await _get_json(f"{base}/git/trees/{sha}?recursive=1", what=f"tree of {sha[:12]}")
    files = [
        TreeFile(str(item["path"]), int(item.get("size") or 0))
        for item in tree.get("tree") or []
        if item.get("type") == "blob" and isinstance(item.get("path"), str)
    ]
    return Snapshot(
        repository=repository,
        ref=target,
        commit=sha,
        default_branch=default_branch,
        license=license_id,
        files=sorted(files, key=lambda f: f.path),
        truncated=bool(tree.get("truncated")),
    )


def _raw_url(repository: Repository, commit: str, path: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise GitHubImportError("Name the commit by its full SHA, as the repository snapshot gives it.")
    clean = path.strip("/")
    if not clean or any(part in {"", ".", ".."} for part in clean.split("/")):
        raise GitHubImportError(f"Not a file path of the repository: {path!r}.")
    return f"{GITHUB_RAW}/{quote(repository.owner)}/{quote(repository.name)}/{commit}/{quote(clean)}"


@dataclass(frozen=True)
class FileStart:
    """At most the first ``max_bytes`` of a repository file."""

    content: bytes
    #: Reading stopped at ``max_bytes``: the file is longer.
    capped: bool
    #: The file's size, when GitHub declared it.
    size: int | None


async def read_file(repository: Repository, commit: str, path: str, *, max_bytes: int) -> FileStart:
    """The file's first *max_bytes* bytes, streamed: a longer file is cut, never refused."""
    from app.services.web_fetch import fetch_and_extract

    url = _raw_url(repository, commit, path)
    try:
        fetched = await fetch_and_extract(url, max_bytes=max_bytes, use_trafilatura=False)
    except (httpx.HTTPError, ValueError) as exc:
        raise _source_error(exc, f"file {path!r}") from exc
    declared = fetched.headers.get("content-length", "")
    size = int(declared) if declared.isdigit() else None
    if size is None and not fetched.body_capped:
        size = len(fetched.body)
    return FileStart(content=fetched.body, capped=fetched.body_capped, size=size)


def file_preview(path: str, data: bytes, size: int | None, *, truncated: bool = False) -> dict[str, Any]:
    """What a person reads of a file: its start as text, or that it is binary. *size* is
    ``None`` when unknown; *truncated* says *data* is only the file's start."""
    head = data[:PREVIEW_BYTES]
    binary = b"\x00" in head[:8192]
    text = None
    if not binary:
        try:
            text = head.decode("utf-8")
        except UnicodeDecodeError as exc:
            # A cut multi-byte character at the edge is still text.
            text = head[: exc.start].decode("utf-8") if exc.start >= len(head) - 3 else None
            binary = text is None
    truncated = truncated or len(data) > len(head) or (size is not None and size > len(head))
    return {"path": path, "size": size, "binary": binary, "content": text, "truncated": truncated}


async def read_files(repository: Repository, commit: str, paths: Sequence[str]) -> dict[str, bytes]:
    """The files a conversion reads, in the order given, within :data:`MAX_SOURCE_FILES`
    and :data:`MAX_SOURCE_BYTES`."""
    unique = list(dict.fromkeys(p.strip("/") for p in paths if p and p.strip("/")))
    if not unique:
        raise GitHubImportError("Choose the repository files the conversion reads.")
    if len(unique) > MAX_SOURCE_FILES:
        raise GitHubImportError(f"A conversion reads at most {MAX_SOURCE_FILES} files ({len(unique)} chosen).", 413)
    for path in unique:
        _raw_url(repository, commit, path)
    gate = asyncio.Semaphore(8)
    budget = {"left": MAX_SOURCE_BYTES}

    async def one(path: str) -> bytes:
        async with gate:
            start = await read_file(repository, commit, path, max_bytes=max(1, budget["left"]))
            budget["left"] -= len(start.content)
            if start.capped or budget["left"] < 0:
                raise GitHubImportError(
                    f"The chosen files exceed {MAX_SOURCE_BYTES // 2**20} MB in all: choose fewer.", 413
                )
            return start.content

    contents = await asyncio.gather(*(one(path) for path in unique))
    return dict(zip(unique, contents, strict=True))


def source_archive(sources: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in sources.items():
            archive.writestr(path, data)
    return buffer.getvalue()


def require_code_interpreter() -> None:
    """Refuse a conversion while the code interpreter is off, before any file is read
    from GitHub: the script runs in its sandbox."""
    from app.core.security_options import security_option

    if security_option("disable_code_interpreter"):
        raise GitHubImportError(
            "The code interpreter is off: the conversion runs in its sandbox. "
            "An administrator turns it on in the security options.",
            409,
        )


async def run_conversion(
    code: str,
    sources: Mapping[str, bytes],
    *,
    user_id: uuid.UUID | None = None,
    db: AsyncSession | None = None,
) -> Conversion:
    """Run *code* after :data:`PRELUDE` in the code interpreter's sandbox, the sources
    mounted as one archive."""
    from app.services.code_interpreter import execute_python

    if not (code or "").strip():
        raise GitHubImportError("Write the conversion script.")
    try:
        result = await execute_python(
            PRELUDE + "\n" + code,
            timeout=CONVERSION_TIMEOUT,
            user_id=user_id,
            quota_user_id=user_id,
            db=db,
            input_files=[(SOURCE_ARCHIVE, source_archive(sources))],
        )
    except RuntimeError as exc:
        # The sandbox is off, or refused the run (its quota): not the script's fault.
        raise GitHubImportError(str(exc), 409) from exc
    conversion = Conversion(
        stdout=str(result.get("stdout") or ""),
        stderr=str(result.get("stderr") or ""),
        error=result.get("error") or None,
        output=None,
    )
    if conversion.error is not None:
        # A script that failed after write_dataset leaves a dataset its own checks did not
        # pass (an assertion on the counts, a step not run): never one to preview or import.
        return conversion
    written = next((f for f in result.get("output_files") or [] if f.get("filename") == DATASET_FILE), None)
    if written is None:
        conversion.warnings.append(
            f"The script wrote no {DATASET_FILE} (or one over 15 MB): call write_dataset(entries, ...)."
        )
        return conversion
    try:
        parsed = json.loads(base64.b64decode(written["data_base64"]))
    except (binascii.Error, ValueError, KeyError):
        conversion.warnings.append(f"{DATASET_FILE} is not JSON.")
        return conversion
    if not isinstance(parsed, dict):
        conversion.warnings.append(f"{DATASET_FILE} is not an object.")
        return conversion
    conversion.output = parsed
    return conversion


def _text(value: object, where: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        # An expected answer is often a structure (a STIX bundle): stored as its JSON.
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    raise GitHubImportError(f"{where} must be text.", 422)


def build_package(
    output: Mapping[str, Any],
    sources: Mapping[str, bytes],
    *,
    default_name: str,
    overrides: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], bytes]:
    """The ``filigran-dataset-v1`` manifest and ZIP of a conversion's output.

    An entry's ``files`` name repository files the conversion read (by path) or hold
    a file the script made (``{"filename", "content"[, "content_type"]}``, text). A
    repository file attached to several entries is stored once. Values are checked
    for shape only: the dataset import validates them as it validates any package.
    """
    dataset = output.get("dataset") or {}
    entries = output.get("entries")
    if not isinstance(dataset, Mapping):
        raise GitHubImportError("The dataset's fields must be an object.", 422)
    if not isinstance(entries, list) or not entries:
        raise GitHubImportError("The conversion produced no entries.", 422)
    if len(entries) > MAX_ENTRIES:
        raise GitHubImportError(f"The conversion produced {len(entries)} entries; at most {MAX_ENTRIES}.", 413)
    unknown = sorted(set(dataset) - set(DATASET_FIELDS))
    if unknown:
        raise GitHubImportError(f"Unknown dataset field(s): {', '.join(unknown)}.", 422)

    meta = {key: dataset[key] for key in DATASET_FIELDS if dataset.get(key) is not None}
    meta.setdefault("name", default_name)
    # What the person importing decides (a name, read-only) wins over the script.
    meta.update({key: value for key, value in (overrides or {}).items() if value is not None})
    members: dict[str, bytes] = {}
    files: list[dict[str, Any]] = []
    file_ids: dict[object, str] = {}

    def add_file(key: object, filename: str, data: bytes, content_type: str) -> str:
        if key in file_ids:
            return file_ids[key]
        fid = f"f{len(files)}"
        safe = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", "_", filename)[-180:] or "file"
        path = f"files/{fid}_{safe}"
        members[path] = data
        files.append(
            {
                "id": fid,
                "filename": safe,
                "content_type": content_type,
                "size": len(data),
                "sha256": _sha256(data),
                "path": path,
            }
        )
        file_ids[key] = fid
        return fid

    manifest_entries = []
    for index, entry in enumerate(entries):
        where = f"Entry {index}"
        if not isinstance(entry, Mapping):
            raise GitHubImportError(f"{where} must be an object.", 422)
        unknown = sorted(set(entry) - set(ENTRY_FIELDS))
        if unknown:
            raise GitHubImportError(f"{where}: unknown field(s) {', '.join(unknown)}.", 422)
        item: dict[str, Any] = {"position": index}
        for key in ("input_prompt", "expected_answer", "evaluation_prompt", "description"):
            value = _text(entry.get(key), f"{where} {key}")
            if value is not None:
                item[key] = value
        item.setdefault("expected_answer", "")
        if entry.get("output_schema") is not None:
            item["output_schema"] = entry["output_schema"]
        attached = []
        for ref in entry.get("files") or []:
            if isinstance(ref, str):
                path = ref.strip("/")
                if path not in sources:
                    raise GitHubImportError(f"{where} attaches {ref!r}, a file the conversion did not read.", 422)
                attached.append(add_file(("source", path), path.rsplit("/", 1)[-1], sources[path], _content_type(path)))
            elif (
                isinstance(ref, Mapping)
                and isinstance(ref.get("filename"), str)
                and isinstance(ref.get("content"), str)
            ):
                data = ref["content"].encode("utf-8")
                attached.append(
                    add_file(
                        ("made", index, len(attached)),
                        ref["filename"],
                        data,
                        str(ref.get("content_type") or _content_type(ref["filename"])),
                    )
                )
            else:
                raise GitHubImportError(f'{where}: a file is a repository path or {{"filename", "content"}}.', 422)
        if attached:
            item["files"] = attached
        manifest_entries.append(item)

    manifest = {
        "format": "filigran-dataset-v1",
        "version": 2,
        "dataset": meta,
        "entries": manifest_entries,
        "files": files,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        for path, data in members.items():
            archive.writestr(path, data)
    return manifest, buffer.getvalue()


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _content_type(name: str) -> str:
    import mimetypes

    return mimetypes.guess_type(name)[0] or (
        "text/plain" if "." not in name.rsplit("/", 1)[-1] else "application/octet-stream"
    )


def import_source(
    repository: Repository, *, commit: str, ref: str | None, paths: Sequence[str], code: str, license_id: str | None
) -> dict[str, Any]:
    """Where an imported dataset came from: enough to read, check and run it again."""
    return {
        "kind": "github",
        "repository": repository.slug,
        "ref": ref or commit,
        "commit": commit,
        "paths": list(dict.fromkeys(paths)),
        "license": license_id,
        "script": code,
    }
