# SPDX-License-Identifier: Apache-2.0

"""Horizon3 NodeZero findings as CTEM signals (#6849).

Every 6 hours, for each connected integration a source includes, the read takes:

- the weakness series: one weakness on one asset across every pentest. Open or regressed, it is recorded on
  ``proven_exploitable`` when the last weakness carries NodeZero's own proof of exploitation
  (``Weakness.has_proof``), else on ``new_vulnerability``: a finding is never called proven without it;
- the Rapid Response assets the account reaches, unless a series already tracks the same weakness there;
- the credentials recent pentests captured AND used, on ``credential_leak``. The secret is never asked for:
  the signal carries the account, its type and a fingerprint of those, nothing else.

What closes a case member is a completed 1-Click Verify whose re-tested weaknesses name the series: the two
vendor pages disagree on what MITIGATED alone means, so MITIGATED without that run, and NO_LONGER_FOUND (not
observed, which proves nothing), are said on the case and close nothing. The status a person gave the
weakness in NodeZero (risk accepted, muted, fixed...) is shown on the signal and decides nothing here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from app.services.ctem.sources.code_findings import FindingSpec
from app.services.ctem.sources.contract import CutReadError, Observation, SourceRead, SourceReading, text_of
from app.services.ctem.surface.source_kind import SOURCE_KIND
from app.services.exposure_findings import fingerprint

from ._common import NodeZeroClient
from .reads import ACCOUNT_DOCUMENT, OBJECT_DOCUMENTS, PAGE_DOCUMENTS

PROVIDER = "horizon3"
LABEL = "Horizon3 NodeZero"
PROVEN_PATH, VULNERABILITY_PATH, CREDENTIAL_PATH = "proven_exploitable", "new_vulnerability", "credential_leak"
PAGE_SIZE = 100
#: Pages read at most per list: past it the read is cut, so it records and closes nothing.
MAX_PAGES = 100
#: The pentests whose credentials are read, newest first.
CREDENTIAL_PENTESTS = 20
#: The verification runs read to confirm a mitigation, newest first; the others stay unconfirmed.
MAX_VERIFICATIONS = 200
_SUMMARY_CAP = 300
OPEN_STATUSES = frozenset({"OPEN", "REGRESSED"})
#: Rapid Response statuses that say an asset is exposed; EXPLOITABLE is the vendor's own confirmation.
RAPID_RESPONSE_OPEN = {"EXPLOITABLE": True, "REGRESSED": False, "VULNERABLE": False}

#: Its own document: the names the inventory may know the host by are not in the weakness list of the agent tools.
PROOFS_DOCUMENT = (
    "query NodeZeroProof($page_input: PageInput) { weaknesses_page(page_input: $page_input) { weaknesses { "
    "uuid has_proof vuln_cisa_kev portal_url affected_host { host_name host_names } } } }"
)


def _rows(value: Any) -> list[Mapping[str, Any]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def cve_of(row: Mapping[str, Any]) -> str:
    """The CVE a weakness is, from its id or its aliases; empty for one of NodeZero's own weaknesses (pure)."""
    names = [row.get("vuln_id"), *(row.get("vuln_aliases") or [])]
    return next((n for v in names if (n := text_of(v).upper()).startswith("CVE-")), "")


def external_id(kind: str, integration_id: str, *parts: Any) -> str:
    """The stable id of a finding: its group is itself, so one finding never closes another (pure)."""
    digest = fingerprint("|".join([integration_id, *(text_of(p).lower() for p in parts)]))[:40]
    return f"{kind}-{digest}:1"


def series_id(row: Mapping[str, Any], integration_id: str) -> str:
    """The id of a weakness series. The API gives the series no id: it is its weakness and its asset (pure)."""
    asset = row.get("affected_asset_name") or row.get("ip")
    return external_id("nz", integration_id, row.get("vuln_id") or row.get("vuln_name"), asset, row.get("port"))


