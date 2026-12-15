# SPDX-License-Identifier: Apache-2.0

"""Kubernetes as an inventory source (#3928 S3): the cluster, its nodes, workloads and images, read-only.

One source of the ``assets`` and ``asset_groups`` sections, read with the administrator's connected
``kubernetes`` integration (``base_url||ca_segment||token``, the agent tools' own credential) through
the API server: ``/version``, ``/api/v1/nodes``, ``/api/v1/namespaces``, ``/api/v1/services`` and the
``apps/v1`` deployments, stateful sets and daemon sets.

Rows (category ``container_workload`` of the taxonomy):

- the cluster (``kubernetes_cluster``), its Kubernetes version as software;
- each node (``kubernetes_node``) with its host name and addresses, so a node an EDR or an MDM also
  reports merges into one asset (identity keys of ``organization_asset_identity``), its kubelet and
  container runtime as software;
- each workload (``container``: a deployment, a stateful set or a daemon set), internet-facing when a
  LoadBalancer or NodePort service (or one with external IPs) selects its pods, its container images
  as software (repository and tag), so the image ties the workload to the image SBOM;
- each distinct container image (``container_image``), keyed by its reference.

Namespaces are asset groups, each holding its workloads. The mapping is pure (no I/O) and tested on
recorded API answers. Registered as a ``cspm`` class source (a cloud workload inventory).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app.core.utils import format_exception_message
from app.services.inventory.connectors.microsoft import (REASON_NO_TOKEN,
                                                         REASON_NOT_CONNECTED,
                                                         EndpointRead, _text,
                                                         has_credential,
                                                         os_family)

if TYPE_CHECKING:
    from app.services.inventory.connectors.groups import GroupRead

logger = logging.getLogger(__name__)

KUBERNETES = "kubernetes"
PROVIDER = "kubernetes"
LABEL = "Kubernetes"
REQUIRED_PERMISSIONS = (
    "get and list on nodes, namespaces, services, and on deployments, statefulsets and daemonsets (apps)"
)
#: The resource types of a read, in the order the Sources panel lists them.
KINDS: tuple[str, ...] = ("cluster", "node", "workload", "image")
#: The filters of the source, in the order the Sources panel shows them.
FILTERS: tuple[str, ...] = ("k8s_type", "namespaces", "skip_software")
FILTER_VALUES: dict[str, tuple[str, ...]] = {"k8s_type": KINDS}
#: The apps/v1 workload kinds read, as the API names their list.
WORKLOAD_KINDS: dict[str, str] = {"deployments": "Deployment", "statefulsets": "StatefulSet", "daemonsets": "DaemonSet"}
#: Namespaces of the platform itself, left out unless picked.
SYSTEM_NAMESPACES: frozenset[str] = frozenset({"kube-system", "kube-public", "kube-node-lease"})
#: Kind of row -> (category, subcategory) of the taxonomy.
TAXONOMY: dict[str, tuple[str, str]] = {
    "cluster": ("container_workload", "kubernetes_cluster"),
    "node": ("container_workload", "kubernetes_node"),
    "workload": ("container_workload", "container"),
    "image": ("container_workload", "container_image"),
}
#: A namespace or workload ``env`` / ``environment`` label value -> the profile's environment.
_ENVIRONMENTS: dict[str, str] = {
    "prod": "production",
    "production": "production",
    "prd": "production",
    "staging": "staging",
    "stage": "staging",
    "stg": "staging",
    "preprod": "staging",
    "dev": "development",
    "development": "development",
    "test": "test",
    "testing": "test",
    "qa": "test",
}
_EXPOSED_SERVICE_TYPES = frozenset({"LoadBalancer", "NodePort"})
_PAGE_LIMIT = 500
_MAX_PAGES = 40
MAX_MEMBERS_PER_GROUP = 2000


@dataclass
class ClusterRead:
    """The raw answers of one cluster read (one list per resource), or the error."""

    host: str = ""
    version: Mapping[str, Any] = field(default_factory=dict)
    nodes: list[Mapping[str, Any]] = field(default_factory=list)
    namespaces: list[Mapping[str, Any]] = field(default_factory=list)
    services: list[Mapping[str, Any]] = field(default_factory=list)
    workloads: list[tuple[str, Mapping[str, Any]]] = field(default_factory=list)
    error: str = ""


# ── Mapping (pure) ────────────────────────────────────────────────────


def cluster_host(base_url: str) -> str:
    """The API server host the cluster is known by (``k8s.example.com:6443`` -> ``k8s.example.com``)."""
    raw = (base_url or "").strip()
    host = urlsplit(raw if "://" in raw else f"https://{raw}").hostname or ""
    return host.lower()[:200]


def _map(value: Any) -> Mapping[str, Any]:
    """*value* when the API answered an object there, else an empty mapping."""
    return value if isinstance(value, Mapping) else {}


def _meta(item: Mapping[str, Any]) -> Mapping[str, Any]:
    return _map(item.get("metadata"))


def _labels(item: Mapping[str, Any]) -> dict[str, str]:
    raw = _meta(item).get("labels")
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, Mapping) else {}


def environment_of(*label_sets: Mapping[str, str]) -> str:
    """The environment an ``env`` or ``environment`` label names (the first set that has one), else ''."""
    for labels in label_sets:
        for key in ("environment", "env"):
            value = _ENVIRONMENTS.get(str(labels.get(key) or "").strip().lower(), "")
            if value:
                return value
    return ""


def split_image(reference: str) -> tuple[str, str]:
    """An image reference as (repository, version): the tag, else the digest, else ``latest``."""
    ref = _text(reference, 400)
    if not ref:
        return "", ""
    if "@" in ref:
        repo, _, digest = ref.partition("@")
        return repo.rsplit(":", 1)[0] if repo.rfind(":") > repo.rfind("/") else repo, digest[:100]
    head, sep, tag = ref.rpartition(":")
    if sep and "/" not in tag:
        return head, tag[:100]
    return ref, "latest"


def _template_spec(workload: Mapping[str, Any]) -> Mapping[str, Any]:
    spec = _map(workload.get("spec"))
    template = _map(spec.get("template"))
    pod_spec = _map(template.get("spec"))
    return pod_spec


def _template_labels(workload: Mapping[str, Any]) -> dict[str, str]:
    spec = _map(workload.get("spec"))
    template = _map(spec.get("template"))
    return _labels(template)


def workload_images(workload: Mapping[str, Any]) -> list[str]:
    """The image references of a workload's containers and init containers, in order, once each."""
    pod_spec = _template_spec(workload)
    images: list[str] = []
    for key in ("initContainers", "containers"):
        for container in pod_spec.get(key) or []:
            if isinstance(container, Mapping) and _text(container.get("image"), 400):
                images.append(_text(container.get("image"), 400))
    return list(dict.fromkeys(images))


