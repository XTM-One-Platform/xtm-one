"""The commit messages of the GitHub merge and rebase tools pass a commit message rule (#7298)."""

from __future__ import annotations

import re

import pytest

from app.integrations.providers.github.merge_messages import (
    ALIGNMENT_HEADLINE_RE,
    MAX_HEADLINE,
    RESOLUTION_HEADLINE_RE,
    alignment_text,
    merge_text,
    replayed_text,
    resolution_text,
    restore_text,
)

#: The rule of the issue, as a ruleset states it.
_RULE = re.compile(r"^(feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(\([a-zA-Z0-9_\-\.]+\))?!?: .+")
_SHA = "0123456789abcdef0123456789abcdef01234567"
_LONG = "feature/" + "a-very-long-branch-name-" * 8
_REFS = ["main", _SHA, _LONG]


@pytest.mark.parametrize("ref", _REFS, ids=["name", "sha", "long"])
def test_every_step_has_a_conforming_headline_that_fits_and_names_the_whole_ref(ref: str) -> None:
    texts = [
        alignment_text(ref, 12),
        resolution_text(ref, 12),
        resolution_text(ref, 1, left=True),
        restore_text(ref, "stopped"),
        restore_text(ref, "refused"),
    ]
    for text in texts:
        assert _RULE.match(text.headline)
        assert len(f"{text.headline} (10/12)") <= MAX_HEADLINE
        assert ref in text.message
        assert (text.body == "") is (ref == "main")


@pytest.mark.parametrize("branch", ["feat/x", _LONG], ids=["short", "long"])
@pytest.mark.parametrize("ref", _REFS, ids=["name", "sha", "long"])
def test_the_default_merge_message_fits_and_names_both_sides(ref: str, branch: str) -> None:
    message = merge_text("", ref, branch)
    subject = message.partition("\n")[0]
    assert _RULE.match(subject) and len(subject) <= MAX_HEADLINE
    assert ref in message and branch in message


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("chore: sync release\n\nwhy", "chore: sync release\n\nwhy"),
        ("Merge master ea812ad9 into x\n\nwhy", "chore(github): Merge master ea812ad9 into x\n\nwhy"),
        ("  ", "chore(github): merge main into x"),
        (None, "chore(github): merge main into x"),
    ],
)
def test_the_message_of_the_caller_goes_through_the_rule_of_the_content_tools(given: str | None, expected: str) -> None:
    assert merge_text(given, "main", "x") == expected


@pytest.mark.parametrize("ref", _REFS, ids=["name", "sha", "long"])
@pytest.mark.parametrize("part", ["", " (2/3)"])
def test_a_stopped_alignment_is_recognised_in_both_forms(ref: str, part: str) -> None:
    for count in (1, 24):
        old = f"Take {ref}'s version of {count} conflicting file{'s' if count > 1 else ''} before the merge{part}"
        new = alignment_text(ref, count).headline + part
        assert ALIGNMENT_HEADLINE_RE.fullmatch(old) and ALIGNMENT_HEADLINE_RE.fullmatch(new)
        assert replayed_text(old).headline == new and replayed_text(new).headline == new


@pytest.mark.parametrize("ref", _REFS, ids=["name", "sha", "long"])
@pytest.mark.parametrize("left", [False, True])
def test_a_stopped_resolution_is_recognised_in_both_forms_with_its_part(ref: str, left: bool) -> None:
    tail = " left by a stopped call" if left else ""
    old = f"Resolve the merge of {ref}: 4 files{tail} (1/2)"
    new = resolution_text(ref, 4, left=left).headline + " (1/2)"
    for headline in (old, new):
        found = RESOLUTION_HEADLINE_RE.fullmatch(headline)
        assert found and (found["part"], found["of"]) == ("1", "2")
    assert replayed_text(old).headline == new
    # A resolution written in one commit is complete: no part to finish.
    assert not RESOLUTION_HEADLINE_RE.fullmatch(resolution_text(ref, 4).headline)


@pytest.mark.parametrize(
    "headline",
    ["Take care of the main page", "Resolve the merge of two ideas", "Restore main's version of the page", "feat: x"],
)
def test_the_headline_of_anyone_else_is_neither_recognised_nor_changed(headline: str) -> None:
    assert not ALIGNMENT_HEADLINE_RE.fullmatch(headline) and not RESOLUTION_HEADLINE_RE.fullmatch(headline)
    assert replayed_text(headline) == (headline, "")
