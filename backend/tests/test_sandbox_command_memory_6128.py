"""#6128: the memory of the command containers (sandbox_workspace.memory)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.services.sandbox_workspace import memory


@pytest.mark.parametrize(
    ("value", "expected"),
    [("8Gi", 8 * 1024**3), ("512Mi", 512 * 1024**2), ("4294967296", 4294967296), ("1.5Gi", int(1.5 * 1024**3))],
)
def test_a_memory_quantity_is_read_in_bytes(value: str, expected: int) -> None:
    assert memory.parse_quantity(value) == expected


@pytest.mark.parametrize("value", ["", "lots", "8GB", "-1Gi", "0", True])
def test_what_is_not_a_quantity_is_none(value: object) -> None:
    assert memory.parse_quantity(value) is None


def _pod(reason: str, *, finished: str = "2026-12-18T01:17:00Z", restarts: int = 4) -> dict:
    return {
        "metadata": {"name": "copilot-python-dev-sandbox-pool-x95gm"},
        "spec": {
            "containers": [
                {"name": "egress", "resources": {"limits": {"memory": "64Mi"}}},
                {"name": "sandbox", "resources": {"limits": {"memory": "4Gi"}}},
            ]
        },
        "status": {
            "containerStatuses": [
                {"name": "egress", "restartCount": 0, "state": {"running": {}}},
                {
                    "name": "sandbox",
                    "restartCount": restarts,
                    "state": {"running": {}},
                    "lastState": {"terminated": {"reason": reason, "exitCode": 137, "finishedAt": finished}},
                },
            ]
        },
    }


def test_a_running_pod_whose_last_end_was_an_oom_kill_names_it_with_the_limit() -> None:
    found = memory.termination_of(_pod("OOMKilled"))
    assert found is not None and found.oom and found.restarts == 4 and found.limit_bytes == 4 * 1024**3
    words = found.words()
    assert words.startswith("out of memory (limit 4 GiB)") and "x95gm" in words


def test_a_termination_before_the_run_started_is_not_its_cause() -> None:
    since = datetime(2026, 12, 18, 2, 0, tzinfo=UTC)
    assert memory.termination_of(_pod("OOMKilled", finished="2026-12-18T01:17:00Z"), since=since) is None


def test_a_pod_that_never_ended_has_no_termination() -> None:
    pod = _pod("OOMKilled")
    pod["status"]["containerStatuses"][1].pop("lastState")
    assert memory.termination_of(pod) is None


class _Kube:
    def __init__(self, pods: dict[str, dict], batch: dict | None, pool: dict | None = None) -> None:
        self.pods, self.batch, self.pool = pods, batch, pool
        self.selectors: list[str] = []

    async def get_custom(self, _group, _version, plural, _name):
        return self.batch if plural == "batchsandboxes" else self.pool

    async def get_pod(self, name):
        return self.pods.get(name)

    async def list_pods(self, selector):
        self.selectors.append(selector)
        return list(self.pods.values())


async def test_the_pool_pod_of_a_sandbox_is_read_through_its_allocation() -> None:
    batch = {"metadata": {"annotations": {memory.ALLOC_STATUS_ANNOTATION: json.dumps({"pods": ["p1"]})}}}
    kube = _Kube({"p1": _pod("OOMKilled")}, batch)
    found = await memory.last_termination("sbx-1", client=kube)
    assert found is not None and found.oom and kube.selectors == []


async def test_a_sandbox_without_allocation_reads_its_labelled_pods() -> None:
    kube = _Kube({"p1": _pod("Error")}, {"metadata": {}})
    found = await memory.last_termination("sbx-1", client=kube)
    assert found is not None and not found.oom and "Error" in found.words()
    assert kube.selectors == [f"{memory.BATCHSANDBOX_NAME_LABEL}=sbx-1"]


async def test_an_unreadable_cluster_answers_none() -> None:
    class _Broken(_Kube):
        async def get_custom(self, *_a):
            raise RuntimeError("403")

    assert await memory.last_termination("sbx-1", client=_Broken({}, None)) is None


async def test_the_pool_memory_is_the_limit_of_its_sandbox_container(monkeypatch) -> None:
    from app.core.config import settings

    monkeypatch.setattr(settings, "opensandbox_k8s_pool_names", {"python-dev": "copilot-python-dev-sandbox-pool"})
    pool = {
        "spec": {
            "template": {"spec": {"containers": [{"name": "sandbox", "resources": {"limits": {"memory": "4Gi"}}}]}}
        }
    }
    assert await memory.pool_memory_limit("python-dev", client=_Kube({}, None, pool)) == 4 * 1024**3
    assert await memory.pool_memory_limit("nodejs-dev", client=_Kube({}, None, pool)) is None
