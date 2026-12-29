# SPDX-License-Identifier: Apache-2.0

"""The re-test of a NodeZero weakness from its case: a 1-Click Verify of that weakness (#6849).

A verification that is done proves the fix only when NodeZero marks the weakness mitigated BY that run; it
proves the weakness still there when the run lists it again. Anything else is inconclusive.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services.ctem.core.validation_contract import (
    FAILED,
    INCONCLUSIVE,
    PASSED,
    RetestError,
    RetestLaunch,
    RetestResult,
    RetestScope,
)
from app.services.ctem.sources.contract import CutReadError, text_of

from . import signals as findings
from ._common import NodeZeroClient
from .reads import OBJECT_DOCUMENTS, PAGE_DOCUMENTS
from .writes import DOCUMENTS

#: The states of a pentest that ended without completing.
STOPPED_STATES = frozenset({"ended", "error", "canceled", "cancelled"})


def same_asset(row: Mapping[str, Any], check: Mapping[str, Any]) -> bool:
    """Whether *row* is about the asset the re-test names (pure)."""
    known = {text_of(check.get(k)).lower() for k in ("asset", "ip")} - {""}
    names = {text_of(row.get(k)).lower() for k in ("affected_asset_display_name", "affected_asset_name", "ip")} - {""}
    return bool(known & names)


class NodeZeroRetest:
    """The 1-Click Verify of one weakness."""

    @staticmethod
    async def _one(token: str, document: str, variables: dict[str, Any], action: str) -> dict[str, Any]:
        try:
            return await findings.Account(NodeZeroClient(token)).one(document, variables, action)
        except CutReadError as exc:
            raise RetestError(str(exc).removeprefix("Error: ")) from exc

    async def scope(self, token: str, evidence: Mapping[str, Any]) -> RetestScope:
        """The weakness and the one asset it is on."""
        weakness = text_of(evidence.get("weakness_uuid"))
        if not weakness:
            raise RetestError("NodeZero verifies a weakness, and this finding names none it can re-test.")
        found = await self._one(token, OBJECT_DOCUMENTS["weakness"], {"id": weakness}, "read the weakness")
        row = found.get("weakness")
        row = row if isinstance(row, Mapping) else {}
        asset, ip = text_of(row.get("affected_asset_display_name")), text_of(row.get("ip"))
        vuln = text_of(row.get("vuln_id"))
        if not vuln or not (asset or ip):
            raise RetestError("NodeZero did not say which weakness and asset this re-test would run on.")
        return RetestScope(
            target=f"1-Click Verify of {text_of(row.get('vuln_name')) or vuln}",
            assets=(asset or ip,),
            check={"weakness_uuid": weakness, "vuln_id": vuln, "asset": asset, "ip": ip},
        )

    async def launch(self, token: str, check: Mapping[str, Any]) -> RetestLaunch:
        """Start the verification once; an answer that never came leaves it unknown."""
        form = {"weakness_uuids": [check["weakness_uuid"]], "skip_if_active_or_queued": True}
        answer = await NodeZeroClient(token).call(
            DOCUMENTS["schedule_weakness_1cv_ops"], {"input": form}, "start the 1-Click Verify", write=True
        )
        if answer.error or answer.data is None:
            return RetestLaunch(error=answer.error or "no answer", unknown=answer.unknown)
        started = answer.data.get("schedule_weakness_1cv_ops")
        started = started if isinstance(started, Mapping) else {}
        for row in started.get("ops") or []:
            op = row.get("op") if isinstance(row, Mapping) else None
            if isinstance(op, Mapping) and text_of(op.get("op_id")):
                return RetestLaunch(ref=text_of(op["op_id"]))
        reasons = [text_of(f.get("reason")) for f in started.get("failures") or [] if isinstance(f, Mapping)]
        return RetestLaunch(error="; ".join(r for r in reasons if r) or "NodeZero started no verification")

    async def result(
        self, token: str, ref: str, check: Mapping[str, Any], *, finding: str, integration_id: str
    ) -> RetestResult | None:
        """The verdict of the verification, ``None`` until its results are processed."""
        op = (await self._one(token, OBJECT_DOCUMENTS["op"], {"id": ref}, "read the verification")).get("op")
        op = op if isinstance(op, Mapping) else {}
        state = text_of(op.get("portal_op_state")).lower()
        if state in STOPPED_STATES or op.get("canceled_at"):
            return RetestResult(INCONCLUSIVE, f"the verification ended without completing ({state})")
        if state != "done" or not op.get("etl_completed_at"):
            return None
        if check.get("weakness_uuid") not in findings.verified_weaknesses(op):
            return RetestResult(INCONCLUSIVE, "the verification did not re-test this weakness")
        by_vuln = [{"field_name": "vuln_id", "values": [check["vuln_id"]]}]
        page = {"page_num": 1, "page_size": findings.PAGE_SIZE, "filter_by_inputs": by_vuln}
        found = {"input": {"op_id": ref}, "page_input": page}
        data = await self._one(token, PAGE_DOCUMENTS["weaknesses_page"], found, "read what it found")
        again = (data.get("weaknesses_page") or {}).get("weaknesses")
        if not isinstance(again, list):
            raise RetestError("NodeZero did not answer what the verification found.")
        if any(isinstance(row, Mapping) and same_asset(row, check) for row in again):
            return RetestResult(FAILED, "the verification found the weakness again")
        series = PAGE_DOCUMENTS["weakness_series_page"]
        data = await self._one(token, series, {"page_input": page}, "read the weakness status")
        for row in (data.get("weakness_series_page") or {}).get("weakness_series") or []:
            if not isinstance(row, Mapping) or not same_asset(row, check):
                continue
            if text_of(row.get("status")).upper() == "MITIGATED" and text_of(row.get("last_mitigated_op_id")) == ref:
                return RetestResult(PASSED, "the verification confirmed the weakness mitigated")
        return RetestResult(INCONCLUSIVE, "the weakness was not seen, and NodeZero does not say it is mitigated")


RETEST = NodeZeroRetest()
