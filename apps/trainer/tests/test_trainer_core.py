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

"""The trainer's pure modules: events, configuration, data and metrics."""

import io
import json
import math

import pytest

from xtm_one_trainer.config import ConfigError, parse_config, resolve_hyperparameters
from xtm_one_trainer.data import DataError, read_rows
from xtm_one_trainer.events import EVENT_PREFIX, emit, format_event, parse_event
from xtm_one_trainer.metrics import build_metric, log_kind


def test_an_event_round_trips_and_non_finite_numbers_become_null():
    line = format_event("metric", step=3, values={"loss": float("nan"), "lr": 1e-4})
    assert line.startswith(EVENT_PREFIX)
    event = parse_event(line)
    assert event == {"v": 1, "type": "metric", "step": 3, "values": {"loss": None, "lr": 1e-4}}


def test_a_log_line_or_an_unknown_type_is_not_an_event():
    assert parse_event("loading checkpoint shards: 50%") is None
    assert parse_event(EVENT_PREFIX + '{"type": "nope"}') is None
    assert parse_event(EVENT_PREFIX + "{not json") is None
    with pytest.raises(ValueError):
        format_event("nope")


def test_emit_writes_one_flushed_line():
    out = io.StringIO()
    emit("finished", stream=out, status="completed")
    assert out.getvalue().count("\n") == 1
    assert parse_event(out.getvalue().strip())["status"] == "completed"


def _config(**over):
    base = {"job_id": "j1", "method": "sft", "base_model": "Qwen/Qwen3-8B"}
    base.update(over)
    return base


def test_defaults_fill_every_hyperparameter():
    config = parse_config(_config())
    assert config.hyperparameters["learning_rate"] == 2e-4
    assert config.hyperparameters["lora_r"] == 16
    assert config.adapter == "lora"


@pytest.mark.parametrize(
    "over, message",
    [
        ({"method": "ppo"}, "method"),
        ({"adapter": "full"}, "adapter"),
        ({"hyperparameters": {"lora_r": 0}}, "lora_r"),
        ({"hyperparameters": {"lora_r": 2.5}}, "integer"),
        ({"hyperparameters": {"learning_rate": True}}, "number"),
        ({"hyperparameters": {"nope": 1}}, "unknown hyper-parameter"),
        ({"surprise": 1}, "unknown field"),
        ({"lora_target_modules": []}, "lora_target_modules"),
        ({"base_model": " "}, "base_model"),
    ],
)
def test_a_bad_configuration_is_refused_by_name(over, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(_config(**over))


def test_an_integer_given_as_float_is_accepted():
    assert resolve_hyperparameters({"lora_r": 8.0})["lora_r"] == 8


def _write(tmp_path, rows):
    path = tmp_path / "train.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n\n", encoding="utf-8")
    return path


def test_sft_rows_are_read_and_checked(tmp_path):
    rows = [{"messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}]}]
    assert read_rows(_write(tmp_path, rows), "sft") == rows


def test_an_sft_row_not_ending_on_the_answer_is_refused_with_its_line(tmp_path):
    rows = [{"messages": [{"role": "user", "content": "q"}]}]
    with pytest.raises(DataError, match=r"train.jsonl:1.*assistant"):
        read_rows(_write(tmp_path, rows), "sft")


def test_dpo_rows_need_a_prompt_and_two_answers(tmp_path):
    good = {
        "prompt": [{"role": "user", "content": "q"}],
        "chosen": [{"role": "assistant", "content": "good"}],
        "rejected": [{"role": "assistant", "content": "bad"}],
    }
    assert read_rows(_write(tmp_path, [good]), "dpo") == [good]
    with pytest.raises(DataError, match="rejected"):
        read_rows(_write(tmp_path, [{**good, "rejected": []}]), "dpo")


def test_an_empty_file_is_refused(tmp_path):
    path = tmp_path / "train.jsonl"
    path.write_text("\n", encoding="utf-8")
    with pytest.raises(DataError, match="no rows"):
        read_rows(path, "sft")


def test_a_train_log_becomes_a_metric_with_progress_and_throughput():
    metric = build_metric(
        {"loss": 1.25, "learning_rate": 1e-4, "grad_norm": 0.8, "epoch": 0.5},
        step=50, total_steps=200, epoch=0.5, elapsed_s=100.0, tokens_seen=400_000,
        vram={"vram_allocated_gb": 30.5},
    )
    assert metric["kind"] == "train"
    assert metric["percentage"] == 25.0
    assert metric["remaining_s"] == 300.0
    assert metric["throughput_tokens_s"] == 4000.0
    assert metric["values"] == {"loss": 1.25, "lr": 1e-4, "grad_norm": 0.8, "vram_allocated_gb": 30.5}


def test_dpo_rewards_and_eval_logs_are_kept_and_nan_dropped():
    logs = {"eval_loss": 0.5, "eval_rewards/margins": 1.2, "eval_rewards/accuracies": 0.75,
            "eval_runtime": 3.0, "eval_logps/chosen": math.nan}
    metric = build_metric(logs, step=10, total_steps=10, epoch=1.0, elapsed_s=5.0)
    assert metric["kind"] == "eval"
    assert metric["values"] == {"eval_loss": 0.5, "eval_rewards/margins": 1.2, "eval_rewards/accuracies": 0.75}
    assert metric["remaining_s"] == 0.0


def test_the_end_of_training_log_is_a_summary():
    assert log_kind({"train_runtime": 10.0, "train_loss": 0.4}) == "summary"


def test_a_step_log_with_its_token_throughput_stays_a_train_log():
    # A step log of transformers 4.57 / TRL 0.24 on a GB10: train_runtime rides
    # along with train_tokens_per_second, and the loss curve must still get it.
    step_log = {"loss": 1.4471, "grad_norm": 1.518, "learning_rate": 0.0002, "entropy": 1.747,
                "num_tokens": 8848.0, "mean_token_accuracy": 0.6, "train_runtime": 6.63,
                "train_tokens_per_second": 1333.97, "epoch": 0.29}
    assert log_kind(step_log) == "train"
