# SPDX-License-Identifier: Apache-2.0

"""#6705: the "version not read" marker is judged per device and says which version is missing.

One signal without a version marked the whole case, on every kind of case, whatever another member, a finding
or the inventory gave for its device; and one device read cleared the marker for every other. The marker now
names the devices with no version read, or the machine an open evidence request asks the version of.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.models.ctem_case import CtemCase, CtemCaseIssue
from app.services.ctem.assets import case_assets, case_findings, case_versions, signal_facts, source_issue
from app.services.ctem.assets import version_match as match
from app.services.ctem.assets import version_missing as missing
from app.services.ctem.assets.source_issue import SourceIssue
from app.services.ctem.reporting import cases_view as view_of

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
CVE = "CVE-2026-1000"
A, B = "laptop-a", "laptop-b"


def _signal(ref: str, *assets: str, version: str | None = None, cve: str | None = CVE, **kw: Any) -> SourceIssue:
    return SourceIssue(
        source="signal",
        external_id=ref,
        name=ref,
        cve=cve,
        cves=(cve,) if cve else (),
        assets=assets,
        first_seen_at=NOW,
        installed_version=version,
        **kw,
    )


def _opencti(ref: str, *assets: str, outcomes: tuple[tuple[str, str], ...] = (), cve: str = CVE) -> SourceIssue:
    return SourceIssue(
        source="opencti",
        external_id=ref,
        name=cve,
        cve=cve,
        assets=assets,
        first_seen_at=NOW,
        version_outcomes=source_issue.version_facts(outcomes),
    )


def _case(kind: str = "patch", **kw: Any) -> CtemCase:
    return CtemCase(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        vertical="cyber",
        title="Patch a product",
        remediation_kind=kind,
        keys=["k"],
        pinned_issues=[],
        state="remediating",
        state_since=NOW,
        updated_at=NOW,
        **kw,
    )


def _row(
    case: CtemCase, *issues: SourceIssue, closed: tuple[str, ...] = (), hidden: tuple[str, ...] = ()
) -> dict[str, Any]:
    rows = [
        CtemCaseIssue(case_id=case.id, source=i.source, external_id=i.external_id, open=i.external_id not in closed)
        for i in issues
    ]
    seen = [i for i in issues if i.external_id not in hidden]
    view = view_of.ViewerView(issues={i.member_id: i for i in seen}, open_ids={i.member_id for i in seen})
    row = view_of.summary(case, rows, view)
    assert row is not None
    return row


def _validation(asset: str | None, version: str = "2.0", product: str = "", at: datetime = NOW) -> dict[str, Any]:
    return {
        "provider": "openaev",
        "ref": "sim-1",
        "at": at.isoformat(),
        "evidence_type": "exposure",
        "conclusive": True,
        "running_versions": [{"asset": asset or "", "product": product, "version": version}],
    }


def _request(what: str, on: str | None, *, to: str | None = None, at: datetime = NOW) -> Any:
    return SimpleNamespace(kind="evidence_request", reason=what, evidence=on, to_value=to, at=at)


def _finding(asset: str, version: str, *, cve: str = CVE, **kw: Any) -> dict[str, Any]:
    return missing._reading("finding", asset, version, cves=[cve], **kw)


def _reconciled(row: dict[str, Any], *, findings: Any = (), names: Any = None, inventory: Any = None) -> dict[str, Any]:
    """The row once the inventory and the findings are read (the pure half of ``reconcile_rows_unverified``)."""
    out = copy.deepcopy(row)
    state = out.pop(missing.MARKS, None)
    if state:
        facts = {"findings": list(findings), "names": {"assets": names or {}, "devices": {}}}
        missing.clear(state, facts, missing.inventory_versions(inventory))
        out.update(match.verdict(state))
    return out


def _devices(row: dict[str, Any]) -> list[str]:
    return list((row["version_missing"] or {}).get("devices", []))


def _inventory(asset_id: str, *versions: str) -> dict[str, Any]:
    return {"devices": {asset_id: {"versions": list(versions), "sources": ["intune"]}}}


# --------------------------------------------------------------------------- which cases carry the marker


@pytest.mark.parametrize("kind", ["close_exposure", "restore_control", "rotate_credential", "config"])
def test_a_case_whose_work_reads_no_version_carries_no_marker(kind: str) -> None:
    row = _row(_case(kind), _signal("s1", A), _opencti("v1", A, outcomes=(("1.0", "unknown"),)))
    assert row["version_unverified"] is False
    assert row["version_unverified_code"] is None and row["version_missing"] is None


@pytest.mark.parametrize("kind", ["patch", "upgrade"])
def test_a_device_without_a_version_is_named(kind: str) -> None:
    row = _row(_case(kind), _signal("s1", A))
    assert row["version_unverified_reason"] == match.UNVERIFIED_NOT_REPORTED
    assert row["version_unverified_code"] == missing.NOT_REPORTED
    assert row["version_missing"] == {
        "devices": [A],
        "device_count": 1,
        "no_device": False,
        "versions": [],
        "request": None,
        "restricted_issues": 0,
    }


def test_a_version_opencti_cannot_place_is_named() -> None:
    row = _row(_case("upgrade"), _opencti("v1", A, outcomes=(("17.1", "unknown"),)))
    assert row["version_unverified_code"] == missing.NOT_KNOWN
    assert row["version_missing"]["versions"] == ["17.1"]
    assert missing.MARKS not in row


# --------------------------------------------------------------------------- who gives the version of the device


def test_a_closed_signal_of_the_same_device_gives_its_version() -> None:
    row = _row(_case(), _signal("s1", A), _signal("s2", A, version="2.0"), closed=("s2",))
    assert row["version_unverified"] is False


def test_another_open_signal_gives_the_version_of_its_own_device_only() -> None:
    issues = (_signal("s1", A), _signal("s2", B))
    assert _devices(_row(_case(), *issues, _signal("s3", B, version="2.0"))) == [A]
    assert _row(_case(), *issues, _signal("s3", A, B, version="2.0"))["version_unverified"] is False


def test_a_finding_then_the_inventory_give_the_version_of_the_device() -> None:
    row = _row(_case(), _signal("s1", A))
    assert _reconciled(row, findings=[_finding(A, "26.7")])["version_unverified"] is False
    inventory = _inventory("asset-a", "26.7")
    assert _reconciled(row, names={A: "asset-a"}, inventory=inventory)["version_unverified"] is False
    elsewhere = _reconciled(row, names={A: "asset-a", B: "asset-b"}, inventory=_inventory("asset-b", "26.7"))
    assert _devices(elsewhere) == [A]


def test_a_device_known_elsewhere_never_clears_another_whatever_the_source() -> None:
    issues = (_signal("s1", A), _signal("s2", B))
    by_inventory = _reconciled(
        _row(_case(), *issues), names={A: "asset-a", B: "asset-b"}, inventory=_inventory("asset-b", "2.0")
    )
    by_validation = _row(_case(validations=[_validation(B)]), *issues)
    by_opencti = _row(_case(), *issues, _opencti("v1", B, outcomes=(("2.0", "affected"),)))
    assert [_devices(r) for r in (by_inventory, by_validation, by_opencti)] == [[A], [A], [A]]


def test_an_opencti_issue_naming_no_device_is_read_on_the_devices_of_its_cve() -> None:
    """Seen on a product case: the chip was there with nothing named, one of the two devices being read."""
    exposed = SourceIssue(
        source="openaev", external_id="f1", name=CVE, cve=CVE, assets=(A, B), first_seen_at=NOW, cves=(CVE,)
    )
    elsewhere = _signal("s2", "laptop-c", version="1.0", cve="CVE-2026-2000")
    issues = (_opencti("v1"), _signal("s1", A, version="2.0"), elsewhere, exposed)
    assert _devices(_row(_case("upgrade"), *issues)) == [B]
    read = _signal("s3", B, version="2.0")
    assert _row(_case("upgrade"), *issues, read)["version_unverified"] is False
    # No member shares its CVE: every device of the case.
    other = _opencti("v2", cve="CVE-2026-3000")
    assert _devices(_row(_case("upgrade"), other, _signal("s1", A), _signal("s2", B, version="2.0"))) == [A]


def test_a_validation_naming_no_machine_answers_a_one_device_case_only() -> None:
    validations = [_validation(None)]
    assert _row(_case(validations=validations), _signal("s1", A))["version_unverified"] is False
    assert _devices(_row(_case(validations=validations), _signal("s1", A), _signal("s2", B))) == [A, B]


def test_another_products_version_on_the_device_keeps_the_marker() -> None:
    case = _case(fixed_versions={"Google Chrome": "150.0"})
    row = _row(case, _signal("s1", A, products=("Google Chrome",)))
    other = _finding(A, "7.2", cve="CVE-2026-2000", products=["Oracle VirtualBox"])
    same = _finding(A, "149.0", cve="CVE-2026-2000", products=["Google Chrome"])
    assert _devices(_reconciled(row, findings=[other])) == [A]
    assert _reconciled(row, findings=[same])["version_unverified"] is False


def test_same_device_and_cve_is_the_same_product_whatever_its_names() -> None:
    """The label, the stored fix and the finding spell one product three ways."""
    case = _case(product_label="nodejs", fixed_versions={"node": "24.1"})
    row = _row(case, _signal("s1", A, products=("nodejs",)))
    assert _reconciled(row, findings=[_finding(A, "22.0", products=["acme/connector"])])["version_unverified"] is False
    # Another CVE: the case's own names decide, the fix's as well as the label's.
    named = _finding(A, "22.0", cve="CVE-2026-2000", products=["node"])
    assert _reconciled(row, findings=[named])["version_unverified"] is False


def test_a_patch_inventory_answer_is_read_product_by_product() -> None:
    answer = {
        "versions": [
            {"product": "Google Chrome", "version": "149.0"},
            {"product": "Mozilla Firefox", "version": "9.1"},
        ],
        **_inventory("asset-a", "Mozilla Firefox 9.1", "Google Chrome unknown"),
    }
    assert missing.inventory_versions(answer) == {"asset-a": [("Mozilla Firefox", "9.1")]}
    case = _case(fixed_versions={"Google Chrome": "150.0", "Mozilla Firefox": "10.0"})
    names = {A: "asset-a"}
    chrome = _row(case, _signal("s1", A, products=("Google Chrome",)))
    assert _devices(_reconciled(chrome, names=names, inventory=answer)) == [A]
    firefox = _row(case, _signal("s1", A, products=("Mozilla Firefox",)))
    assert _reconciled(firefox, names=names, inventory=answer)["version_unverified"] is False


def test_a_name_two_assets_carry_proves_nothing_without_the_source_device_id() -> None:
    names = {A: missing.AMBIGUOUS}
    row = _row(_case(), _signal("s1", A, device_id="dev-1"))
    other = _finding(A, "2.0", asset_id="asset-2")
    assert _devices(_reconciled(row, findings=[other], names=names)) == [A]
    own = _finding(A, "2.0", asset_id="asset-2", device="dev-1")
    assert _reconciled(row, findings=[own], names=names)["version_unverified"] is False


def test_a_name_the_case_gives_a_device_is_the_asset_its_source_id_decided() -> None:
    """#6688: two laptops told apart by the start of their asset id, and a renamed one whose name another asset has."""
    first, second, renamed = "laptop (aaaa1111)", "laptop (bbbb2222)", "laptop-new"
    held = {first: "aaaa1111-1", second: "bbbb2222-2", renamed: "cccc3333-3"}
    issues = [_signal(f"s{n}", n, asset_ids=((n, i),)) for n, i in held.items()]
    # What the inventory answers for these names: nothing for the first two, the other asset for the third.
    names = {first: None, second: None, renamed: "dddd4444-4"}
    row = _row(_case(), *issues)
    for asset_id, left in (
        ("aaaa1111-1", [second, renamed]),
        ("cccc3333-3", [first, second]),
        ("dddd4444-4", [first, second, renamed]),
    ):
        assert _devices(_reconciled(row, names=names, inventory=_inventory(asset_id, "26.7"))) == left, asset_id


