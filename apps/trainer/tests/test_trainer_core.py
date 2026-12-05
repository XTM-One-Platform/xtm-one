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

"""The trainer's pure modules: events, configuration, data, metrics and the preflight checks."""

import io
import json
import math

import pytest

from xtm_one_trainer.config import ConfigError, parse_config, resolve_hyperparameters
from xtm_one_trainer.data import DataError, read_rows
from xtm_one_trainer.events import EVENT_PREFIX, emit, format_event, parse_event
from xtm_one_trainer.metrics import build_metric, log_kind
from xtm_one_trainer.preflight import cuda_version_problem, gpu_operation_problem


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
        ({"lora_target_parameters": []}, "lora_target_parameters"),
        ({"lora_target_parameters": "mlp.experts"}, "lora_target_parameters"),
        ({"trust_remote_code": "yes"}, "trust_remote_code"),
        ({"answer_held_out": 1}, "answer_held_out"),
        ({"answer_max_new_tokens": 0}, "answer_max_new_tokens"),
        ({"answer_max_new_tokens": True}, "answer_max_new_tokens"),
        ({"base_model": " "}, "base_model"),
    ],
)
def test_a_bad_configuration_is_refused_by_name(over, message):
    with pytest.raises(ConfigError, match=message):
        parse_config(_config(**over))


def test_expert_weights_and_remote_code_are_off_unless_asked():
    config = parse_config(_config())
    assert config.lora_target_parameters is None
    assert config.trust_remote_code is False
    asked = parse_config(_config(
        lora_target_parameters=["mlp.experts.gate_up_proj", "mlp.experts.down_proj"], trust_remote_code=True,
    ))
    assert asked.lora_target_parameters == ["mlp.experts.gate_up_proj", "mlp.experts.down_proj"]
    assert asked.trust_remote_code is True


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


def test_a_gpu_sharing_host_memory_gets_the_reclaimable_memory_as_budget(tmp_path):
    from xtm_one_trainer.train import (
        _SHARED_MEMORY_HEADROOM,
        _available_host_memory,
        _shared_memory_budget,
    )

    meminfo_file = tmp_path / "meminfo"
    meminfo_file.write_text("MemTotal:       127535548 kB\nMemFree:         3000000 kB\nMemAvailable:   123731968 kB\n")
    available = _available_host_memory(str(meminfo_file))
    assert available == 123731968 * 1024
    budget = available - _SHARED_MEMORY_HEADROOM
    assert _shared_memory_budget(True, available) == {0: budget, "cpu": budget}
    # A discrete GPU keeps accelerate's own figures; an unreadable meminfo too.
    assert _shared_memory_budget(False, available) is None
    assert _shared_memory_budget(True, _available_host_memory(str(tmp_path / "missing"))) is None
    assert _shared_memory_budget(True, _SHARED_MEMORY_HEADROOM) is None


class _RepositoryTokenizer:
    """A tokenizer from model repository code: a generation prompt by default, a batch axis kept."""

    def __init__(self):
        self.calls = []

    def apply_chat_template(self, conversation, add_generation_prompt=True, tokenize=False, return_dict=False, **kwargs):
        self.calls.append(add_generation_prompt)
        ids = [1, 2] + ([9] if add_generation_prompt else [])
        if not tokenize:
            return "text"
        return {"input_ids": [ids], "attention_mask": [[1] * len(ids)]} if return_dict else [ids]


def test_a_repository_tokenizer_follows_the_chat_template_contract():
    from xtm_one_trainer.train import _follow_chat_template_contract

    tokenizer = _follow_chat_template_contract(_RepositoryTokenizer())
    messages = [{"role": "user", "content": "hi"}]
    # TRL's call for prompt + answer: no generation prompt after it, one flat list.
    assert tokenizer.apply_chat_template(messages, tokenize=True, return_dict=True) == {
        "input_ids": [1, 2], "attention_mask": [1, 1]}
    assert tokenizer.apply_chat_template(messages, tokenize=True, add_generation_prompt=True) == [1, 2, 9]
    # A batch of conversations keeps its axis, and text stays text.
    assert tokenizer.apply_chat_template([messages], tokenize=True) == [[1, 2]]
    assert tokenizer.apply_chat_template(messages) == "text"


def test_a_tokenizer_already_following_the_contract_is_unchanged():
    from xtm_one_trainer.train import _follow_chat_template_contract

    class Standard:
        def apply_chat_template(self, conversation, add_generation_prompt=False, tokenize=True, return_dict=False):
            return {"input_ids": [5, 6, 7]} if return_dict else [5, 6, 7]

    tokenizer = _follow_chat_template_contract(Standard())
    assert tokenizer.apply_chat_template([{"role": "user", "content": "x"}], return_dict=True) == {"input_ids": [5, 6, 7]}
    assert tokenizer.apply_chat_template([{"role": "user", "content": "x"}]) == [5, 6, 7]


def test_held_out_answers_are_off_unless_asked():
    config = parse_config(_config())
    assert config.answer_held_out is False and config.answer_max_new_tokens is None
    asked = parse_config(_config(answer_held_out=True, answer_max_new_tokens=512))
    assert asked.answer_held_out is True and asked.answer_max_new_tokens == 512


