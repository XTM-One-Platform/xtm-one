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

"""The checkout record carries no formatter-parsable name (#1804); the former ``.xtm-checkout.json`` is no record (#5257)."""

from __future__ import annotations

import pytest
from app.services.frictions import checkout_source_writes
from app.services.sandbox_workspace import checkout
from app.services.sandbox_workspace.checkout import (RECORD_NAME, build_record,
                                                     held_record_path,
                                                     is_record_name,
                                                     read_record_bytes,
                                                     record_root, write_record)
from app.services.sandbox_workspace.commands import keep_vanished_checkouts
from app.services.sandbox_workspace.eviction import checkout_roots


def test_record_name_has_no_extension_a_formatter_infers_a_parser_from():
    assert RECORD_NAME == ".xtm-checkout"
    assert "." not in RECORD_NAME.lstrip(".")


def test_no_former_record_name_is_kept():
    assert not hasattr(checkout, "LEGACY_RECORD_NAME")
    assert not hasattr(checkout, "RECORD_NAMES")
    assert not hasattr(checkout.CheckoutRecord, "legacy_record_path")


def test_only_the_current_name_is_a_record():
    assert is_record_name("co/.xtm-checkout") and is_record_name(".xtm-checkout")
    assert not is_record_name("co/.xtm-checkout.json")
    assert not is_record_name("co/xtm-checkout.json") and not is_record_name("co/.xtm-checkout.jsonl")
    assert record_root("a/b/.xtm-checkout") == "a/b"
    assert record_root("a/.xtm-checkout.json") is None
    assert record_root(".xtm-checkout") == ""
    assert record_root("a/b.py") is None


def test_checkout_roots_reads_the_current_name_only():
    entries = ["new/.xtm-checkout", "old/.xtm-checkout.json", "x/a.py"]
    assert checkout_roots(entries) == ["new"]


def test_held_record_path():
    assert held_record_path({"co/.xtm-checkout": 1}, "co") == "co/.xtm-checkout"
    assert held_record_path({"co/.xtm-checkout.json": 1}, "co") is None
    assert held_record_path({"co/a.py": 1}, "co") is None


def test_a_former_record_name_is_no_vanished_checkout():
    removals = ["old/.xtm-checkout.json", "new/.xtm-checkout", "new/a.py", "other/b.py"]
    kept, vanished = keep_vanished_checkouts(removals)
    assert vanished == ["new"]
    assert "other/b.py" in kept and "old/.xtm-checkout.json" in kept


def test_friction_source_writes_skip_the_record():
    found = checkout_source_writes(["new/a.py", "new/.xtm-checkout"], ["new/.xtm-checkout", "new/a.py"])
    assert found == {"new": ["new/a.py"]}


class _Session:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[list[str], list[str]]] = []

    async def get_bytes(self, path: str):
        if path not in self.files:
            raise FileNotFoundError(path)
        return object(), self.files[path]

    async def put_tree(self, files, *, under: str = "", replace=(), remove=(), operation: str = "put"):
        written = [path for path, _data in files]
        dropped = [path for path in remove if path in self.files]
        for path, data in files:
            self.files[path] = data
        for path in dropped:
            self.files.pop(path, None)
        self.calls.append((written, dropped))
        return None


def _record(path: str = "co"):
    return build_record(
        provider="github", repository="o/r", ref="main", commit="a" * 40, path=path, sub_paths=(), files=[]
    )


@pytest.mark.asyncio
async def test_read_refuses_the_former_name():
    data = _record().to_json()
    _entry, got = await read_record_bytes(_Session({"co/.xtm-checkout": data}), "co")
    assert got == data
    with pytest.raises(FileNotFoundError):
        await read_record_bytes(_Session({"co/.xtm-checkout.json": data}), "co")


@pytest.mark.asyncio
async def test_write_touches_the_current_name_only():
    record = _record()
    session = _Session({"co/.xtm-checkout.json": b"{}"})
    await write_record(session, record, operation="checkout_advance")
    assert "co/.xtm-checkout" in session.files
    assert session.calls == [(["co/.xtm-checkout"], [])]
