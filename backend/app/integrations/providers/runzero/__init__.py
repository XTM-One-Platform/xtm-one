# SPDX-License-Identifier: Apache-2.0

"""runZero integration: asset discovery and inventory reads and writes for agents.

The runZero (active and passive network discovery, cyber asset inventory)
surface an agentic security or CTEM fleet needs (#3929, slice 5). runZero is
picked before Axonius because its own scans find the assets no other tool
knows, the raw material of a ``blind_spot`` source, where Axonius only joins
what its adapters already hold. Reads:

- Assets by runZero search query (``os:windows``, ``alive:t``,
  ``tag:crown``...), one asset with its addresses, names, services, tags and
  owners.
- Services (open ports and protocols) by search query.
- Vulnerabilities and software found on the assets (the export API, by
  search query).
- Sites, explorers (the scanning agents) and tasks (scans, imports) with their
  status; one task.
- The organization the token belongs to.

Writes (each declared ``writes``, so a read-only binding withholds them and the
write approval rules apply):

- Set or remove tags on assets, set an asset's comments.
- Start a scan of targets on a site (``always_ask``: it sends traffic to the
  customer's network) and stop a running task.
- Delete assets from the inventory (``always_ask``).

Authentication: an Organization API token (``Authorization: Bearer``). A
self-hosted console sets its URL in ``base_url``; empty is
``https://console.runzero.com``. The compound ``base_url||api_token`` (token
read greedily) is assembled by ``integration_tools._get_token``. Writes are
never retried on a 5xx: the change may have landed.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlparse

from app.core.egress import egress_client
from app.integrations.http import TRANSIENT_RETRY_STATUSES, parse_compound_token, safe_request
from app.integrations.signal_sources import SignalSource, register_signal_sources
from app.tools.base import CallableToolExecutor, ToolDefinition
from app.tools.effects import Effects, ToolEffects

logger = logging.getLogger(__name__)

# #3929: new after #2436 and mirrors no default-on source: off until an administrator includes it.
register_signal_sources(
    "runzero",
    SignalSource(
        "surface_drift",
        "sync",
        "The runZero asset sync finds an asset that no other inventory source knows",
        default_on=False,
    ),
    order=170,
    after_asset_writes=f"{__name__}.signals",
)

_PROVIDER = "runZero"
_SOURCE = "integration:runzero"
DEFAULT_BASE_URL = "https://console.runzero.com"
_API_PATH = "/api/v1.0"
_DEFAULT_TIMEOUT = 60
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200

TASK_STATUSES = ("processed", "failed", "stopped", "active", "new", "waiting")


def runzero_base_url(base_url: str) -> str:
    """The console host with no path: empty gives ``https://console.runzero.com``.

    Shared by the tools and the connectivity test. An ``http://`` URL keeps its
    scheme so the call fails visibly instead of being upgraded silently.
    """
    raw = (base_url or "").strip()
    if not raw:
        return DEFAULT_BASE_URL
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if not parsed.netloc:
        return DEFAULT_BASE_URL
    return f"{parsed.scheme}://{parsed.netloc}"


def build_runzero_headers(api_token: str) -> dict[str, str]:
    """The one header builder, shared with the connectivity test."""
    return {
        "Authorization": f"Bearer {api_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _seg(value: Any) -> str:
    return quote(str(value).strip(), safe="")


def _trunc(text: Any, max_len: int = 200) -> str:
    if not text:
        return ""
    value = str(text)
    return value[:max_len] + ("…" if len(value) > max_len else "")


def _ts(value: Any) -> str:
    """An epoch in seconds as ``YYYY-MM-DD HH:MM`` UTC."""
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return ""
    if seconds <= 0:
        return ""
    return datetime.fromtimestamp(seconds, tz=UTC).strftime("%Y-%m-%d %H:%M")


def _limit(count: Any, default: int = _DEFAULT_LIMIT) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, _MAX_LIMIT))


def _csv(value: Any) -> list[str]:
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def _join(values: Any, max_items: int = 5) -> str:
    items = [str(v) for v in values if v] if isinstance(values, list) else []
    more = f" (+{len(items) - max_items})" if len(items) > max_items else ""
    return ", ".join(items[:max_items]) + more


def _tags(value: Any) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" if v else str(k) for k, v in list(value.items())[:10])
    return ""


def _asset_line(asset: dict[str, Any]) -> str:
    os_name = " ".join(str(v) for v in (asset.get("os_vendor"), asset.get("os"), asset.get("os_version")) if v)
    head = (
        f"- {_join(asset.get('names'), 2) or '(no name)'} ({asset.get('id') or '?'}): "
        f"{asset.get('type') or '?'}, {os_name or 'OS unknown'}" + ("" if asset.get("alive", True) else ", offline")
    )
    lines = [head]
    where = " | ".join(
        p
        for p in (
            _join(asset.get("addresses"), 4),
            f"site {asset.get('site_name')}" if asset.get("site_name") else "",
            f"{asset.get('service_count')} service(s)" if asset.get("service_count") is not None else "",
        )
        if p
    )
    if where:
        lines.append(f"  {where}")
    seen = " | ".join(
        p
        for p in (f"first {_ts(asset.get('first_seen'))}", f"last {_ts(asset.get('last_seen'))}")
        if not p.endswith(" ")
    )
    if seen:
        lines.append(f"  {seen}")
    if tags := _tags(asset.get("tags")):
        lines.append(f"  tags: {tags}")
    return "\n".join(lines)


def _task_line(task: dict[str, Any]) -> str:
    return (
        f"- {task.get('id') or '?'} {task.get('name') or '?'} [{task.get('status') or '?'}] "
        f"{task.get('type') or 'scan'}, site {task.get('site_name') or task.get('site_id') or '?'}, "
        f"created {_ts(task.get('created_at')) or '?'}" + (f", {task.get('error')}" if task.get("error") else "")
    )


def build_tools(token: str, executor: CallableToolExecutor, **_kwargs: Any) -> list[ToolDefinition]:
    """Build the runZero tools from the compound ``base_url||api_token`` (the base URL may be empty).

    Missing credentials still build the full tool surface: the call-time guard
    then answers a clear configuration error.
    """
    if "||" in (token or ""):
        base_url, api_token = parse_compound_token(token or "", 2, greedy_last=True)
    else:
        base_url, api_token = "", token
    api = f"{runzero_base_url(base_url or '')}{_API_PATH}"
    api_token = (api_token or "").strip()

    def _missing() -> str | None:
        if not api_token:
            return (
                "Error: runZero API token is not configured. Edit the integration and set the Organization API token."
            )
        return None

    async def _call(
        method: str,
        path: str,
        action: str,
        *,
        params: dict[str, Any] | None = None,
        body: Any = None,
        read: bool = True,
    ) -> tuple[Any, str | None]:
        """One API call: ``(json or None, error)``. A read retries transient 5xx; a write never does."""
        if err := _missing():
            return None, err
        kwargs: dict[str, Any] = {"headers": build_runzero_headers(api_token)}
        if params:
            kwargs["params"] = {k: v for k, v in params.items() if v not in (None, "")}
        if body is not None:
            kwargs["json"] = body
        if read:
            kwargs["retry_statuses"] = TRANSIENT_RETRY_STATUSES
        async with egress_client(timeout=_DEFAULT_TIMEOUT) as client:
            resp, err = await safe_request(client, method, f"{api}{path}", _PROVIDER, action, **kwargs)
        if err or resp is None:
            return None, err or f"Error: {_PROVIDER} {action} returned no response."
        try:
            return resp.json(), None
        except Exception:
            return None, None

    def _rows(data: Any) -> list[dict[str, Any]]:
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def _capped(rows: list[str], total: int, shown: int, noun: str) -> str:
        more = f" (first {shown} of {total}; narrow the search)" if total > shown else ""
        return f"{total} {noun}{more}:\n" + "\n".join(rows)

    # ── Reads ─────────────────────────────────────────────────────────────

    async def list_runzero_assets(search: str = "", count: int = _DEFAULT_LIMIT) -> str:
        """Assets of the organization matching a runZero search query."""
        data, err = await _call("get", "/org/assets", "list assets", params={"search": search.strip()})
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero asset matches this search."
        shown = rows[: _limit(count)]
        return _capped([_asset_line(a) for a in shown], len(rows), len(shown), "asset(s)")

    async def get_runzero_asset(asset_id: str) -> str:
        """One asset with its addresses, names, hardware, services, tags and owners."""
        if not asset_id.strip():
            return "Error: asset_id is required."
        data, err = await _call("get", f"/org/assets/{_seg(asset_id)}", "get asset")
        if err:
            return err
        if not isinstance(data, dict) or not data.get("id"):
            return f"runZero asset {asset_id} was not found."
        lines = [_asset_line(data)]
        hw = " ".join(str(v) for v in (data.get("hw_vendor"), data.get("hw"), data.get("hw_product")) if v)
        if hw:
            lines.append(f"  hardware: {hw}")
        if data.get("macs"):
            lines.append(f"  MACs: {_join(data.get('macs'), 4)}")
        if data.get("domains"):
            lines.append(f"  domains: {_join(data.get('domains'), 4)}")
        for key, label in (("risk", "risk"), ("criticality", "criticality"), ("detected_by", "detected by")):
            if data.get(key):
                lines.append(f"  {label}: {data.get(key)}")
        raw_owners = data.get("owners")
        owners: list[Any] = raw_owners if isinstance(raw_owners, list) else []
        names = [str(o.get("name") or o.get("owner") or "") for o in owners if isinstance(o, dict)]
        if any(names):
            lines.append(f"  owners: {_join(names, 5)}")
        if data.get("comments"):
            lines.append(f"  comments: {_trunc(data.get('comments'), 400)}")
        raw_services = data.get("services")
        services: list[Any] = raw_services if isinstance(raw_services, list) else []
        for svc in services[:20]:
            if isinstance(svc, dict):
                lines.append(
                    f"  service: {svc.get('service_address') or '?'}:{svc.get('service_port') or '?'}/"
                    f"{svc.get('service_transport') or '?'} {_trunc(svc.get('service_summary') or svc.get('service_protocol'), 80)}".rstrip()
                )
        return "\n".join(lines)

    async def list_runzero_services(search: str = "", count: int = _DEFAULT_LIMIT) -> str:
        """Services (open ports and protocols) matching a runZero search query."""
        data, err = await _call("get", "/org/services", "list services", params={"search": search.strip()})
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero service matches this search."
        shown = rows[: _limit(count)]
        lines = [
            f"- {s.get('service_address') or '?'}:{s.get('service_port') or '?'}/{s.get('service_transport') or '?'} "
            f"{_trunc(s.get('service_summary') or s.get('service_protocol'), 100) or '?'} "
            f"(asset {s.get('service_asset_id') or '?'})"
            for s in shown
        ]
        return _capped(lines, len(rows), len(shown), "service(s)")

    async def list_runzero_vulnerabilities(search: str = "", count: int = _DEFAULT_LIMIT) -> str:
        """Vulnerabilities found on the assets, from the export API."""
        data, err = await _call(
            "get", "/export/org/vulnerabilities.json", "export vulnerabilities", params={"search": search.strip()}
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero vulnerability matches this search."
        rows.sort(
            key=lambda v: -float(v.get("vulnerability_risk_score") or v.get("vulnerability_cvss3_base_score") or 0)
        )
        shown = rows[: _limit(count)]
        lines = [
            f"- {v.get('vulnerability_cve') or v.get('vulnerability_id') or '?'} "
            f"[{str(v.get('vulnerability_severity') or v.get('vulnerability_risk') or '?').upper()}] "
            f"{_trunc(v.get('vulnerability_name'), 120)} on {v.get('vulnerability_asset_id') or '?'}"
            + (
                f" ({v.get('vulnerability_service_address')}:{v.get('vulnerability_service_port')})"
                if v.get("vulnerability_service_port")
                else ""
            )
            for v in shown
        ]
        return _capped(lines, len(rows), len(shown), "vulnerabilit(ies), riskiest first")

    async def list_runzero_software(search: str = "", count: int = _DEFAULT_LIMIT) -> str:
        """Software found on the assets, from the export API."""
        data, err = await _call(
            "get", "/export/org/software.json", "export software", params={"search": search.strip()}
        )
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero software matches this search."
        shown = rows[: _limit(count)]
        lines = [
            f"- {' '.join(str(p) for p in (s.get('software_vendor'), s.get('software_product'), s.get('software_version')) if p) or '?'}"
            f" on {s.get('software_asset_id') or '?'}"
            + (f" ({s.get('software_cpe23')})" if s.get("software_cpe23") else "")
            for s in shown
        ]
        return _capped(lines, len(rows), len(shown), "software record(s)")

    async def list_runzero_sites() -> str:
        """The sites of the organization (each a network scope with its own scan settings)."""
        data, err = await _call("get", "/org/sites", "list sites")
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero site is defined."
        lines = [
            f"- {s.get('name') or '?'} ({s.get('id') or '?'})"
            + (f": {_trunc(s.get('description'), 100)}" if s.get("description") else "")
            + (f" | scope {_trunc(s.get('scope'), 120)}" if s.get("scope") else "")
            for s in rows[:200]
        ]
        return f"{len(rows)} site(s):\n" + "\n".join(lines)

    async def list_runzero_explorers() -> str:
        """The explorers (scanning agents) with their site, host and connection state."""
        data, err = await _call("get", "/org/explorers", "list explorers")
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero explorer is registered."
        lines = [
            f"- {e.get('name') or e.get('host_id') or '?'} ({e.get('id') or '?'}): "
            f"{'connected' if e.get('connected') else 'disconnected'}, {e.get('os') or '?'}, "
            f"version {e.get('version') or '?'}, site {e.get('site_name') or e.get('site_id') or '?'}"
            for e in rows[:200]
        ]
        return f"{len(rows)} explorer(s):\n" + "\n".join(lines)

    async def list_runzero_tasks(status: str = "", search: str = "", count: int = _DEFAULT_LIMIT) -> str:
        """Tasks (scans, imports) with their status."""
        raw = status.strip().lower()
        if raw and raw not in TASK_STATUSES:
            return f"Error: status must be one of {', '.join(TASK_STATUSES)} (got {raw})."
        data, err = await _call("get", "/org/tasks", "list tasks", params={"status": raw, "search": search.strip()})
        if err:
            return err
        rows = _rows(data)
        if not rows:
            return "No runZero task matches these filters."
        shown = rows[: _limit(count)]
        return _capped([_task_line(t) for t in shown], len(rows), len(shown), "task(s)")

    async def get_runzero_task(task_id: str) -> str:
        """One task with its parameters and outcome."""
        if not task_id.strip():
            return "Error: task_id is required."
        data, err = await _call("get", f"/org/tasks/{_seg(task_id)}", "get task")
        if err:
            return err
        if not isinstance(data, dict) or not data.get("id"):
            return f"runZero task {task_id} was not found."
        lines = [_task_line(data)]
        raw_params = data.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if params.get("targets"):
            lines.append(f"  targets: {_trunc(params.get('targets'), 300)}")
        raw_stats = data.get("stats")
        stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
        if stats:
            lines.append("  stats: " + ", ".join(f"{k}={v}" for k, v in list(stats.items())[:10]))
        for key, label in (("start_time", "started"), ("updated_at", "updated")):
            if _ts(data.get(key)):
                lines.append(f"  {label}: {_ts(data.get(key))}")
        return "\n".join(lines)

    async def get_runzero_organization() -> str:
        """The organization the token belongs to, with its asset counts."""
        data, err = await _call("get", "/org", "get organization")
        if err:
            return err
        if not isinstance(data, dict) or not data.get("id"):
            return "runZero answered no organization for this token."
        parts = [f"runZero organization {data.get('name') or '?'} ({data.get('id')})"]
        for key, label in (
            ("asset_count", "assets"),
            ("service_count", "services"),
            ("live_asset_count", "live assets"),
        ):
            if data.get(key) is not None:
                parts.append(f"{label}: {data.get(key)}")
        if data.get("description"):
            parts.append(f"description: {_trunc(data.get('description'), 200)}")
        return "\n".join(parts)

    # ── Writes ────────────────────────────────────────────────────────────

    async def update_runzero_asset_tags(asset_ids: str, add: str = "", remove: str = "") -> str:
        """Add tags (``key=value`` or ``key``) and remove tags (by key) on assets."""
        ids = _csv(asset_ids)
        if not ids:
            return "Error: asset_ids is required (comma list)."
        added, removed = _csv(add), _csv(remove)
        if not (added or removed):
            return "Error: give tags to add or remove."
        if any(" " in t for t in added + removed):
            return "Error: a tag holds no space (use key=value, comma separated)."
        tags = " ".join(added + [f"-{t.split('=', 1)[0]}" for t in removed])
        done: list[str] = []
        for asset_id in ids:
            _data, err = await _call(
                "patch", f"/org/assets/{_seg(asset_id)}/tags", "update asset tags", body={"tags": tags}, read=False
            )
            if err:
                prefix = f"Tags updated on {', '.join(done)}; then " if done else ""
                return f"{prefix}{err}"
            done.append(asset_id)
        return f"Tags updated on {len(done)} runZero asset(s) ({tags}): {', '.join(done)}."

    async def set_runzero_asset_comments(asset_id: str, comments: str) -> str:
        """Set an asset's comments (replaces them; empty clears them)."""
        if not asset_id.strip():
            return "Error: asset_id is required."
        _data, err = await _call(
            "patch",
            f"/org/assets/{_seg(asset_id)}/comments",
            "update asset comments",
            body={"comments": comments.strip()},
            read=False,
        )
        if err:
            return err
        return f"Comments {'set' if comments.strip() else 'cleared'} on runZero asset {asset_id.strip()}."

    async def start_runzero_scan(
        site_id: str, targets: str, name: str = "", explorer_id: str = "", rate: int = 0
    ) -> str:
        """Start a scan of targets (CIDRs, ranges, hosts) on a site, from an explorer."""
        if not site_id.strip():
            return "Error: site_id is required (list_runzero_sites)."
        target_list = [t for t in str(targets or "").replace("\n", ",").split(",") if t.strip()]
        if not target_list:
            return "Error: targets is required (comma list of CIDRs, ranges or hosts)."
        body: dict[str, Any] = {
            "targets": "\n".join(t.strip() for t in target_list),
            "scan-name": name.strip() or "Scan started by XTM One",
        }
        if explorer_id.strip():
            body["agent"] = explorer_id.strip()
        try:
            rate_value = int(rate or 0)
        except (TypeError, ValueError):
            return "Error: rate must be a whole number (packets per second)."
        if rate_value > 0:
            body["rate"] = str(rate_value)
        data, err = await _call("put", f"/org/sites/{_seg(site_id)}/scan", "start scan", body=body, read=False)
        if err:
            return err
        task_id = data.get("id") if isinstance(data, dict) else None
        return f"runZero scan started on site {site_id.strip()} for {len(target_list)} target(s)" + (
            f": task {task_id} (follow it with get_runzero_task)." if task_id else "."
        )

    async def stop_runzero_task(task_id: str) -> str:
        """Stop a running task."""
        if not task_id.strip():
            return "Error: task_id is required."
        _data, err = await _call("post", f"/org/tasks/{_seg(task_id)}/stop", "stop task", read=False)
        if err:
            return err
        return f"runZero task {task_id.strip()} stopped."

    async def delete_runzero_assets(asset_ids: str) -> str:
        """Delete assets from the runZero inventory (a later scan finds a live one again)."""
        ids = _csv(asset_ids)
        if not ids:
            return "Error: asset_ids is required (comma list)."
        _data, err = await _call(
            "post", "/org/assets/bulk/delete", "delete assets", body={"asset_ids": ids}, read=False
        )
        if err:
            return err
        return f"{len(ids)} runZero asset(s) deleted: {', '.join(ids)}."

    for fn in (
        list_runzero_assets,
        get_runzero_asset,
        list_runzero_services,
        list_runzero_vulnerabilities,
        list_runzero_software,
        list_runzero_sites,
        list_runzero_explorers,
        list_runzero_tasks,
        get_runzero_task,
        get_runzero_organization,
        update_runzero_asset_tags,
        set_runzero_asset_comments,
        start_runzero_scan,
        stop_runzero_task,
        delete_runzero_assets,
    ):
        executor.register(fn.__name__, fn)

    search = {
        "search": {
            "type": "string",
            "description": "runZero search query, e.g. os:windows alive:t, or empty for all.",
        },
        "count": {"type": "integer", "description": f"Rows shown, 1 to {_MAX_LIMIT} (default {_DEFAULT_LIMIT})."},
    }
    asset_ids = {"asset_ids": {"type": "string", "description": "Comma list of runZero asset ids (UUIDs)."}}

    def _read(
        name: str, description: str, properties: dict[str, Any], required: list[str], effects: ToolEffects | None = None
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            read_only=True,
        )

    def _write(
        name: str,
        description: str,
        properties: dict[str, Any],
        required: list[str],
        *,
        always_ask: bool = False,
        effects: ToolEffects | None = None,
    ) -> ToolDefinition:
        return ToolDefinition(
            name=name,
            effects=effects,
            description=description,
            input_schema={"type": "object", "properties": properties, "required": required},
            source=_SOURCE,
            writes=True,
            always_ask=always_ask,
        )

    reads = [
        _read(
            "list_runzero_assets",
            "List runZero assets (discovered devices) matching a search query: names, type, OS, addresses, site, services, tags.",
            search,
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_runzero_asset",
            "Read one runZero asset: addresses, names, hardware, MACs, domains, risk, owners, comments and services.",
            {"asset_id": {"type": "string", "description": "runZero asset id (UUID)."}},
            ["asset_id"],
            effects=Effects.READ,
        ),
        _read(
            "list_runzero_services",
            "List runZero services (open ports and protocols on the assets) matching a search query.",
            search,
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_runzero_vulnerabilities",
            "List vulnerabilities runZero found on the assets (CVE, severity, asset, service), riskiest first.",
            search,
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_runzero_software",
            "List software runZero found on the assets (vendor, product, version, CPE).",
            search,
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_runzero_sites",
            "List the runZero sites (network scopes) with their scan scope.",
            {},
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_runzero_explorers",
            "List the runZero explorers (scanning agents): connection state, OS, version and site.",
            {},
            [],
            effects=Effects.READ,
        ),
        _read(
            "list_runzero_tasks",
            "List runZero tasks (scans and imports) with their status and site.",
            {
                "status": {"type": "string", "description": f"Task status: {', '.join(TASK_STATUSES)}."},
                **search,
            },
            [],
            effects=Effects.READ,
        ),
        _read(
            "get_runzero_task",
            "Read one runZero task: targets, statistics and timing.",
            {"task_id": {"type": "string", "description": "runZero task id (UUID)."}},
            ["task_id"],
            effects=Effects.READ,
        ),
        _read(
            "get_runzero_organization",
            "Read the runZero organization the token belongs to, with its asset and service counts.",
            {},
            [],
            effects=Effects.READ,
        ),
    ]
    writes = [
        _write(
            "update_runzero_asset_tags",
            "Add tags (key=value or key) and remove tags (by key) on runZero assets.",
            {
                **asset_ids,
                "add": {"type": "string", "description": "Comma list of tags to add, e.g. owner=netops,critical."},
                "remove": {"type": "string", "description": "Comma list of tag keys to remove."},
            },
            ["asset_ids"],
            effects=Effects.CHANGES,
        ),
        _write(
            "set_runzero_asset_comments",
            "Set the comments of a runZero asset (replaces them; empty clears them).",
            {
                "asset_id": {"type": "string", "description": "runZero asset id (UUID)."},
                "comments": {"type": "string", "description": "The comments text."},
            },
            ["asset_id", "comments"],
            effects=Effects.CHANGES,
        ),
        _write(
            "start_runzero_scan",
            "Start a runZero scan of targets on a site: it sends discovery traffic to the customer's network.",
            {
                "site_id": {"type": "string", "description": "Site id (list_runzero_sites)."},
                "targets": {"type": "string", "description": "Comma list of CIDRs, ranges or hosts, e.g. 10.0.0.0/24."},
                "name": {"type": "string", "description": "Scan name (optional)."},
                "explorer_id": {
                    "type": "string",
                    "description": "Explorer that runs it (optional; list_runzero_explorers).",
                },
                "rate": {
                    "type": "integer",
                    "description": "Packets per second (optional; the site's default otherwise).",
                },
            },
            ["site_id", "targets"],
            always_ask=True,
            effects=Effects.ADDS,
        ),
        _write(
            "stop_runzero_task",
            "Stop a running runZero task (scan or import).",
            {"task_id": {"type": "string", "description": "runZero task id (UUID)."}},
            ["task_id"],
            effects=Effects.CHANGES,
        ),
        _write(
            "delete_runzero_assets",
            "Delete assets from the runZero inventory; a live asset is found again by the next scan.",
            asset_ids,
            ["asset_ids"],
            always_ask=True,
            effects=Effects.DELETES,
        ),
    ]
    return reads + writes
