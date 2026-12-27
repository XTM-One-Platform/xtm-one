# SPDX-License-Identifier: Apache-2.0

"""Kubernetes as an inventory source (#3928 S3): mapping and reads on recorded API answers, no live cluster."""

from __future__ import annotations

from typing import Any, cast

import httpx
import pytest

from app.services.inventory import platform_import as imp
from app.services.inventory.asset_identity import BUILTIN_SOURCE_CLASSES
from app.services.inventory.connectors import kubernetes as k8s
from app.services.inventory.sources import DISPLAY_NAMES
from app.services.organization.profile import AssetEntry

HOST = "k8s.example.com"
TOKEN = f"https://{HOST}:6443||||sa-token"

VERSION = {"gitVersion": "v1.30.4", "platform": "linux/amd64"}
NODES = {
    "items": [
        {
            "metadata": {"name": "ip-10-0-1-12.eu-west-1.compute.internal"},
            "spec": {"providerID": "aws:///eu-west-1a/i-0abc123def4567890"},
            "status": {
                "addresses": [
                    {"type": "InternalIP", "address": "10.0.1.12"},
                    {"type": "ExternalIP", "address": "54.1.2.3"},
                    {"type": "Hostname", "address": "ip-10-0-1-12.eu-west-1.compute.internal"},
                ],
                "conditions": [{"type": "Ready", "status": "True"}],
                "nodeInfo": {
                    "osImage": "Ubuntu 22.04.4 LTS",
                    "operatingSystem": "linux",
                    "architecture": "amd64",
                    "kubeletVersion": "v1.30.4",
                    "containerRuntimeVersion": "containerd://1.7.13",
                },
            },
        },
        {
            "metadata": {"name": "worker-2"},
            "spec": {"unschedulable": True},
            "status": {"conditions": [{"type": "Ready", "status": "False"}]},
        },
    ],
    "metadata": {},
}
NAMESPACES = {
    "items": [
        {"metadata": {"name": "shop", "labels": {"env": "prod"}}},
        {"metadata": {"name": "kube-system"}},
        {"metadata": {"name": "tools"}},
    ]
}
SERVICES = {
    "items": [
        {
            "metadata": {"namespace": "shop", "name": "web"},
            "spec": {"type": "LoadBalancer", "selector": {"app": "web"}},
        },
        {"metadata": {"namespace": "shop", "name": "db"}, "spec": {"type": "ClusterIP", "selector": {"app": "db"}}},
    ]
}


def _workload(namespace: str, name: str, app: str, images: list[str]) -> dict[str, Any]:
    return {
        "metadata": {"namespace": namespace, "name": name, "labels": {"app": app}},
        "spec": {
            "template": {"metadata": {"labels": {"app": app}}, "spec": {"containers": [{"image": i} for i in images]}}
        },
    }


DEPLOYMENTS = {
    "items": [
        _workload("shop", "web", "web", ["registry.example.com/shop/web:2.4.1", "nginx:1.25"]),
        _workload("kube-system", "coredns", "coredns", ["registry.k8s.io/coredns/coredns:v1.11.1"]),
    ],
    "metadata": {"continue": "page2"},
}
DEPLOYMENTS_2 = {"items": [_workload("tools", "runner", "runner", ["nginx:1.25"])], "metadata": {}}
STATEFULSETS = {"items": [_workload("shop", "db", "db", ["postgres@sha256:abc123"])]}
DAEMONSETS: dict[str, Any] = {"items": []}


def _transport(calls: list[str], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}?{request.url.query.decode()}")
        if status != 200:
            return httpx.Response(status, json={"kind": "Status"})
        path = request.url.path
        answers = {
            "/version": VERSION,
            "/api/v1/nodes": NODES,
            "/api/v1/namespaces": NAMESPACES,
            "/api/v1/services": SERVICES,
            "/apis/apps/v1/statefulsets": STATEFULSETS,
            "/apis/apps/v1/daemonsets": DAEMONSETS,
        }
        if path == "/apis/apps/v1/deployments":
            body = DEPLOYMENTS_2 if "continue=page2" in request.url.query.decode() else DEPLOYMENTS
            return httpx.Response(200, json=body)
        return httpx.Response(200, json=answers[path])

    return httpx.MockTransport(handler)


