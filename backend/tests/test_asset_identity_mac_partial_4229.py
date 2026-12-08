"""One laptop seen through different adapters by two sources is one asset (#4229).

Pure: ``match_records`` on records in memory, no database.
"""

from __future__ import annotations

import itertools

from app.services import organization_asset_identity as ident
from app.services.organization_asset_identity import SourceRecord


def _rec(source: str, ext: str, **ids: str | list[str]) -> SourceRecord:
    return SourceRecord(
        source=source,
        external_id=ext,
        identifiers={k: v if isinstance(v, list) else [v] for k, v in ids.items()},
    )


def _intune() -> SourceRecord:
    return _rec("intune", "d-1", hostname="LAPT-X-0001", mac="F8:FE:5E:42:33:80", serial="BVMFP34")


def _openaev() -> SourceRecord:
    return _rec(
        "openaev",
        "a-1",
        hostname="lapt-x-0001",
        mac=["f8fe5e423381", "fafe5e423380", "00ff2d942d75", "2800af1b52db"],
    )


def test_disjoint_adapter_macs_do_not_veto_the_hostname_merge() -> None:
    [asset] = ident.match_records([_intune(), _openaev()])
    assert asset.sources == ["intune", "openaev"]
    assert asset.explanation() == "merged on hostname"
    assert asset.possible_matches == []


def test_the_answer_does_not_depend_on_the_order_of_the_records() -> None:
    for perm in itertools.permutations([_intune(), _openaev()]):
        [asset] = ident.match_records(list(perm))
        assert asset.explanation() == "merged on hostname"


def test_a_shared_mac_still_merges_whatever_the_names() -> None:
    a = _rec("intune", "d-1", hostname="alpha", mac="f8:fe:5e:42:33:80")
    b = _rec("openaev", "a-1", hostname="beta", mac=["F8-FE-5E-42-33-80", "00ff2d942d75"])
    [asset] = ident.match_records([a, b])
    assert asset.explanation() == "merged on MAC address"


def test_two_serials_under_one_hostname_stay_two_assets_named_as_possible_matches() -> None:
    a = _rec("intune", "d-1", serial="AAA111", hostname="ws-7")
    b = _rec("openaev", "a-1", serial="BBB222", hostname="WS-7")
    first, second = ident.match_records([a, b])
    assert first.possible_matches == [{"kind": "hostname", "value": "ws-7", "with": second.id}]
    assert second.possible_matches == [{"kind": "hostname", "value": "ws-7", "with": first.id}]


def test_two_cloud_ids_under_one_hostname_stay_two_assets() -> None:
    a = _rec("aws", "i-1", cloud_resource_id="arn:aws:ec2:i-1", hostname="web")
    b = _rec("openaev", "a-1", cloud_resource_id="arn:aws:ec2:i-2", hostname="web", mac="f8fe5e423381")
    first, second = ident.match_records([a, b])
    assert [h["kind"] for h in first.possible_matches] == ["hostname"]
    assert second.possible_matches[0]["with"] == first.id


def test_one_source_with_two_ids_is_no_possible_match() -> None:
    """Two devices of one source are two things by that source's word, not a pair to review."""
    a = _rec("intune", "d-1", hostname="ws-7")
    b = _rec("intune", "d-2", hostname="ws-7")
    assert [c.possible_matches for c in ident.match_records([a, b])] == [[], []]
