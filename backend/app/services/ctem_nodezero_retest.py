# SPDX-License-Identifier: Apache-2.0

"""The re-test of a NodeZero weakness from its case: a 1-Click Verify of that weakness (#6849).

A verification that is done proves the fix only when NodeZero marks the weakness mitigated BY that run; it
proves the weakness still there when the run lists it again. Anything else is inconclusive.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.services import ctem_nodezero_findings as findings
from app.services.ctem_validation_contract import (
    FAILED,
    INCONCLUSIVE,
    PASSED,
    RetestError,
    RetestLaunch,
    RetestResult,
    RetestScope,
)

WEAKNESS_QUERY = (
    "query NodeZeroRetested($id: String!) { weakness(uuid: $id) { uuid vuln_id vuln_name ip "
    "affected_asset_display_name } }"
)
RUN_QUERY = (
    "query NodeZeroRetest($id: String!) { op(op_id: $id) { op_id portal_op_state etl_completed_at canceled_at "
    "one_click_verify_data { weakness_uuids } } }"
)
FOUND_QUERY = (
    "query NodeZeroFoundAgain($input: OpInput, $page_input: PageInput) { "
    "weaknesses_page(input: $input, page_input: $page_input) { weaknesses { uuid ip affected_asset_display_name } } }"
)
MITIGATED_QUERY = (
    "query NodeZeroMitigated($page_input: PageInput!) { weakness_series_page(page_input: $page_input) { "
    "weakness_series { status ip affected_asset_name last_mitigated_op_id } } }"
)
#: The states of a pentest that ended without completing.
STOPPED_STATES = frozenset({"ended", "error", "canceled", "cancelled"})


def _text(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def same_asset(row: Mapping[str, Any], check: Mapping[str, Any]) -> bool:
    """Whether *row* is about the asset the re-test names (pure)."""
    known = {_text(check.get(k)).lower() for k in ("asset", "ip")} - {""}
    names = {_text(row.get(k)).lower() for k in ("affected_asset_display_name", "affected_asset_name", "ip")} - {""}
    return bool(known & names)


class NodeZeroRetest:
    """The 1-Click Verify of one weakness."""

    @staticmethod
    async def _one(token: str, document: str, variables: dict[str, Any], action: str) -> dict[str, Any]:
        from app.integrations.providers.horizon3 import NodeZeroClient

        answer = await NodeZeroClient(token).call(document, variables, action)
        if answer.error or answer.data is None:
            raise RetestError((answer.error or f"{action}: no answer").removeprefix("Error: "))
        return answer.data

    async def scope(self, token: str, evidence: Mapping[str, Any]) -> RetestScope:
        """The weakness and the one asset it is on."""
        weakness = _text(evidence.get("weakness_uuid"))
        if not weakness:
            raise RetestError("NodeZero verifies a weakness, and this finding names none it can re-test.")
        row = (await self._one(token, WEAKNESS_QUERY, {"id": weakness}, "read the weakness")).get("weakness")
        row = row if isinstance(row, Mapping) else {}
        asset, ip = _text(row.get("affected_asset_display_name")), _text(row.get("ip"))
        vuln = _text(row.get("vuln_id"))
        if not vuln or not (asset or ip):
            raise RetestError("NodeZero did not say which weakness and asset this re-test would run on.")
        return RetestScope(
            target=f"1-Click Verify of {_text(row.get('vuln_name')) or vuln}",
            assets=(asset or ip,),
            check={"weakness_uuid": weakness, "vuln_id": vuln, "asset": asset, "ip": ip},
        )

    async def launch(self, token: str, check: Mapping[str, Any]) -> RetestLaunch:
        """Start the verification once; an answer that never came leaves it unknown."""
        from app.integrations.providers.horizon3 import NodeZeroClient
        from app.integrations.providers.horizon3.writes import DOCUMENTS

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
            if isinstance(op, Mapping) and _text(op.get("op_id")):
                return RetestLaunch(ref=_text(op["op_id"]))
        reasons = [_text(f.get("reason")) for f in started.get("failures") or [] if isinstance(f, Mapping)]
        return RetestLaunch(error="; ".join(r for r in reasons if r) or "NodeZero started no verification")

    async def result(
        self, token: str, ref: str, check: Mapping[str, Any], *, finding: str, integration_id: str
    ) -> RetestResult | None:
        """The verdict of the verification, ``None`` until its results are processed."""
        op = (await self._one(token, RUN_QUERY, {"id": ref}, "read the verification")).get("op")
        op = op if isinstance(op, Mapping) else {}
        state = _text(op.get("portal_op_state")).lower()
        if state in STOPPED_STATES or op.get("canceled_at"):
            return RetestResult(INCONCLUSIVE, f"the verification ended without completing ({state})")
        if state != "done" or not op.get("etl_completed_at"):
            return None
        if check.get("weakness_uuid") not in findings.verified_weaknesses(op):
            return RetestResult(INCONCLUSIVE, "the verification did not re-test this weakness")
        by_vuln = [{"field_name": "vuln_id", "values": [check["vuln_id"]]}]
        page = {"page_num": 1, "page_size": findings.PAGE_SIZE, "filter_by_inputs": by_vuln}
        data = await self._one(token, FOUND_QUERY, {"input": {"op_id": ref}, "page_input": page}, "read what it found")
        again = (data.get("weaknesses_page") or {}).get("weaknesses")
        if not isinstance(again, list):
            raise RetestError("NodeZero did not answer what the verification found.")
        if any(isinstance(row, Mapping) and same_asset(row, check) for row in again):
            return RetestResult(FAILED, "the verification found the weakness again")
        data = await self._one(token, MITIGATED_QUERY, {"page_input": page}, "read the weakness status")
        for row in (data.get("weakness_series_page") or {}).get("weakness_series") or []:
            if not isinstance(row, Mapping) or not same_asset(row, check):
                continue
            if _text(row.get("status")).upper() == "MITIGATED" and _text(row.get("last_mitigated_op_id")) == ref:
                return RetestResult(PASSED, "the verification confirmed the weakness mitigated")
        return RetestResult(INCONCLUSIVE, "the weakness was not seen, and NodeZero does not say it is mitigated")


RETEST = NodeZeroRetest()
