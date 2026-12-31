# SPDX-License-Identifier: Apache-2.0

"""An asset's first and last seen dates (#7460): the readers, the merge, the OpenCRQ push and what comes back."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.integrations.providers.opencrq.supporting_assets import supporting_asset_row
from app.services import exposure_findings_push as findings_push
from app.services.inventory import asset_identity as identity
from app.services.inventory import outbound_opencrq as crq
from app.services.inventory.connectors import crowdstrike, qualys, runzero, servicenow, tanium, tenable

BOTH = frozenset(crq.SEEN_INPUTS)
FIRST, LAST = "2026-10-01T08:00:00Z", "2026-12-30T22:15:00Z"
ROWS: list[dict[str, Any]] = [
    {
        "name": "srv-1",
        "source": "defender",
        "external_id": "d",
        "first_seen": "2026-11-02T10:00:00Z",
        "last_seen": LAST,
    },
    {
        "name": "srv-1",
        "source": "crowdstrike",
        "external_id": "c",
        "first_seen": FIRST,
        "last_seen": "2026-12-01T00:00:00Z",
    },
    # OpenCRQ's own dates are the widest here and must never be sent back to it.
    {
        "name": "srv-1",
        "source": "opencrq",
        "external_id": "o",
        "first_seen": "2020-01-01T00:00:00Z",
        "last_seen": "2026-12-31T00:00:00Z",
    },
]


def _dates(body: dict[str, Any] | None) -> dict[str, Any]:
    assert body is not None
    return {k: v for k, v in body.items() if k in BOTH}


def test_the_earliest_first_and_the_latest_last_seen_across_time_zones() -> None:
    first, last = identity.seen_span(
        [
            ("2026-10-01T01:00:00+02:00", datetime(2026, 12, 1, tzinfo=UTC)),
            ("2026-09-30T23:30:00Z", "2026-11-30T23:00:00-05:00"),
        ]
    )
    assert first == datetime(2026, 9, 30, 23, 0, tzinfo=UTC)
    assert last == datetime(2026, 12, 1, 4, 0, tzinfo=UTC)


@pytest.mark.parametrize("unreadable", [None, "", "yesterday", "2026-02-31T10:00:00Z", "0001-01-01T00:00:00+05:00", 0])
def test_a_date_no_source_gives_is_none_never_the_other_one(unreadable: Any) -> None:
    assert identity.seen_span([(unreadable, LAST)]) == (None, datetime(2026, 12, 30, 22, 15, tzinfo=UTC))
    assert identity.seen_span([(FIRST, unreadable)]) == (datetime(2026, 10, 1, 8, tzinfo=UTC), None)
    assert identity.seen_span([]) == (None, None)


def test_both_pushes_carry_the_merged_dates_without_those_of_opencrq() -> None:
    expected = {"firstSeenAt": "2026-10-01T08:00:00+00:00", "lastSeenAt": "2026-12-30T22:15:00+00:00"}
    assert _dates(crq.push_body("a1", ROWS, BOTH)) == expected
    # OpenCRQ clears the dates a push leaves out, so the findings push carries them too.
    assert _dates(findings_push.minimal_asset_body("a1", ROWS, BOTH)) == expected


def test_an_opencrq_that_does_not_declare_the_dates_gets_neither() -> None:
    assert _dates(crq.push_body("a1", ROWS)) == {}
    assert _dates(crq.push_body("a1", ROWS, {"lastSeenAt"})) == {"lastSeenAt": "2026-12-30T22:15:00+00:00"}


def test_an_unreadable_date_is_left_out_and_one_without_a_zone_is_sent_with_it() -> None:
    row = {"name": "srv-1", "source": "servicenow", "external_id": "s", "first_seen": "last spring"}
    assert _dates(crq.push_body("a1", [{**row, "last_seen": "2026-11-21 09:00:00"}], BOTH)) == {
        "lastSeenAt": "2026-11-21T09:00:00+00:00"
    }


def test_the_manifest_says_whether_the_dates_are_taken() -> None:
    nullable = {"anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}]}
    asset = {"type": "object", "properties": {"sameAs": {}, **{name: nullable for name in crq.SEEN_INPUTS}}}
    schema = {"type": "object", "properties": {"assets": {"type": "array", "items": asset}}}

    class Manifest:
        procedures = {crq.PUSH_PROCEDURE: {"input": schema}}

    assert crq.asset_inputs(Manifest()) == BOTH


PUSHED = {"source": None, "sourceAssetId": "xtm_one:a1", "firstSeenAt": "2020-01-01T00:00:00.000Z", "lastSeenAt": LAST}


def _read(sources: list[dict[str, Any]] | None) -> tuple[str, str]:
    item: dict[str, Any] = {"id": "o", "name": "srv-1", "firstSeenAt": PUSHED["firstSeenAt"], "lastSeenAt": LAST}
    row = supporting_asset_row(item if sources is None else {**item, "sources": sources})
    assert row is not None
    return row["first_seen"], row["last_seen"]


def test_a_date_xtm_one_pushed_never_comes_back_as_a_sighting() -> None:
    openaev = {"source": "openaev", "sourceAssetId": "e1", "firstSeenAt": FIRST, "lastSeenAt": "2026-11-01T00:00:00Z"}
    graph = {
        "source": "microsoft_graph",
        "sourceAssetId": "m1",
        "firstSeenAt": None,
        "lastSeenAt": "2026-10-15T00:00:00Z",
    }
    assert _read([PUSHED]) == ("", "")
    assert _read([PUSHED, graph, openaev]) == ("2026-10-01T08:00:00+00:00", "2026-11-01T00:00:00+00:00")
    assert _read(None) == ("2020-01-01T00:00:00+00:00", "2026-12-30T22:15:00+00:00")


def test_every_source_that_gives_a_first_seen_date_keeps_it() -> None:
    assert crowdstrike.host_row({"device_id": "c", "hostname": "h", "first_seen": FIRST})["first_seen"] == FIRST
    assert tanium.endpoint_row({"id": "t", "name": "h", "eidFirstSeen": FIRST})["first_seen"] == FIRST
    assert "eidFirstSeen" in tanium.ENDPOINTS_QUERY
    assert tenable.asset_row({"id": "t", "hostnames": ["h"], "first_seen": FIRST})["first_seen"] == FIRST
    assert (
        runzero.asset_row({"id": "r", "names": ["h"], "first_seen": 1790841600})["first_seen"] == "2026-10-01T08:00:00Z"
    )
    hosts, _next, error = qualys.host_page(
        f"<R><RESPONSE><HOST_LIST><HOST><ID>1</ID><DNS>h</DNS><FIRST_FOUND_DATE>{FIRST}</FIRST_FOUND_DATE></HOST>"
        "</HOST_LIST></RESPONSE></R>"
    )
    assert error == "" and qualys.host_row(hosts[0])["first_seen"] == FIRST


def test_servicenow_dates_are_the_stored_utc_ones_not_the_displayed_ones() -> None:
    row = servicenow.ci_row(
        {
            "sys_id": "s",
            "name": "h",
            "first_discovered": {"value": "2026-10-01 08:00:00", "display_value": "01-10-2026 10:00:00"},
            "last_discovered": {"value": "2026-11-21 09:00:00", "display_value": "21-11-2026 10:00:00"},
        }
    )
    assert (row["first_seen"], row["last_seen"]) == ("2026-10-01 08:00:00", "2026-11-21 09:00:00")
    assert "first_discovered" in servicenow.CI_FIELDS
