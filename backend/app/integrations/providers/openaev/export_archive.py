# SPDX-License-Identifier: Apache-2.0

"""Read and rewrite the scenario JSON of an OpenAEV scenario export, in memory.

What is changed in it belongs to the callers: :mod:`export_personal_data` for every
export, :mod:`export_targets` for one that will be published. Every other member of the
archive, and every member's ``ZipInfo`` (comment included), is kept; an archive in which
nothing changed is returned as it came.
"""

from __future__ import annotations

import json
import zipfile
from collections.abc import Callable
from io import BytesIO
from typing import Any

from app.core.archive_reading import ArchiveBudget, ArchiveTooLargeError

#: The zip comment OpenAEV gives the scenario JSON member of an export.
SCENARIO_COMMENT = b"Scenario"

#: What the archive's members may expand to in all, and the scenario JSON alone.
_MAX_EXPANDED_BYTES = 256 * 1024 * 1024
_MAX_SCENARIO_JSON_BYTES = 32 * 1024 * 1024


class ExportArchiveError(ValueError):
    """The export, or a part of its scenario, cannot be read: it is never delivered as is."""


def compact_json(value: Any) -> str:
    """JSON as Jackson writes it: compact, non-ASCII text as it is."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def object_list(holder: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The objects of the list ``holder[key]``, none when it is absent."""
    value = holder.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ExportArchiveError(f"{key} is not a list of objects")
    return value


class OpenedObjects:
    """The objects an export may hold as JSON text: read as objects, then written back as text."""

    def __init__(self) -> None:
        self._texts: list[tuple[dict[str, Any], str, dict[str, Any], str]] = []

    def read(self, holder: dict[str, Any], key: str) -> dict[str, Any] | None:
        """The object ``holder[key]``, or None when it holds nothing."""
        value = holder.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        found = value
        if isinstance(value, str):
            try:
                found = json.loads(value)
            except (ValueError, RecursionError):
                raise ExportArchiveError(f"{key} is not readable JSON") from None
        if not isinstance(found, dict):
            raise ExportArchiveError(f"{key} is not an object")
        if isinstance(value, str):
            self._texts.append((holder, key, found, compact_json(found)))
        return found

    def write_back(self) -> None:
        """Write each changed object back as text, the innermost first."""
        for holder, key, found, before in reversed(self._texts):
            after = compact_json(found)
            if after != before:
                holder[key] = after


def _scenario_member(infos: list[zipfile.ZipInfo]) -> zipfile.ZipInfo:
    commented = [info for info in infos if info.comment == SCENARIO_COMMENT]
    if len(commented) == 1:
        return commented[0]
    if not commented:
        jsons = [info for info in infos if info.filename.lower().endswith(".json") and not info.is_dir()]
        if len(jsons) == 1:
            return jsons[0]
    raise ExportArchiveError("the export holds no single scenario JSON member")


def rewrite_export(data: bytes, change: Callable[[dict[str, Any]], bool]) -> bytes:
    """*data*, a scenario export archive, with *change* applied to its scenario JSON in place.

    *change* says whether it changed anything: *data* itself is returned when it did not.
    Synchronous and CPU-bound (decompression): an async caller runs it with
    ``asyncio.to_thread``. ``ExportArchiveError`` when the archive or its scenario JSON
    cannot be read: the export is then never delivered as is.
    """
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            infos = archive.infolist()
            member = _scenario_member(infos)
            budget = ArchiveBudget(_MAX_EXPANDED_BYTES)
            raw = budget.read(archive, member, max_member=_MAX_SCENARIO_JSON_BYTES)
            scenario = json.loads(raw.decode("utf-8"))
            if not isinstance(scenario, dict):
                raise ExportArchiveError("the scenario JSON is not an object")
            if not change(scenario):
                return data
            rewritten = compact_json(scenario).encode("utf-8")
            members = [(info, rewritten if info is member else budget.read(archive, info)) for info in infos]
            comment = archive.comment
    except ExportArchiveError:
        raise
    except ArchiveTooLargeError:
        raise ExportArchiveError("the export expands past what can be read in memory") from None
    except (zipfile.BadZipFile, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ExportArchiveError("the export is not a readable scenario archive") from None
    out = BytesIO()
    with zipfile.ZipFile(out, "w") as rebuilt:
        rebuilt.comment = comment
        for info, content in members:
            # writestr(info, ...) keeps the member's name, date, comment, attributes and
            # compression; only its sizes and CRC are recomputed.
            rebuilt.writestr(info, content)
    return out.getvalue()
