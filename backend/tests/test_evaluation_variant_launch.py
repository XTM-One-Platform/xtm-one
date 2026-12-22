"""A launch with variants, with no database (dev-docs/evaluation-variants.md, 6.3, D9, D10).

The order of a launch's runs, the part of a fingerprint a variant adds, and
how a variant's changes overlay a run's version snapshot. The pins, which read
versions, and the launch itself run in ``test_evaluation_variant_launch_postgres``.
"""

from __future__ import annotations

import uuid
from collections import Counter
from types import SimpleNamespace

import pytest

from app.services.builtin_tools import SkillSubstitute
from app.services.evaluation.launch import OrderedRun
from app.services.evaluation.variants.apply import fingerprint_part, variant_overrides
from app.services.evaluation.variants.launch import VariantLaunch, interleave, model_skip_reason
from app.services.evaluation.variants.ops import check_changes

AGENT = uuid.uuid4()
SKILL = uuid.uuid4()
OTHER_SKILL = uuid.uuid4()
CELLS = [
    OrderedRun(model_id="gpt-4o", agent_id=AGENT),
    OrderedRun(model_id="gpt-4o", agent_id=AGENT, columns={"variant_id": uuid.uuid4()}),
    OrderedRun(model_id="gpt-4o", agent_id=AGENT, columns={"variant_id": uuid.uuid4()}),
    OrderedRun(model_id="claude", agent_id=AGENT),
]


def _cell(run: OrderedRun) -> tuple[str, object]:
    return run.model_id, run.columns.get("variant_id")


def test_every_trial_runs_every_cell_once_and_trials_follow_each_other():
    runs = interleave(CELLS, trials=3, seed="a-launch")

    assert [run.trial for run in runs] == [0] * 4 + [1] * 4 + [2] * 4
    for trial in range(3):
        assert Counter(_cell(run) for run in runs if run.trial == trial) == Counter(_cell(cell) for cell in CELLS)


def test_the_order_of_a_trial_follows_the_seed():
    """The same seed gives the same order; the trials of a launch are not all ordered alike (D9)."""
    runs = interleave(CELLS, trials=8, seed="a-launch")
    orders = {tuple(_cell(run) for run in runs if run.trial == trial) for trial in range(8)}

    assert runs == interleave(CELLS, trials=8, seed="a-launch")
    assert len(orders) > 1
    assert runs != interleave(CELLS, trials=8, seed="another-launch")


def test_an_interleaved_run_has_its_own_columns():
    (run, *_) = interleave(CELLS[1:2], trials=2, seed="a-launch")

    run.columns["variant_id"] = None
    assert CELLS[1].columns["variant_id"] is not None


def test_a_launch_counts_its_executions_and_its_waves():
    launch = VariantLaunch(seed="s", trials=5, entries=3, runs=interleave(CELLS, trials=5, seed="s"))

    assert launch.executions == 60
    assert (launch.waves(4), launch.waves(6), launch.waves(0)) == (5, 4, 20)


def test_the_reference_adds_nothing_to_a_fingerprint():
    assert fingerprint_part(None) is None
    assert fingerprint_part({"name": "Empty", "revision": 1, "changes": []}) is None


def test_a_variant_s_fingerprint_is_what_reaches_the_model():
    """A skill's text with the name and description it is shown with; not the variant's or a Prompt's name (D10)."""
    prompt = uuid.uuid4()
    changes = [
        {"op": "remove", "target": f"prompt:{prompt}", "name": "House style"},
        {"op": "set", "target": f"skill:{SKILL}", "value": "Sort.", "name": "Triage", "description": "Sorts."},
    ]

    part = fingerprint_part({"name": "Terse", "revision": 1, "changes": changes})
    assert part == [
        {"op": "remove", "target": f"prompt:{prompt}"},
        {"op": "set", "target": f"skill:{SKILL}", "value": "Sort.", "name": "Triage", "description": "Sorts."},
    ]
    renamed = [{**changes[0], "name": "Style"}, changes[1]]
    assert fingerprint_part({"name": "Renamed", "revision": 2, "changes": renamed}) == part
    for shown in ({"name": "Sorting"}, {"description": "Ranks."}):
        assert (
            fingerprint_part({"name": "Terse", "revision": 1, "changes": [changes[0], {**changes[1], **shown}]}) != part
        )


