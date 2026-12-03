"""Issue #3533 H6: every current quality finding is listable, read only. Synthetic findings only.

* ``get_video(fields=['findings'])`` lists every finding, none cut at the save's eight, each with a stable id, its
  scene, its kind, its severity, its moment when measured and what to change;
* the save's answer, cut at eight, names that listing;
* the listing says plainly when there is nothing, when the check is off and when the layout was not measured.
"""

from __future__ import annotations

from typing import Any

from app.services.builtin_tools import video_studio as tool
from app.services.video_studio import quality


def _finding(i: int, **extra: Any) -> quality.QualityFinding:
    return quality.QualityFinding(i, f"s{i}", "recording", "", "pace", "advisory", f"fix number {i}", **extra)


def _many() -> tuple[quality.QualityFinding, ...]:
    return tuple(_finding(i) for i in range(quality.MAX_REPORTED_FINDINGS + 3))


def test_the_listing_shows_every_finding_with_its_id_scene_kind_severity_and_fix() -> None:
    report = quality.QualityReport(12, _many())
    text = quality.format_findings_listing(report)
    lines = text.splitlines()
    assert lines[0].startswith(f"Quality findings: {len(report.findings)}, worst first (read only")
    assert len(lines) == 1 + len(report.findings) and "more" not in text
    for finding in report.findings:
        expected = f"- [{quality.finding_id(finding)}] scene {finding.scene_index} [{finding.scene_id}] recording"
        assert any(line.startswith(expected) for line in lines)
    assert "pace (advisory): fix number 10" in text


def test_a_finding_id_is_stable_and_tells_findings_apart() -> None:
    assert quality.finding_id(_finding(1)) == quality.finding_id(_finding(1))
    assert quality.finding_id(_finding(1)) != quality.finding_id(_finding(2))
    assert len(quality.finding_id(_finding(1))) == 10


def test_identical_findings_of_one_report_read_distinct_ids() -> None:
    twins = (_finding(1), _finding(1), _finding(1))
    lines = quality.format_findings_listing(quality.QualityReport(1, twins)).splitlines()[1:]
    ids = [line.split("]", 1)[0].removeprefix("- [") for line in lines]
    assert len(set(ids)) == 3
    assert ids[0] == quality.finding_id(_finding(1))
    assert ids == [quality.finding_id(_finding(1), n) for n in range(3)]


def test_the_moment_is_said_when_the_check_measured_one() -> None:
    text = quality.format_findings_listing(quality.QualityReport(1, (_finding(0, data={"at": 12.345}),)))
    assert "pace (advisory) at 12.3s: fix number 0" in text
    text = quality.format_findings_listing(quality.QualityReport(1, (_finding(0, data={"at": True}),)))
    assert " at " not in text.splitlines()[1]


def test_nothing_off_and_unmeasured_are_said() -> None:
    assert quality.format_findings_listing(quality.QualityReport(3)) == "Quality findings: none."
    assert "switched off" in quality.format_findings_listing(quality.QualityReport(0, skipped="disabled"))
    text = quality.format_findings_listing(quality.QualityReport(0, (_finding(0),), skipped="no browser"))
    assert text.startswith("Quality findings (the layout was not measured: no browser): 1,")
    # The layout was not measured but the content checks ran clean: their result is said, the layout's gap too.
    layout_only = quality.format_findings_listing(quality.QualityReport(0, skipped="no browser"))
    assert layout_only == "Quality findings (the layout was not measured: no browser): none in the content checks."
    # Neither was judged: never read as clean.
    unjudged = (f"{quality.CONTENT_NOT_JUDGED}: the video changed while it was checked",)
    skipped = quality.format_findings_listing(quality.QualityReport(0, skipped="no browser", unchecked=unjudged))
    assert skipped.startswith("Quality findings: none read, the quality check was skipped: no browser.")
    assert "Not judged (no finding read): the content checks" in skipped
    # A partial or ambient unchecked line (an insert not read for legibility) is not the whole content unjudged.
    partial = ("scene `s1` the overlay was not read for legibility",)
    ambient = quality.format_findings_listing(quality.QualityReport(0, skipped="no browser", unchecked=partial))
    assert ambient.startswith("Quality findings (the layout was not measured: no browser): none in the content checks.")
    assert "Not judged (no finding read): scene `s1` the overlay was not read for legibility" in ambient


def test_unjudged_content_is_said_never_read_as_clean() -> None:
    report = quality.QualityReport(3, unchecked=(f"{quality.CONTENT_NOT_JUDGED}: not finished within 30 s",))
    text = quality.format_findings_listing(report)
    assert text.startswith("Quality findings: none.")
    assert "Not judged (no finding read): the content checks" in text


def test_the_save_answer_cut_at_eight_names_the_listing() -> None:
    text = quality.format_quality_report(quality.QualityReport(12, _many()))
    assert "get_video(fields=['findings']) lists every one without saving" in text
    assert text.endswith("the next check lists the rest.")


def test_get_video_offers_findings_as_an_opt_in_field() -> None:
    assert tool.video_fields(["findings"]) == {"findings"}
    assert "findings" not in tool.video_fields(None)
    definitions, _executor = tool.build_video_studio_tools(user_id="")
    get_video = next(d for d in definitions if d.name == "get_video")
    assert "findings" in get_video.input_schema["properties"]["fields"]["items"]["enum"]
    assert "all findings)" in get_video.description