def exposed(namespace: str, pod_labels: Mapping[str, str], services: list[Mapping[str, Any]]) -> bool:
    """Whether a LoadBalancer or NodePort service of *namespace*, or one with external IPs, selects these pods."""
    for service in services:
        if _text(_meta(service).get("namespace"), 63) != namespace:
            continue
        spec = _map(service.get("spec"))
        selector = _map(spec.get("selector"))
        if not selector:
            continue
        if not (spec.get("type") in _EXPOSED_SERVICE_TYPES or spec.get("externalIPs")):
            continue
        if all(pod_labels.get(str(k)) == str(v) for k, v in selector.items()):
            return True
    return False


def _key(host: str, *parts: str) -> str:
    return "k8s:" + "/".join([host, *parts])[:190]


def cluster_row(host: str, version: Mapping[str, Any]) -> dict[str, Any]:
    """The cluster as an asset row, {} without a host."""
    if not host:
        return {}
    category, subcategory = TAXONOMY["cluster"]
    git_version = _text(version.get("gitVersion"), 60)
    tags = ["k8s_type:cluster", f"cluster:{host}"]
    if platform := _text(version.get("platform"), 40):
        tags.append(f"platform:{platform}")
    return {
        "name": f"Kubernetes cluster {host}"[:200],
        "category": category,
        "subcategory": subcategory,
        "source": KUBERNETES,
        "external_id": _key(host),
        "fqdn": host if "." in host and not host.replace(".", "").isdigit() else "",
        "tags": tags + ([f"kubernetes:{git_version}"] if git_version else []),
    }


