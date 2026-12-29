# SPDX-License-Identifier: Apache-2.0

"""#6416: a ``new_exposure`` sighting on an asset never folds a different finding into its signal and case.

- the dedupe key of a subject key naming no CVE ends with what was found (ATT&CK technique ids, else a
  short hash of the title): two findings on one asset are two signals, the same finding twice is one;
- a sighting that names nothing that identifies it keeps today's key, and a signal recorded under the
  legacy key for the same finding is met there (no migration rekey);
- a claimed finding keeps its first ``summary``; a different later one is appended, bounded;
- a re-sighting with a changed summary writes a case event naming both summaries; on a closed case the
  signal goes back to the scope gate;
- the case write's answer for a side finding that joined a signal names that signal's case and state;
- a claim whose evidence names neither a technique nor a title is keyed on its subject label when the label
  says what was found; a listener's delivery never is.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.ctem.cases import case_side_findings as side
from app.services.ctem.scoping import control_findings
from app.services.ctem.signals import signals

ORG = uuid.UUID("00000000-0000-0000-0000-000000006416")
NOW = datetime(2026, 12, 21, 13, 0, tzinfo=UTC)
NETWORK = {"summary": "Outbound connection to a blocked destination", "technique": "T1071.001"}
KEYCHAIN = {"summary": "Keychain dump by a scripting host", "technique": "T1555.001"}


def _exposure(evidence: dict[str, Any], **extra: Any) -> signals.SignalInput:
    return signals.SignalInput(
        trigger_path="new_exposure",
        source_provider="manual",
        subject_kind="asset",
        subject_ref="LAPTOP-42",
        evidence=evidence,
        **extra,
    )


def test_two_findings_on_one_asset_are_two_keys_and_the_same_finding_is_one() -> None:
    first = signals.normalize(_exposure(NETWORK))
    second = signals.normalize(_exposure(KEYCHAIN))
    again = signals.normalize(_exposure({**NETWORK, "summary": "Blocked destination reached again"}))
    assert first.dedupe_key == "new_exposure:asset:laptop-42:t1071.001"
    assert second.dedupe_key == "new_exposure:asset:laptop-42:t1555.001"
    assert again.dedupe_key == first.dedupe_key
    # The key it had before #6416 is kept as the legacy one, met for the same finding.
    assert first.legacy_dedupe_key == "new_exposure:asset:laptop-42"


def test_a_title_tells_two_findings_apart_when_no_technique_is_named() -> None:
    x = signals.finding_discriminator({"title": "Blocked network destination"})
    y = signals.finding_discriminator({"title": "Credential access on the workstation"})
    assert x.startswith("f") and len(x) == 13 and x != y
    assert signals.finding_discriminator({"title": "  blocked   NETWORK destination "}) == x
    # Technique ids win over the title, and are read from the summary text too.
    assert signals.finding_discriminator({"title": "x", "summary": "seen as t1555 then T1003.001"}) == "t1003.001+t1555"


def test_a_sighting_without_a_discriminator_keeps_todays_key() -> None:
    out = signals.normalize(_exposure({"summary": "Something on the asset"}))
    assert out.dedupe_key == "new_exposure:asset:laptop-42"
    assert out.legacy_dedupe_key is None
    assert signals.default_dedupe_key("new_exposure", "manual", None, "asset", "LAPTOP-42") == out.dedupe_key


def test_a_source_object_key_and_a_cve_key_take_no_finding_part() -> None:
    by_object = signals.normalize(_exposure(NETWORK, source_external_id="alert-7"))
    assert by_object.dedupe_key == "new_exposure:manual:alert-7"
    assert by_object.legacy_dedupe_key is None
    with_cve = signals.default_dedupe_key(
        "new_exposure", "manual", None, "asset", "LAPTOP-42", ["CVE-2026-1234"], "t1555.001"
    )
    assert with_cve == "new_exposure:asset:laptop-42:cve-2026-1234"


def test_a_claimed_finding_keeps_its_first_summary_and_appends_the_later_ones() -> None:
    stored = {"summary": "Network block pilot"}
    merged = signals.merge_evidence(stored, {"summary": "Keychain dump"}, keep_first_summary=True)
    assert merged["summary"] == "Network block pilot"
    assert merged[signals.LATER_SUMMARIES_EVIDENCE] == ["Keychain dump"]
    # The same later summary is never appended twice, and the list keeps the newest five.
    again = signals.merge_evidence(merged, {"summary": "keychain  DUMP"}, keep_first_summary=True)
    assert again[signals.LATER_SUMMARIES_EVIDENCE] == ["Keychain dump"]
    rolling = merged
    for n in range(7):
        rolling = signals.merge_evidence(rolling, {"summary": f"finding {n}"}, keep_first_summary=True)
    assert rolling["summary"] == "Network block pilot"
    assert rolling[signals.LATER_SUMMARIES_EVIDENCE] == [f"finding {n}" for n in range(2, 7)]
    # A listener's sighting keeps the latest summary, as before.
    assert signals.merge_evidence(stored, {"summary": "Keychain dump"})["summary"] == "Keychain dump"


def test_new_summary_is_the_text_the_evidence_never_held() -> None:
    stored = {"summary": "A", signals.LATER_SUMMARIES_EVIDENCE: ["B"]}
    assert signals.new_summary(stored, {"summary": "C"}) == "C"
    assert signals.new_summary(stored, {"summary": " b "}) is None
    assert signals.new_summary(stored, {"status": 200}) is None
    assert signals.new_summary({}, {"summary": "C"}) is None


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("analyzing", signals.CHANGED_EVIDENCE_REASON),
        ("resolved", signals.CHANGED_EVIDENCE_CLOSED_REASON),
    ],
)
def test_the_case_event_names_both_summaries(state: str, reason: str) -> None:
    case_id, signal_id = uuid.uuid4(), uuid.uuid4()
    event = signals.changed_evidence_event(
        case_id,
        signal_id,
        actor="agent-1",
        at=NOW,
        earlier="Network block pilot",
        fresh="Keychain dump",
        case_state=state,
    )
    assert (event.case_id, event.kind, event.issue) == (case_id, "signal", f"signal:{signal_id}")
    assert (event.from_value, event.to_value, event.reason) == ("Network block pilot", "Keychain dump", reason)
    assert json.loads(event.evidence) == {
        "earlier_summary": "Network block pilot",
        "new_summary": "Keychain dump",
        "case_state": state,
    }


class _Db:
    """The reads the #6416 helpers make: the stored keys of a recorder, a case by id; the events added."""

    def __init__(
        self, stored: dict[str, dict[str, Any]] | None = None, case: Any = None, label: str | None = None
    ) -> None:
        self.stored = stored or {}
        self.label = label
        self.case = case
        self.added: list[Any] = []

    async def execute(self, _statement: Any) -> Any:
        return SimpleNamespace(all=lambda: [(key, evidence, self.label) for key, evidence in self.stored.items()])

    async def get(self, _model: Any, ident: Any) -> Any:
        return self.case if self.case is not None and self.case.id == ident else None

    def add(self, obj: Any) -> None:
        self.added.append(obj)


