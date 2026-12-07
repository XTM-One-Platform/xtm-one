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

An SFT file holding trajectory rows (``data.py``) is tokenized here, the loss
on the assistant turns only (``trajectories.py``), before the model is loaded:
a row the model's chat template cannot render fails the job in seconds.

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
from xtm_one_trainer.data import read_numbered_rows, rows_kind
from xtm_one_trainer.events import emit
from xtm_one_trainer.gpu import GpuSampler
from xtm_one_trainer.metrics import build_metric
from xtm_one_trainer.trajectories import count_longer_than, tokenize_trajectories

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


# Kept free of the model on a GPU that shares the host's memory: the trainer's
# own process, the batch's activations and the optimizer state live there too.
_SHARED_MEMORY_HEADROOM = 8 * 1024**3


def _available_host_memory(meminfo: str = "/proc/meminfo") -> int | None:
    """``MemAvailable``, in bytes: free memory plus the page cache the kernel can reclaim."""
    try:
        with open(meminfo, encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _shared_memory_budget(integrated: bool, available: int | None) -> dict[Any, int] | None:
    """The ``max_memory`` that places a model on a GPU sharing the host's memory.

    On such a GPU (a DGX Spark's, say) the CUDA free-memory figure leaves out
    the page cache, which a model download or an image pull has just filled:
    ``device_map="auto"`` then sees too little room and sends weights to disk,
    which a fused MoE checkpoint cannot be re-saved for. The kernel's
    ``MemAvailable`` counts the cache it can reclaim, so it is the budget, less
    a headroom, for the GPU and the host alike since both draw on it. ``None``
    on a discrete GPU, where accelerate's own figures hold.
    """
    if not integrated or not available or available <= _SHARED_MEMORY_HEADROOM:
        return None
    budget = available - _SHARED_MEMORY_HEADROOM
    return {0: budget, "cpu": budget}


def _single_row(value: Any) -> Any:
    """A token list with a batch axis of one, unwrapped; anything else as it is."""
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], list):
        return value[0]
    return value


def _follow_chat_template_contract(tokenizer: Any) -> Any:
    """Make ``apply_chat_template`` behave as transformers documents it.

    TRL tokenizes each conversation through it and relies on that contract: no
    generation prompt unless asked, and one conversation in, one flat token list
    out. A tokenizer shipped as model repository code (``trust_remote_code``)
    may differ on both, adding a generation prompt after the answer or keeping
    a batch axis, which trains on a context the model never sees. A tokenizer
    that already follows the contract is unchanged by this.
    """
    original = tokenizer.apply_chat_template

    def apply_chat_template(conversation: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("add_generation_prompt", False)
        result = original(conversation, *args, **kwargs)
        single = isinstance(conversation, list) and (not conversation or isinstance(conversation[0], dict))
        if not single or not kwargs.get("tokenize", True) or kwargs.get("return_tensors") is not None:
            return result
        if isinstance(result, dict) or hasattr(result, "keys"):
            for key in list(result.keys()):
                result[key] = _single_row(result[key])
            return result
        return _single_row(result)

    tokenizer.apply_chat_template = apply_chat_template
    return tokenizer


def _checkpoint_quantization(config: TrainingConfig) -> str | None:
    """The quantization a checkpoint ships in (``fp8``...), or ``None``."""
    from transformers import AutoConfig

    model_config = AutoConfig.from_pretrained(config.base_model, trust_remote_code=config.trust_remote_code)
    quantization = getattr(model_config, "quantization_config", None)
    if quantization is None:
        return None
    if isinstance(quantization, dict):
        return str(quantization.get("quant_method") or "quantized")
    return str(getattr(quantization, "quant_method", None) or "quantized")


def _load_tokenizer(config: TrainingConfig) -> Any:
    from transformers import AutoTokenizer

    tokenizer = _follow_chat_template_contract(
        AutoTokenizer.from_pretrained(config.base_model, trust_remote_code=config.trust_remote_code)
    )
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token
    return tokenizer


def _load_model(config: TrainingConfig):
    import torch
    from transformers import AutoModelForCausalLM, BitsAndBytesConfig

    dtype = torch.bfloat16 if config.bf16 and torch.cuda.is_bf16_supported() else torch.float16
    kwargs: dict[str, Any] = {
        "dtype": dtype,
        "device_map": "auto",
        "trust_remote_code": config.trust_remote_code,
    }
    if torch.cuda.device_count() == 1:
        budget = _shared_memory_budget(
            bool(torch.cuda.get_device_properties(0).is_integrated), _available_host_memory()
        )
        if budget:
            kwargs["max_memory"] = budget
    # A checkpoint published quantized (an FP8 release, say) trains as it is:
    # its own quantization config loads it, and LoRA goes on top. QLoRA would
    # quantize it a second time, which transformers refuses.
    shipped = _checkpoint_quantization(config)
    if shipped and config.adapter == "qlora":
        raise ValueError(
            f"{config.base_model} is already quantized ({shipped}): train it with the 'lora' adapter"
        )
    if config.adapter == "qlora":
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True,
        )
    return AutoModelForCausalLM.from_pretrained(config.base_model, **kwargs), dtype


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
        # transformers 5 folds the ratio into warmup_steps: below 1, a share of the steps.
        "warmup_steps": hp["warmup_ratio"],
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


