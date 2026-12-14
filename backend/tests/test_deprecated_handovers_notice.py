"""The run notice for an agent's deprecated handovers.

An assignment run appends it to its result and a flow's agent step carries it
as its warning. Whoever reads the run may not be allowed to open the target,
so it counts the handovers and names none.
"""

from app.services.fleets import deprecated_handovers_notice


def test_no_deprecated_handover_adds_no_notice() -> None:
    assert deprecated_handovers_notice(0, "markdown") == ""


def test_the_notice_counts_the_handovers_the_run_went_without() -> None:
    one = deprecated_handovers_notice(1, "markdown")
    several = deprecated_handovers_notice(3, "text")
    assert one.startswith("⚠️ Inactive handovers: One of this agent's handovers is deprecated")
    assert several == (
        "⚠️ Inactive handovers: 3 of this agent's handovers are deprecated: it no longer reaches their "
        "targets, so this run went without them until the targets are shared back."
    )
    assert "shared back" in one


def test_an_html_agent_gets_the_notice_as_a_paragraph() -> None:
    assert deprecated_handovers_notice(2, "html").startswith("<p><strong>Inactive handovers:</strong> 2 of")