def series_finding(row: Mapping[str, Any], proof: Mapping[str, Any], integration_id: str) -> dict[str, Any]:
    """The finding of one open weakness series, with what its last weakness says (pure)."""
    host = proof.get("affected_host")
    host = host if isinstance(host, Mapping) else {}
    names = [
        text_of(host.get("host_name")),
        *(text_of(n) for n in host.get("host_names") or []),
        text_of(row.get("ip")),
    ]
    affected = text_of(row.get("affected_asset_name"))
    if not any(names) and row.get("port"):
        # The affected asset is named with its port and service (``srv-1:445``): the machine is what comes before.
        names.append(affected.partition(f":{row['port']}")[0])
    return {
        "external_id": series_id(row, integration_id),
        "event": "nodezero_weakness",
        "cve": cve_of(row),
        "vuln_id": text_of(row.get("vuln_id")),
        "name": text_of(row.get("vuln_name")) or text_of(row.get("name")),
        "severity": text_of(row.get("severity")).lower(),
        "assets": [n for n in [*names, affected] if n],
        "facts": {
            "integration_id": integration_id,
            "proof_of_exploitation": bool(proof.get("has_proof")),
            "nodezero_status": text_of(row.get("status")),
            "marked_as": text_of(row.get("annotation_status")),
            "weakness_uuid": text_of(row.get("last_weakness_uuid")),
            "pentest": text_of(row.get("last_found_op_id")),
            "attack_paths": row.get("attack_paths_count") or None,
            "port": row.get("port"),
            "protocol": text_of(row.get("protocol")),
            "first_seen": text_of(row.get("first_seen_at")),
            "last_seen": text_of(row.get("last_seen_at")),
            "kev": proof.get("vuln_cisa_kev") if isinstance(proof.get("vuln_cisa_kev"), bool) else None,
            "finding_url": text_of(proof.get("portal_url")),
        },
    }


def rapid_response_findings(row: Mapping[str, Any], integration_id: str) -> list[tuple[bool, dict[str, Any]]]:
    """Per CVE of the advisory, ``(confirmed exploitable, finding)`` of an exposed asset; [] otherwise (pure)."""
    status, asset = text_of(row.get("exposure_status")).upper(), text_of(row.get("asset_name"))
    advisory = row.get("rapid_response")
    advisory = advisory if isinstance(advisory, Mapping) else {}
    config = advisory.get("config")
    cves = [text_of(v).upper() for v in (config.get("vuln_ids") if isinstance(config, Mapping) else None) or []]
    if status not in RAPID_RESPONSE_OPEN or not asset:
        return []
    return [
        (
            RAPID_RESPONSE_OPEN[status],
            {
                "external_id": external_id("nzrr", integration_id, cve, asset),
                "event": "nodezero_rapid_response",
                "cve": cve if cve.startswith("CVE-") else "",
                "vuln_id": cve,
                "name": text_of(advisory.get("name")) or cve,
                "severity": "",
                "assets": [asset],
                "facts": {
                    "nodezero_status": status,
                    "last_seen": text_of(row.get("status_changed_at")),
                    "internet_facing": row.get("is_external") if isinstance(row.get("is_external"), bool) else None,
                },
            },
        )
        for cve in dict.fromkeys(c for c in cves if c)
    ]


def credential_finding(row: Mapping[str, Any], op_id: str, integration_id: str) -> dict[str, Any] | None:
    """The finding of a credential NodeZero captured and used; ``None`` for any other one (pure).

    A credential the customer gave the pentest (``is_injected``) is no leak, and one never used proves nothing.
    """
    user = text_of(row.get("user_name"))
    if not row.get("is_validated") or row.get("is_injected") or not user:
        return None
    kind = text_of(row.get("cred_type"))
    where = text_of(row.get("product")) or text_of(row.get("ip"))
    return {
        "external_id": external_id("nzc", integration_id, user, kind, where),
        "event": "nodezero_credential",
        "user": user,
        "severity": text_of(row.get("severity")).lower(),
        "assets": [v for v in (text_of(row.get("ip")),) if v],
        "facts": {
            "credential_type": kind,
            "credential_fingerprint": fingerprint(f"{user}|{kind}|{where}"),
            "service": text_of(row.get("product")),
            "domain_admin": bool(row.get("is_domain_admin")) or None,
            "local_admin": bool(row.get("is_local_admin")) or None,
            "pentest": op_id,
            "last_seen": text_of(row.get("created_at")),
            "finding_url": text_of(row.get("portal_url")),
        },
    }


def _evidence(finding: Mapping[str, Any]) -> dict[str, Any]:
    evidence: dict[str, Any] = {"event": finding["event"]}
    evidence.update({k: v for k, v in finding["facts"].items() if v not in (None, "")})
    if finding.get("severity"):
        evidence["severity"] = finding["severity"]
    evidence["assets"] = list(dict.fromkeys(a for a in finding["assets"] if a))
    return evidence