# --------------------------------------------------------------------------- what counts as a version


@pytest.mark.parametrize("text", ["2.4.1", "Tahoe 26.7", "Windows 11 23H2", "149", "unknown, 1.2", "10.0.26100.4349"])
def test_a_real_version_is_reported(text: str) -> None:
    assert missing.is_reported(text) is True


@pytest.mark.parametrize("text", [None, "", "unknown", "Unknown", "N/A", "n/a", "Windows unknown", "not reported", "-"])
def test_a_placeholder_is_not_a_version(text: str | None) -> None:
    assert missing.is_reported(text) is False


@pytest.mark.parametrize("version", ["unknown", "N/A"])
def test_a_signal_reporting_a_placeholder_keeps_the_marker(version: str) -> None:
    reported = signal_facts.signal_running_version({"running_version": version})
    assert _devices(_row(_case(), _signal("s1", A, version=reported))) == [A]


def test_a_finding_reading_windows_unknown_keeps_the_marker() -> None:
    row = _row(_case(), _signal("s1", A))
    assert _devices(_reconciled(row, findings=[_finding(A, "Windows unknown")])) == [A]


# --------------------------------------------------------------------------- no device, restricted members


def test_a_signal_naming_no_device_keeps_the_marker_and_says_so() -> None:
    row = _row(_case(), _signal("s1"), _signal("s2", A, version="2.0"))
    assert row["version_missing"]["no_device"] is True and _devices(row) == []