def cloud_resource_id(provider_id: str) -> str:
    """A node's ``providerID`` in the form the Azure and GCP sources key the same machine by, else ''.

    ``azure:///subscriptions/...`` -> the ARM id ``/subscriptions/...`` (the Azure source's key);
    ``gce://<project>/<zone>/<name>`` -> the Cloud Asset name
    ``//compute.googleapis.com/projects/<project>/zones/<zone>/instances/<name>`` (the GCP source's key).
    An EKS ``aws:///<zone>/<instance id>`` names no account, so the ARN the AWS source keys by cannot be
    built: such a node reconciles with its EC2 row through its addresses, its instance id kept as a tag.
    """
    text = (provider_id or "").strip()
    if text.lower().startswith("azure://"):
        arm = "/" + text[len("azure://") :].lstrip("/")
        return arm if arm.lower().startswith("/subscriptions/") else ""
    if text.lower().startswith("gce://"):
        parts = [p for p in text[len("gce://") :].split("/") if p]
        if len(parts) == 3:
            project, zone, name = parts
            return f"//compute.googleapis.com/projects/{project}/zones/{zone}/instances/{name}"
    return ""


def aws_instance_id(provider_id: str) -> str:
    """The EC2 instance id of an EKS node's ``aws:///<zone>/<instance id>`` providerID, else ''."""
    text = (provider_id or "").strip()
    if not text.lower().startswith("aws://"):
        return ""
    last = text.rstrip("/").rsplit("/", 1)[-1]
    return last if last.startswith("i-") else ""


def node_row(host: str, node: Mapping[str, Any]) -> dict[str, Any]:
    """A node as an asset row with its identity keys (host name, addresses), {} without a name."""
    name = _text(_meta(node).get("name"), 200)
    if not name:
        return {}
    status = _map(node.get("status"))
    info = _map(status.get("nodeInfo"))
    hostname, ips, external = "", [], False
    for address in status.get("addresses") or []:
        if not isinstance(address, Mapping):
            continue
        kind, value = _text(address.get("type"), 20), _text(address.get("address"), 255)
        if not value:
            continue
        if kind == "Hostname":
            hostname = value
        elif kind in ("InternalIP", "ExternalIP"):
            ips.append(value)
            external = external or kind == "ExternalIP"
    host_name = (hostname or name).split(".")[0].lower()
    fqdn = (hostname or name).lower() if "." in (hostname or name) else ""
    ready = next(
        (
            c.get("status")
            for c in status.get("conditions") or []
            if isinstance(c, Mapping) and c.get("type") == "Ready"
        ),
        None,
    )
    os_image = _text(info.get("osImage"), 80)
    category, subcategory = TAXONOMY["node"]
    tags = ["k8s_type:node", f"cluster:{host}"]
    if arch := _text(info.get("architecture"), 20):
        tags.append(f"arch:{arch}")
    spec = _map(node.get("spec"))
    if spec.get("unschedulable"):
        tags.append("cordoned")
    provider_id = _text(spec.get("providerID"), 300)
    if instance := aws_instance_id(provider_id):
        tags.append(f"aws_instance:{instance}")
    return {
        "name": name,
        "category": category,
        "subcategory": subcategory,
        "source": KUBERNETES,
        "external_id": _key(host, "node", name),
        "hostname": host_name[:255],
        "fqdn": fqdn[:255],
        "ip": list(dict.fromkeys(ips))[:10],
        "os_family": os_family(os_image or _text(info.get("operatingSystem"), 40)),
        "os_version": os_image,
        "internet_facing": "yes" if external else "unknown",
        "cloud_resource_id": cloud_resource_id(provider_id),
        "status": "" if ready is None else ("active" if ready == "True" else "inactive"),
        "tags": tags,
    }