def weakness_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal of a weakness on an asset: the CVE is the subject when it is one, else the asset (pure)."""
    evidence = _evidence(finding)
    name, cve = text_of(finding.get("name"))[:_SUMMARY_CAP], text_of(finding.get("cve"))
    asset = evidence["assets"][0] if evidence["assets"] else ""
    evidence["summary"] = name
    if cve:
        evidence["cve_id"] = cve
    elif finding.get("vuln_id"):
        evidence["vulnerability_id"] = finding["vuln_id"]
    what = cve or name or text_of(finding.get("vuln_id"))
    ref = cve or asset or what
    if not ref:
        return None
    label = f"{what} on {asset}" if asset and what != asset else what
    return {"external_id": finding["external_id"], "ref": ref, "label": label[:_SUMMARY_CAP], "evidence": evidence}


def credential_fields(finding: Mapping[str, Any]) -> dict[str, Any] | None:
    """The signal of a used credential: the account is the subject, the secret is nowhere (pure)."""
    user, evidence = text_of(finding.get("user")), _evidence(finding)
    evidence["summary"] = f"NodeZero captured and used a credential of {user}"[:_SUMMARY_CAP]
    return {
        "external_id": finding["external_id"],
        "ref": user[:_SUMMARY_CAP],
        "label": f"Credential of {user} used by NodeZero"[:_SUMMARY_CAP],
        "evidence": evidence,
    }


def asset_of(finding: Mapping[str, Any]) -> str:
    """The machine a finding is about; empty for a credential whose machine NodeZero does not name (pure)."""
    return next((a for a in finding["assets"] if a), "")


def _spec(path: str, lens: str, subject: str, fields: Any) -> FindingSpec:
    return FindingSpec(PROVIDER, path, lens, subject, fields, source_kind=SOURCE_KIND, asset_of=asset_of)


#: A weakness with a CVE has the CVE as its subject, so it joins the case another source opened on it.
SPECS: dict[str, FindingSpec] = {
    "proven_cve": _spec(PROVEN_PATH, "inside", "vulnerability", weakness_fields),
    "proven_weakness": _spec(PROVEN_PATH, "inside", "asset", weakness_fields),
    "unproven_cve": _spec(VULNERABILITY_PATH, "inside", "vulnerability", weakness_fields),
    "unproven_weakness": _spec(VULNERABILITY_PATH, "inside", "asset", weakness_fields),
    "credential": _spec(CREDENTIAL_PATH, "inside", "identity", credential_fields),
}


def weakness_spec(proven: bool, cve: str) -> str:
    """The spec of a weakness (pure)."""
    return f"{'proven' if proven else 'unproven'}_{'cve' if cve else 'weakness'}"


def tracked(findings: Iterable[tuple[str, Iterable[str]]]) -> set[tuple[str, str]]:
    """The ``(vulnerability, asset)`` pairs of *findings*, compared as text (pure)."""
    return {(vuln.lower(), a.lower()) for vuln, assets in findings for a in assets if vuln and a}


class Account:
    """The paged reads of one account; any failure voids the read."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def one(self, document: str, variables: dict[str, Any], action: str) -> dict[str, Any]:
        """The data of one query."""
        result = await self._client.call(document, variables, action)
        if result.error or result.data is None:
            raise CutReadError(result.error or f"{action}: no answer")
        data: dict[str, Any] = result.data
        return data

    async def pages(
        self, page: str, items: str, *, extra: dict[str, Any] | None = None, **page_input: Any
    ) -> list[Mapping[str, Any]]:
        """Every row of the paged list *page*, or :class:`CutReadError`."""
        rows: list[Mapping[str, Any]] = []
        for number in range(1, MAX_PAGES + 1):
            variables = {**(extra or {}), "page_input": {"page_num": number, "page_size": PAGE_SIZE, **page_input}}
            data = await self.one(PAGE_DOCUMENTS[page], variables, f"list {items.replace('_', ' ')}")
            holder = data.get(page)
            if not isinstance(holder, Mapping) or not isinstance(holder.get(items), list):
                raise CutReadError(f"{items}: unexpected answer")
            found = _rows(holder[items])
            rows.extend(found)
            if len(holder[items]) < PAGE_SIZE:
                return rows
        raise CutReadError(f"{items}: cut at {MAX_PAGES} pages")


async def _proofs(reads: Account, uuids: list[str]) -> dict[str, Mapping[str, Any]]:
    """What the last weakness of each series says, by uuid."""
    found: dict[str, Mapping[str, Any]] = {}
    for start in range(0, len(uuids), PAGE_SIZE):
        batch = uuids[start : start + PAGE_SIZE]
        page_input = {
            "page_num": 1,
            "page_size": PAGE_SIZE,
            "filter_by_inputs": [{"field_name": "uuid", "values": batch}],
        }
        data = await reads.one(PROOFS_DOCUMENT, {"page_input": page_input}, "read the proof of weaknesses")
        for row in _rows((data.get("weaknesses_page") or {}).get("weaknesses")):
            found[text_of(row.get("uuid"))] = row
    return found


def verified_weaknesses(op: Mapping[str, Any] | None) -> set[str]:
    """The weaknesses a COMPLETED 1-Click Verify re-tested; nothing for any other run or state (pure)."""
    if not isinstance(op, Mapping) or text_of(op.get("portal_op_state")).lower() != "done":
        return set()
    data = op.get("one_click_verify_data")
    return {text_of(u) for u in (data.get("weakness_uuids") if isinstance(data, Mapping) else None) or []}