def test_a_device_the_inventory_lacks_is_named() -> None:
    row = _row(_case(), _signal("s1", assets_not_in_inventory=("laptop-new",)))
    assert _devices(row) == ["laptop-new"] and row["version_missing"]["no_device"] is False


def test_a_member_the_viewer_cannot_see_is_counted_never_named() -> None:
    row = _row(_case(), _signal("s1", A), _opencti("v1", "secret-host"), hidden=("v1",))
    assert _devices(row) == [A]
    assert row["version_missing"]["restricted_issues"] == 1
    assert "secret-host" not in str(row)


def test_the_devices_named_are_bounded_and_counted() -> None:
    row = _row(_case(), *(_signal(f"s{i}", f"host-{i}") for i in range(12)))
    assert len(_devices(row)) == missing.MAX_DEVICES and row["version_missing"]["device_count"] == 12


# --------------------------------------------------------------------------- the open evidence request

ASK = "Which version of the connector image runs on this server?"


def _asked(case: CtemCase, *events: Any, issues: tuple[SourceIssue, ...]) -> dict[str, Any]:
    row = _row(case, *issues)
    missing.with_requests([row], {case.id: events})
    return _reconciled(row)


def test_the_machine_asked_about_stands_for_the_repositories_the_signals_name() -> None:
    issues = (_signal("s1", "acme/api", repository="acme/api"), _signal("s2", "acme/web", repository="acme/web"))
    row = _asked(_case(), _request(ASK, "server-01"), issues=issues)
    assert _devices(row) == ["server-01"] and row["version_missing"]["request"] == ASK
    later = NOW.replace(hour=11)
    # The check calls the product another name: made on the machine since the request, it answers it.
    checked = _case(validations=[_validation("server-01", product="node", at=later)])
    assert _asked(checked, _request(ASK, "server-01"), issues=issues)["version_unverified"] is False
    answered = _request(ASK, None, to="answered", at=later)
    assert _asked(checked, _request(ASK, "server-01"), answered, issues=issues)["version_unverified"] is False
    elsewhere = _case(validations=[_validation("server-02", at=later)])
    assert _devices(_asked(elsewhere, _request(ASK, "server-01"), issues=issues)) == ["server-01"]