async def _read(filters: dict[str, Any], calls: list[str] | None = None, status: int = 200) -> Any:
    seen: list[str] = calls if calls is not None else []
    async with httpx.AsyncClient(transport=_transport(seen, status)) as client:
        return await k8s.read_assets(TOKEN, filters, limit=1000, client=client)


def _by_id(read: Any) -> dict[str, dict[str, Any]]:
    return {r["external_id"]: r for r in read.rows}


def test_registered_on_both_sections_with_filters_and_name() -> None:
    assert "kubernetes" in imp.SECTION_SOURCES["assets"]
    assert "kubernetes" in imp.SECTION_SOURCES["asset_groups"]
    assert imp.SOURCE_FILTERS[("assets", "kubernetes")] == k8s.FILTERS
    assert DISPLAY_NAMES["kubernetes"] == "Kubernetes"
    assert BUILTIN_SOURCE_CLASSES["kubernetes"] == "cspm"


def test_split_image() -> None:
    assert k8s.split_image("nginx:1.25") == ("nginx", "1.25")
    assert k8s.split_image("registry.example.com:5000/shop/web") == ("registry.example.com:5000/shop/web", "latest")
    assert k8s.split_image("registry.example.com:5000/shop/web:2.4.1") == (
        "registry.example.com:5000/shop/web",
        "2.4.1",
    )
    assert k8s.split_image("postgres@sha256:abc123") == ("postgres", "sha256:abc123")


def test_cloud_resource_id_matches_the_azure_and_gcp_row_keys() -> None:
    from app.services.inventory.asset_identity import normalize_identifier

    # The Azure source keys a VM by its ARM id (Resource Graph ``id``), the GCP source by its
    # Cloud Asset ``name``: the node's providerID must normalise to the same identifier.
    arm = (
        "/subscriptions/0000-1111/resourceGroups/MC_rg_aks_westeurope/providers/"
        "Microsoft.Compute/virtualMachineScaleSets/aks-pool-1/virtualMachines/0"
    )
    assert normalize_identifier("cloud_resource_id", k8s.cloud_resource_id(f"azure://{arm}")) == normalize_identifier(
        "cloud_resource_id", arm
    )
    name = "//compute.googleapis.com/projects/my-project/zones/europe-west1-b/instances/gke-pool-1-abcd"
    assert k8s.cloud_resource_id("gce://my-project/europe-west1-b/gke-pool-1-abcd") == name
    assert k8s.cloud_resource_id("aws:///eu-west-1a/i-0abc") == ""
    assert k8s.aws_instance_id("aws:///eu-west-1a/i-0abc") == "i-0abc"
    assert k8s.cloud_resource_id("kind://docker/kind/kind-control-plane") == ""
    assert k8s.cloud_resource_id("") == ""


def test_cluster_host() -> None:
    assert k8s.cluster_host("https://K8S.example.com:6443") == "k8s.example.com"
    assert k8s.cluster_host("") == ""