def node_software(node: Mapping[str, Any]) -> list[dict[str, str]]:
    """The kubelet and the container runtime of a node, with their versions."""
    status = _map(node.get("status"))
    info = _map(status.get("nodeInfo"))
    entries: list[dict[str, str]] = []
    if kubelet := _text(info.get("kubeletVersion"), 60):
        entries.append({"vendor": "Kubernetes", "product": "kubelet", "version": kubelet.lstrip("v")})
    runtime = _text(info.get("containerRuntimeVersion"), 100)
    if "://" in runtime:
        product, _, version = runtime.partition("://")
        entries.append({"vendor": "", "product": product, "version": version or "unknown"})
    return entries


def workload_row(
    host: str,
    kind: str,
    workload: Mapping[str, Any],
    services: list[Mapping[str, Any]],
    namespace_labels: Mapping[str, str],
) -> dict[str, Any]:
    """A deployment, stateful set or daemon set as an asset row, {} without a namespace and a name."""
    meta = _meta(workload)
    name, namespace = _text(meta.get("name"), 120), _text(meta.get("namespace"), 63)
    if not (name and namespace):
        return {}
    labels = _labels(workload)
    pod_labels = _template_labels(workload)
    category, subcategory = TAXONOMY["workload"]
    tags = [f"k8s_type:{kind.lower()}", f"namespace:{namespace}", f"cluster:{host}"]
    tags.extend(f"{_text(k, 40)}:{_text(v, 40)}" for k, v in sorted(labels.items()) if _text(v, 40))
    return {
        "name": f"{namespace}/{name}"[:200],
        "category": category,
        "subcategory": subcategory,
        "source": KUBERNETES,
        "external_id": _key(host, namespace, kind.lower(), name),
        "environment": environment_of(labels, pod_labels, namespace_labels),
        "internet_facing": "yes" if exposed(namespace, pod_labels, services) else "unknown",
        "tags": list(dict.fromkeys(tags))[:50],
    }


def image_software(images: list[str]) -> list[dict[str, str]]:
    """Image references as software entries (repository, tag or digest)."""
    entries = []
    for ref in images:
        repo, version = split_image(ref)
        if repo:
            entries.append({"vendor": "", "product": repo[:200], "version": version or "unknown"})
    return entries


def image_row(host: str, reference: str, namespaces: list[str]) -> dict[str, Any]:
    """A distinct container image as an asset row, keyed by its reference within the cluster."""
    repo, version = split_image(reference)
    if not repo:
        return {}
    category, subcategory = TAXONOMY["image"]
    tags = ["k8s_type:image", f"cluster:{host}", *(f"namespace:{ns}" for ns in namespaces[:20])]
    return {
        "name": f"{repo}:{version}"[:200] if version and not version.startswith("sha256:") else repo[:200],
        "category": category,
        "subcategory": subcategory,
        "source": KUBERNETES,
        "external_id": _key(host, "image", reference),
        "tags": list(dict.fromkeys(tags))[:50],
    }


def wanted_kinds(filters: Mapping[str, Any]) -> tuple[str, ...]:
    """The resource types a read keeps (empty filter: every type)."""
    raw = filters.get("k8s_type")
    picked = raw if isinstance(raw, list) else ([raw] if raw else [])
    kinds = tuple(k for k in KINDS if k in {str(p).strip().lower() for p in picked})
    return kinds or KINDS


def wanted_namespaces(filters: Mapping[str, Any]) -> set[str]:
    """The namespaces a read keeps (empty: every namespace but the platform's own)."""
    raw = filters.get("namespaces")
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    return {_text(i, 63).lower() for i in items if _text(i, 63)}


def namespace_kept(namespace: str, picked: set[str]) -> bool:
    return namespace in picked if picked else namespace not in SYSTEM_NAMESPACES


