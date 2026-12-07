"""The editor preview's picture clock never takes the playhead back (#3507).

Sam's retest of 6 Dec 2026 (film cce4e62c, build 1.261206.0-dev.2d7f9a4): the preview played 0:50.4 to 1:14.1 again
and again. Two scenes cut from one take; at 1:14.1 the next scene's video, still on its way to its trim (or a
looping end back at its loop's start), was read by ``__xtm.clock`` as the output time on screen, and the host's
playing loop set the playhead there. The clock now answers only a reading within ``CLOCK_SLACK_S`` of the frame drawn
last, and nothing for a looping end. ``outputTime`` and the clock run in node on the page's own source.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from app.services.video_studio import compositor_page


def _definition(js: str, pattern: str) -> str:
    found = re.search(pattern, js, re.S)
    assert found, pattern
    return found.group(0)


def test_the_clock_answers_only_a_reading_near_the_frame_drawn():
    js = compositor_page.PAGE_JS
    assert "const CLOCK_SLACK_S = 0.5;" in js
    assert "Number.isFinite(t) && Math.abs(t - S.T) <= CLOCK_SLACK_S" in js
    assert "if (ext && ext.mode === 'loop' && x >= ext.from - ext.fade) return null;" in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_clock_in_node_never_rewinds(tmp_path):
    js = compositor_page.PAGE_JS
    parts = [
        _definition(js, r"const clamp = [^\n]*\n"),
        _definition(js, r"function mapTime\(points, x\) \{.*?\n\}"),
        _definition(js, r"function mapRate\(points, x\) \{.*?\n\}"),
        _definition(js, r"function outputTime\(source, now\) \{.*?\n\}"),
        _definition(js, r"const CLOCK_SLACK_S = [^\n]*\n"),
        _definition(js, r"const CLOCK_PACE_MIN = .*?\nfunction keepsPace\(video, now\) \{.*?\n\}"),
        "const clockOf = function " + _definition(js, r"\n  clock\(\) \{.*?\n  \},").strip().rstrip(",") + ";",
    ]
    # Scene b: output 74.1 to 90 s, its take cut from 20 s (the take scene a played 50.4 to 74.1 from 0 s).
    script = tmp_path / "clock.js"
    script.write_text(
        "let now = 0;\nconst performance = { now: () => now };\n"
        "const S = { media: {}, playing: true, T: 0, active: [0], built: new Map() };\n"
        + "\n".join(parts)
        + """
const scene = { start: 74.1, end: 90, time_map: [[0, 20], [15.9, 35.9]] };
const looped = { start: 10, end: 14, time_map: [[0, 0], [2, 2], [4, 2]],
  extend: { mode: 'loop', from: 2, to: 4, period: 1, fade: 0.3, src_from: 1, speed: 1 } };
const video = { paused: false, seeking: false, readyState: 4, currentTime: 0, playbackRate: 1 };
const source = { scene, video, active: true, covers: [] };
S.built.set(0, { sources: [source] });
const out = {};
// A take just set playing that barely moves (it stood until the cut): never the clock until it keeps pace.
S.T = 74.12; now = 1000; video.currentTime = 20.02; playedAt.set(video, 990);  // `drive` set it playing
out.firstReading = clockOf();
now = 1150; video.currentTime = 20.03;          // 10 ms over 150 ms of wall time
out.stalled = clockOf();
now = 1300; video.currentTime = 20.18;          // 150 ms over 150 ms: it plays
S.T = 74.27;
out.paced = clockOf();
now = 1320; S.T = 74.12; video.currentTime = 0.05;  // the take not moved to its trim yet
out.notThere = clockOf();
now = 1340; S.T = 74.12; video.currentTime = 20.03; // at its time
out.there = clockOf();
now = 2000; video.currentTime = 20.5;           // read again after a gap: a new window, not trusted yet
playedAt.set(video, 1950);                       // set playing again (`drive`) just before
out.afterGap = clockOf();
now = 2130; video.currentTime = 20.65;          // keeps pace again: the loop case below is judged on its own
clockOf();
// A take slower than the wall clock (a throttled link) past CLOCK_START_MS: the clock again, the picture leads.
now = 2600; S.T = 74.6; video.currentTime = 20.52;
clockOf();
now = 2750; S.T = 74.75; video.currentTime = 20.56; // 40 ms over 150 ms of wall time
out.slowPastStart = clockOf();
now = 2760; source.scene = looped; S.T = 13; video.currentTime = 1.2;  // a looping end back at its loop's start
out.loop = clockOf();
console.log(JSON.stringify(out));
""",
        encoding="utf-8",
    )
    node = shutil.which("node") or "node"
    result = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603
    assert result.returncode == 0, result.stderr
    got = json.loads(result.stdout)
    assert got["firstReading"] is None
    assert got["stalled"] is None
    assert got["paced"] == pytest.approx(74.28)
    assert got["afterGap"] is None
    assert got["slowPastStart"] == pytest.approx(74.66)
    assert got["notThere"] is None
    assert got["there"] == pytest.approx(74.13)
    assert got["loop"] is None
