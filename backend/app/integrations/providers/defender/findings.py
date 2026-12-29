# SPDX-License-Identifier: Apache-2.0

"""The findings of Microsoft Defender: its vulnerability management export, streamed (#5219, #5403)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable
from typing import Any

from app.integrations.providers.vuln_intel import EPSS_BASE, KEV_FEED_URL
from app.services.ctem.sources import scanner_findings as scans
from app.services.ctem.sources.code_findings import DEFENDER_TVM
from app.services.ctem.sources.cve_scores import kev_and_epss, with_cve_scores
from app.services.ctem.sources.scanner_findings import ScannerRead, ScannerReading
from app.services.exposure_finding_holds import activity_of

logger = logging.getLogger(__name__)

#: Machines asked for identity at most: a device of the export past it is kept with the export's own name.
DEFENDER_MACHINES = 100_000


async def read_defender(token: str, *, client: Any = None) -> ScannerRead:
    """The Defender Vulnerability Management export of every device, with no asset sync (#5219); never raises.

    *token* is a Defender for Endpoint bearer (:func:`organization_context_microsoft.mde_token`). The
    ``/machines`` list gives each device its identity keys (Entra device id, hostname, FQDN); every device of
    the export is kept, whether an inventory imported it or not, under the keys the Defender asset sync wrote
    (``<deviceId>:<CVE>:<vendor>/<software>``), so nothing reopens or closes on the switch. A failed or cut
    export records and closes nothing.
    """
    from app.core.egress import egress_client
    from app.services.inventory.connectors import microsoft as mde

    result = ScannerRead()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    own = client is None
    http = client or egress_client(timeout=120)
    try:
        if own:
            http = await http.__aenter__()
        machines, _cut, err = await mde._paged(
            http, f"{mde.MDE_BASE}/machines", headers, mde.DEFENDER, DEFENDER_MACHINES
        )
        if err:
            result.error = err
            return result
        rows = [mde.defender_machine_row(m) for m in machines]
        identity = {r["external_id"]: r for r in rows if r["external_id"]}
        # #6632: Defender stops listing the vulnerabilities of a device silent for up to 30 days, never the device.
        result.activity = {machine: activity_of(row) for machine, row in identity.items()}
        del machines, rows
        # #5403: the export streamed page by page, each page mapped to findings then dropped: the read holds one
        # raw page and the findings, never the whole raw export beside them (OOM-killed on a 2 GiB worker).
        found: dict[str, dict[str, dict[str, Any]]] = {machine: {} for machine in identity}
        read_rows = 0
        try:
            async for page in mde.each_page(http, mde.VULNERABILITIES_URL, headers, mde.DEFENDER):
                read_rows += len(page)
                if read_rows > mde.MAX_VULNERABILITY_ROWS:
                    result.error = f"{mde.DEFENDER}: vulnerability export cut at {mde.MAX_VULNERABILITY_ROWS} rows"
                    return result
                mde.add_defender_vulnerabilities(found, page, identity, keep_unlisted=True)
                del page
                await scans.page_read(read_rows)
        except mde.PageError as cut:
            result.error = str(cut)
            return result
        result.rows = read_rows
        result.records = {machine: list(items.values()) for machine, items in found.items()}
        del found
        # #5380: Defender's export gives a CVSS score but no KEV nor EPSS: read once per pass for its CVEs.
        # #5403: the distinct CVE ids only, never a list of every finding's.
        cves = sorted({str(r.get("cve_id") or "") for items in result.records.values() for r in items})
        with_cve_scores(result.records, *await kev_and_epss(http, cves, kev_feed=KEV_FEED_URL, epss_api=EPSS_BASE))
        return result
    except Exception as exc:  # reported, never guessed
        logger.warning("Defender vulnerability read failed: %s", type(exc).__name__)
        result.error = f"{mde.DEFENDER}: {type(exc).__name__}"
        return result
    finally:
        if own:
            await http.__aexit__(None, None, None)


def exchange_token(token: str, integration_id: str) -> Awaitable[tuple[str | None, str]]:
    from app.services.inventory.connectors.microsoft import mde_token

    return mde_token(token, integration_id)


#: Its stored credential is exchanged for a bearer (delegated or app, #5219), its findings keep their own keys (#3927).
FINDINGS = ScannerReading(read=read_defender, exchange=exchange_token, spec=DEFENDER_TVM)
