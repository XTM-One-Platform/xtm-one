# SPDX-License-Identifier: Apache-2.0

"""#5075: the validation launch card keeps the whole incompatible reason and the option's own effect.

The reason recorded for the techniques no scoped platform can run is kept whole (cut on a word with the cut
mark beyond its cap, never silently), each technique is named with its own reason (never the generic
"on the scoped platforms" phrase when its reason says otherwise), and a launch option's own effect is never
cut to fit the shared not-tested suffix: the suffix is shortened instead, the full list staying in the context.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from app.services.ctem.cases import decision_notes
from app.services.ctem.validation import validation_scenario as scenario_mod
from app.services.decision_ask import CUT_MARK, MAX_EFFECT_CHARS

_SCENARIO_ID = "3f2b1c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
_URL = f"https://aev.example.com/admin/scenarios/{_SCENARIO_ID}"
_REASON = (
    "Attacker-side preparation (compromised mail accounts), trusted relationship, password spraying "
    "(attacker side or cloud)"
)
_IDS = ["T1586.002", "T1199", "T1110.003"]


class _Db:
    def __init__(self) -> None:
        self.added: list[Any] = []

    def add(self, row: Any) -> None:
        self.added.append(row)


def _found(raw: dict[str, Any]) -> dict[str, Any]:
    db = _Db()
    case = SimpleNamespace(id=uuid.uuid4())
    scenario_mod.record_scenario(
        cast(Any, db), case, {"scenario_id": _SCENARIO_ID, "name": "APT emulation", "url": _URL, **raw}, actor="agent"
    )
    (row,) = db.added
    assert len(row.from_value) <= 300
    row.at = datetime.now(UTC)
    found = scenario_mod.scenario_of([row])
    assert found is not None
    return found


def _partial(**extra: Any) -> dict[str, Any]:
    return _found(
        {
            "techniques_total": 10,
            "techniques_playable": 7,
            "incompatible_techniques": _IDS,
            "incompatible_reason": _REASON,
            "completion_ran": True,
            "playable_tests": ["Credential dumping on the laptop"],
            **extra,
        }
    )


def test_the_incompatible_reason_is_kept_whole() -> None:
    found = _partial()
    assert found["name"] == "APT emulation"
    assert found["playable_tests"] == "Credential dumping on the laptop"
    text = scenario_mod.untested(found)["text"]
    assert _REASON in text
    assert "T1586.002, T1199, T1110.003" in text
    out = scenario_mod.complete_ask(
        {"question": "Launch?", "context": "Ready.", "options": [], "recommendation": ""}, found, None, "APT-X"
    )
    # #6185: the card names the techniques, the reason is read whole under Full context.
    assert "3 not runnable (T1586.002, T1199, T1110.003)" in str(out["context"])
    assert _REASON in str(out["context_full"])


def test_a_reason_past_its_cap_is_cut_on_a_word_with_the_mark() -> None:
    long_reason = " ".join(["attacker side preparation"] * 30)
    found = _partial(incompatible_reason=long_reason)
    (group,) = found["incompatible_reasons"]
    assert group["reason"].endswith(CUT_MARK)
    assert len(group["reason"]) <= 300
    assert long_reason.startswith(group["reason"][: -len(CUT_MARK)])
    assert group["reason"][: -len(CUT_MARK)].split()[-1] in {"attacker", "side", "preparation"}


def test_no_scoped_platform_phrase_for_a_technique_whose_reason_says_otherwise() -> None:
    found = _partial()
    text = scenario_mod.untested(found)["text"]
    assert "scoped platforms" not in text
    assert text.startswith("3 not runnable (T1586.002, T1199, T1110.003): Attacker-side preparation")


def test_each_technique_carries_its_own_reason() -> None:
    found = _partial(
        incompatible_techniques=[
            {"id": "T1586.002", "reason": "Attacker-side preparation (compromised mail accounts)"},
            {"id": "T1199", "reason": "Trusted relationship, cloud side"},
            "T1110.003",
        ],
        incompatible_reason="",
    )
    text = scenario_mod.untested(found)["text"]
    assert "1 not runnable (T1586.002): Attacker-side preparation (compromised mail accounts)" in text
    assert "1 not runnable (T1199): Trusted relationship, cloud side" in text
    # Only the technique with no reason recorded falls back to the platform phrase.
    assert "1 not runnable on the scoped platforms (T1110.003)" in text


def test_an_older_event_with_the_short_reason_still_reads() -> None:
    row = SimpleNamespace(
        kind=decision_notes.SCENARIO_KIND,
        at=datetime.now(UTC),
        to_value=_SCENARIO_ID,
        from_value="8/10/2+c||inc=T1059.004,T1543.002;why=Linux-only",
        reason="APT emulation",
        evidence=_URL,
    )
    found = scenario_mod.scenario_of([row])
    assert found is not None
    assert found["name"] == "APT emulation"
    text = scenario_mod.untested(found)["text"]
    assert "2 not runnable (T1059.004, T1543.002): Linux-only" in text


def test_the_option_effect_is_never_cut_to_fit_the_suffix() -> None:
    effect = (
        "Measures that laptop only; widening needs a second approval from the asset owner and a maintenance "
        "window. Runs the playable injects on the single Windows laptop in scope, nothing else on the fleet."
    )
    assert len(effect) >= 190
    found = _partial()
    assert len(scenario_mod.untested(found)["text"]) > 150
    out = scenario_mod._launch_effect(effect, found)
    assert out.startswith(effect)
    assert len(out) <= MAX_EFFECT_CHARS
    assert scenario_mod.PARTIAL_RUN in out
    assert "Not tested:" in out and "(see the context)" in out


def test_a_short_effect_keeps_the_whole_list() -> None:
    found = _found(
        {
            "techniques_total": 10,
            "techniques_playable": 9,
            "incompatible_techniques": ["T1199"],
            "incompatible_reason": "Cloud side",
            "completion_ran": True,
        }
    )
    out = scenario_mod._launch_effect("Runs it on 3 assets.", found)
    assert out == f"Runs it on 3 assets. Not tested: 1 not runnable (T1199): Cloud side. {scenario_mod.PARTIAL_RUN}"