async def test_a_signal_recorded_before_the_change_for_the_same_finding_is_met_under_its_old_key() -> None:
    clean = signals.normalize(_exposure(NETWORK))
    db: Any = _Db({"new_exposure:asset:laptop-42": {"summary": "x", "technique": "T1071.001"}})
    met = await control_findings.same_finding_key(db, ORG, "user-1", clean)
    assert met.dedupe_key == "new_exposure:asset:laptop-42"


async def test_a_legacy_signal_of_another_finding_stays_apart() -> None:
    clean = signals.normalize(_exposure(KEYCHAIN))
    for stored in ({"summary": "x", "technique": "T1071.001"}, {"summary": "no technique named"}):
        db: Any = _Db({"new_exposure:asset:laptop-42": stored})
        assert (await control_findings.same_finding_key(db, ORG, "user-1", clean)).dedupe_key == clean.dedupe_key
    # A signal already under the new key is that signal, whatever the legacy one holds.
    both: Any = _Db({clean.dedupe_key or "": KEYCHAIN, "new_exposure:asset:laptop-42": KEYCHAIN})
    assert (await control_findings.same_finding_key(both, ORG, "user-1", clean)).dedupe_key == clean.dedupe_key


@pytest.mark.parametrize(("state", "back"), [("remediating", False), ("resolved", True), ("accepted_risk", True)])
async def test_a_changed_summary_is_written_on_the_case_and_a_closed_case_sends_the_signal_back(
    state: str, back: bool
) -> None:
    case = SimpleNamespace(id=uuid.uuid4(), state=state)
    row = SimpleNamespace(id=uuid.uuid4(), state="case_opened", case_id=case.id)
    db: Any = _Db(case=case)
    sent = await signals._note_changed_evidence(
        db, row, earlier="Network block pilot", fresh="Keychain dump", actor="agent-1", at=NOW
    )
    assert sent is back
    assert [e.kind for e in db.added] == ["signal"]
    assert row.joined_case == {"case_id": str(case.id), "case_state": state, "back_to_gate": back}
    assert (row.state, row.case_id) == (("new", None) if back else ("case_opened", case.id))


