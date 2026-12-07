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

"""Trajectory rows as tokens: a whole agent run, the loss on the assistant turns only.

A trajectory row (``data.py``) is rendered by the model's own chat template,
with the row's tool definitions (``apply_chat_template(..., tools=...)``), as
the server that will serve the adapter renders the same conversation: tool-call
arguments are objects there, whatever text the wire carried. No per-model
template table: where an assistant turn starts is read from the template
itself, by rendering the conversation up to that turn.

* the tokens before turn *i* are the conversation up to it, with the
  generation prompt: what the model is given when it must write that turn;
* the tokens through turn *i* are the same conversation with the turn, whose
  own tokens start after the generation prompt.

Every other token (system, user, tool results, the template's own markers
before a turn) is labelled ``-100``: the model reads it and is not trained to
write it.

A row is **one sample** when the template renders a turn the same whether or
not the conversation goes on after it: the full conversation, every assistant
turn labelled. Some templates render a turn differently once it is history
(a reasoning block kept on the last turn only, say): the full conversation
would then train turns as the model never writes them, so the row becomes
**one sample per assistant turn**: the conversation up to the turn with the
generation prompt, as the model is given it at that step, then the turn it
wrote, labelled.

A template that does not render tools, tool calls or tool results, or in which
a turn cannot be told from what precedes it, is refused with the row's line:
training on it would teach a conversation the model never sees.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from xtm_one_trainer.data import DataError, call_arguments

#: Label of a token the loss leaves out (PyTorch's ``ignore_index``).
IGNORED = -100
#: Tokens a turn's boundary may differ by: the one token a tokenizer merges
#: across the boundary, or the end marker a template writes after the last turn only.
BOUNDARY_SLACK = 1


def token_ids(result: Any) -> list[int]:
    """Flat token ids, whatever ``apply_chat_template`` returned.

    transformers 5 returns a mapping (``input_ids``, ``attention_mask``) where
    older versions returned the list itself; a tokenizer may keep a batch axis.
    """
    if hasattr(result, "keys"):
        result = result["input_ids"]
    if hasattr(result, "tolist"):
        result = result.tolist()
    ids = list(result)
    if len(ids) == 1 and isinstance(ids[0], list | tuple):
        ids = list(ids[0])
    return [int(token) for token in ids]


def template_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The row's messages as a chat template reads them.

    Tool-call arguments become objects and an assistant turn that only calls
    tools has an empty text, never ``null``: what an OpenAI-compatible server
    hands the template for the same request.
    """
    out: list[dict[str, Any]] = []
    for message in messages:
        copy = dict(message)
        if copy["role"] == "assistant":
            copy["content"] = copy.get("content") or ""
            if copy.get("tool_calls"):
                copy["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["function"]["name"],
                            "arguments": call_arguments(call["function"].get("arguments")) or {},
                        },
                    }
                    for call in copy["tool_calls"]
                ]
            else:
                copy.pop("tool_calls", None)
        out.append(copy)
    return out


def _common_prefix(a: list[int], b: list[int]) -> int:
    length = min(len(a), len(b))
    for index in range(length):
        if a[index] != b[index]:
            return index
    return length


def _occurrences(tokens: list[int], needle: list[int]) -> list[int]:
    """Every position *needle* occurs at in *tokens*."""
    width = len(needle)
    return [index for index in range(len(tokens) - width + 1) if tokens[index : index + width] == needle]


def _turn_start(prior: list[int], before: list[int], through: list[int]) -> int | None:
    """Where an assistant turn's own tokens start in *through*; ``None`` when it cannot be told.

    *prior* is the conversation before the turn, *before* the same with the
    generation prompt, which ends it. The turn starts right after that prompt
    in *through*: its n-th occurrence there, n being how many times its tokens
    occur in *before* (an earlier turn opens on the same tokens, and a tool
    result may quote them). Looking for the prompt, not for where the two
    renderings part, holds when a template closes the message before a turn
    differently once the turn follows it, or opens on something the turn
    changes. A template without a generation prompt, or whose prompt merges
    with the turn's first token, starts the turn where the renderings part,
    within :data:`BOUNDARY_SLACK`.
    """
    prompt = before[len(prior) :] if before[: len(prior)] == prior else []
    if prompt:
        rank = len(_occurrences(before, prompt))
        found = _occurrences(through, prompt)
        if len(found) >= rank:
            return found[rank - 1] + len(prompt)
    parted = _common_prefix(before, through)
    return parted if len(before) - parted <= BOUNDARY_SLACK else None


