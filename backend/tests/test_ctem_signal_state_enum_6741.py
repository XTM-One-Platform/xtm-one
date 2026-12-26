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

"""#6741: the ``state`` enum of the signal list and count tools takes every key ``counts`` returns."""

from __future__ import annotations

import uuid

from app.services import ctem_signals as signals
from app.services.builtin_tools.ctem_admin import COUNT_TOOL, build_ctem_admin_tools
from app.services.builtin_tools.ctem_signals import build_ctem_signal_tools
from app.tools.base import ToolDefinition


def _state_enum(definitions: list[ToolDefinition], name: str) -> list[str]:
    tool = next(d for d in definitions if d.name == name)
    return list(tool.input_schema["properties"]["state"]["enum"])


def test_list_and_count_state_enums_accept_every_count_key_6741() -> None:
    count_keys = set(signals._empty_state_counts())
    assert signals.CASE_CLOSED_COUNT in count_keys

    list_defs, _ = build_ctem_signal_tools(user_id=str(uuid.uuid4()))
    admin_defs, _ = build_ctem_admin_tools(user_id=str(uuid.uuid4()))

    list_enum = set(_state_enum(list_defs, "list_ctem_signals"))
    count_enum = set(_state_enum(admin_defs, COUNT_TOOL))

    assert count_keys <= list_enum
    assert count_keys <= count_enum
    assert "bogus" not in list_enum
    assert "bogus" not in count_enum
