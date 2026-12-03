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

"""GPU telemetry through NVML: memory, utilisation, temperature and power.

LLaMA-Factory shows VRAM only when ``RECORD_VRAM`` is set; here every visible
GPU is sampled on a fixed period for the whole job, and the sample is one
``gpu`` event. Without NVML (no driver in the container) the sampler reports
nothing rather than failing the job.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


def _nvml() -> Any | None:
    try:
        import pynvml  # nvidia-ml-py

        pynvml.nvmlInit()
        return pynvml
    except Exception:
        return None


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


def sample(nvml: Any | None = None) -> list[dict[str, Any]]:
    """One reading of every visible GPU; an empty list without NVML."""
    nvml = nvml or _nvml()
    if nvml is None:
        return []
    gpus: list[dict[str, Any]] = []
    for index in range(nvml.nvmlDeviceGetCount()):
        handle = nvml.nvmlDeviceGetHandleByIndex(index)
        reading: dict[str, Any] = {"index": index, "name": _text(nvml.nvmlDeviceGetName(handle))}
        try:
            memory = nvml.nvmlDeviceGetMemoryInfo(handle)
            reading["memory_used_mb"] = round(memory.used / 2**20)
            reading["memory_total_mb"] = round(memory.total / 2**20)
        except Exception:
            pass
        try:
            reading["utilization_pct"] = nvml.nvmlDeviceGetUtilizationRates(handle).gpu
        except Exception:
            pass
        try:
            reading["temperature_c"] = nvml.nvmlDeviceGetTemperature(handle, nvml.NVML_TEMPERATURE_GPU)
        except Exception:
            pass
        try:
            reading["power_w"] = round(nvml.nvmlDeviceGetPowerUsage(handle) / 1000.0, 1)
        except Exception:
            pass
        gpus.append(reading)
    return gpus


def driver_facts() -> dict[str, Any]:
    nvml = _nvml()
    if nvml is None:
        return {"nvml": False}
    facts: dict[str, Any] = {"nvml": True}
    try:
        facts["driver_version"] = _text(nvml.nvmlSystemGetDriverVersion())
    except Exception:
        pass
    try:
        version = nvml.nvmlSystemGetCudaDriverVersion()
        facts["cuda_driver_version"] = f"{version // 1000}.{(version % 1000) // 10}"
    except Exception:
        pass
    facts["gpus"] = sample(nvml)
    return facts


class GpuSampler:
    """Calls ``report(gpus)`` every ``period`` seconds until stopped."""

    def __init__(self, report: Callable[[list[dict[str, Any]]], None], period: float = 10.0):
        self._report = report
        self._period = max(1.0, float(period))
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="gpu-sampler", daemon=True)
        self._nvml = _nvml()

    def _run(self) -> None:
        while not self._stop.is_set():
            gpus = sample(self._nvml) if self._nvml else []
            if gpus:
                self._report(gpus)
            self._stop.wait(self._period)

    def start(self) -> GpuSampler:
        if self._nvml is not None:
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=5)
