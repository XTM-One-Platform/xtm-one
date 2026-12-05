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

"""Answers to the held-out entries, by the fine-tuned model and by its base.

Right after the adapter is saved, while the model is still loaded, the trainer
answers every held-out row twice: with the adapter (``fine_tuned``) and with it
disabled (``base``). Each answer is one ``answer`` event; the platform imports
both sets into an evaluation, which scores them with its own metrics and
judge. Decoding is greedy, so the two answers differ by the adapter only; the
prompt is the row's own conversation through the model's chat template, as in
training. A leading reasoning block is left out of the answer, as vLLM's
reasoning parser leaves it out of what the platform scores.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from xtm_one_trainer.events import emit

SUBJECTS = ("fine_tuned", "base")
#: The reasoning block open-weight chat models write before their answer, as
#: vLLM's reasoning parsers split it off: the platform never scores it.
REASONING_OPEN, REASONING_CLOSE = "<think>", "</think>"
#: Most prompts generated together.
MAX_BATCH = 8


def prompt_messages(row: dict[str, Any], method: str) -> list[dict[str, str]]:
    """What the model is asked: the conversation before the expected answer."""
    if method == "sft":
        return list(row["messages"][:-1])
    return list(row["prompt"])


def entry_key(row: dict[str, Any], index: int) -> str:
    """The id the platform gave the row, else its position in the file."""
    value = row.get("id")
    return value if isinstance(value, str) and value else str(index)


def prompt_ids(tokenizer: Any, messages: list[dict[str, str]]) -> list[int]:
    """The token ids of a prompt, ready for the answer to follow.

    transformers 5 returns a mapping (``input_ids``, ``attention_mask``) where
    older versions returned the list itself; a tokenizer may keep a batch axis.
    """
    result = tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True)
    if hasattr(result, "keys"):
        result = result["input_ids"]
    if hasattr(result, "tolist"):
        result = result.tolist()
    ids = list(result)
    if len(ids) == 1 and isinstance(ids[0], list | tuple):
        ids = list(ids[0])
    return [int(token) for token in ids]


def without_reasoning(text: str) -> tuple[str, bool]:
    """The answer after a leading reasoning block, and whether there was one.

    A block left open (the length limit hit while reasoning) leaves no answer.
    """
    stripped = text.lstrip()
    if stripped.startswith(REASONING_OPEN):
        end = stripped.find(REASONING_CLOSE)
        if end < 0:
            return "", True
        return stripped[end + len(REASONING_CLOSE) :].strip(), True
    # A template that opens the block itself leaves only its end in the output.
    end = stripped.find(REASONING_CLOSE)
    if end >= 0 and REASONING_OPEN not in stripped[:end]:
        return stripped[end + len(REASONING_CLOSE) :].strip(), True
    return text.strip(), False


def left_pad(sequences: list[list[int]], pad_id: int) -> tuple[list[list[int]], list[list[int]]]:
    """Token ids padded on the left to one length, and their attention mask."""
    width = max((len(s) for s in sequences), default=0)
    ids = [[pad_id] * (width - len(s)) + list(s) for s in sequences]
    mask = [[0] * (width - len(s)) + [1] * len(s) for s in sequences]
    return ids, mask


def answer_length(tokens: list[int], stop_ids: set[int]) -> int:
    """Tokens of a generated answer before its first end or padding token."""
    for position, token in enumerate(tokens):
        if token in stop_ids:
            return position
    return len(tokens)


def batches(items: list[Any], size: int) -> Iterator[list[Any]]:
    for start in range(0, len(items), max(1, size)):
        yield items[start : start + max(1, size)]


def _generate(model: Any, tokenizer: Any, prompts: list[list[int]], max_new_tokens: int) -> list[tuple[str, int]]:
    import torch

    pad_id = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else tokenizer.eos_token_id
    ids, mask = left_pad(prompts, pad_id)
    device = model.get_input_embeddings().weight.device
    input_ids = torch.tensor(ids, device=device)
    with torch.no_grad():
        output = model.generate(
            input_ids=input_ids,
            attention_mask=torch.tensor(mask, device=device),
            max_new_tokens=max_new_tokens,
            do_sample=False,
            pad_token_id=pad_id,
        )
    stop_ids = {pad_id}
    eos = tokenizer.eos_token_id
    stop_ids.update(eos if isinstance(eos, list) else [eos] if eos is not None else [])
    answers = []
    for row in output[:, input_ids.shape[1] :].tolist():
        length = answer_length(row, stop_ids)
        answers.append((tokenizer.decode(row[:length], skip_special_tokens=True).strip(), length))
    return answers


def answer_held_out(
    model: Any,
    tokenizer: Any,
    rows: list[dict[str, Any]],
    method: str,
    *,
    max_new_tokens: int,
    batch_size: int,
    should_stop: Callable[[], bool],
) -> int:
    """Emit an ``answer`` event per row and subject; the answers emitted."""
    prompts = [
        (entry_key(row, index), prompt_ids(tokenizer, prompt_messages(row, method)))
        for index, row in enumerate(rows)
    ]
    model.eval()
    if hasattr(model, "config"):
        model.config.use_cache = True
    emitted = 0
    for subject in SUBJECTS:
        for chunk in batches(prompts, min(batch_size, MAX_BATCH)):
            if should_stop():
                return emitted
            if subject == "base":
                with model.disable_adapter():
                    answers = _generate(model, tokenizer, [ids for _, ids in chunk], max_new_tokens)
            else:
                answers = _generate(model, tokenizer, [ids for _, ids in chunk], max_new_tokens)
            for (key, ids), (text, tokens) in zip(chunk, answers, strict=True):
                answer, reasoned = without_reasoning(text)
                emit(
                    "answer",
                    subject=subject,
                    entry=key,
                    answer=answer,
                    reasoned=reasoned,
                    prompt_tokens=len(ids),
                    answer_tokens=tokens,
                    cut=tokens >= max_new_tokens,
                )
                emitted += 1
    return emitted
