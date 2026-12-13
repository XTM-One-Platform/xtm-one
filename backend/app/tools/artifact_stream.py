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

"""Chat artifacts: a text file an agent writes, shown live in the chat's panel.

The file tools are the declaration (#5194): ``generate_file`` of a text format
creates an artifact, ``edit_file_content`` on it adds a version, and the file
store with its revisions is the artifact store. Nothing new is asked of the
model and nothing is added to its prompt.

What this module adds is the live part. A provider streams a tool call's
arguments as JSON fragments (Anthropic ``input_json_delta``, the OpenAI
``tool_calls`` deltas); :class:`ArtifactStreamTracker` reads the ``filename``,
``file_tag`` and ``content`` string fields of a ``generate_file`` call out of
those fragments as they arrive and hands throttled ``artifact_progress``
events to the chat stream, so the panel opens and fills while the model
writes.

Only a file handed to the user opens the panel (#5260): a ``generate_file``
call whose ``file_tag`` is ``download_file``. A working file (the default
``file_tag``), the code ``code_interpreter`` runs and the files it writes are
internal: they stay cards in the message, opened on the user's click.

Each event carries the text added since the previous one (``offset`` +
``append``), never the whole text again: a 400 KB artifact costs its own size
on the stream, not its size times the number of redraws.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

#: The tool whose streamed input is an artifact being written.
ARTIFACT_TOOL = "generate_file"

#: The tool_progress event the chat panel follows.
ARTIFACT_PROGRESS_EVENT = "artifact_progress"

#: The tools whose input is a document the user watches being written: a
#: provider that buffers a tool parameter before streaming it (Anthropic, unless
#: the tool sets ``eager_input_streaming``) is asked to stream these as the
#: model writes them. Set on the tool definition whatever the call, never only
#: when a panel follows it: the definitions are part of the cached prompt prefix,
#: and a flag that came and went would cost a cache write per turn (#5248).
STREAMED_INPUT_TOOLS: frozenset[str] = frozenset({"generate_file", "edit_file_content"})

#: The string fields the tracker reads out of each followed tool's input.
#: ``generate_file`` writes an artifact, shown only for a ``download_file``
#: (#5260); ``edit_file_content`` marks the artifact it changes as updating,
#: which the panel shows only when that artifact is on screen (#5248).
_FOLLOWED_FIELDS: dict[str, frozenset[str]] = {
    ARTIFACT_TOOL: frozenset({"filename", "content", "encoding", "file_tag"}),
    "edit_file_content": frozenset({"file_id"}),
}

#: The ``file_tag`` of a file handed to the user: the only file that opens the
#: panel by itself (#5260). Absent or ``working_file``: an internal file.
USER_FILE_TAG = "download_file"

#: ``kind`` of a progress event that is not an artifact's own text: an edit
#: running on an artifact (``updating``, keyed by the ``file`` the call names:
#: an id or a file name).
UPDATING_KIND = "updating"

#: The tool event a file tool emits when it stored a text file the panel shows
#: as an artifact version: ``file_id``, ``filename``, ``language``, ``size``.
#: The text is fetched by the panel from the file, never carried on the frame.
ARTIFACT_SAVED_EVENT = "artifact_saved"

#: The tool event ``edit_file_content`` emits when it returns WITHOUT storing a
#: revision (an error, a ``find`` that does not match, "No change"): ``file``,
#: the id or name the call named, as on its ``updating`` frames. The panel ends
#: the Updating state it set, which only a stored version ends otherwise.
ARTIFACT_EDIT_ENDED_EVENT = "artifact_edit_ended"

#: The text formats shown as an artifact, by extension, with the language the
#: panel renders them in. Images, PDF, DOCX, decks, videos and reports keep
#: their own preview.
ARTIFACT_LANGUAGES: dict[str, str] = {
    "md": "markdown",
    "markdown": "markdown",
    "html": "html",
    "htm": "html",
    "txt": "text",
    "log": "log",
    "csv": "csv",
    "tsv": "csv",
    "json": "json",
    "jsonl": "json",
    "yaml": "yaml",
    "yml": "yaml",
    "xml": "xml",
    "py": "python",
    "js": "javascript",
    "ts": "typescript",
    "sh": "shell",
    "sql": "sql",
    "sigma": "sigma",
    "kql": "kql",
    "spl": "spl",
    "yar": "yara",
    "yara": "yara",
    "rules": "suricata",
    "suricata": "suricata",
    "snort": "suricata",
    "eql": "eql",
}

#: The largest artifact the panel shows live (characters); past it the panel
#: says the artifact is too large to follow and the file card stays.
ARTIFACT_MAX_CHARS = 400_000

#: The least time between two progress events of one call: the panel redraws
#: at most this often, the stream is never flooded by 7-byte deltas.
PROGRESS_INTERVAL_S = 0.25

ProgressSink = Callable[[dict[str, Any]], Awaitable[None]]

#: What a provider reports each streamed tool-call argument fragment to:
#: ``(call_id, tool_name, fragment)``.
ToolCallDeltaSink = Callable[[str, str, str], Awaitable[None]]

logger = logging.getLogger(__name__)

#: Bound by the agent loop around one streamed model call. A ContextVar, not a
#: provider kwarg: the failover wrapper hands its kwargs to every provider and
#: SDK, and a provider that does not stream tool input simply never reads it.
_tool_call_delta_sink: ContextVar[ToolCallDeltaSink | None] = ContextVar("tool_call_delta_sink", default=None)


def bind_tool_call_delta_sink(sink: ToolCallDeltaSink | None) -> Token:
    """Bind *sink* for the model call that follows; reset with the token."""
    return _tool_call_delta_sink.set(sink)


def reset_tool_call_delta_sink(token: Token) -> None:
    _tool_call_delta_sink.reset(token)


def tool_call_deltas_wanted() -> bool:
    """Whether a sink is bound: a provider skips the bookkeeping otherwise."""
    return _tool_call_delta_sink.get() is not None


async def report_tool_call_delta(call_id: str, name: str, fragment: str) -> None:
    """Hand one argument fragment to the bound sink; never raises.

    A live preview is never worth failing the model call it follows.
    """
    sink = _tool_call_delta_sink.get()
    if sink is None or not fragment:
        return
    try:
        await sink(call_id, name, fragment)
    except Exception:  # a preview never fails the call
        logger.warning("artifact preview: a tool-call fragment was not delivered", exc_info=True)


async def report_artifact_saved(file_id: object, filename: str | None, size: int) -> None:
    """Tell the chat panel a tool stored *filename* as a text artifact version.

    A no-op for a file that is no artifact (an image, a PDF) and outside a
    loop with a consumer; never raises (``emit_tool_event``). The panel opens
    the version at once instead of waiting for the reply's file card (#5248).
    """
    language = artifact_language(filename)
    if language is None or size > ARTIFACT_MAX_CHARS:
        return
    from app.tools.tool_events import emit_tool_event

    await emit_tool_event(ARTIFACT_SAVED_EVENT, file_id=str(file_id), filename=filename, language=language, size=size)


async def report_artifact_edit_ended(file: object) -> None:
    """Tell the chat panel an edit of *file* returned without a new version.

    Every exit of ``edit_file_content`` that stores nothing calls it, so an
    Updating state never outlives its call; never raises (``emit_tool_event``).
    """
    name = str(file or "").strip()
    if not name:
        return
    from app.tools.tool_events import emit_tool_event

    await emit_tool_event(ARTIFACT_EDIT_ENDED_EVENT, file=name)


def artifact_language(filename: str | None) -> str | None:
    """The panel language of *filename*, ``None`` when it is no artifact."""
    if not filename:
        return None
    suffix = PurePosixPath(filename.strip()).suffix.lower().lstrip(".")
    return ARTIFACT_LANGUAGES.get(suffix)


class _JsonStringFields:
    """Reads top-level string fields of a JSON object fed in fragments.

    A small state machine, not a parser of the whole document: it follows the
    object's top level only, decodes the escapes of the string values it is
    asked for, and keeps a value's text so far while the value is still open,
    so a caller sees ``content`` grow before its closing quote arrives. Any
    other value (a number, a nested object) is skipped by depth.
    """

    def __init__(self, wanted: frozenset[str], *, cap: int | None = None) -> None:
        self._wanted = wanted
        # A wanted value keeps at most *cap* characters: past it the rest is
        # only counted, so a value of any size costs bounded memory and time.
        self._cap = cap
        # The closed values (capped); the open one lives in _buf until it closes.
        self.values: dict[str, str] = {}
        self._lengths: dict[str, int] = {}
        self._dropped = 0
        # Keys whose string value saw its closing quote: until then the value
        # may be a prefix of the real one (a file name cut after "data.js").
        self.closed: set[str] = set()
        self._state = "start"  # start, key_or_end, key, colon, value, string, skip, comma
        self._depth = 0
        self._key: list[str] = []
        self._current_key = ""
        self._buf: list[str] = []
        self._escape = ""
        self._skip_in_string = False
        self._skip_escape = False

    def feed(self, chunk: str) -> None:
        for ch in chunk:
            self._step(ch)

    def _open_key(self) -> str | None:
        if self._state == "string" and self._current_key in self._wanted:
            return self._current_key
        return None

    def length(self, key: str) -> int:
        """The characters of *key*'s value so far, those past the cap included."""
        if key == self._open_key():
            return len(self._buf) + self._dropped
        return self._lengths.get(key, 0)

    def text(self, key: str, start: int = 0) -> str:
        """*key*'s value so far from *start* (kept characters only).

        Joins only the characters asked for: reading the new tail of a growing
        value costs the tail, never the whole value again.
        """
        if key == self._open_key():
            return "".join(self._buf[start:])
        return self.values.get(key, "")[start:]

    def _step(self, ch: str) -> None:
        state = self._state
        if state == "start":
            if ch == "{":
                self._state = "key_or_end"
        elif state == "key_or_end":
            if ch == '"':
                self._key = []
                self._state = "key"
        elif state == "key":
            if ch == '"':
                self._current_key = "".join(self._key)
                self._state = "colon"
            else:
                self._key.append(ch)
        elif state == "colon":
            if ch == ":":
                self._state = "value"
        elif state == "value":
            if ch.isspace():
                return
            if ch == '"':
                self._buf = []
                self._dropped = 0
                self._escape = ""
                self._state = "string"
            else:
                self._depth = 0
                self._skip_in_string = False
                self._state = "skip"
                self._skip(ch)
        elif state == "string":
            self._string(ch)
        elif state == "skip":
            self._skip(ch)
        elif state == "comma" and ch == ",":
            self._state = "key_or_end"

    def _string(self, ch: str) -> None:
        if self._escape:
            self._escape += ch
            if self._escape.startswith("\\u"):
                if len(self._escape) < 6:
                    return
                with contextlib.suppress(ValueError):
                    self._keep(chr(int(self._escape[2:], 16)))
            else:
                self._keep({"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}.get(ch, ch))
            self._escape = ""
        elif ch == "\\":
            self._escape = "\\"
        elif ch == '"':
            key = self._current_key
            if key in self._wanted:
                self.values[key] = "".join(self._buf)
                self._lengths[key] = len(self._buf) + self._dropped
                self.closed.add(key)
            self._buf = []
            self._dropped = 0
            self._state = "comma"
        else:
            self._keep(ch)

    def _keep(self, ch: str) -> None:
        if self._current_key not in self._wanted:
            return  # a value nobody asked for is never kept
        if self._cap is not None and len(self._buf) >= self._cap:
            self._dropped += 1
        else:
            self._buf.append(ch)

    def _skip(self, ch: str) -> None:
        if self._skip_in_string:
            if self._skip_escape:
                self._skip_escape = False
            elif ch == "\\":
                self._skip_escape = True
            elif ch == '"':
                self._skip_in_string = False
            return
        if ch == '"':
            self._skip_in_string = True
        elif ch in "{[":
            self._depth += 1
        elif ch in "}]":
            if self._depth == 0:
                self._state = "start"  # the object closed
                return
            self._depth -= 1
        elif ch == "," and self._depth == 0:
            self._state = "key_or_end"


@dataclass
class _CallState:
    name: str
    # One character past the cap is kept so the size check sees the cap crossed.
    fields: _JsonStringFields = field(init=False)
    last_sent: float = 0.0
    sent_chars: int = 0
    announced: bool = False
    finished: bool = False
    too_large: bool = False

    def __post_init__(self) -> None:
        self.fields = _JsonStringFields(_FOLLOWED_FIELDS[self.name], cap=ARTIFACT_MAX_CHARS + 1)


class ArtifactStreamTracker:
    """Turns a turn's streamed tool-call fragments into artifact progress events.

    One tracker per model call. ``on_delta(call_id, name, fragment)`` is what a
    provider calls with each argument fragment; ``finish()`` sends the last
    state of every call still being followed. Events go to *sink* as
    ``{"event": "artifact_progress", ...}`` payloads of a ``tool_progress``
    frame.
    """

    def __init__(self, sink: ProgressSink, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._sink = sink
        self._clock = clock
        self._calls: dict[str, _CallState] = {}

    async def on_delta(self, call_id: str, name: str, fragment: str) -> None:
        if name and name not in _FOLLOWED_FIELDS:
            return
        state = self._calls.get(call_id)
        if state is None:
            if name not in _FOLLOWED_FIELDS:
                return
            state = self._calls[call_id] = _CallState(name=name)
        state.fields.feed(fragment)
        await self._maybe_send(call_id, state, final=False)

    async def finish(self) -> None:
        for call_id, state in list(self._calls.items()):
            await self._maybe_send(call_id, state, final=True)

    async def _send_updating(self, call_id: str, state: _CallState, *, final: bool) -> None:
        """One frame when the edited file is named, one when the call closes."""
        fields = state.fields
        if state.finished or "file_id" not in fields.closed:
            return
        if state.announced and not final:
            return
        state.announced = True
        state.finished = final
        await self._sink(
            {
                "event": ARTIFACT_PROGRESS_EVENT,
                "tool": state.name,
                "tool_call_id": call_id,
                "kind": UPDATING_KIND,
                "file": fields.text("file_id").strip(),
                "done": final,
            }
        )

    async def _maybe_send(self, call_id: str, state: _CallState, *, final: bool) -> None:
        fields = state.fields
        if state.name == "edit_file_content":
            await self._send_updating(call_id, state, final=final)
            return
        # Only a closed file name: a prefix ("data.js" of "data.json") would
        # announce an artifact the panel keys apart and never finishes.
        filename = fields.text("filename") if "filename" in fields.closed else None
        language = artifact_language(filename)
        key = "content"
        if language is None or fields.text("encoding") == "base64":
            return
        # A file handed to the user, never a working file (#5260): nothing is
        # sent before its file_tag closes; a tag written after the content sends
        # the text so far in one frame, the next ones follow live.
        if "file_tag" not in fields.closed or fields.text("file_tag").strip().lower() != USER_FILE_TAG:
            return
        if state.finished:
            return
        now = self._clock()
        size = fields.length(key)
        if not final and state.announced and now - state.last_sent < PROGRESS_INTERVAL_S:
            return
        if not final and state.announced and size == state.sent_chars:
            return
        too_large = size > ARTIFACT_MAX_CHARS
        if too_large and state.too_large and not final:
            return
        payload: dict[str, Any] = {
            "event": ARTIFACT_PROGRESS_EVENT,
            "tool": state.name,
            "tool_call_id": call_id,
            "filename": filename,
            "language": language,
            "chars": size,
            "done": final,
            "file_tag": USER_FILE_TAG,
        }
        if too_large:
            payload["too_large"] = True
        else:
            payload["offset"] = state.sent_chars
            payload["append"] = fields.text(key, state.sent_chars)
            state.sent_chars = size
        state.announced = True
        state.finished = final
        state.too_large = too_large
        state.last_sent = now
        await self._sink(payload)
