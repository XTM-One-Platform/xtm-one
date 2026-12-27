# SPDX-License-Identifier: Apache-2.0

"""Kubernetes integration - a cluster's network surface, workloads and response actions.

Through the Kubernetes API server (core API ``/api/v1``):

  - Services: every service of the cluster or of one namespace with its type,
    cluster IP, ports, node ports, external IPs and load balancer ingress
    (the ``kubectl get svc -A`` read).
  - Namespaces: their names and phase.
  - Nodes: their addresses (internal and external IPs, host names), so a node
    port can be turned into a reachable address.
  - Deployments (``/apis/apps/v1``): their replicas (desired, ready, available) and images.

Writes (each declared ``writes``, #3928): scale a deployment, restart its pods
(the ``kubectl rollout restart`` annotation), cordon or uncordon a node and
delete a pod. Authentication is a service account token sent as
``Authorization: Bearer <token>``; grant it ``get`` / ``list`` on ``services``,
``namespaces``, ``nodes`` and ``deployments`` for the reads, and ``patch`` on
``deployments``, ``deployments/scale`` and ``nodes`` plus ``delete`` on ``pods``
only for the writes the agents should hold (a ClusterRole).

The API server URL is the integration's ``base_url``, required and checked by
:func:`~app.integrations.http.operator_base_url`. A cluster CA that is not
publicly signed (the usual case) is pasted as ``ca_cert`` (PEM): the server's
certificate is then verified against it, never skipped.

Token format: ``base_url||ca_segment||token``, the CA as
:func:`encode_ca_segment` writes it (base64url, so a PEM never holds ``||``).
"""

from __future__ import annotations

import base64
import binascii
import re
import ssl
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core.egress import egress_client
from app.integrations.connectivity import ProbeContext, ProbeResult, register_connectivity
from app.integrations.http import (
    TRANSIENT_RETRY_STATUSES,
    bearer_auth_headers,
    clip_text,
    operator_base_url,
    parse_compound_token,
    safe_request,
)
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

PROVIDER = "kubernetes"
_PROVIDER = "Kubernetes"
_SOURCE = "integration:kubernetes"

_TIMEOUT = 30
_PAGE_LIMIT = 500
_MAX_PAGES = 20
_MAX_LINES = 400
_CA_PREFIX = "ca1."
_PEM_MARK = "-----BEGIN CERTIFICATE-----"

#: A namespace name (RFC 1123 label).
_NAMESPACE_RE = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
#: An object name (RFC 1123 subdomain): a deployment, a pod or a node.
_OBJECT_RE = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
_MAX_REPLICAS = 1000
_MERGE_PATCH = "application/merge-patch+json"
_RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
_SERVICE_TYPES = ("ClusterIP", "NodePort", "LoadBalancer", "ExternalName")


def kubernetes_api(base_url: str) -> str | None:
    """The API server URL, ``None`` when *base_url* is blank or not usable."""
    return operator_base_url(base_url) if (base_url or "").strip() else None