def map_cluster(read: ClusterRead, filters: Mapping[str, Any], *, limit: int) -> EndpointRead:
    """The rows and software of one cluster read, ``limit`` rows at most."""
    result = EndpointRead()
    kinds = wanted_kinds(filters)
    picked = wanted_namespaces(filters)
    software = not bool(filters.get("skip_software"))
    rows: list[tuple[dict[str, Any], list[dict[str, str]]]] = []
    if "cluster" in kinds and (row := cluster_row(read.host, read.version)):
        version = _text(read.version.get("gitVersion"), 60).lstrip("v")
        rows.append((row, [{"vendor": "Kubernetes", "product": "Kubernetes", "version": version}] if version else []))
    if "node" in kinds:
        for node in read.nodes:
            if row := node_row(read.host, node):
                rows.append((row, node_software(node)))
    ns_labels = {_text(_meta(n).get("name"), 63): _labels(n) for n in read.namespaces}
    image_namespaces: dict[str, list[str]] = {}
    for kind, workload in read.workloads:
        namespace = _text(_meta(workload).get("namespace"), 63)
        if not namespace_kept(namespace, picked):
            continue
        images = workload_images(workload)
        for ref in images:
            image_namespaces.setdefault(ref, [])
            if namespace not in image_namespaces[ref]:
                image_namespaces[ref].append(namespace)
        if "workload" in kinds and (
            row := workload_row(read.host, kind, workload, read.services, ns_labels.get(namespace, {}))
        ):
            rows.append((row, image_software(images)))
    if "image" in kinds:
        for ref, namespaces in image_namespaces.items():
            if row := image_row(read.host, ref, namespaces):
                rows.append((row, image_software([ref])))
    result.total = len(rows)
    result.truncated = len(rows) > limit
    for row, entries in rows[:limit]:
        result.rows.append(row)
        if software and entries:
            result.software[row["external_id"]] = entries
            result.software_rows += len(entries)
    return result


def map_groups(read: ClusterRead, filters: Mapping[str, Any], *, limit: int) -> GroupRead:
    """The namespaces as asset groups, each holding its workloads (#1556 model)."""
    from app.services.inventory.connectors.groups import (GroupRead, group_row,
                                                          matches_search)

    result = GroupRead()
    members: dict[str, list[str]] = {}
    for kind, workload in read.workloads:
        meta = _meta(workload)
        namespace, name = _text(meta.get("namespace"), 63), _text(meta.get("name"), 120)
        if namespace and name:
            group = members.setdefault(namespace, [])
            if len(group) < MAX_MEMBERS_PER_GROUP:
                group.append(_key(read.host, namespace, kind.lower(), name))
    names = sorted(
        {_text(_meta(n).get("name"), 63) for n in read.namespaces} - {""} | set(members),
        key=str.casefold,
    )
    kept = [ns for ns in names if ns not in SYSTEM_NAMESPACES and matches_search(ns, dict(filters))]
    result.total = len(kept)
    result.truncated = len(kept) > limit
    for namespace in kept[:limit]:
        row = group_row(
            KUBERNETES,
            f"kubernetes:namespace:{read.host}/{namespace}",
            f"Kubernetes namespace {namespace} ({read.host})",
            "",
            ["kubernetes:namespace", f"cluster:{read.host}"],
        )
        result.rows.append(row)
        result.members[row["external_id"]] = list(dict.fromkeys(members.get(namespace, [])))
    return result


def missing_permission_message(status: int) -> str:
    return f"{LABEL} refused the read (HTTP {status}): the service account needs {REQUIRED_PERMISSIONS}"


def not_connected_message() -> str:
    return f"no {LABEL} integration is connected"


def no_token_message() -> str:
    return f"no credential for the {LABEL} integration: configure it again"


# ── Connection (I/O) ──────────────────────────────────────────────────


async def credential(db: Any, user_id: str) -> tuple[str | None, str]:
    """The compound token of the Kubernetes integration (as its agent tools read it), or the reason."""
    from app.services import integration_tools as it
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return None, not_connected_message()
    token = await it._get_token(db, str(integ.id), PROVIDER, user_id=user_id)
    if not token:
        return None, no_token_message()
    return token, ""


async def connection_status(db: Any, user_id: str) -> tuple[bool, str, str]:
    """Whether a Kubernetes integration this administrator may read with exists (no API call)."""
    from app.services.inventory.connectors.microsoft import _integration

    integ = await _integration(db, user_id, PROVIDER)
    if integ is None:
        return False, not_connected_message(), REASON_NOT_CONNECTED
    if not has_credential(integ):
        return False, no_token_message(), REASON_NO_TOKEN
    return True, "", ""


