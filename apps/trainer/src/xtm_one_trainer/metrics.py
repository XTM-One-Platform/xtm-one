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

"""From a Hugging Face trainer log to a ``metric`` event.

The KPI set is LLaMA-Factory's ``LogCallback`` (steps, percentage, epoch,
learning rate, loss, eval loss, elapsed and remaining time, throughput, tokens
seen, VRAM) plus what it leaves out: ``grad_norm``, every TRL preference metric
(``rewards/chosen``, ``rewards/rejected``, ``rewards/margins``,
``rewards/accuracies``, ``logps/*``, ``logits/*``) and VRAM always on. Pure, so
it is tested without a GPU.
"""

from __future__ import annotations

import math
from typing import Any

# HF names a few keys differently from what the page shows.
_RENAMES = {"learning_rate": "lr"}

# Keys HF adds to a log that are bookkeeping, not metrics.
_SKIP = {"epoch", "step", "total_flos", "train_runtime", "train_samples_per_second",
         "train_steps_per_second", "eval_runtime", "eval_samples_per_second",
         "eval_steps_per_second", "num_input_tokens_seen"}


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if hasattr(value, "item") and callable(value.item):
        try:
            value = value.item()
        except (TypeError, ValueError):
            return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def log_kind(logs: dict[str, Any]) -> str:
    """``eval`` for an evaluation log, ``summary`` for the end-of-training one, else ``train``.

    Only the end-of-training log carries ``train_loss``: with per-step token
    throughput on, transformers puts ``train_runtime`` in every step log too.
    """
    if any(key.startswith("eval_") for key in logs):
        return "eval"
    if "train_loss" in logs:
        return "summary"
    return "train"


def build_metric(
    logs: dict[str, Any],
    *,
    step: int,
    total_steps: int,
    epoch: float | None,
    elapsed_s: float,
    tokens_seen: int | None = None,
    vram: dict[str, float] | None = None,
) -> dict[str, Any]:
    """The fields of one ``metric`` event."""
    values: dict[str, float] = {}
    for key, raw in logs.items():
        if key in _SKIP:
            continue
        value = _finite(raw)
        if value is None:
            continue
        values[_RENAMES.get(key, key)] = value
    percentage = round(100.0 * step / total_steps, 2) if total_steps > 0 else None
    remaining = None
    if total_steps > 0 and step > 0:
        remaining = max(0.0, elapsed_s / step * (total_steps - step))
    throughput = None
    if tokens_seen and elapsed_s > 0:
        throughput = tokens_seen / elapsed_s
    if vram:
        values.update({k: v for k, v in vram.items() if _finite(v) is not None})
    return {
        "kind": log_kind(logs),
        "step": int(step),
        "total_steps": int(total_steps),
        "epoch": _finite(epoch),
        "percentage": percentage,
        "elapsed_s": round(elapsed_s, 2),
        "remaining_s": None if remaining is None else round(remaining, 2),
        "throughput_tokens_s": None if throughput is None else round(throughput, 2),
        "total_tokens": int(tokens_seen) if tokens_seen else None,
        "values": values,
    }
