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

"""An owner's instruction: where its result goes, as the turn's structure says.

Under a rule with ``trigger: owner_instruction`` the agent only listens; the
account's owner instructs it by mentioning their own account in a message
(``rules._own_message``). The result goes to the owner alone unless the
instruction asks for it in the conversation - "reply here", "answer them in
the thread", any wording that means so. Whether it does is the agent's
judgment, carried by the turn's structured output (``destination``), never a
list of words in code (invariant 18); a rule may also force the destination
(``owner_instruction_destination``), and the turn then answers in plain text.
Pure: no I/O.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

#: Where the agent may put the result: to the owner alone, or into the conversation.
DESTINATIONS = ("owner", "conversation")


@dataclass(frozen=True)
class Result:
    """What the turn answered to the owner's instruction."""

    #: ``owner`` or ``conversation`` (``DESTINATIONS``).
    destination: str
    text: str


def asks_agent(destination: str | None) -> bool:
    """Whether the agent decides where the result goes (the rule forces nothing)."""
    return destination not in DESTINATIONS


def output_schema() -> dict[str, Any]:
    """The structure an instruction's turn ends in when the agent decides where the result goes."""
    return {
        "type": "object",
        "properties": {
            "destination": {
                "type": "string",
                "enum": list(DESTINATIONS),
                "description": (
                    "owner: the result goes to the account's owner alone (the default; nothing is posted). "
                    "conversation: it is posted in the conversation, as the account - only when the "
                    "instruction asks for an answer there."
                ),
            },
            "result": {
                "type": "string",
                "description": (
                    "The result in Markdown: for owner, what the owner asked for (a draft, a summary, an "
                    "answer to them); for conversation, the message as the participants will read it."
                ),
            },
        },
        "required": ["destination", "result"],
        "additionalProperties": False,
    }


def _unfenced(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return text.strip()


def read(text: str, destination: str | None) -> Result | None:
    """The result of the turn; ``None`` when there is none to deliver.

    With a destination the rule forces, *text* is the result itself. Otherwise
    it is the structure of :func:`output_schema`; anything else - or a
    destination outside :data:`DESTINATIONS` - is no result.
    """
    if not asks_agent(destination):
        text = (text or "").strip()
        return Result(str(destination), text) if text else None
    try:
        data = json.loads(_unfenced(text or ""))
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("destination") not in DESTINATIONS:
        return None
    result = data.get("result")
    if not isinstance(result, str) or not result.strip():
        return None
    return Result(str(data["destination"]), result.strip())