def build_kubernetes_headers(token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity probe."""
    return bearer_auth_headers(token, extra={"Accept": "application/json"})


def encode_ca_segment(ca_cert: str | None) -> str:
    """The token segment for a pasted CA certificate, ``""`` when none is set."""
    pem = (ca_cert or "").strip()
    if not pem:
        return ""
    return _CA_PREFIX + base64.urlsafe_b64encode(pem.encode()).decode()


def decode_ca_segment(segment: str) -> str:
    """The PEM :func:`encode_ca_segment` wrote, ``""`` when the segment is empty or unreadable."""
    text = (segment or "").strip()
    if not text.startswith(_CA_PREFIX):
        return ""
    try:
        return base64.urlsafe_b64decode(text[len(_CA_PREFIX) :].encode()).decode()
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return ""


def tls_verify(ca_pem: str) -> ssl.SSLContext | bool:
    """The ``verify`` option: the pasted CA when there is one, the public roots otherwise.

    Raises :class:`ValueError` when a pasted CA is not a PEM certificate.
    """
    if not ca_pem:
        return True
    if _PEM_MARK not in ca_pem:
        raise ValueError("the CA certificate is not a PEM certificate (-----BEGIN CERTIFICATE-----).")
    try:
        return ssl.create_default_context(cadata=ca_pem)
    except ssl.SSLError as exc:
        raise ValueError(f"the CA certificate could not be loaded ({exc.reason or exc}).") from None


def _clean(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value if value is not None else "").split())
    return clip_text(text, limit) if text else "-"


def _port_text(port: dict[str, Any]) -> str:
    number = port.get("port")
    target = port.get("targetPort")
    text = f"{number}/{port.get('protocol') or 'TCP'}"
    if port.get("nodePort"):
        text += f" nodePort {port['nodePort']}"
    if target not in (None, "", number):
        text += f" -> {target}"
    if port.get("name"):
        text = f"{_clean(port['name'], 40)} {text}"
    return text


def service_line(item: dict[str, Any]) -> str:
    """One service as ``kubectl get svc -o wide`` would show it, on one line."""
    meta = item.get("metadata") or {}
    spec = item.get("spec") or {}
    ingress = ((item.get("status") or {}).get("loadBalancer") or {}).get("ingress") or []
    kind = spec.get("type") or "ClusterIP"
    parts = [f"- {_clean(meta.get('namespace'), 63)}/{_clean(meta.get('name'), 63)}: {kind}"]
    if kind == "ExternalName":
        parts.append(f"external name {_clean(spec.get('externalName'))}")
    else:
        parts.append(f"cluster IP {_clean(spec.get('clusterIP'), 64)}")
    ports = [_port_text(p) for p in spec.get("ports") or [] if isinstance(p, dict)]
    if ports:
        parts.append("ports " + ", ".join(ports))
    external = [str(ip) for ip in spec.get("externalIPs") or []]
    external += [
        str(i.get("ip") or i.get("hostname"))
        for i in ingress
        if isinstance(i, dict) and (i.get("ip") or i.get("hostname"))
    ]
    if external:
        parts.append("external " + ", ".join(_clean(x, 253) for x in external))
    return ", ".join(parts)


def _node_line(item: dict[str, Any]) -> str:
    meta = item.get("metadata") or {}
    status = item.get("status") or {}
    addresses = [
        f"{a.get('type')} {a.get('address')}"
        for a in status.get("addresses") or []
        if isinstance(a, dict) and a.get("address")
    ]
    ready = next(
        (c.get("status") for c in status.get("conditions") or [] if isinstance(c, dict) and c.get("type") == "Ready"),
        "Unknown",
    )
    line = f"- {_clean(meta.get('name'), 253)}: ready {ready}"
    if (item.get("spec") or {}).get("unschedulable"):
        line += ", cordoned"
    return line + (", " + ", ".join(_clean(a, 260) for a in addresses) if addresses else "")


def deployment_line(item: dict[str, Any]) -> str:
    """One deployment: replicas desired, ready and available, and its container images."""
    meta = item.get("metadata") or {}
    spec = item.get("spec") or {}
    status = item.get("status") or {}
    containers = ((spec.get("template") or {}).get("spec") or {}).get("containers") or []
    images = [_clean(c.get("image"), 200) for c in containers if isinstance(c, dict) and c.get("image")]
    line = (
        f"- {_clean(meta.get('namespace'), 63)}/{_clean(meta.get('name'), 253)}: "
        f"replicas {spec.get('replicas', 1)}, ready {status.get('readyReplicas') or 0}, "
        f"available {status.get('availableReplicas') or 0}"
    )
    return line + (", images " + ", ".join(images) if images else "")


def _items(resp: httpx.Response) -> tuple[list[dict[str, Any]], str]:
    try:
        body = resp.json()
    except ValueError:
        return [], ""
    if not isinstance(body, dict):
        return [], ""
    items = [i for i in body.get("items") or [] if isinstance(i, dict)]
    return items, str((body.get("metadata") or {}).get("continue") or "")


def _bounded(lines: list[str], what: str, filters: str = "") -> str:
    if not lines:
        return f"No {what}{filters}."
    shown = lines[:_MAX_LINES]
    head = (
        f"{len(lines)} {what}{filters}" + (f", the first {_MAX_LINES} shown" if len(lines) > _MAX_LINES else "") + ":"
    )
    return "\n".join([head, *shown])


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    base_url, ca_segment, access_token = parse_compound_token(token or "", 3, greedy_last=True)
    api = kubernetes_api(base_url)
    if api is None or not access_token.strip():
        return []
    headers = build_kubernetes_headers(access_token.strip())
    ca_pem = decode_ca_segment(ca_segment)

    async def _list(
        path: str, action: str, params: dict[str, Any] | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Every item of a list endpoint, page by page (``limit`` / ``continue``)."""
        try:
            verify = tls_verify(ca_pem)
        except ValueError as exc:
            return [], f"Error: {exc} Fix ca_cert on the Kubernetes integration."
        items: list[dict[str, Any]] = []
        query: dict[str, Any] = {**(params or {}), "limit": _PAGE_LIMIT}
        async with egress_client(timeout=_TIMEOUT, verify=verify) as client:
            for _ in range(_MAX_PAGES):
                resp, err = await safe_request(
                    client,
                    "get",
                    f"{api}{path}",
                    _PROVIDER,
                    action,
                    headers=headers,
                    params=query,
                    retry_statuses=TRANSIENT_RETRY_STATUSES,
                )
                if err:
                    return items, err
                page, cont = _items(resp)
                items.extend(page)
                if not cont:
                    break
                query["continue"] = cont
        return items, None

    async def list_kubernetes_services(namespace: str = "", service_type: str = "") -> str:
        ns = (namespace or "").strip()
        if ns and not _NAMESPACE_RE.fullmatch(ns):
            return "Error: namespace must be a Kubernetes namespace name (lower-case letters, digits and '-')."
        kind = (service_type or "").strip()
        if kind and kind not in _SERVICE_TYPES:
            return f"Error: service_type must be one of {', '.join(_SERVICE_TYPES)}."
        path = f"/api/v1/namespaces/{ns}/services" if ns else "/api/v1/services"
        items, err = await _list(path, "list services")
        if err:
            return err
        if kind:
            items = [i for i in items if ((i.get("spec") or {}).get("type") or "ClusterIP") == kind]
        filters = (f" in namespace {ns}" if ns else "") + (f" of type {kind}" if kind else "")
        return _bounded([service_line(i) for i in items], "service(s)", filters)

    async def list_kubernetes_namespaces() -> str:
        items, err = await _list("/api/v1/namespaces", "list namespaces")
        if err:
            return err
        lines = [
            f"- {_clean((i.get('metadata') or {}).get('name'), 63)}: {_clean((i.get('status') or {}).get('phase'), 20)}"
            for i in items
        ]
        return _bounded(lines, "namespace(s)")

    async def list_kubernetes_nodes() -> str:
        items, err = await _list("/api/v1/nodes", "list nodes")
        if err:
            return err
        return _bounded([_node_line(i) for i in items], "node(s)")

    async def list_kubernetes_deployments(namespace: str = "") -> str:
        ns = (namespace or "").strip()
        if ns and not _NAMESPACE_RE.fullmatch(ns):
            return "Error: namespace must be a Kubernetes namespace name (lower-case letters, digits and '-')."
        path = f"/apis/apps/v1/namespaces/{ns}/deployments" if ns else "/apis/apps/v1/deployments"
        items, err = await _list(path, "list deployments")
        if err:
            return err
        return _bounded([deployment_line(i) for i in items], "deployment(s)", f" in namespace {ns}" if ns else "")

    # ── Writes ────────────────────────────────────────────────────────────

    async def _write(method: str, path: str, action: str, body: dict[str, Any] | None = None) -> str | None:
        """One write call; ``None`` on success, else the error to return."""
        try:
            verify = tls_verify(ca_pem)
        except ValueError as exc:
            return f"Error: {exc} Fix ca_cert on the Kubernetes integration."
        kwargs: dict[str, Any] = {"headers": headers}
        if body is not None:
            kwargs["headers"] = {**headers, "Content-Type": _MERGE_PATCH}
            kwargs["json"] = body
        async with egress_client(timeout=_TIMEOUT, verify=verify) as client:
            _resp, err = await safe_request(client, method, f"{api}{path}", _PROVIDER, action, **kwargs)
        return err

    def _names(namespace: str, name: str, what: str) -> str | None:
        if not _NAMESPACE_RE.fullmatch((namespace or "").strip()):
            return "Error: namespace is required (a Kubernetes namespace name)."
        if not _OBJECT_RE.fullmatch((name or "").strip()):
            return f"Error: {what} must be a Kubernetes object name (lower-case letters, digits, '-' and '.')."
        return None

    async def scale_kubernetes_deployment(namespace: str, name: str, replicas: int) -> str:
        if refusal := _names(namespace, name, "name"):
            return refusal
        try:
            count = int(replicas)
        except (TypeError, ValueError):
            count = -1
        if not 0 <= count <= _MAX_REPLICAS:
            return f"Error: replicas must be a whole number from 0 to {_MAX_REPLICAS}."
        ns, dep = namespace.strip(), name.strip()
        err = await _write(
            "patch",
            f"/apis/apps/v1/namespaces/{ns}/deployments/{dep}/scale",
            "scale deployment",
            {"spec": {"replicas": count}},
        )
        return err or f"Deployment {ns}/{dep} scaled to {count} replica(s)."

    async def restart_kubernetes_deployment(namespace: str, name: str) -> str:
        if refusal := _names(namespace, name, "name"):
            return refusal
        ns, dep = namespace.strip(), name.strip()
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"spec": {"template": {"metadata": {"annotations": {_RESTART_ANNOTATION: stamp}}}}}
        err = await _write("patch", f"/apis/apps/v1/namespaces/{ns}/deployments/{dep}", "restart deployment", body)
        return err or f"Rollout restart of {ns}/{dep} requested ({stamp}): its pods are replaced one by one."

    async def cordon_kubernetes_node(name: str, uncordon: bool = False) -> str:
        node = (name or "").strip()
        if not _OBJECT_RE.fullmatch(node):
            return "Error: name must be a node name (lower-case letters, digits, '-' and '.')."
        action = "uncordon node" if uncordon else "cordon node"
        err = await _write("patch", f"/api/v1/nodes/{node}", action, {"spec": {"unschedulable": not uncordon}})
        if err:
            return err
        if uncordon:
            return f"Node {node} uncordoned: new pods can be scheduled on it again."
        return f"Node {node} cordoned: no new pod is scheduled on it; its running pods stay. Undo: uncordon=true."

    async def delete_kubernetes_pod(namespace: str, name: str) -> str:
        if refusal := _names(namespace, name, "name"):
            return refusal
        ns, pod = namespace.strip(), name.strip()
        err = await _write("delete", f"/api/v1/namespaces/{ns}/pods/{pod}", "delete pod")
        return err or f"Pod {ns}/{pod} deleted (its controller, if any, starts a replacement)."

    handlers = {
        "list_kubernetes_services": list_kubernetes_services,
        "list_kubernetes_namespaces": list_kubernetes_namespaces,
        "list_kubernetes_nodes": list_kubernetes_nodes,
        "list_kubernetes_deployments": list_kubernetes_deployments,
        "scale_kubernetes_deployment": scale_kubernetes_deployment,
        "restart_kubernetes_deployment": restart_kubernetes_deployment,
        "cordon_kubernetes_node": cordon_kubernetes_node,
        "delete_kubernetes_pod": delete_kubernetes_pod,
    }
    for name, fn in handlers.items():
        executor.register(name, fn)

    def _tool(
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        *,
        write: bool = False,
        always_ask: bool = False,
        effects: ToolEffects | None = None,
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            read_only=not write,
            writes=write,
            always_ask=always_ask,
        )

    ns_prop = {"type": "string", "description": "Namespace of the object."}
    dep_prop = {"type": "string", "description": "Deployment name."}

    return [
        _tool(
            "list_kubernetes_services",
            "List a Kubernetes cluster's services (read-only, the 'kubectl get svc -A' read): namespace/name, "
            "type, cluster IP, ports with their node ports and target ports, external IPs and load balancer "
            "ingress. Pair a node port with list_kubernetes_nodes for the address it is reachable on.",
            {
                "namespace": {"type": "string", "description": "Only this namespace (default: every namespace)"},
                "service_type": {
                    "type": "string",
                    "enum": list(_SERVICE_TYPES),
                    "description": "Only services of this type (e.g. NodePort, LoadBalancer)",
                },
            },
            [],
            effects=Effects.READ,
        ),
        _tool(
            "list_kubernetes_namespaces",
            "List a Kubernetes cluster's namespaces and their phase (read-only).",
            {},
            [],
            effects=Effects.READ,
        ),
        _tool(
            "list_kubernetes_nodes",
            "List a Kubernetes cluster's nodes (read-only): readiness, cordoned or not, and their addresses "
            "(InternalIP, ExternalIP, Hostname).",
            {},
            [],
            effects=Effects.READ,
        ),
        _tool(
            "list_kubernetes_deployments",
            "List a Kubernetes cluster's deployments (read-only): replicas desired, ready and available, and images.",
            {"namespace": {"type": "string", "description": "Only this namespace (default: every namespace)"}},
            [],
            effects=Effects.READ,
        ),
        _tool(
            "scale_kubernetes_deployment",
            "Scale a Kubernetes deployment to a number of replicas (0 stops its pods).",
            {"namespace": ns_prop, "name": dep_prop, "replicas": {"type": "integer", "description": "0 to 1000."}},
            ["namespace", "name", "replicas"],
            write=True,
            effects=Effects.ASKS,
        ),
        _tool(
            "restart_kubernetes_deployment",
            "Restart a Kubernetes deployment's pods one by one (kubectl rollout restart).",
            {"namespace": ns_prop, "name": dep_prop},
            ["namespace", "name"],
            write=True,
            effects=Effects.ASKS,
        ),
        _tool(
            "cordon_kubernetes_node",
            "Cordon a Kubernetes node (no new pod scheduled on it), or uncordon it.",
            {
                "name": {"type": "string", "description": "Node name."},
                "uncordon": {"type": "boolean", "description": "Uncordon instead (default false)."},
            },
            ["name"],
            write=True,
            effects=Effects.ASKS,
        ),
        _tool(
            "delete_kubernetes_pod",
            "Delete a Kubernetes pod (each call asks a person); its controller starts a replacement.",
            {"namespace": ns_prop, "name": {"type": "string", "description": "Pod name."}},
            ["namespace", "name"],
            write=True,
            always_ask=True,
            effects=Effects.DELETES,
        ),
    ]


async def check_connectivity(ctx: ProbeContext) -> ProbeResult:
    """List one namespace with the integration's token, its CA verifying the server."""
    api = kubernetes_api(str(ctx.extra.get("base_url") or ""))
    if api is None:
        return ProbeResult.failed(
            "Missing or invalid base_url (the API server URL, e.g. https://k8s.company.com:6443)."
        )
    token = (ctx.token or "").strip()
    if not token:
        return ProbeResult.failed("Missing service account token.")
    try:
        verify = tls_verify(str(ctx.extra.get("ca_cert") or "").strip())
    except ValueError as exc:
        return ProbeResult.failed(f"ca_cert: {exc}")
    async with egress_client(timeout=15, verify=verify) as client:
        resp, err = await safe_request(
            client,
            "get",
            f"{api}/api/v1/namespaces",
            _PROVIDER,
            "list namespaces",
            headers=build_kubernetes_headers(token),
            params={"limit": 1},
        )
    if resp is None or err:
        return ProbeResult.failed(
            (err or "The Kubernetes API server could not be reached.")
            + " The token's service account needs get/list on services, namespaces and nodes."
        )
    return ProbeResult.ok("Connected: the API server accepted the token and listed namespaces.")


register_connectivity(PROVIDER, check_connectivity)
