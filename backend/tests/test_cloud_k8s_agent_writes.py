"""Agent write tools of the AWS, Google Cloud and Kubernetes integrations (#3928).

The "full-fledged agent integrations" rule of #3928: each inventory source is also an agent
integration with reads AND writes. Every vendor call is answered from recorded shapes
(EC2 query XML, Compute Engine JSON, Kubernetes API JSON); no network, no tenant.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from app.integrations.providers import aws_security
from app.integrations.providers import gcp_cloud as gc
from app.integrations.providers import kubernetes
from app.services.integration_read_only import integration_tool_access
from app.services.integration_tools import _SafeIntegrationExecutor
from app.tools.base import CallableToolExecutor

# --- AWS EC2 -------------------------------------------------------------------

_NS = 'xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"'
_AWS_WRITES = ("set_aws_ec2_tags", "start_aws_ec2_instance", "stop_aws_ec2_instance", "create_aws_ebs_snapshot")


class _Resp:
    def __init__(self, xml: str) -> None:
        self.status_code = 200
        self.content = xml.encode()


def _aws(monkeypatch: pytest.MonkeyPatch, answers: dict[str, str]) -> tuple[list[dict[str, list[str]]], Any]:
    calls: list[dict[str, list[str]]] = []

    async def _signed(**kwargs: Any) -> tuple[_Resp, None]:
        form = parse_qs(kwargs["raw_body"].decode())
        calls.append(form)
        return _Resp(answers.get(form["Action"][0], f"<Ok {_NS}/>")), None

    monkeypatch.setattr(aws_security, "_signed_request", _signed)
    executor = CallableToolExecutor()
    aws_security.build_tools("us-east-1||AKIA_TEST||secret", executor)
    return calls, executor


def test_aws_writes_are_declared_writes() -> None:
    defs = {d.name: d for d in aws_security.build_tools("us-east-1||AKIA_TEST||secret", CallableToolExecutor())}
    for name in _AWS_WRITES:
        assert defs[name].writes and not defs[name].read_only, name
        assert integration_tool_access(name) == "write", name


@pytest.mark.asyncio
async def test_aws_tags_create_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, executor = _aws(monkeypatch, {})
    out = await executor.handler("set_aws_ec2_tags")(resource_id="i-0abc12345678", tags="env=prod, owner=web")
    assert calls[0]["Action"] == ["CreateTags"]
    assert calls[0]["Tag.1.Key"] == ["env"] and calls[0]["Tag.1.Value"] == ["prod"]
    assert calls[0]["Tag.2.Key"] == ["owner"]
    assert "set on i-0abc12345678: env, owner" in out

    out = await executor.handler("set_aws_ec2_tags")(resource_id="vol-0abc12345678", tags="env", remove=True)
    assert calls[1]["Action"] == ["DeleteTags"] and "Tag.1.Value" not in calls[1]
    assert "removed from vol-0abc12345678" in out


@pytest.mark.asyncio
async def test_aws_tags_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, executor = _aws(monkeypatch, {})
    assert (await executor.handler("set_aws_ec2_tags")(resource_id="arn:x", tags="a=b")).startswith("Error:")
    assert (await executor.handler("set_aws_ec2_tags")(resource_id="i-0abc12345678", tags="")).startswith("Error:")
    assert "reserved" in await executor.handler("set_aws_ec2_tags")(resource_id="i-0abc12345678", tags="aws:x=1")
    assert calls == []


@pytest.mark.asyncio
async def test_aws_start_stop_read_the_new_state(monkeypatch: pytest.MonkeyPatch) -> None:
    def state(action: str, name: str) -> str:
        return (
            f"<{action}Response {_NS}><instancesSet><item><instanceId>i-0abc12345678</instanceId>"
            f"<currentState><name>{name}</name></currentState></item></instancesSet></{action}Response>"
        )

    calls, executor = _aws(
        monkeypatch,
        {"StopInstances": state("StopInstances", "stopping"), "StartInstances": state("StartInstances", "pending")},
    )
    out = await executor.handler("stop_aws_ec2_instance")(instance_id="i-0abc12345678", hibernate=True)
    assert calls[0]["InstanceId.1"] == ["i-0abc12345678"] and calls[0]["Hibernate"] == ["true"]
    assert "state now stopping" in out
    assert "state now pending" in await executor.handler("start_aws_ec2_instance")(instance_id="i-0abc12345678")
    assert (await executor.handler("start_aws_ec2_instance")(instance_id="web-01")).startswith("Error:")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_aws_ebs_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, executor = _aws(
        monkeypatch,
        {
            "CreateSnapshot": f"<CreateSnapshotResponse {_NS}><snapshotId>snap-0f00</snapshotId></CreateSnapshotResponse>"
        },
    )
    out = await executor.handler("create_aws_ebs_snapshot")(volume_id="vol-0abc12345678", description="before fix")
    assert calls[0]["VolumeId"] == ["vol-0abc12345678"] and calls[0]["Description"] == ["before fix"]
    assert "snap-0f00" in out
    assert (await executor.handler("create_aws_ebs_snapshot")(volume_id="i-0abc12345678")).startswith("Error:")


# --- Google Cloud Compute Engine -----------------------------------------------

_KEY = json.dumps({"type": "service_account", "project_id": "shop-prod", "client_email": "a@b", "private_key": "k"})
_GCP_TOKEN = f"projects/shop-prod||{_KEY}"
_INSTANCE = "/projects/shop-prod/zones/europe-west1-b/instances/web-01"


class _Router:
    def __init__(self, answers: dict[tuple[str, str], Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(
        self, _client: Any, method: str, url: str, _provider: str, _action: str, **kwargs: Any
    ) -> tuple[httpx.Response | None, str | None]:
        path = url.removeprefix(gc.COMPUTE_API)
        self.calls.append((method, path, kwargs))
        body = self.answers.get((method, path), {"kind": "compute#operation", "status": "RUNNING"})
        return httpx.Response(200, json=body, request=httpx.Request(method.upper(), url)), None


@pytest.fixture
def gcp(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(answers: dict[tuple[str, str], Any]) -> tuple[_Router, CallableToolExecutor]:
        router = _Router(answers)
        monkeypatch.setattr(gc, "safe_request", router)

        async def _token(_sa: str) -> tuple[str, str]:
            return "gcp-token", ""

        monkeypatch.setattr(gc, "access_token", _token)
        executor = CallableToolExecutor()
        gc.build_tools(_GCP_TOKEN, executor)
        return router, executor

    return install


@pytest.mark.asyncio
async def test_gcp_start_and_stop(gcp: Any) -> None:
    router, executor = gcp({})
    out = await executor.handler("stop_gcp_instance")(project="shop-prod", zone="europe-west1-b", instance="web-01")
    assert router.calls[0][:2] == ("post", f"{_INSTANCE}/stop") and "Stop requested" in out
    await executor.handler("start_gcp_instance")(project="shop-prod", zone="europe-west1-b", instance="web-01")
    assert router.calls[1][:2] == ("post", f"{_INSTANCE}/start")


@pytest.mark.asyncio
async def test_gcp_labels_merge_with_the_fingerprint(gcp: Any) -> None:
    router, executor = gcp({("get", _INSTANCE): {"labels": {"env": "prod"}, "labelFingerprint": "fp42"}})
    out = await executor.handler("set_gcp_instance_labels")(
        project="shop-prod", zone="europe-west1-b", instance="web-01", labels="owner=team-web"
    )
    method, path, kwargs = router.calls[1]
    assert (method, path) == ("post", f"{_INSTANCE}/setLabels")
    assert kwargs["json"] == {"labels": {"env": "prod", "owner": "team-web"}, "labelFingerprint": "fp42"}
    assert "set on web-01: owner" in out

    await executor.handler("set_gcp_instance_labels")(
        project="shop-prod", zone="europe-west1-b", instance="web-01", labels="env", remove=True
    )
    assert router.calls[3][2]["json"]["labels"] == {}


@pytest.mark.asyncio
async def test_gcp_snapshot_and_refusals(gcp: Any) -> None:
    router, executor = gcp({})
    out = await executor.handler("create_gcp_disk_snapshot")(
        project="shop-prod", zone="europe-west1-b", disk="web-01-boot", snapshot_name="web-01-before-fix"
    )
    assert router.calls[0][:2] == ("post", "/projects/shop-prod/zones/europe-west1-b/disks/web-01-boot/createSnapshot")
    assert router.calls[0][2]["json"] == {"name": "web-01-before-fix"} and "requested" in out
    refusals = [
        await executor.handler("stop_gcp_instance")(project="../x", zone="europe-west1-b", instance="web-01"),
        await executor.handler("stop_gcp_instance")(project="shop-prod", zone="europe", instance="web-01"),
        await executor.handler("stop_gcp_instance")(project="shop-prod", zone="europe-west1-b", instance="Web/01"),
        await executor.handler("set_gcp_instance_labels")(
            project="shop-prod", zone="europe-west1-b", instance="web-01", labels="Bad Key=x"
        ),
    ]
    assert all(r.startswith("Error:") for r in refusals)
    assert len(router.calls) == 1


# --- Kubernetes ----------------------------------------------------------------

_API = "https://k8s.example.com:6443"


def _k8s(monkeypatch: pytest.MonkeyPatch, status: int = 200) -> tuple[list[httpx.Request], dict[str, Any]]:
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            item = {
                "metadata": {"namespace": "web", "name": "front"},
                "spec": {"replicas": 3, "template": {"spec": {"containers": [{"image": "nginx:1.27"}]}}},
                "status": {"readyReplicas": 2, "availableReplicas": 2},
            }
            return httpx.Response(200, json={"kind": "List", "metadata": {}, "items": [item]})
        return httpx.Response(status, json={"message": "forbidden" if status >= 400 else "ok"})

    def _client(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(_handler), **kwargs)

    monkeypatch.setattr(kubernetes, "egress_client", _client)
    executor = _SafeIntegrationExecutor()
    kubernetes.build_tools(f"{_API}||||saTok", executor)
    return seen, executor._handlers


@pytest.mark.asyncio
async def test_k8s_deployments_list_shows_replicas_and_images(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, handlers = _k8s(monkeypatch)
    out = await handlers["list_kubernetes_deployments"](namespace="web")
    assert seen[0].url.path == "/apis/apps/v1/namespaces/web/deployments"
    assert out == "1 deployment(s) in namespace web:\n- web/front: replicas 3, ready 2, available 2, images nginx:1.27"


@pytest.mark.asyncio
async def test_k8s_scale_restart_cordon_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, handlers = _k8s(monkeypatch)
    assert "scaled to 0" in await handlers["scale_kubernetes_deployment"](namespace="web", name="front", replicas=0)
    assert (seen[0].method, seen[0].url.path) == ("PATCH", "/apis/apps/v1/namespaces/web/deployments/front/scale")
    assert seen[0].headers["content-type"] == "application/merge-patch+json"
    assert json.loads(seen[0].content) == {"spec": {"replicas": 0}}

    await handlers["restart_kubernetes_deployment"](namespace="web", name="front")
    annotations = json.loads(seen[1].content)["spec"]["template"]["metadata"]["annotations"]
    assert "kubectl.kubernetes.io/restartedAt" in annotations

    assert "cordoned" in await handlers["cordon_kubernetes_node"](name="node-1")
    assert seen[2].url.path == "/api/v1/nodes/node-1" and json.loads(seen[2].content) == {
        "spec": {"unschedulable": True}
    }
    assert "uncordoned" in await handlers["cordon_kubernetes_node"](name="node-1", uncordon=True)
    assert json.loads(seen[3].content) == {"spec": {"unschedulable": False}}

    assert "deleted" in await handlers["delete_kubernetes_pod"](namespace="web", name="front-6d4b9-x2k1p")
    assert (seen[4].method, seen[4].url.path) == ("DELETE", "/api/v1/namespaces/web/pods/front-6d4b9-x2k1p")


@pytest.mark.asyncio
async def test_k8s_writes_refused_before_any_call(monkeypatch: pytest.MonkeyPatch) -> None:
    seen, handlers = _k8s(monkeypatch)
    refusals = [
        await handlers["scale_kubernetes_deployment"](namespace="web", name="front", replicas=-1),
        await handlers["scale_kubernetes_deployment"](namespace="web", name="front", replicas=5000),
        await handlers["scale_kubernetes_deployment"](namespace="", name="front", replicas=1),
        await handlers["delete_kubernetes_pod"](namespace="web", name="../secrets"),
        await handlers["cordon_kubernetes_node"](name="Node_1"),
    ]
    assert all(r.startswith("Error:") for r in refusals)
    assert seen == []


@pytest.mark.asyncio
async def test_k8s_a_refused_write_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    _seen, handlers = _k8s(monkeypatch, status=403)
    out = await handlers["delete_kubernetes_pod"](namespace="web", name="front-1")
    assert out.startswith("Error: Kubernetes access denied while trying to delete pod")