PORT = "Remote access port reachable from the internet"
TOOL = "Unsanctioned remote access tool, no approval record found"
FACTS = {"rule": "remote-tools", "counts": {"processes": 4}}


def test_a_claim_with_no_title_is_keyed_on_the_label_that_says_what_was_found() -> None:
    port = signals.normalize(_exposure(FACTS, subject_label=PORT), claimed=True)
    tool = signals.normalize(_exposure(FACTS, subject_label=TOOL), claimed=True)
    assert len({port.dedupe_key, tool.dedupe_key, "new_exposure:asset:laptop-42"}) == 3
    assert tool.legacy_dedupe_key == "new_exposure:asset:laptop-42"
    # Case and spacing do not split it; the same words as a title are the same finding.
    again = signals.normalize(_exposure(FACTS, subject_label=f"  {TOOL.upper()} "), claimed=True)
    titled = signals.normalize(_exposure({"title": TOOL}, subject_label="LAPTOP-42"), claimed=True)
    assert again.dedupe_key == titled.dedupe_key == tool.dedupe_key
    # A technique still wins over the label, and a listener's delivery keeps the key it always had.
    assert str(signals.normalize(_exposure(NETWORK, subject_label=TOOL), claimed=True).dedupe_key).endswith("t1071.001")
    assert signals.normalize(_exposure(FACTS, subject_label=TOOL)).dedupe_key == "new_exposure:asset:laptop-42"


@pytest.mark.parametrize(
    "change",
    [
        {"subject_label": "laptop-42"},
        {"subject_label": None},
        {"source_external_id": "alert-7"},
        {"evidence": {"cve": "CVE-2026-1234"}},
        {"trigger_path": "stale_asset"},
        {"trigger_path": "new_vulnerability", "subject_kind": "vulnerability", "subject_ref": "CVE-2026-1234"},
        {"trigger_path": "relevant_threat", "subject_kind": "threat", "subject_ref": "Example Group"},
    ],
    ids=["display-name", "none", "source-object", "cve", "stale-asset", "vulnerability", "threat"],
)
def test_a_label_never_enters_the_key_of_a_finding_already_identified(change: dict[str, Any]) -> None:
    base = _exposure(FACTS, subject_label=TOOL)
    inp = replace(base, **change)
    assert signals.normalize(inp, claimed=True).dedupe_key == signals.normalize(inp).dedupe_key


async def test_a_signal_under_the_legacy_key_is_met_for_the_same_label_only() -> None:
    clean = signals.normalize(_exposure(FACTS, subject_label=TOOL), claimed=True)
    legacy = "new_exposure:asset:laptop-42"
    for label, key in ((TOOL, legacy), (PORT, clean.dedupe_key), (None, clean.dedupe_key)):
        db: Any = _Db({legacy: {"summary": "x"}}, label=label)
        assert (await control_findings.same_finding_key(db, ORG, "user-1", clean, claimed=True)).dedupe_key == key