async def _verified(reads: Account, mitigated: list[Mapping[str, Any]]) -> dict[str, set[str]]:
    """Per verification run that mitigated a series, the weaknesses it re-tested."""
    newest = sorted(mitigated, key=lambda r: text_of(r.get("last_mitigated_at")), reverse=True)
    ops = list(dict.fromkeys(o for r in newest if (o := text_of(r.get("last_mitigated_op_id")))))[:MAX_VERIFICATIONS]
    return {
        op: verified_weaknesses((await reads.one(OBJECT_DOCUMENTS["op"], {"id": op}, "read a verification")).get("op"))
        for op in ops
    }


async def _read_weaknesses(reads: Account, integration_id: str, read: SourceRead) -> None:
    series = await reads.pages("weakness_series_page", "weakness_series")
    open_rows = [r for r in series if text_of(r.get("status")).upper() in OPEN_STATUSES]
    uuids = list(dict.fromkeys(u for r in open_rows if (u := text_of(r.get("last_weakness_uuid")))))
    proofs = await _proofs(reads, uuids)
    seen: list[tuple[str, list[str]]] = []
    for row in open_rows:
        proof = proofs.get(text_of(row.get("last_weakness_uuid"))) or {}
        finding = series_finding(row, proof, integration_id)
        read.add(weakness_spec(bool(proof.get("has_proof")), finding["cve"]), finding)
        seen.append((finding["cve"] or finding["vuln_id"], finding["assets"]))
    mitigated = [r for r in series if text_of(r.get("status")).upper() == "MITIGATED"]
    verified = await _verified(reads, mitigated)
    for row in series:
        status, key = text_of(row.get("status")).upper(), series_id(row, integration_id)
        if status in OPEN_STATUSES:
            continue
        op = text_of(row.get("last_mitigated_op_id"))
        if status == "MITIGATED" and text_of(row.get("last_weakness_uuid")) in verified.get(op, set()):
            for name in SPECS:
                if name != "credential":
                    read.gone(name, key)
        elif status in ("MITIGATED", "NO_LONGER_FOUND"):
            read.observations.append(
                Observation(
                    key,
                    f"{LABEL}: mitigated, no completed 1-Click Verify of this weakness read, so the fix is not proven"
                    if status == "MITIGATED"
                    else f"{LABEL}: no longer found by the last pentest, which does not prove it fixed",
                    {"pentest": op, "status": status},
                )
            )
    access = (await reads.one(ACCOUNT_DOCUMENT, {}, "read the account")).get("session_user_account")
    if not (isinstance(access, Mapping) and access.get("has_rapid_response_access")):
        return
    known = tracked(seen)
    for row in await reads.pages("rapid_response_assets_page", "rapid_response_assets"):
        for proven, finding in rapid_response_findings(row, integration_id):
            if (finding["vuln_id"].lower(), finding["assets"][0].lower()) not in known:
                read.add(weakness_spec(proven, finding["cve"]), finding)


async def _read_credentials(reads: Account, integration_id: str, read: SourceRead) -> None:
    page_input = {
        "page_num": 1,
        "page_size": CREDENTIAL_PENTESTS,
        "sort_inputs": [{"order_by": "scheduled_at", "sort_order": "DESC"}],
        "filter_by_inputs": [{"field_name": "state", "values": ["done"]}],
    }
    data = await reads.one(PAGE_DOCUMENTS["pentests_page"], {"page_input": page_input}, "list pentests")
    for pentest in _rows((data.get("pentests_page") or {}).get("pentests")):
        op_id = text_of(pentest.get("op_id"))
        for row in await reads.pages("credentials_page", "credentials", extra={"input": {"op_id": op_id}}):
            finding = credential_finding(row, op_id, integration_id)
            # Newest pentest first: the first one that used a credential names it.
            if finding is not None and finding["external_id"].split(":", 1)[0] not in read.findings.get(
                "credential", {}
            ):
                read.add("credential", finding)


async def read_account(token: str, paths: tuple[str, ...], integration_id: str) -> SourceRead:
    """Everything the included *paths* need of one NodeZero account, or the error that cut the read."""
    client = NodeZeroClient(token)
    if missing := client.missing():
        return SourceRead(errors=[missing])
    reads, read = Account(client), SourceRead()
    try:
        if PROVEN_PATH in paths or VULNERABILITY_PATH in paths:
            await _read_weaknesses(reads, integration_id, read)
        if CREDENTIAL_PATH in paths:
            await _read_credentials(reads, integration_id, read)
    except CutReadError as exc:
        return SourceRead(errors=[str(exc)])
    return read


READING = SourceReading(PROVIDER, SPECS, read_account)