def _answer_held_out(config: TrainingConfig, model: Any, tokenizer: Any, rows: list[dict[str, Any]]) -> str | None:
    """Answer the held-out rows when the job asks; why it could not, else ``None``.

    The adapter is saved by then: a failure here (memory, a model that cannot
    generate) leaves the job completed and says why its entries have no answer.
    """
    if not config.answer_held_out or not rows:
        return None
    if rows_kind(rows, config.method) == "trajectory":
        # Its tool calls need the tools to run: only the adapter served to the agent answers it.
        return "held-out trajectory rows are not answered by the bare model"
    from xtm_one_trainer.answers import answer_held_out

    hp = config.hyperparameters
    emit("phase", phase="answering_held_out", entries=len(rows))
    try:
        answer_held_out(
            model,
            tokenizer,
            rows,
            config.method,
            max_new_tokens=config.answer_max_new_tokens or hp["max_seq_length"],
            batch_size=hp["per_device_train_batch_size"],
            should_stop=lambda: _cancel_requested,
        )
    except Exception as exc:
        traceback.print_exc()
        return f"{type(exc).__name__}: {exc}"[:2000]
    return None


def _adapter_targets(config: TrainingConfig) -> dict[str, Any]:
    """What the adapter carries, for whoever serves it.

    ``moe_lora_3d``: LoRA on fused MoE expert weights, which vLLM loads only
    with ``--enable-mixed-moe-lora-format`` and ``is_3d_lora_weight``.
    """
    return {
        "lora_target_modules": config.lora_target_modules,
        "lora_target_parameters": config.lora_target_parameters,
        "moe_lora_3d": bool(config.lora_target_parameters),
    }


