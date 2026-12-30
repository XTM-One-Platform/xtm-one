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

"""The one rule agents follow when a module is not connected (#7339).

OpenCTI, OpenAEV and OpenCRQ are each optional: an agent works with the ones
that are there, says what is not covered, and never stops because one is
absent. The chat turn states it for the modules the agent could read and does
not have (``app.services.agent_chat``), and every seeded CTEM agent carries it
in its guardrails (``builtin_agents.CTEM_SEED_GUARDRAILS``).
"""

from __future__ import annotations

from collections.abc import Iterable

OPTIONAL_MODULES_RULE = (
    "OpenCTI, OpenAEV and OpenCRQ are each optional. Work with the modules and the other integrations "
    "(EDR, SIEM, scanners, ticketing, source code) whose tools you hold. When an absent module leaves "
    "something out of the answer, say in one line what is not covered. Never stop, wait or report a fault "
    "because a module is absent. Without OpenAEV, ask for no security coverage and no scenario: propose a "
    "manual validation, or closing on evidence. Without OpenCRQ, leave the price out and do not mention it."
)


def absent_modules_note(names: Iterable[str]) -> str:
    """What a chat turn tells the agent about the modules *names* it could read and that are not connected."""
    listed = ", ".join(names)
    return (
        f"\n\nNot connected here: {listed}. {OPTIONAL_MODULES_RULE} When the person asks for something only "
        f"{listed} can answer, say that connecting it in Settings > Integrations adds it, as a suggestion, and "
        "answer the rest."
    )