def test_a_request_beside_a_named_device_names_both() -> None:
    row = _asked(_case(), _request(ASK, "server-01"), issues=(_signal("s1", A),))
    assert _devices(row) == ["server-01", A]


@pytest.mark.parametrize(
    "what",
    [
        "Who owns this server?",
        "Confirm the owner of server-01, which runs version 2.4",
        "Approve the upgrade to version 2.4 on server-01",
    ],
)
def test_a_request_about_something_else_is_never_the_missing_version(what: str) -> None:
    row = _asked(_case(), _request(what, "server-01"), issues=(_signal("s1", A),))
    assert _devices(row) == [A] and row["version_missing"]["request"] is None


def test_an_unsure_request_gives_its_machine_and_no_text() -> None:
    what = "Which version runs on the server, and who is its owner?"
    row = _asked(_case(), _request(what, "server-01"), issues=(_signal("s1"),))
    assert _devices(row) == ["server-01"] and row["version_missing"]["request"] is None


def test_a_request_holding_a_code_word_shows_the_machine_alone() -> None:
    row = _asked(_case(), _request("Read running_version on the server", "server-01"), issues=(_signal("s1"),))
    assert _devices(row) == ["server-01"] and row["version_missing"]["request"] is None


def test_a_long_request_is_cut_at_a_sentence_else_at_a_word() -> None:
    sentences = f"{ASK} " + "Read it on the machine itself and report the exact build. " * 6
    cut = missing.request_text(sentences)
    assert cut is not None and len(cut) <= missing.REQUEST_TEXT_MAX and cut.endswith((".", "?"))
    words = missing.request_text("Which version runs on " + "server " * 60)
    assert words is not None and len(words) <= missing.REQUEST_TEXT_MAX and words.endswith("server\u2026")


