# SPDX-License-Identifier: Apache-2.0

"""The cryptography the OpenAEV ``tls-pqc`` measures state, read once a day as components (#4073)."""

from __future__ import annotations

import logging
from typing import Any

from app.services.ctem.surface.crypto_inventory import (
    ALGORITHM,
    CERTIFICATE,
    PROTOCOL,
    QV_NO,
    CryptoComponent,
    _int,
    _list,
    _text,
    component,
    obj,
    protocol_label,
    quantum_vulnerability,
    unique,
)
from app.services.ctem.surface.crypto_sync import CryptoRead

logger = logging.getLogger(__name__)


def from_tls_pqc(report: Any) -> list[CryptoComponent]:
    """The cryptography an OpenAEV ``tls-pqc`` measurement states per endpoint (pure, #4073).

    *report* is the injector's ``action_output`` (the JSON string or its parsed object):
    ``{endpoints: [{host, port, reachable, negotiated_version, negotiated_group,
    accepted_versions, certificates: [{subject, signature_algorithm, public_key_algorithm,
    public_key_size, curve, post_quantum}]}]}``. Per reachable endpoint: one protocol per
    accepted version, the negotiated key exchange group (``X25519MLKEM768`` is ``no``, a
    classical group ``yes``) and one certificate per chain certificate. The asset ref is the
    endpoint host, the location ``<port>/tcp``. An unreachable endpoint states nothing.
    """
    import json

    if isinstance(report, str):
        try:
            report = json.loads(report)
        except ValueError:
            return []
    out: list[CryptoComponent | None] = []
    for endpoint in _list(obj(report).get("endpoints")):
        endpoint = obj(endpoint)
        host = _text(endpoint.get("host"), 300)
        if not host or endpoint.get("reachable") is False:
            continue
        port = _int(endpoint.get("port"))
        location = f"{port}/tcp" if port else ""
        negotiated = protocol_label(endpoint.get("negotiated_version"))
        for version in _list(endpoint.get("accepted_versions")):
            label = protocol_label(version)
            if label:
                out.append(component("openaev", host, PROTOCOL, label, protocol=label, location=location))
        group = _text(endpoint.get("negotiated_group"))
        if group:
            out.append(component("openaev", host, ALGORITHM, group, protocol=negotiated, location=location))
        for cert in _list(endpoint.get("certificates")):
            cert = obj(cert)
            key_algorithm = _text(cert.get("public_key_algorithm"))
            curve = _text(cert.get("curve"))
            signature = _text(cert.get("signature_algorithm"))
            name = " ".join(filter(None, (key_algorithm, curve))) or signature
            if not name:
                continue
            verdict = QV_NO if cert.get("post_quantum") is True else quantum_vulnerability(f"{name} {signature}")
            out.append(
                component(
                    "openaev",
                    host,
                    CERTIFICATE,
                    name,
                    key_size=_int(cert.get("public_key_size")),
                    certificate=_text(cert.get("subject"), 300),
                    location=location,
                    quantum_vulnerable=verdict,
                )
            )
    return unique(out)


#: The contract of the ``tls-pqc`` injector (``tls_pqc_constants.TLS_PQC_CHECK_CONTRACT``).
TLS_PQC_CONTRACT = "8f3c2a71-5d4e-4b9a-a6c1-3e7f90d2b154"
#: The output field the injector writes its whole report in (a JSON string).
TLS_PQC_REPORT_FIELD = "action_output"
_OAEV_PAGE = 100
_OAEV_MAX_PAGES = 5
#: Simulations whose injects are read at most per pass, and finished tls-pqc injects read at most.
_OAEV_MAX_SIMULATIONS = 100
_OAEV_MAX_INJECTS = 200
#: Inject statuses that are not a finished execution (no report to read yet).
_OAEV_UNFINISHED = frozenset({"DRAFT", "QUEUING", "EXECUTING", "PENDING"})


def tls_pqc_inject(row: Any) -> bool:
    """Whether an inject search row runs the tls-pqc contract and has finished (pure)."""
    if not isinstance(row, dict):
        return False
    contract = row.get("inject_injector_contract")
    contract_id = contract.get("injector_contract_id") if isinstance(contract, dict) else contract
    if str(contract_id or "") != TLS_PQC_CONTRACT:
        return False
    status = row.get("inject_status")
    if not isinstance(status, dict) or not status.get("tracking_end_date"):
        return False
    return str(status.get("status_name") or "").upper() not in _OAEV_UNFINISHED


def tls_pqc_report(status: Any) -> tuple[Any, bool]:
    """The tls-pqc report of an inject status read, and whether the read exposes structured outputs.

    The report is the ``action_output`` of the newest trace that carries one (``None`` when the
    inject reported none). An OpenAEV before #10341 sends no ``execution_structured_output`` key
    on any trace: the second value is then ``False`` and the read cannot be trusted as complete.
    """
    traces = status.get("status_main_traces") if isinstance(status, dict) else None
    exposed = False
    found: tuple[str, Any] | None = None
    for trace in traces if isinstance(traces, list) else []:
        if not isinstance(trace, dict) or "execution_structured_output" not in trace:
            continue
        exposed = True
        output = trace.get("execution_structured_output")
        report = output.get(TLS_PQC_REPORT_FIELD) if isinstance(output, dict) else None
        if report:
            moment = str(trace.get("execution_time") or "")
            if found is None or moment >= found[0]:
                found = (moment, report)
    return (found[1] if found else None), exposed


