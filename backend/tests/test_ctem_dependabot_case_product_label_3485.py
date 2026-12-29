# SPDX-License-Identifier: Apache-2.0

"""A Dependabot dependency upgrade case names its product (#3485).

A Dependabot alert's evidence names ``affected_package``, ``fixed_version`` and ``repository``
and no ``products`` / ``software`` / ``case_fix``. Its upgrade case must still carry the package
as ``product_label``, so the version match reads the repository's package rows and the case's
signals instead of reporting the running side blind. A case opened before the fix is labelled
by the sweep's backfill, and the version match derives the label at read time meanwhile.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.assets import case_versions as versions
from app.services.ctem.assets import inventory_rows, version_match
from app.services.ctem.cases import product_labels
from app.services.ctem.scoping import fix_resolution


def _dependabot(package: str = "minimatch", installed: str | None = None) -> dict[str, Any]:
    evidence: dict[str, Any] = {
        "event": "dependabot_alert",
        "affected_package": package,
        "fixed_version": "11.0.8",
        "repository": "acme/web",
    }
    if installed is not None:
        evidence["installed_version"] = installed
    return evidence


def _signal(evidence: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        trigger_path="code_flaw",
        subject_kind="repository",
        subject_ref="acme/web",
        subject_label="acme/web",
        evidence=evidence,
    )


def test_a_dependabot_signal_names_the_alerted_package() -> None:
    signal = _signal(_dependabot())
    assert product_labels.product_label(signal) == "minimatch"  # type: ignore[arg-type]
    fix = fix_resolution.fix_of(signal)  # type: ignore[arg-type]
    assert fix.kind == "upgrade" and fix.title == "Upgrade minimatch to 11.0.8 in acme/web"


def test_a_scoped_package_keeps_its_scope() -> None:
    assert product_labels.product_label(_signal(_dependabot("@graphql-tools/utils"))) == "@graphql-tools/utils"  # type: ignore[arg-type]


def test_a_source_label_and_a_product_still_win_over_the_package() -> None:
    named = _dependabot() | {"case_fix": {"product_label": "Minimatch"}}
    assert product_labels.product_label(_signal(named)) == "Minimatch"  # type: ignore[arg-type]
    software = _dependabot() | {"software": ["minimatch-js"]}
    assert product_labels.product_label(_signal(software)) == "minimatch-js"  # type: ignore[arg-type]


def test_a_signal_without_a_package_still_names_nothing() -> None:
    assert product_labels.product_label(_signal({"repository": "acme/web"})) is None  # type: ignore[arg-type]
    assert versions.product_label_of([{"repository": "acme/web"}, {"affected_package": "  "}]) is None


class _Db:
    """A session whose savepoint opens and whose read answers the given signal evidences."""

    def __init__(self, evidences: list[dict[str, Any]]) -> None:
        self._evidences = evidences
        self.reads = 0

    def begin_nested(self) -> Any:
        class _Savepoint:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *exc: object) -> bool:
                return False

        return _Savepoint()

    async def execute(self, _statement: object) -> Any:
        self.reads += 1
        return SimpleNamespace(all=lambda: [(e,) for e in self._evidences])


def _case(product_label: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        remediation_kind="upgrade",
        product_label=product_label,
        fixed_version="11.0.8",
        fixed_versions=None,
    )


@pytest.mark.asyncio
async def test_the_inventory_is_read_for_the_signal_package_of_an_unlabelled_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    async def read(
        _db: object, _org: object, *, product_label: str | None, fixed_version: str | None, **_: object
    ) -> dict[str, Any] | None:
        seen.append(product_label)
        rows = [
            {"vendor": "", "product": "minimatch", "version": v, "asset_ids": [a], "sources": ["github"]}
            for v, a in (("9.0.9", "acme/web#a"), ("11.0.9", "acme/web#b"))
        ]
        return versions.running_versions(rows, product_label=product_label, fixed_version=fixed_version)

    monkeypatch.setattr(versions, "read_running_versions", read)
    match = await version_match.match_for_case(_Db([_dependabot()]), _case())  # type: ignore[arg-type]
    assert seen == ["minimatch"]
    assert match is not None
    assert not match["running"].startswith("unknown")
    assert "9.0.9" in match["running"]
    running = await versions.for_case(_Db([_dependabot()]), _case())  # type: ignore[arg-type]
    assert running is not None and running["assets_below_fixed"] == 1
    assert running["product_label"] == "minimatch"


@pytest.mark.asyncio
async def test_with_no_inventory_row_the_signal_version_is_the_running_one(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_inventory(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(versions, "read_running_versions", no_inventory)
    match = await version_match.match_for_case(_Db([_dependabot(installed="10.2.6")]), _case())  # type: ignore[arg-type]
    assert match is not None
    assert match["running"].startswith("10.2.6")
    assert "no asset reports" not in match["running"]


@pytest.mark.asyncio
async def test_a_labelled_case_reads_no_signal_for_its_label(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _Db([_dependabot()])
    assert await versions.signal_product_label(db, _case("lodash")) == "lodash"  # type: ignore[arg-type]
    assert db.reads == 0


class _BackfillSession:
    """The backfill's reads in order: the unlabelled open upgrade cases, then their signals."""

    def __init__(self, cases: list[SimpleNamespace], signals: list[tuple[uuid.UUID, dict[str, Any]]]) -> None:
        self.cases = cases
        self.signals = signals
        self.calls = 0
        self.statements: list[Any] = []

    async def execute(self, statement: object) -> Any:
        self.calls += 1
        self.statements.append(statement)
        if self.calls == 1:
            cases = self.cases
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: cases))
        signals = self.signals
        return SimpleNamespace(all=lambda: signals)