@pytest.mark.asyncio
async def test_read_maps_cluster_nodes_workloads_images() -> None:
    calls: list[str] = []
    read = await _read({}, calls)
    assert not read.error
    rows = _by_id(read)
    cluster = rows[f"k8s:{HOST}"]
    assert (cluster["category"], cluster["subcategory"]) == ("container_workload", "kubernetes_cluster")
    assert cluster["fqdn"] == HOST
    node = rows[f"k8s:{HOST}/node/ip-10-0-1-12.eu-west-1.compute.internal"]
    assert node["hostname"] == "ip-10-0-1-12"
    assert node["ip"] == ["10.0.1.12", "54.1.2.3"]
    assert node["internet_facing"] == "yes"
    # An EKS providerID names no account: no ARN, the instance id kept as a tag (#4010 review).
    assert node["cloud_resource_id"] == ""
    assert "aws_instance:i-0abc123def4567890" in node["tags"]
    assert node["status"] == "active"
    cordoned = rows[f"k8s:{HOST}/node/worker-2"]
    assert cordoned["status"] == "inactive" and "cordoned" in cordoned["tags"]
    web = rows[f"k8s:{HOST}/shop/deployment/web"]
    assert web["internet_facing"] == "yes"
    assert web["environment"] == "production"
    assert web["name"] == "shop/web"
    db = rows[f"k8s:{HOST}/shop/statefulset/db"]
    assert db["internet_facing"] == "unknown"
    # kube-system is left out unless picked; the second deployments page is read.
    assert f"k8s:{HOST}/kube-system/deployment/coredns" not in rows
    assert f"k8s:{HOST}/tools/deployment/runner" in rows
    nginx = rows[f"k8s:{HOST}/image/nginx:1.25"]
    assert nginx["subcategory"] == "container_image"
    assert {"namespace:shop", "namespace:tools"} <= set(nginx["tags"])
    assert read.software[web["external_id"]] == [
        {"vendor": "", "product": "registry.example.com/shop/web", "version": "2.4.1"},
        {"vendor": "", "product": "nginx", "version": "1.25"},
    ]
    assert {"vendor": "Kubernetes", "product": "kubelet", "version": "1.30.4"} in read.software[node["external_id"]]
    assert {"vendor": "", "product": "containerd", "version": "1.7.13"} in read.software[node["external_id"]]
    assert read.software[cluster["external_id"]] == [
        {"vendor": "Kubernetes", "product": "Kubernetes", "version": "1.30.4"}
    ]
    # Read-only: every call is a GET.
    assert calls and all(c.startswith("GET ") for c in calls)
    # Every row validates as a profile asset entry.
    for row in read.rows:
        AssetEntry.model_validate(row)


@pytest.mark.asyncio
async def test_filters_types_namespaces_and_skip_software() -> None:
    read = await _read({"k8s_type": ["workload"], "namespaces": ["kube-system"], "skip_software": "true"})
    assert [r["external_id"] for r in read.rows] == [f"k8s:{HOST}/kube-system/deployment/coredns"]
    assert read.software == {} and read.software_rows == 0


@pytest.mark.asyncio
async def test_refusal_fails_the_read_whole() -> None:
    read = await _read({}, status=403)
    assert read.rows == []
    assert "HTTP 403" in read.error and "service account needs" in read.error


@pytest.mark.asyncio
async def test_no_token() -> None:
    read = await k8s.read_assets("https://k8s.example.com||||", {}, limit=10)
    assert read.error == k8s.no_token_message()


@pytest.mark.asyncio
async def test_namespaces_as_groups_with_workload_members() -> None:
    async with httpx.AsyncClient(transport=_transport([])) as client:
        groups = await k8s.read_groups(TOKEN, {}, limit=100, client=client)
    assert not groups.error
    names = [g["name"] for g in groups.rows]
    assert names == [f"Kubernetes namespace shop ({HOST})", f"Kubernetes namespace tools ({HOST})"]
    shop = groups.rows[0]["external_id"]
    assert groups.members[shop] == [f"k8s:{HOST}/shop/deployment/web", f"k8s:{HOST}/shop/statefulset/db"]


@pytest.mark.asyncio
async def test_options_offer_the_resource_types() -> None:
    options = await k8s.READER.options(cast(Any, None), "u", k8s.KUBERNETES, "assets")
    assert [o["value"] for o in options.options["k8s_type"]] == list(k8s.KINDS)
