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

"""The install check: the runner keeps a new version only if this passes.

Prints one JSON object on stdout (``ok``, ``version``, the reasons when not
ok, and what was found) and exits 0 when ok, 1 otherwise. It checks that the
training stack imports, that PyTorch sees at least one CUDA device, and that
the driver supports the CUDA version the image was built against.
"""

from __future__ import annotations

import json
from typing import Any

from xtm_one_trainer import __version__
from xtm_one_trainer.gpu import driver_facts


def _version_tuple(value: str | None) -> tuple[int, ...] | None:
    if not value:
        return None
    try:
        return tuple(int(part) for part in value.split(".")[:2])
    except ValueError:
        return None


def run_preflight() -> dict[str, Any]:
    problems: list[str] = []
    report: dict[str, Any] = {"version": __version__}
    try:
        import peft
        import torch
        import transformers
        import trl

        report["torch"] = torch.__version__
        report["transformers"] = transformers.__version__
        report["trl"] = trl.__version__
        report["peft"] = peft.__version__
        report["cuda_build"] = torch.version.cuda
        report["cuda_available"] = torch.cuda.is_available()
        report["device_count"] = torch.cuda.device_count() if torch.cuda.is_available() else 0
        report["bf16_supported"] = bool(torch.cuda.is_available() and torch.cuda.is_bf16_supported())
        if not torch.cuda.is_available():
            problems.append("PyTorch sees no CUDA device: start the container with GPU access (--gpus all)")
    except Exception as exc:
        problems.append(f"the training stack does not import: {exc}")
    facts = driver_facts()
    report["driver"] = facts
    if not facts.get("nvml"):
        problems.append("NVML is not reachable: no NVIDIA driver is visible in the container")
    built = _version_tuple(report.get("cuda_build"))
    supported = _version_tuple(facts.get("cuda_driver_version"))
    if built and supported and supported < built:
        problems.append(
            f"the driver supports CUDA {facts.get('cuda_driver_version')}, "
            f"the image needs {report.get('cuda_build')}: update the NVIDIA driver"
        )
    report["ok"] = not problems
    report["problems"] = problems
    return report


def main() -> int:
    report = run_preflight()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1
