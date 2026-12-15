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

"""A training job's configuration: method, adapter, hyper-parameters.

The same fields and bounds as the trainer's own check
(``apps/trainer/src/xtm_one_trainer/config.py``): the platform refuses a bad
value when the job is saved, the trainer again before the GPU. A change here
is a change there (``tests/test_training_config.py`` pins the two together).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.models.training import (TRAINING_ACCEPTANCE_VERDICTS,
                                 TRAINING_ADAPTERS, TRAINING_METHODS,
                                 TRAINING_PRIORITIES)

SCHEDULERS: tuple[str, ...] = ("linear", "cosine", "constant", "constant_with_warmup")

# name -> (type, default, minimum, maximum)
HYPERPARAMETERS: dict[str, tuple[type, Any, Any, Any]] = {
    "learning_rate": (float, 2e-4, 1e-7, 1e-2),
    "num_train_epochs": (float, 3.0, 0.01, 100.0),
    "per_device_train_batch_size": (int, 2, 1, 256),
    "gradient_accumulation_steps": (int, 8, 1, 1024),
    "max_seq_length": (int, 4096, 128, 131072),
    "warmup_ratio": (float, 0.03, 0.0, 0.5),
    "weight_decay": (float, 0.0, 0.0, 1.0),
    "max_grad_norm": (float, 1.0, 0.0, 100.0),
    "lora_r": (int, 16, 1, 512),
    "lora_alpha": (int, 32, 1, 1024),
    "lora_dropout": (float, 0.05, 0.0, 0.9),
    "logging_steps": (int, 5, 1, 10000),
    "eval_steps": (int, 50, 1, 100000),
    "save_steps": (int, 200, 1, 100000),
    "seed": (int, 42, 0, 2**31 - 1),
    "dpo_beta": (float, 0.1, 0.0, 10.0),
}


class TrainingConfigError(ValueError):
    """A configuration refused, naming the field."""


def resolve_hyperparameters(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = dict(raw or {})
    unknown = sorted(set(raw) - set(HYPERPARAMETERS))
    if unknown:
        raise TrainingConfigError(f"Unknown hyper-parameter(s): {', '.join(unknown)}.")
    resolved: dict[str, Any] = {}
    for name, (kind, default, low, high) in HYPERPARAMETERS.items():
        value = raw.get(name)
        if value is None:
            resolved[name] = default
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TrainingConfigError(f"{name}: a number is required.")
        if kind is int and float(value) != int(value):
            raise TrainingConfigError(f"{name}: an integer is required.")
        value = kind(value)
        if value < low or value > high:
            raise TrainingConfigError(f"{name}: between {low} and {high}.")
        resolved[name] = value
    return resolved


def check_method(method: str) -> str:
    if method not in TRAINING_METHODS:
        raise TrainingConfigError(f"method: one of {', '.join(TRAINING_METHODS)}.")
    return method


def check_adapter(adapter: str) -> str:
    if adapter not in TRAINING_ADAPTERS:
        raise TrainingConfigError(f"adapter: one of {', '.join(TRAINING_ADAPTERS)}.")
    return adapter


def check_scheduler(name: str) -> str:
    if name not in SCHEDULERS:
        raise TrainingConfigError(f"lr_scheduler_type: one of {', '.join(SCHEDULERS)}.")
    return name


def check_target_modules(value: Any) -> list[str] | str:
    if value in (None, "", "all-linear"):
        return "all-linear"
    if isinstance(value, list) and value and all(isinstance(v, str) and v.strip() for v in value):
        return [v.strip() for v in value]
    raise TrainingConfigError("lora_target_modules: 'all-linear' or a list of module names.")


def check_target_parameters(value: Any) -> list[str] | None:
    """Fused MoE expert weights to train, by name; ``None``: none (the default)."""
    if value in (None, [], ""):
        return None
    if isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value):
        names = [v.strip() for v in value]
        if len(names) <= 64 and all(len(n) <= 200 and not any(c.isspace() for c in n) for n in names):
            return names
    raise TrainingConfigError("lora_target_parameters: a list of parameter names, such as mlp.experts.gate_up_proj.")


def check_base_model(value: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > 300 or any(c.isspace() for c in value):
        raise TrainingConfigError("base_model: a Hugging Face model id such as Qwen/Qwen3-8B.")
    return value


# ── The plan (dev-docs/training.md > Planning board) ────────────────────────
#: Longest objective and delivery note kept, in characters.
MAX_PLAN_TEXT = 5000


def check_priority(value: Any) -> str:
    if value in (None, ""):
        return "normal"
    if value not in TRAINING_PRIORITIES:
        raise TrainingConfigError(f"priority: one of {', '.join(TRAINING_PRIORITIES)}.")
    return str(value)


def check_acceptance_verdict(value: Any) -> str | None:
    """The lowest held-out verdict that delivers the job; ``None``: any completed training."""
    if value in (None, "", "any"):
        return None
    if value not in TRAINING_ACCEPTANCE_VERDICTS:
        raise TrainingConfigError(
            f"acceptance_verdict: one of {', '.join(TRAINING_ACCEPTANCE_VERDICTS)}, or empty for any."
        )
    return str(value)


def check_planned_start(value: Any) -> datetime | None:
    """When the job may start: an aware date-time (a string in ISO 8601 with its offset), or ``None``."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            value = None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise TrainingConfigError(
            "planned_start_at: an ISO 8601 date-time with its offset, such as 2026-12-06T22:00:00Z."
        )
    return value


def check_plan_text(name: str, value: Any) -> str | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise TrainingConfigError(f"{name}: text is required.")
    text = value.strip()
    if len(text) > MAX_PLAN_TEXT:
        raise TrainingConfigError(f"{name}: at most {MAX_PLAN_TEXT} characters.")
    return text or None


def trainer_config(job: Any) -> dict[str, Any]:
    """What the runner writes to the job's ``config.json`` (it adds the paths)."""
    return {
        "method": job.method,
        "base_model": job.base_model,
        "adapter": job.adapter,
        "lr_scheduler_type": job.lr_scheduler_type,
        "lora_target_modules": job.lora_target_modules or "all-linear",
        "lora_target_parameters": job.lora_target_parameters or None,
        "trust_remote_code": bool(job.trust_remote_code),
        "hyperparameters": dict(job.hyperparameters or {}),
        # Answer the held-out entries once trained, for an evaluation to score (#3873).
        "answer_held_out": bool(getattr(job, "evaluation_id", None) and job.eval_entry_ids),
    }
