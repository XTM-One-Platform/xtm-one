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

"""One training run: SFT or DPO, LoRA or QLoRA, on TRL + PEFT.

Everything the page shows comes out of here as events (``events.py``): the
phases, a ``metric`` per trainer log, a ``gpu`` sample on a fixed period, the
saved adapter, and the end. ``SIGTERM`` (``docker stop``, the job's Cancel)
stops at the next step boundary and ends ``cancelled``, never ``failed``.
"""

from __future__ import annotations

import json
import signal
import time
import traceback
from pathlib import Path
from typing import Any

from xtm_one_trainer import __version__
from xtm_one_trainer.config import TrainingConfig
from xtm_one_trainer.data import read_rows
from xtm_one_trainer.events import emit
from xtm_one_trainer.gpu import GpuSampler
from xtm_one_trainer.metrics import build_metric

_cancel_requested = False


def _on_sigterm(_signum: int, _frame: Any) -> None:
    global _cancel_requested
    _cancel_requested = True


def _sft_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Messages to prompt / completion: the loss is computed on the answer only."""
    return [{"prompt": row["messages"][:-1], "completion": [row["messages"][-1]]} for row in rows]


def _vram() -> dict[str, float]:
    import torch

    if not torch.cuda.is_available():
        return {}
    allocated = sum(torch.cuda.memory_allocated(i) for i in range(torch.cuda.device_count()))
    reserved = sum(torch.cuda.memory_reserved(i) for i in range(torch.cuda.device_count()))
    return {"vram_allocated_gb": round(allocated / 2**30, 3), "vram_reserved_gb": round(reserved / 2**30, 3)}


def _callback_class():
    from transformers import TrainerCallback

    class EventCallback(TrainerCallback):
        """Turns every trainer log into a ``metric`` event and honours a cancel."""

        def __init__(self) -> None:
            self.started = time.monotonic()

        def on_train_begin(self, args, state, control, **kwargs):
            self.started = time.monotonic()
            emit("phase", phase="training", total_steps=state.max_steps)

        def on_log(self, args, state, control, logs=None, **kwargs):
            if not logs:
                return
            emit(
                "metric",
                **build_metric(
                    logs,
                    step=state.global_step,
                    total_steps=state.max_steps,
                    epoch=state.epoch,
                    elapsed_s=time.monotonic() - self.started,
                    tokens_seen=getattr(state, "num_input_tokens_seen", None) or None,
                    vram=_vram(),
                ),
            )

        def on_step_end(self, args, state, control, **kwargs):
            if _cancel_requested:
                control.should_training_stop = True

    return EventCallback


def _load_model(config: TrainingConfig):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    dtype = torch.bfloat16 if config.bf16 and torch.cuda.is_bf16_supported() else torch.float16
    kwargs: dict[str, Any] = {"torch_dtype": dtype, "device_map": "auto"}
    if config.adapter == "qlora":
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True,
        )
    tokenizer = AutoTokenizer.from_pretrained(config.base_model)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    model = AutoModelForCausalLM.from_pretrained(config.base_model, **kwargs)
    return model, tokenizer, dtype


def _common_args(config: TrainingConfig, has_eval: bool, dtype: Any) -> dict[str, Any]:
    import torch

    hp = config.hyperparameters
    return {
        "output_dir": str(Path(config.output_dir) / "checkpoints"),
        "learning_rate": hp["learning_rate"],
        "num_train_epochs": hp["num_train_epochs"],
        "per_device_train_batch_size": hp["per_device_train_batch_size"],
        "per_device_eval_batch_size": hp["per_device_train_batch_size"],
        "gradient_accumulation_steps": hp["gradient_accumulation_steps"],
        "warmup_ratio": hp["warmup_ratio"],
        "weight_decay": hp["weight_decay"],
        "max_grad_norm": hp["max_grad_norm"],
        "lr_scheduler_type": config.lr_scheduler_type,
        "logging_steps": hp["logging_steps"],
        "logging_first_step": True,
        "eval_strategy": "steps" if has_eval else "no",
        "eval_steps": hp["eval_steps"] if has_eval else None,
        "save_strategy": "steps",
        "save_steps": hp["save_steps"],
        "save_total_limit": 2,
        "seed": hp["seed"],
        "bf16": dtype == torch.bfloat16,
        "fp16": dtype == torch.float16,
        "gradient_checkpointing": config.gradient_checkpointing,
        "include_num_input_tokens_seen": True,
        "report_to": [],
        "disable_tqdm": True,
    }


def _adapter_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def run_training(config: TrainingConfig) -> int:
    """Run the job end to end; the exit code is 0 unless it failed."""
    signal.signal(signal.SIGTERM, _on_sigterm)
    emit("started", version=__version__, job_id=config.job_id, method=config.method,
         base_model=config.base_model, adapter=config.adapter, hyperparameters=config.hyperparameters)
    sampler = GpuSampler(lambda gpus: emit("gpu", gpus=gpus), config.gpu_sample_seconds).start()
    try:
        emit("phase", phase="preparing_data")
        train_rows = read_rows(config.train_file, config.method)
        eval_rows = (
            read_rows(config.eval_file, config.method)
            if config.eval_file and Path(config.eval_file).exists()
            else []
        )
        emit("phase", phase="preparing_data", train_rows=len(train_rows), eval_rows=len(eval_rows))

        from datasets import Dataset
        from peft import LoraConfig

        if config.method == "sft":
            train_rows, eval_rows = _sft_rows(train_rows), _sft_rows(eval_rows)
        train_ds = Dataset.from_list(train_rows)
        eval_ds = Dataset.from_list(eval_rows) if eval_rows else None

        emit("phase", phase="loading_model")
        model, tokenizer, dtype = _load_model(config)
        hp = config.hyperparameters
        peft_config = LoraConfig(
            r=hp["lora_r"],
            lora_alpha=hp["lora_alpha"],
            lora_dropout=hp["lora_dropout"],
            target_modules=config.lora_target_modules,
            task_type="CAUSAL_LM",
        )
        args = _common_args(config, eval_ds is not None, dtype)
        callback = _callback_class()()
        if config.method == "sft":
            from trl import SFTConfig, SFTTrainer

            trainer = SFTTrainer(
                model=model,
                args=SFTConfig(max_length=hp["max_seq_length"], completion_only_loss=True, **args),
                train_dataset=train_ds,
                eval_dataset=eval_ds,
                processing_class=tokenizer,
                peft_config=peft_config,
                callbacks=[callback],
            )
        else:
            from trl import DPOConfig, DPOTrainer

            trainer = DPOTrainer(
                model=model,
                args=DPOConfig(max_length=hp["max_seq_length"], beta=hp["dpo_beta"], **args),
                train_dataset=train_ds,
                eval_dataset=eval_ds,
                processing_class=tokenizer,
                peft_config=peft_config,
                callbacks=[callback],
            )
        trainer.train()
        if _cancel_requested:
            emit("finished", status="cancelled")
            return 0
        if eval_ds is not None:
            trainer.evaluate()

        emit("phase", phase="saving")
        adapter_dir = Path(config.output_dir) / "adapter"
        trainer.save_model(str(adapter_dir))
        tokenizer.save_pretrained(str(adapter_dir))
        (adapter_dir / "xtm_one_training.json").write_text(
            json.dumps({"job_id": config.job_id, "trainer_version": __version__,
                        "base_model": config.base_model, "method": config.method,
                        "adapter": config.adapter, "hyperparameters": config.hyperparameters},
                       indent=2, sort_keys=True),
            encoding="utf-8",
        )
        emit("artifact", kind="lora_adapter", path=str(adapter_dir), size_bytes=_adapter_size(adapter_dir),
             base_model=config.base_model)
        emit("finished", status="completed")
        return 0
    except Exception as exc:
        traceback.print_exc()
        emit("finished", status="cancelled" if _cancel_requested else "failed",
             error=f"{type(exc).__name__}: {exc}"[:2000])
        return 0 if _cancel_requested else 1
    finally:
        sampler.stop()