def tls_pqc_components(reports: list[Any]) -> list[Any]:
    """The components of the reports, newest first: a host measured again keeps only its newest measure (pure)."""
    out: list[Any] = []
    seen: set[str] = set()
    for report in reports:
        items = from_tls_pqc(report)
        hosts = {c.asset_ref for c in items}
        out.extend(c for c in items if c.asset_ref not in seen)
        seen |= hosts
    return unique(out)


async def read_crypto(token: str, *, client: Any = None) -> CryptoRead:
    """The latest tls-pqc measure of every host the OpenAEV of *token* probed (:func:`_read`); never raises."""
    from app.integrations.http import parse_compound_token
    from app.integrations.providers.openaev._common import _headers

    try:
        base_url, api_token = parse_compound_token(token or "", 2)
    except Exception:
        return CryptoRead(error="OpenAEV: malformed credentials")
    base_url, api_token = base_url.strip().rstrip("/"), api_token.strip()
    if not base_url or not api_token:
        return CryptoRead(error="OpenAEV: no URL or API token")
    return await _read(base_url, _headers(api_token), client=client)


async def read_integration(integration_id: str) -> CryptoRead:
    """The read of one connected OpenAEV, made as the first identity it accepts (``openaev_events.reader_ids``, #4292).

    The owner of a platform-managed row often has no account on OpenAEV (#7332). An identity OpenAEV refuses hands
    the whole read to the next one; when none is left the read says so (reason ``no_account``). Never raises.
    """
    from app.services.ctem.cases import openaev_events as events

    try:
        found = await events._readers(integration_id)
        refused = 0
        for user_id in (found[1] if found else [])[: events.MAX_READERS]:
            connection = await events.reader_connection(integration_id, user_id)
            if connection is None:
                continue
            read = await _read(*connection)
            if events.refused(read.error):
                refused += 1
                continue
            if not read.error:
                events._ACCEPTED_READER[integration_id] = user_id
            return read
    except Exception:  # reported, never guessed
        logger.warning("OpenAEV crypto read of %s failed", integration_id, exc_info=True)
        return CryptoRead.unexpected()
    if refused:
        return CryptoRead(error=f"OpenAEV refused every account tried ({refused})", reason="no_account")
    return CryptoRead(error="no account can read OpenAEV", reason="no_account")


async def _read(base_url: str, headers: Any, *, client: Any = None) -> CryptoRead:
    """The latest tls-pqc measure of every host the connected OpenAEV probed; never raises.

    Reads the atomic testings and the simulations' injects (``/api/atomic-testings/search``,
    ``/api/exercises/search``, ``/api/exercises/{id}/injects/search``), keeps the finished
    injects of the tls-pqc contract, newest first, then each one's
    ``/api/injects/status-all-traces`` and its trace's ``execution_structured_output``. An
    OpenAEV that does not expose structured outputs stops the read (nothing erased).
    """
    from app.integrations.providers.openaev._common import _api, _search_body

    result = CryptoRead()

    async def _pages(path: str, action: str, cap: int) -> list[Any] | None:
        rows: list[Any] = []
        more = False
        for page in range(_OAEV_MAX_PAGES):
            resp, err = await _api(
                base_url, headers, "post", path, action, json=_search_body(page=page, size=_OAEV_PAGE), client=client
            )
            if err or resp is None:
                result.error = err or f"OpenAEV: {action} unread"
                return None
            body = resp.json()
            content = body.get("content") if isinstance(body, dict) else None
            rows.extend(content if isinstance(content, list) else [])
            more = body.get("last") is False
            if len(rows) >= cap or not more:
                break
        if more or len(rows) > cap:
            # Rows left unread past the page or row cap: the read is partial, it erases nothing.
            result.partial = True
        return rows[:cap]

    try:
        injects = await _pages("/api/atomic-testings/search", "search atomic testings", _OAEV_PAGE * _OAEV_MAX_PAGES)
        if injects is None:
            return result
        simulations = await _pages("/api/exercises/search", "search simulations", _OAEV_MAX_SIMULATIONS)
        if simulations is None:
            return result
        for simulation in simulations:
            simulation_id = simulation.get("exercise_id") if isinstance(simulation, dict) else None
            if not simulation_id:
                continue
            rows = await _pages(
                f"/api/exercises/{simulation_id}/injects/search",
                "search the injects of a simulation",
                _OAEV_PAGE * _OAEV_MAX_PAGES,
            )
            if rows is None:
                return result
            injects.extend(rows)
        finished = [row for row in injects if tls_pqc_inject(row)]
        finished.sort(key=lambda row: str(row["inject_status"]["tracking_end_date"]), reverse=True)
        if len(finished) > _OAEV_MAX_INJECTS:
            result.partial = True
        reports: list[Any] = []
        for row in finished[:_OAEV_MAX_INJECTS]:
            resp, err = await _api(
                base_url,
                headers,
                "get",
                "/api/injects/status-all-traces",
                "read the traces of a tls-pqc inject",
                params={"injectId": row.get("inject_id")},
                client=client,
            )
            if err or resp is None:
                result.error = err or "OpenAEV: inject traces unread"
                return result
            report, exposed = tls_pqc_report(resp.json())
            if not exposed:
                # An OpenAEV before its #10341.
                return CryptoRead(
                    error="OpenAEV must be updated: it does not share its test results", reason="outdated"
                )
            if report:
                reports.append(report)
        result.components = tls_pqc_components(reports)
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("OpenAEV tls-pqc read failed: %s", type(exc).__name__)
        return CryptoRead.unexpected()
