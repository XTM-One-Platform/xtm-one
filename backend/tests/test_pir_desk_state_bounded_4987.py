"""#4987: the PIR desk bounds every list it appends to its shared state entry.

Step 7 (State) of the orchestrator persona bounded the answers list but told the desk to
append its triage runs with no bound, so ``opencti:pir-desk:state`` passed the 32,768
soft limit within a day on an active instance. Every appended list now carries
``keep_last_json`` and an ``archive_key`` in the same write, and a ``size_warning`` makes
the next write act on what the warning names (#7458).
"""

from __future__ import annotations

import pathlib

from app.agents.opencti_pir_desk import ORCHESTRATOR, STATE_KEY
from app.core.config import settings
from app.services.shared_state import _trim_to_hard_limit, apply_list_ops, size_warning, value_size

_PERSONA = (
    pathlib.Path(__file__).resolve().parents[1]
    / "app"
    / "agents"
    / "seed_data"
    / "agent_persona"
    / f"{ORCHESTRATOR}.md"
)

_RUNS_KEEP = 30
_ANSWERS_KEEP = 50
_RUNS_ARCHIVE = f"{STATE_KEY}:runs-archive"
_ANSWERS_ARCHIVE = f"{STATE_KEY}:answers-archive"


def _state_step() -> str:
    persona = _PERSONA.read_text(encoding="utf-8")
    return next(line for line in persona.splitlines() if line.startswith("7. **State**"))


def test_step_7_bounds_every_appended_list_with_keep_last_and_an_archive_key() -> None:
    step = _state_step()
    assert f'`keep_last_json` `{{"answers": {_ANSWERS_KEEP}}}`' in step
    assert f"`archive_key` `{_ANSWERS_ARCHIVE}`" in step
    assert f'`keep_last_json` `{{"triage_runs": {_RUNS_KEEP}}}`' in step
    assert f"`archive_key` `{_RUNS_ARCHIVE}`" in step
    assert "each with `archive_evict` `true`" in step
    assert "a new list you append later gets the same three before its first append" in step
    # The unbounded wording of #4780 is gone.
    assert "goes in its own list, appended." not in step
    assert "goes in its own list, appended with its bound" in step


def test_step_7_acts_on_a_size_warning() -> None:
    step = _state_step()
    assert "When a write answers `size_warning`" in step
    # #7458: the warning names what takes the room, a list or objects, and the desk acts on that.
    assert "acts on what the warning names, under the `path` it gives" in step
    assert "never below the bound set above" in step
    assert "bounds its longest list" not in step


def _triage_run(n: int) -> dict:
    return {
        "run": f"{n:08d}-0000-4000-8000-000000000000",
        "at": f"2026-12-11T{n % 24:02d}:00:00Z",
        "trigger": "Report containing a PIR entity",
        "entities": [f"report--{n:08d}-0000-4000-8000-000000000000"],
        "matched_pirs": ["pir-a", "pir-b"],
        "filed": 1,
        "note": "triage of one report, two PIRs matched, filed in the standing cases" * 2,
    }


def test_200_replayed_triage_writes_stay_under_the_soft_limit() -> None:
    # The entry as observed on #4987, less the unbounded runs: pirs, answers at their bound, counters.
    value: dict = {
        "pirs": {f"pir-{i}": {"case_id": f"case-{i:032d}", "draft_id": f"draft-{i:032d}"} for i in range(60)},
        "answers": [{"pir": f"pir-{i % 6}", "week": i, "summary": "x" * 150} for i in range(_ANSWERS_KEEP)],
        "counters": {"entities_filed": 0, "approval_items": 0},
    }
    archive: list = []
    for n in range(200):
        dropped: dict[str, list] = {}
        value, _ = apply_list_ops(
            value,
            append={"triage_runs": [_triage_run(n)]},
            keep_last={"triage_runs": _RUNS_KEEP},
            guard_trim=True,
            dropped=dropped,
        )
        archive.extend(dropped.get("triage_runs", []))
        assert size_warning(value) is None, f"write {n}: {size_warning(value)}"

    assert value_size(value) < settings.shared_state_value_soft_limit_chars
    assert [r["run"] for r in value["triage_runs"]] == [_triage_run(n)["run"] for n in range(170, 200)]
    assert [r["run"] for r in archive] == [_triage_run(n)["run"] for n in range(170)]


def test_the_runs_archive_stays_under_the_hard_limit_only_with_archive_evict() -> None:
    # Review of #4992: the archive entry has no bound of its own. Replayed archive writes
    # reach the hard limit; past it the service refuses the write unless archive_evict
    # is passed, which the persona now prescribes, and the archive keeps the newest runs.
    hard = settings.shared_state_value_hard_limit_chars
    archive: dict = {"triage_runs": []}
    evicted: list = []
    for n in range(2000):
        archive["triage_runs"].append(_triage_run(n))
        _trim_to_hard_limit(archive, {"triage_runs": 1}, evicted)
        assert value_size(archive) <= hard, f"archive write {n}: {value_size(archive)}"
    # Without archive_evict these evictions are the refusal the review describes.
    assert evicted, "2000 archived runs never reached the hard limit: the replay proves nothing"
    assert archive["triage_runs"][-1]["run"] == _triage_run(1999)["run"]
    assert [r["run"] for r in evicted] == [_triage_run(n)["run"] for n in range(len(evicted))]