def _adapter_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def run_training(config: TrainingConfig) -> int:
    """Run the job end to end; the exit code is 0 unless it failed."""
    signal.signal(signal.SIGTERM, _on_sigterm)
    emit("started", version=__version__, job_id=config.job_id, method=config.method,
         base_model=config.base_model, adapter=config.adapter, hyperparameters=config.hyperparameters,
         lora_target_modules=config.lora_target_modules, lora_target_parameters=config.lora_target_parameters)
    sampler = GpuSampler(lambda gpus: emit("gpu", gpus=gpus), config.gpu_sample_seconds).start()
    try:
        emit("phase", phase="preparing_data")
        numbered_train = read_numbered_rows(config.train_file, config.method)
        numbered_eval = (
            read_numbered_rows(config.eval_file, config.method)
            if config.eval_file and Path(config.eval_file).exists()
            else []
        )
        train_rows = [row for _number, row in numbered_train]
        eval_rows = [row for _number, row in numbered_eval]
        kind = rows_kind(train_rows + eval_rows, config.method)
        emit("phase", phase="preparing_data", train_rows=len(train_rows), eval_rows=len(eval_rows), rows_kind=kind)

        from datasets import Dataset
        from peft import LoraConfig

        hp = config.hyperparameters
        tokenizer = _load_tokenizer(config)
        held_out = list(eval_rows)
        if kind == "trajectory":
            # One trajectory row makes the whole file train that way: a
            # single-turn row is a trajectory of one assistant turn.
            rows = len(train_rows), len(eval_rows)
            train_rows = tokenize_trajectories(tokenizer, numbered_train, config.train_file)
            eval_rows = tokenize_trajectories(tokenizer, numbered_eval, config.eval_file or "")
            truncated = count_longer_than(train_rows + eval_rows, hp["max_seq_length"])
            longest = max(len(sample["input_ids"]) for sample in train_rows + eval_rows)
            emit("phase", phase="preparing_data", rows_kind=kind, train_samples=len(train_rows),
                 eval_samples=len(eval_rows), truncated_samples=truncated, longest_sample_tokens=longest)
            # A log line too: the job page shows the log, not a phase's fields.
            print(f"trajectory rows: {rows[0]} train and {rows[1]} held out, as {len(train_rows)} and "
                  f"{len(eval_rows)} samples, the longest {longest} tokens; {truncated} longer than "
                  f"max_seq_length ({hp['max_seq_length']}) are cut there, and what they train on past it is lost",
                  flush=True)
        elif config.method == "sft":
            train_rows, eval_rows = _sft_rows(train_rows), _sft_rows(eval_rows)
        else:
            # A held-out row carries the platform's entry id, not a training column.
            eval_rows = [{k: row[k] for k in ("prompt", "chosen", "rejected")} for row in eval_rows]
        train_ds = Dataset.from_list(train_rows)
        eval_ds = Dataset.from_list(eval_rows) if eval_rows else None

        emit("phase", phase="loading_model")
        model, dtype = _load_model(config)
        peft_config = LoraConfig(
            r=hp["lora_r"],
            lora_alpha=hp["lora_alpha"],
            lora_dropout=hp["lora_dropout"],
            target_modules=config.lora_target_modules,
            target_parameters=config.lora_target_parameters,
            task_type="CAUSAL_LM",
        )
        args = _common_args(config, eval_ds is not None, dtype)
        callback = _callback_class()()
        if config.method == "sft":
            from trl import SFTConfig, SFTTrainer

            trainer = SFTTrainer(
                model=model,
                # Packing would join conversations into one sequence, which
                # models with sparse attention or n-gram lookups do not keep apart.
                # Trajectory rows come tokenized with their own labels, which
                # TRL uses as they are and cuts to max_length.
                args=SFTConfig(max_length=hp["max_seq_length"], completion_only_loss=kind != "trajectory",
                               packing=False, **args),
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
        targets = _adapter_targets(config)
        (adapter_dir / "xtm_one_training.json").write_text(
            json.dumps({"job_id": config.job_id, "trainer_version": __version__,
                        "base_model": config.base_model, "method": config.method,
                        "adapter": config.adapter, "hyperparameters": config.hyperparameters,
                        "rows_kind": kind, **targets},
                       indent=2, sort_keys=True),
            encoding="utf-8",
        )
        emit("artifact", kind="lora_adapter", path=str(adapter_dir), size_bytes=_adapter_size(adapter_dir),
             base_model=config.base_model, **targets)
        answer_error = _answer_held_out(config, trainer.model, tokenizer, held_out)
        if _cancel_requested:
            emit("finished", status="cancelled")
            return 0
        emit("finished", status="completed", **({"answer_error": answer_error} if answer_error else {}))
        return 0
    except Exception as exc:
        traceback.print_exc()
        emit("finished", status="cancelled" if _cancel_requested else "failed",
             error=f"{type(exc).__name__}: {exc}"[:2000])
        return 0 if _cancel_requested else 1
    finally:
        sampler.stop()