def test_a_claim_changed_without_a_summary_is_told_by_its_label_or_title() -> None:
    stored = _exposure({"summary": "Port open"}, subject_label=PORT)
    fresh = _exposure(FACTS, subject_label=TOOL)
    assert signals.changed_claim(stored, fresh) == ("Port open", TOOL)
    assert signals.changed_claim(_exposure({"title": PORT}), _exposure({"title": TOOL})) == (PORT, TOOL)
    # The same label, a label where there was nothing to compare, and one already noted are no change.
    assert signals.changed_claim(stored, _exposure(FACTS, subject_label=PORT.lower())) is None
    assert signals.changed_claim(_exposure({}), fresh) is None
    noted = signals.merge_evidence(stored.evidence, FACTS, keep_first_summary=True, fresh_claim=TOOL)
    assert (noted["summary"], noted[signals.LATER_SUMMARIES_EVIDENCE]) == ("Port open", [TOOL])
    assert signals.changed_claim(replace(stored, evidence=noted), fresh) is None
    # The same summary under a reworded label is the same finding; a CVE is compared on its summary alone.
    assert signals.changed_claim(stored, _exposure({"summary": "port OPEN"}, subject_label=TOOL)) is None
    cve = {"cve": "CVE-2026-1234"}
    assert signals.changed_claim(_exposure(cve, subject_label=PORT), _exposure(cve, subject_label=TOOL)) is None


def test_a_long_later_summary_is_known_when_it_comes_back() -> None:
    long = {"summary": "word " * 300}
    merged = signals.merge_evidence({"summary": "A"}, long, keep_first_summary=True)
    assert signals.new_summary(merged, long) is None


async def test_the_record_tools_answer_the_case_a_known_signal_is_in() -> None:
    from app.services.builtin_tools.ctem_signals import joined_fields

    case = SimpleNamespace(id=uuid.uuid4(), state="resolved")
    db: Any = _Db(case=case)
    row = SimpleNamespace(case_id=case.id)
    assert await joined_fields(db, row, created=True) == {}
    out = await joined_fields(db, row, created=False)
    assert out["joined_existing_signal"] is True and str(case.id) in out["note"]
    assert out["joined_case"] == {"case_id": str(case.id), "case_state": "resolved", "back_to_gate": False}
    # In no case: one flag, no note. Sent back to the gate: the case it left is named.
    assert await joined_fields(db, SimpleNamespace(case_id=None), created=False) == {"joined_existing_signal": True}
    left = {"case_id": str(case.id), "case_state": "resolved", "back_to_gate": True}
    moved = await joined_fields(db, SimpleNamespace(case_id=None, joined_case=left), created=False)
    assert moved["joined_case"] == left and "went back to the scope gate" in moved["note"]


def test_side_findings_on_one_asset_with_different_techniques_are_two_signals() -> None:
    a = side.signal_input(side.SideFinding("LAPTOP-42", "asset", "new_exposure", evidence=dict(NETWORK)), case_id=None)
    b = side.signal_input(side.SideFinding("LAPTOP-42", "asset", "new_exposure", evidence=dict(KEYCHAIN)), case_id=None)
    assert a.dedupe_key != b.dedupe_key
    assert a.legacy_dedupe_key == b.legacy_dedupe_key == "new_exposure:asset:laptop-42"
    plain = side.signal_input(
        side.SideFinding("LAPTOP-42", "asset", "new_exposure", evidence={"summary": "x"}), case_id=None
    )
    assert plain.dedupe_key == "new_exposure:asset:laptop-42" and plain.legacy_dedupe_key is None


def test_the_case_write_answer_names_the_case_a_finding_joined() -> None:
    finding = side.SideFinding("LAPTOP-42", "asset", "new_exposure", evidence={"summary": "Keychain dump"})
    case_id = str(uuid.uuid4())
    joined = {"case_id": case_id, "case_state": "resolved", "back_to_gate": True}
    out = side.outcome_of(finding, ref="signal:1", joined=joined)
    assert out["joined_existing_signal"] is True and out["joined_case"] == joined
    assert f"case {case_id} (resolved)" in out["note"] and "back to the scope gate" in out["note"]
    fresh = side.outcome_of(finding, ref="signal:2")
    assert "joined_existing_signal" not in fresh and "note" not in fresh