# --------------------------------------------------------------------------- the reads of a page


class _Own:
    async def __aenter__(self) -> Any:
        return object()

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Db:
    def __init__(self, cases: list[Any]) -> None:
        self.cases, self.calls = cases, 0

    async def execute(self, _query: Any) -> Any:
        self.calls += 1
        return SimpleNamespace(scalars=lambda: self.cases)


@pytest.fixture
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(match, "_open_session", _Own)
    monkeypatch.setattr(match, "_read_memo", {})
    monkeypatch.setattr(match, "_reads_in_flight", {})
    monkeypatch.setattr(match, "_read_slots", None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean")
async def test_a_page_of_fifty_marked_cases_reads_its_facts_once_and_the_case_read_agrees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facts_reads: list[int] = []
    cases = [_case("upgrade") for _ in range(50)]
    rows = [_row(case, _signal("s1", A)) for case in cases]
    known = {str(case.id) for case in cases[::2]}

    async def read_facts(_db: Any, asked: Any, names: Any) -> dict[str, Any]:
        facts_reads.append(len(asked))
        assert all(names[c] == {A} for c in asked)
        return {
            c: {"findings": [_finding(A, "2.0")] if c in known else [], "names": {"assets": {}, "devices": {}}}
            for c in asked
        }

    async def for_case(_db: Any, _case: Any, **kw: Any) -> None:
        assert kw == {"with_devices": True}
        await asyncio.sleep(0.001)

    monkeypatch.setattr(missing, "read_facts", read_facts)
    monkeypatch.setattr(case_versions, "for_case", for_case)
    listed = copy.deepcopy(rows)
    db = _Db(cases)
    assert await match.reconcile_rows_unverified(db, listed) == []  # type: ignore[arg-type]
    assert facts_reads == [50] and db.calls == 1
    assert [r["version_unverified"] for r in listed] == [str(c.id) not in known for c in cases]
    assert all(missing.MARKS not in r for r in listed)
    # The case read calls the same function on its one case: the same answer, from the kept reads.
    for case, row, of_list in zip(cases[:2], rows, listed, strict=False):
        body = copy.deepcopy(row)
        await match.reconcile_rows_unverified(_Db([case]), [body], budget=match.CASE_READ_BUDGET_SECONDS)  # type: ignore[arg-type]
        assert body == of_list
    assert facts_reads == [50]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean")
async def test_the_kept_facts_never_answer_a_viewer_who_sees_other_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    asked_names: list[Any] = []

    async def read_facts(_db: Any, asked: Any, names: Any) -> dict[str, Any]:
        asked_names.append(names)
        return {c: {"findings": [], "names": {"assets": {}, "devices": {}}} for c in asked}

    async def for_case(_db: Any, _case: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(missing, "read_facts", read_facts)
    monkeypatch.setattr(case_versions, "for_case", for_case)
    case = _case("upgrade")
    issues = (_opencti("v1", A), _opencti("v2", B))
    one, both = _row(case, *issues, hidden=("v2",)), _row(case, *issues)
    for row in (one, both):
        await match.reconcile_rows_unverified(_Db([case]), [row])  # type: ignore[arg-type]
    assert (_devices(one), _devices(both)) == ([A], [A, B])
    assert [n[str(case.id)] for n in asked_names] == [{A}, {A, B}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("_clean")
async def test_a_patch_case_with_no_known_fix_reads_its_inventory_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    case = _case(product_label="macOS")
    assert case_versions.patch_products(case) == []

    async def read_facts(_db: Any, asked: Any, _names: Any) -> dict[str, Any]:
        return {c: {"findings": [], "names": {"assets": {A: "asset-a"}, "devices": {}}} for c in asked}

    async def members(_db: Any, _case: Any) -> Any:
        return [A], ["macOS"], frozenset({"asset-a"})

    read: list[dict[str, Any]] = []

    async def running(_db: Any, _org: Any, **kw: Any) -> dict[str, Any]:
        read.append(kw)
        return {"versions": [{"version": "26.7", "asset_ids": ["asset-a"]}], **_inventory("asset-a", "26.7")}

    monkeypatch.setattr(missing, "read_facts", read_facts)
    monkeypatch.setattr(case_versions, "patch_case_members", members)
    monkeypatch.setattr(case_versions, "read_running_versions", running)
    row = _row(case, _signal("s1", A))
    await match.reconcile_rows_unverified(_Db([case]), [row])  # type: ignore[arg-type]
    assert row["version_unverified"] is False
    assert [(kw["product_label"], kw["fixed_version"]) for kw in read] == [("macOS", None)]
    # What the case page serves and the close pass reads is unchanged: no running versions without a fix.
    assert await match.shared_for_case(case) is None and len(read) == 1


@pytest.mark.asyncio
async def test_the_findings_of_a_page_are_read_in_one_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    organization = uuid.uuid4()
    cases = {str(uuid.UUID(int=i + 1)): SimpleNamespace(organization_id=organization) for i in range(50)}
    reads: list[int] = []

    class _Signals:
        calls = 0

        async def execute(self, _query: Any) -> Any:
            _Signals.calls += 1
            return SimpleNamespace(all=lambda: [(uuid.UUID(c), "edr", f"f-{c}") for c in cases])

    async def findings_by_signal(_db: Any, _org: Any, signals: Any, _products: Any = ()) -> Any:
        reads.append(len(signals))
        return [
            ([pair], {"installed_version": "2.0", "asset_name": A, "asset_id": "asset-a", "title": CVE})
            for pair in signals
        ]

    async def lookup_names(_db: Any, _org: Any, names: list[str]) -> Any:
        return {n: {"asset_id": "asset-a"} for n in names}, set()

    monkeypatch.setattr(case_findings, "findings_by_signal", findings_by_signal)
    monkeypatch.setattr(case_assets, "lookup_names", lookup_names)
    facts = await missing.read_facts(_Signals(), cases, {c: {A} for c in cases})  # type: ignore[arg-type]
    assert reads == [50] and _Signals.calls == 1
    assert all(len(f["findings"]) == 1 and f["names"]["assets"] == {A: "asset-a"} for f in facts.values())


def test_every_read_serving_a_case_asks_the_same_function() -> None:
    from app.api.v1 import ctem_cases as api
    from app.services.builtin_tools import ctem_cases as tools

    # The case page derives its row in ``_assembled``, once its details are in (#6303).
    assert "await _assembled(" in inspect.getsource(api.get_ctem_case)
    readers = (api.list_ctem_cases, api._assembled, api.visible_case, tools.case_read_extra)
    assert all("reconcile_rows_unverified(" in inspect.getsource(reader) for reader in readers)
