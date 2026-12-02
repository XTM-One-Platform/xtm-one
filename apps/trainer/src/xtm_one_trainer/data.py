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

"""Training data: the JSONL files the platform builds from a dataset version.

SFT rows are conversational, ``{"messages": [{"role", "content"}, ...]}``,
the last message the assistant's answer. DPO rows are
``{"prompt": [...messages], "chosen": [assistant], "rejected": [assistant]}``.
Both are the shapes TRL reads directly; the tokenizer's own chat template
turns them into tokens, so no per-model template table is needed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROLES = ("system", "user", "assistant")


class DataError(ValueError):
    """A training file the trainer refuses, naming the line."""


def _check_messages(value: Any, where: str, *, last_role: str | None = None) -> None:
    if not isinstance(value, list) or not value:
        raise DataError(f"{where}: a non-empty list of messages is required")
    for i, message in enumerate(value):
        if not isinstance(message, dict):
            raise DataError(f"{where}[{i}]: a message object is required")
        if message.get("role") not in ROLES:
            raise DataError(f"{where}[{i}]: role must be one of {', '.join(ROLES)}")
        if not isinstance(message.get("content"), str):
            raise DataError(f"{where}[{i}]: content must be a string")
    if last_role and value[-1]["role"] != last_role:
        raise DataError(f"{where}: the last message must be the {last_role}'s")


def check_row(row: Any, method: str, where: str) -> None:
    if not isinstance(row, dict):
        raise DataError(f"{where}: a JSON object is required")
    if method == "sft":
        _check_messages(row.get("messages"), f"{where}.messages", last_role="assistant")
    elif method == "dpo":
        _check_messages(row.get("prompt"), f"{where}.prompt", last_role="user")
        _check_messages(row.get("chosen"), f"{where}.chosen", last_role="assistant")
        _check_messages(row.get("rejected"), f"{where}.rejected", last_role="assistant")
    else:
        raise DataError(f"unknown method {method!r}")


def read_rows(path: str | Path, method: str) -> list[dict[str, Any]]:
    """Every row of a JSONL file, each checked; a blank line is skipped."""
    rows: list[dict[str, Any]] = []
    try:
        handle = Path(path).open(encoding="utf-8")
    except OSError as exc:
        raise DataError(f"cannot read {path}: {exc}") from exc
    with handle:
        for number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise DataError(f"{path}:{number}: invalid JSON ({exc})") from exc
            check_row(row, method, f"{path}:{number}")
            rows.append(row)
    if not rows:
        raise DataError(f"{path}: no rows")
    return rows
