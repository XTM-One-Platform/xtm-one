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

"""The job configuration the runner writes to ``/work/config.json``.

The platform validates the same fields with the same bounds when a job is
created (``backend/app/services/evaluation/training/config.py``); the trainer
checks them again, because it is the last line before the GPU.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

METHODS = ("sft", "dpo")
ADAPTERS = ("lora", "qlora")
SCHEDULERS = ("linear", "cosine", "constant", "constant_with_warmup")

# name -> (type, default, minimum, maximum); None bound = unbounded.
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


class ConfigError(ValueError):
    """A configuration the trainer refuses, named field by field."""


@dataclass
class TrainingConfig:
    job_id: str
    method: str
    base_model: str
    adapter: str = "lora"
    lr_scheduler_type: str = "cosine"
    lora_target_modules: list[str] | str = "all-linear"
    # Fused MoE expert weights are 3D parameters, not linear layers: neither
    # "all-linear" nor a module name reaches them. Training the experts is an
    # explicit choice, by parameter name (PEFT ``target_parameters``), and
    # yields an adapter served with vLLM's 3D MoE LoRA format.
    lora_target_parameters: list[str] | None = None
    # Run the model repository's own Python (tokenizer, processor, model code).
    # Off unless the job asks: some checkpoints ship a tokenizer that needs it.
    trust_remote_code: bool = False
    # After saving the adapter, answer every held-out entry twice, with the
    # adapter and with the base model alone, for the platform to score both.
    answer_held_out: bool = False
    # Most tokens an answer may have; null: the job's max_seq_length.
    answer_max_new_tokens: int | None = None
    bf16: bool = True
    gradient_checkpointing: bool = True
    hyperparameters: dict[str, Any] = field(default_factory=dict)
    train_file: str = "/work/train.jsonl"
    eval_file: str | None = "/work/eval.jsonl"
    output_dir: str = "/work/output"
    gpu_sample_seconds: float = 10.0

    def hp(self, name: str) -> Any:
        return self.hyperparameters[name]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _coerce(name: str, raw: Any) -> Any:
    kind, _default, low, high = HYPERPARAMETERS[name]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{name}: a number is required, got {raw!r}")
    if kind is int and float(raw) != int(raw):
        raise ConfigError(f"{name}: an integer is required, got {raw!r}")
    value = kind(raw)
    if low is not None and value < low:
        raise ConfigError(f"{name}: {value} is below the minimum {low}")
    if high is not None and value > high:
        raise ConfigError(f"{name}: {value} is above the maximum {high}")
    return value


def resolve_hyperparameters(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Every hyper-parameter, the defaults filled in; an unknown one is refused."""
    raw = dict(raw or {})
    unknown = sorted(set(raw) - set(HYPERPARAMETERS))
    if unknown:
        raise ConfigError(f"unknown hyper-parameter(s): {', '.join(unknown)}")
    resolved: dict[str, Any] = {}
    for name, (_kind, default, _low, _high) in HYPERPARAMETERS.items():
        resolved[name] = _coerce(name, raw[name]) if raw.get(name) is not None else default
    return resolved


def parse_config(data: dict[str, Any]) -> TrainingConfig:
    if not isinstance(data, dict):
        raise ConfigError("the configuration must be a JSON object")
    for required in ("job_id", "method", "base_model"):
        if not isinstance(data.get(required), str) or not data[required].strip():
            raise ConfigError(f"{required}: a non-empty string is required")
    if data["method"] not in METHODS:
        raise ConfigError(f"method: one of {', '.join(METHODS)}, got {data['method']!r}")
    adapter = data.get("adapter", "lora")
    if adapter not in ADAPTERS:
        raise ConfigError(f"adapter: one of {', '.join(ADAPTERS)}, got {adapter!r}")
    scheduler = data.get("lr_scheduler_type", "cosine")
    if scheduler not in SCHEDULERS:
        raise ConfigError(f"lr_scheduler_type: one of {', '.join(SCHEDULERS)}, got {scheduler!r}")
    targets = data.get("lora_target_modules", "all-linear")
    if not (
        targets == "all-linear"
        or (isinstance(targets, list) and targets and all(isinstance(t, str) and t for t in targets))
    ):
        raise ConfigError("lora_target_modules: 'all-linear' or a non-empty list of module names")
    parameters = data.get("lora_target_parameters")
    if parameters is not None and not (
        isinstance(parameters, list) and parameters and all(isinstance(p, str) and p for p in parameters)
    ):
        raise ConfigError("lora_target_parameters: a non-empty list of parameter names, or null")
    trust = data.get("trust_remote_code", False)
    if not isinstance(trust, bool):
        raise ConfigError("trust_remote_code: true or false")
    answer = data.get("answer_held_out", False)
    if not isinstance(answer, bool):
        raise ConfigError("answer_held_out: true or false")
    max_new = data.get("answer_max_new_tokens")
    if max_new is not None and (isinstance(max_new, bool) or not isinstance(max_new, int) or not 1 <= max_new <= 131072):
        raise ConfigError("answer_max_new_tokens: an integer from 1 to 131072, or null")
    known = {f for f in TrainingConfig.__dataclass_fields__}
    unknown = sorted(set(data) - known)
    if unknown:
        raise ConfigError(f"unknown field(s): {', '.join(unknown)}")
    values = dict(data)
    values["adapter"] = adapter
    values["lr_scheduler_type"] = scheduler
    values["lora_target_modules"] = targets
    values["lora_target_parameters"] = parameters
    values["trust_remote_code"] = trust
    values["answer_held_out"] = answer
    values["answer_max_new_tokens"] = max_new
    values["hyperparameters"] = resolve_hyperparameters(data.get("hyperparameters"))
    return TrainingConfig(**values)


def load_config(path: str | Path) -> TrainingConfig:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    return parse_config(data)