# ── Reading (I/O) ─────────────────────────────────────────────────────


async def read_cluster(token: str, *, client: Any = None) -> ClusterRead:
    """Every resource the inventory maps, read with the compound token; a refusal fails the read whole."""
    from app.core.egress import egress_client
    from app.integrations.http import parse_compound_token, safe_request
    from app.integrations.providers.kubernetes import (
        build_kubernetes_headers, decode_ca_segment, kubernetes_api,
        tls_verify)

    base_url, ca_segment, access_token = parse_compound_token(token or "", 3, greedy_last=True)
    api = kubernetes_api(base_url)
    read = ClusterRead(host=cluster_host(base_url))
    if api is None or not (access_token or "").strip():
        read.error = no_token_message()
        return read
    headers = build_kubernetes_headers(access_token.strip())

    async def fetch(http: Any, path: str, what: str) -> tuple[Any, str]:
        resp, err = await safe_request(
            http, "get", f"{api}{path}", LABEL, what, headers=headers, expected_statuses={401, 403}
        )
        if resp is not None and resp.status_code in (401, 403):
            return None, missing_permission_message(resp.status_code)
        if err or resp is None:
            return None, err or f"{LABEL}: no answer"
        return resp.json(), ""

    async def list_all(http: Any, path: str, what: str) -> tuple[list[Mapping[str, Any]], str]:
        items: list[Mapping[str, Any]] = []
        cont = ""
        for _page in range(_MAX_PAGES):
            query = f"?limit={_PAGE_LIMIT}" + (f"&continue={cont}" if cont else "")
            body, err = await fetch(http, path + query, what)
            if err:
                return [], err
            body = body if isinstance(body, Mapping) else {}
            items.extend(i for i in body.get("items") or [] if isinstance(i, Mapping))
            meta = _map(body.get("metadata"))
            cont = _text(meta.get("continue"), 2000)
            if not cont:
                return items, ""
        return [], f"{LABEL}: {what} cut at {_MAX_PAGES} pages"

    own = client is None
    try:
        http = client
        if own:
            http = await egress_client(timeout=60, verify=tls_verify(decode_ca_segment(ca_segment))).__aenter__()
        try:
            version, err = await fetch(http, "/version", "read the cluster version")
            if err:
                read.error = err
                return read
            read.version = version if isinstance(version, Mapping) else {}
            for path, what, target in (
                ("/api/v1/nodes", "list nodes", "nodes"),
                ("/api/v1/namespaces", "list namespaces", "namespaces"),
                ("/api/v1/services", "list services", "services"),
            ):
                items, err = await list_all(http, path, what)
                if err:
                    read.error = err
                    return read
                setattr(read, target, items)
            for plural, kind in WORKLOAD_KINDS.items():
                items, err = await list_all(http, f"/apis/apps/v1/{plural}", f"list {plural}")
                if err:
                    read.error = err
                    return read
                read.workloads.extend((kind, item) for item in items)
        finally:
            if own:
                await http.__aexit__(None, None, None)
    except ValueError as exc:  # a pasted CA that is not a certificate
        read.error = f"{LABEL}: {exc}"
    except Exception as exc:  # reported, never guessed
        logger.warning("Kubernetes inventory read failed: %s", format_exception_message(exc))
        read.error = f"{KUBERNETES}: {type(exc).__name__}"
    return read


async def read_assets(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> EndpointRead:
    """The cluster's rows and software (``limit`` rows at most), or the error."""
    read = await read_cluster(token, client=client)
    if read.error:
        return EndpointRead(error=read.error)
    return map_cluster(read, filters, limit=limit)


async def read_groups(token: str, filters: Mapping[str, Any], *, limit: int, client: Any = None) -> GroupRead:
    """The cluster's namespaces as asset groups, or the error."""
    from app.services.inventory.connectors.groups import GroupRead

    read = await read_cluster(token, client=client)
    if read.error:
        return GroupRead(error=read.error)
    return map_groups(read, filters, limit=limit)