@pytest.mark.asyncio
async def test_the_sweep_backfills_the_label_of_an_open_dependabot_case() -> None:
    labelled, other = _case(), _case()
    db = _BackfillSession([labelled, other], [(labelled.id, _dependabot("minimatch")), (other.id, {"cve": "x"})])
    assert await product_labels.backfill_product_labels(db) == 1  # type: ignore[arg-type]
    assert labelled.product_label == "minimatch"
    assert other.product_label is None


@pytest.mark.asyncio
async def test_the_backfill_reads_no_signal_when_no_case_waits() -> None:
    db = _BackfillSession([], [])
    assert await product_labels.backfill_product_labels(db) == 0  # type: ignore[arg-type]
    assert db.calls == 1


@pytest.mark.asyncio
async def test_the_backfill_takes_only_string_packages_oldest_case_first() -> None:
    from sqlalchemy.dialects import postgresql

    db = _BackfillSession([], [])
    await product_labels.backfill_product_labels(db)  # type: ignore[arg-type]
    sql = str(db.statements[0].compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "json_typeof" in sql and "btrim" in sql
    assert "ORDER BY ctem_cases.created_at, ctem_cases.id" in sql


@pytest.mark.asyncio
async def test_the_case_assets_of_an_unlabelled_case_read_the_signal_package(monkeypatch: pytest.MonkeyPatch) -> None:
    keys_read: list[object] = []

    async def rows(_db: object, _org: object, keys: object, _case_id: object) -> list[tuple[str, dict[str, Any]]]:
        keys_read.append(keys)
        return [("acme/web#a", {"product": "minimatch"}), ("acme/web#b", {"product": "lodash"})]

    monkeypatch.setattr(versions, "_read_running_names", rows)
    monkeypatch.setattr(inventory_rows, "matches_case", lambda label, _vendor, product, package: label == product)
    names = await versions.running_asset_names(_Db([_dependabot()]), _case())  # type: ignore[arg-type]
    assert names == ["acme/web#a"]
    assert keys_read


@pytest.mark.asyncio
async def test_the_agent_case_read_serves_the_signal_version_with_no_inventory_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.builtin_tools import ctem_cases
    from app.services.ctem.cases import case_routing as ctem_case_routing
    from app.services.ctem.decisions import gate_order as ctem_gate_order
    from app.services.ctem.validation import validation_scopes as ctem_validation_scopes

    async def _places(_db: object, _ids: object) -> dict[str, Any]:
        return {}

    async def _decisions(_case_id: str, *, user_id: str, **_: object) -> list[dict[str, Any]]:
        return []

    async def _scopes(_db: object, _case: object, _rendered: object) -> None:
        return None

    monkeypatch.setattr(ctem_case_routing, "catch_up_places", _places)
    monkeypatch.setattr(ctem_gate_order, "pending_decisions", _decisions)
    monkeypatch.setattr(ctem_validation_scopes, "for_case", _scopes)
    case = _case()
    case.validations = []
    db = _Db([_dependabot(installed="10.2.6")])
    extra = await ctem_cases.case_read_extra(db, case, {"issues": []}, None, user_id="u-1")  # type: ignore[arg-type]
    assert extra["running_versions"]["product_label"] == "minimatch"
    assert extra["version_match"]["running"].startswith("10.2.6")
    assert "no asset reports" not in extra["version_match"]["running"]