def test_a_held_out_row_is_asked_what_comes_before_its_answer():
    from xtm_one_trainer.answers import (
        answer_length,
        batches,
        entry_key,
        left_pad,
        prompt_messages,
    )

    system = {"role": "system", "content": "s"}
    user = {"role": "user", "content": "q"}
    sft = {"id": "e-1", "messages": [system, user, {"role": "assistant", "content": "a"}]}
    assert prompt_messages(sft, "sft") == [system, user]
    assert prompt_messages({"prompt": [user], "chosen": [], "rejected": []}, "dpo") == [user]
    assert entry_key(sft, 3) == "e-1"
    assert entry_key({"messages": []}, 3) == "3"
    assert left_pad([[5, 6, 7], [8]], 0) == ([[5, 6, 7], [0, 0, 8]], [[1, 1, 1], [0, 0, 1]])
    assert answer_length([4, 9, 2, 0, 0], {2, 0}) == 2
    assert answer_length([4, 9], {2}) == 2
    assert [len(b) for b in batches(list(range(10)), 4)] == [4, 4, 2]


def test_every_held_out_row_is_answered_by_the_fine_tuned_model_then_its_base(monkeypatch, capsys):
    import contextlib

    from xtm_one_trainer import answers

    class Model:
        adapter_on = True

        def eval(self):
            return self

        @contextlib.contextmanager
        def disable_adapter(self):
            self.adapter_on = False
            yield
            self.adapter_on = True

    class Tokenizer:
        # transformers 5: a mapping, not the ids themselves.
        def apply_chat_template(self, messages, tokenize, add_generation_prompt):
            assert tokenize and add_generation_prompt
            ids = [1] * len(messages[-1]["content"])
            return {"input_ids": ids, "attention_mask": [1] * len(ids)}

    model = Model()

    def fake_generate(model_, tokenizer, prompts, max_new_tokens):
        who = "tuned" if model_.adapter_on else "base"
        return [(f"{who}:{len(p)}", 4 if who == "tuned" else max_new_tokens) for p in prompts]

    monkeypatch.setattr(answers, "_generate", fake_generate)
    rows = [{"id": f"e{i}", "messages": [{"role": "user", "content": "x" * (i + 1)},
                                           {"role": "assistant", "content": "a"}]} for i in range(3)]
    count = answers.answer_held_out(model, Tokenizer(), rows, "sft", max_new_tokens=8, batch_size=2,
                                    should_stop=lambda: False)
    assert count == 6
    events = [parse_event(line) for line in capsys.readouterr().out.splitlines()]
    assert [(e["subject"], e["entry"], e["answer"]) for e in events] == [
        ("fine_tuned", "e0", "tuned:1"), ("fine_tuned", "e1", "tuned:2"), ("fine_tuned", "e2", "tuned:3"),
        ("base", "e0", "base:1"), ("base", "e1", "base:2"), ("base", "e2", "base:3"),
    ]
    assert [e["cut"] for e in events] == [False, False, False, True, True, True]
    # A cancel stops at the next batch.
    assert answers.answer_held_out(model, Tokenizer(), rows, "sft", max_new_tokens=8, batch_size=2,
                                   should_stop=lambda: True) == 0


@pytest.mark.parametrize(
    "returned",
    [[5, 6, 7], [[5, 6, 7]], {"input_ids": [5, 6, 7], "attention_mask": [1, 1, 1]}, {"input_ids": [[5, 6, 7]]}],
)
def test_a_prompt_is_read_as_flat_token_ids_whatever_the_template_returns(returned):
    from xtm_one_trainer import answers

    class Tokenizer:
        def apply_chat_template(self, messages, tokenize, add_generation_prompt):
            return returned

    assert answers.prompt_ids(Tokenizer(), [{"role": "user", "content": "x"}]) == [5, 6, 7]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Plain answer. ", ("Plain answer.", False)),
        ("<think>\n\n</think>\n\nIn STIX 2.1...", ("In STIX 2.1...", True)),
        ("<think>Let me recall what STIX is", ("", True)),
        ("reasoning only after the template opened it</think>\nAnswer", ("Answer", True)),
        ("An answer that names <think> blocks", ("An answer that names <think> blocks", False)),
    ],
)
def test_the_reasoning_before_an_answer_is_not_scored(text, expected):
    from xtm_one_trainer import answers

    assert answers.without_reasoning(text) == expected


@pytest.mark.parametrize(
    ("build", "driver", "refused"),
    [
        ("13.5", "13.0", False),  # minor version compatibility
        ("13.0", "13.0", False),
        ("12.8", "13.0", False),
        ("13.0", "12.9", True),
        (None, "13.0", False),
        ("13.5", None, False),
    ],
)
def test_the_driver_is_refused_only_for_an_older_cuda_major_version(build, driver, refused):
    problem = cuda_version_problem(build, driver)
    assert (problem is not None) is refused
    if refused:
        assert "update the NVIDIA driver" in problem


class _FakeTensor:
    def __init__(self, value):
        self.value = value

    def __matmul__(self, other):
        return _FakeTensor(self.value * other.value * 64)

    def float(self):
        return self

    def sum(self):
        return _FakeTensor(self.value * 64 * 64)

    def item(self):
        return self.value


class _FakeTorch:
    bfloat16 = "bf16"

    def __init__(self, fail=None, scale=1.0):
        self.fail = fail
        self.scale = scale
        self.cuda = self

    def ones(self, shape, device, dtype):
        if self.fail:
            raise RuntimeError(self.fail)
        return _FakeTensor(self.scale)

    def synchronize(self):
        pass


def test_a_gpu_whose_cuda_operation_runs_passes():
    assert gpu_operation_problem(_FakeTorch()) is None


def test_a_gpu_whose_cuda_operation_fails_or_is_wrong_is_refused():
    assert "fails on the GPU: no kernel image" in gpu_operation_problem(_FakeTorch(fail="no kernel image"))
    assert "wrong result" in gpu_operation_problem(_FakeTorch(scale=0.5))