async def _overrides(changes: list[dict], **overrides) -> dict[str, object]:
    agent = SimpleNamespace(id=AGENT, skill_ids=[str(SKILL), str(OTHER_SKILL)])
    # No change below reads a version: the database is never reached.
    return await variant_overrides(None, SimpleNamespace(), agent, overrides, {"changes": changes})  # type: ignore[arg-type]


async def test_scalar_changes_take_the_variant_s_value_over_the_snapshot():
    applied = await _overrides(
        [
            {"op": "set", "target": "temperature", "value": 0.2},
            {"op": "set", "target": "reasoning_effort", "value": "low"},
            {"op": "set", "target": "persona", "value": "You answer in one line."},
        ],
        persona="The persona the run pins.",
        temperature=0.7,
        max_iterations=4,
    )

    assert applied == {
        "persona": "You answer in one line.",
        "temperature": 0.2,
        "reasoning_effort": "low",
        "max_iterations": 4,
    }


async def test_a_removed_persona_is_an_empty_one():
    assert (await _overrides([{"op": "remove", "target": "persona"}], persona="P."))["persona"] == ""


async def test_removed_skills_join_the_snapshot_s_and_appear_once():
    one = await _overrides([{"op": "remove", "target": f"skill:{SKILL}"}], skill_ids_removed=[str(SKILL)])
    every = await _overrides([{"op": "remove", "target": "skills"}], skill_ids_removed=["an-earlier-one"])

    assert one["skill_ids_removed"] == [str(SKILL)]
    assert every["skill_ids_removed"] == ["an-earlier-one", str(SKILL), str(OTHER_SKILL)]


async def test_a_skill_s_text_set_by_the_variant_joins_the_snapshot_s_substitutes():
    kept = SkillSubstitute(name="Other", description="", content="Kept.")
    applied = await _overrides(
        [
            {
                "op": "set",
                "target": f"skill:{SKILL}",
                "value": "Sort by asset value.",
                "name": "Triage",
                "description": "Sorts.",
            }
        ],
        skill_substitutes={str(OTHER_SKILL): kept},
        skill_versions={str(OTHER_SKILL): 3},
    )

    assert applied["skill_substitutes"] == {
        str(OTHER_SKILL): kept,
        str(SKILL): SkillSubstitute(name="Triage", description="Sorts.", content="Sort by asset value."),
    }
    assert applied["skill_versions"] == {str(OTHER_SKILL): 3}


@pytest.mark.parametrize("snapshot", [{}, {"persona": "P."}])
async def test_no_change_leaves_the_snapshot_as_it_is(snapshot):
    assert await _overrides([], **snapshot) == snapshot


def _changes(*items: dict) -> list:
    return check_changes(list(items))


@pytest.mark.parametrize(
    ("changes", "model_id", "reason"),
    [
        (({"op": "set", "target": "temperature", "value": 0.2},), "gpt-5.2-chat", "The model takes no temperature"),
        (({"op": "set", "target": "temperature", "value": 0.2},), "gpt-4o", None),
        (
            ({"op": "set", "target": "reasoning_effort", "value": "low"},),
            "gpt-4o",
            "The model takes no reasoning effort",
        ),
        (({"op": "set", "target": "persona", "value": "P."},), "gpt-5.2-chat", None),
    ],
    ids=["temperature-dropped", "temperature-taken", "effort-dropped", "persona"],
)
def test_a_variant_gets_no_run_on_a_model_that_drops_its_parameter(changes, model_id, reason):
    assert model_skip_reason(_changes(*changes), model_id) == reason
