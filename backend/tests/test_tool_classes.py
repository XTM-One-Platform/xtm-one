# SPDX-License-Identifier: Apache-2.0

"""No tool became easier to run when its class moved to its definition (#6761).

Whether a call asks a person first, whether a read-only binding keeps a tool,
whether the loop repeats it and which approval gate holds it are read from the
class of the tool. ``data/tool_classes.tsv`` holds that class for every tool as
it was before; each one still answers the same, or stricter with the reason
in :data:`STRICTER`.
"""

from __future__ import annotations

from tests import tool_class_census as census

#: ``{(tool, column): (its class now, why it is stricter)}``. Never a looser class.
STRICTER: dict[tuple[str, str], tuple[str, str]] = {}


def test_every_tool_keeps_its_class() -> None:
    before = census.read_snapshot()
    tools = census.known_tools()
    assert len(before) > 4_000
    # A tool removed since has no class to keep; the bulk of them must still be there to compare.
    assert len(before.keys() & tools.keys()) > 0.9 * len(before)

    changed: list[str] = []
    for name in sorted(before.keys() & tools.keys()):
        now = census.classes_of(tools[name])
        for column, was, is_now in zip(census.COLUMNS, before[name], now, strict=True):
            if column == "source" or was == is_now:
                continue
            if STRICTER.get((name, column), ("", ""))[0] != is_now:
                changed.append(f"{name}: {column} {was} -> {is_now}")
    assert not changed, "The class of these tools changed:\n" + "\n".join(changed)