def _renders_the_same(render: Callable[..., list[int]], reference: list[int], *args: Any) -> bool:
    """Whether another rendering gives the same tokens; one the template refuses does not."""
    try:
        return render(*args) == reference
    except Exception:
        return False


def _check_tools_are_rendered(
    render: Callable[..., list[int]],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    full: list[int],
    where: str,
) -> None:
    """Refuse a template that leaves the tools, the calls or the results out."""
    if tools and _renders_the_same(render, full, messages, None, False):
        raise DataError(f"{where}: the model's chat template does not render tool definitions")
    if any(m.get("tool_calls") for m in messages):
        without_calls = [{k: v for k, v in m.items() if k != "tool_calls"} for m in messages]
        if _renders_the_same(render, full, without_calls, tools, False):
            raise DataError(f"{where}: the model's chat template does not render tool calls")
    if any(m["role"] == "tool" for m in messages):
        without_results = [m for m in messages if m["role"] != "tool"]
        if _renders_the_same(render, full, without_results, tools, False):
            raise DataError(f"{where}: the model's chat template does not render tool results")


def _labelled(tokens: list[int], spans: list[tuple[int, int]]) -> dict[str, list[int]]:
    labels = [IGNORED] * len(tokens)
    for start, end in spans:
        labels[start:end] = tokens[start:end]
    return {"input_ids": tokens, "labels": labels}


def tokenize_trajectory(tokenizer: Any, row: dict[str, Any], where: str) -> list[dict[str, list[int]]]:
    """The ``{"input_ids", "labels"}`` samples of one checked SFT row, the labels on its assistant turns.

    One sample, or one per assistant turn when the template renders a turn
    differently once the conversation goes on (module docstring). *where* names
    the row (``file:line``) in the :class:`DataError` raised when the model's
    chat template cannot render it.
    """
    messages = template_messages(row["messages"])
    tools = row.get("tools") or None

    def render(conversation: list[dict[str, Any]], with_tools: Any, generation_prompt: bool) -> list[int]:
        return token_ids(
            tokenizer.apply_chat_template(
                conversation, tools=with_tools, tokenize=True, add_generation_prompt=generation_prompt
            )
        )

    try:
        full = render(messages, tools, False)
    except Exception as exc:
        raise DataError(
            f"{where}: the model's chat template cannot render this row ({type(exc).__name__}: {exc})"
        ) from exc
    if not full:
        raise DataError(f"{where}: the model's chat template renders no token for this row")
    _check_tools_are_rendered(render, messages, tools, full, where)

    turns: list[tuple[list[int], int, list[int]]] = []
    for index, message in enumerate(messages):
        if message["role"] != "assistant":
            continue
        try:
            prior = render(messages[:index], tools, False) if index else []
            before = render(messages[:index], tools, True)
            through = render(messages[: index + 1], tools, False)
        except Exception as exc:
            raise DataError(
                f"{where}: the model's chat template cannot render the conversation up to message {index} "
                f"({type(exc).__name__}: {exc})"
            ) from exc
        start = _turn_start(prior, before, through)
        if start is None or start >= len(through):
            raise DataError(
                f"{where}: the model's chat template does not render message {index} as a continuation of "
                "the conversation before it, so the assistant turn cannot be told apart"
            )
        turns.append((before, start, through))

    # One sample when every turn reads the same in the full conversation.
    spans: list[tuple[int, int]] = []
    for _before, start, through in turns:
        end = _common_prefix(through, full)
        if len(through) - end > BOUNDARY_SLACK or end <= start or (spans and start < spans[-1][1]):
            break
        spans.append((start, end))
    else:
        return [_labelled(full, spans)]
    # Else one per turn: what the model is given at that step, then the turn it wrote.
    return [
        _labelled(before + through[start:], [(len(before), len(before) + len(through) - start)])
        for before, start, through in turns
    ]


def tokenize_trajectories(
    tokenizer: Any, rows: list[tuple[int, dict[str, Any]]], path: str
) -> list[dict[str, list[int]]]:
    """Every row of a file as samples, each row named by its line when refused."""
    return [sample for number, row in rows for sample in tokenize_trajectory(tokenizer, row, f"{path}:{number}")]


def count_longer_than(samples: list[dict[str, list[int]]], max_length: int) -> int:
    """Samples the sequence length cuts: what they train on past it is lost."""
    return sum(1 for sample in samples if len(sample["input_ids"]) > max_length)
