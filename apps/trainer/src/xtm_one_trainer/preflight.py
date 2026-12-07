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
training stack imports, that PyTorch sees at least one CUDA device, that the
driver is of the CUDA major version the image was built against, and that a
CUDA operation runs on the GPU.

A driver of the same major version but an older minor one is accepted: CUDA's
minor version compatibility runs a 13.5 build on a 13.0 driver. The operation
that has to run is what proves it on this driver, not the version numbers.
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


def cuda_version_problem(cuda_build: str | None, cuda_driver: str | None) -> str | None:
    """Why this driver cannot run this CUDA build, or None.

    Only the major version must match or be newer: within one major version
    CUDA's minor version compatibility applies, and `gpu_operation_problem`
    checks that it holds on this GPU.
    """
    built = _version_tuple(cuda_build)
    supported = _version_tuple(cuda_driver)
    if built and supported and supported[0] < built[0]:
        return f"the driver supports CUDA {cuda_driver}, the image needs CUDA {built[0]}: update the NVIDIA driver"
    return None


def gpu_operation_problem(torch: Any) -> str | None:
    """Why a small bf16 matrix product fails on the first GPU, or None."""
    try:
        a = torch.ones((64, 64), device="cuda", dtype=torch.bfloat16)
        total = float((a @ a).float().sum().item())
        torch.cuda.synchronize()
    except Exception as exc:
        return f"a CUDA operation fails on the GPU: {exc}"
    if total != 64.0 * 64 * 64:
        return f"a CUDA operation gives a wrong result on the GPU ({total})"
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
        else:
            operation = gpu_operation_problem(torch)
            if operation:
                problems.append(operation)
    except Exception as exc:
        problems.append(f"the training stack does not import: {exc}")
    facts = driver_facts()
    report["driver"] = facts
    if not facts.get("nvml"):
        problems.append("NVML is not reachable: no NVIDIA driver is visible in the container")
    version = cuda_version_problem(report.get("cuda_build"), facts.get("cuda_driver_version"))
    if version:
        problems.append(version)
    report["ok"] = not problems
    report["problems"] = problems
    return report


def main() -> int:
    report = run_preflight()
    print(json.dumps(report, sort_keys=True))
    return 0 if report["ok"] else 1
