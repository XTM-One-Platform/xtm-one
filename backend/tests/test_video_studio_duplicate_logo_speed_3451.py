"""The duplicate logo pass costs seconds, not minutes (issue #3451).

``logos.brand_marks_on`` shares the frame's spectra across the sizes it tries, keeps the marks' spectra for the pass and
screens each size on the frame at a quarter and half size: the places it finds are the ones the direct correlations
find. The pass reads a scene the page draws no brand over on its first sample only, reads its samples together only
while that is faster than one at a time on the worker, keeps a verdict per sample frame so an unchanged frame is not
matched again, and says the time left on its stage line.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from app.services.video_studio import logos, render
from app.services.video_studio.render import (DUPLICATE_LOGO_STAGE,
                                              ReadbackWhere)
from PIL import Image, ImageDraw

FPS = 10


def _logo() -> Image.Image:
    logo = Image.new("RGBA", (600, 150), (0, 0, 0, 0))
    pen = ImageDraw.Draw(logo)
    pen.ellipse((0, 0, 149, 149), fill=(15, 188, 255, 255))
    pen.rectangle((160, 40, 590, 110), fill=(255, 255, 255, 255))
    pen.rectangle((200, 60, 300, 90), fill=(20, 20, 20, 255))
    return logo


def _frame(seed: int, places: list[tuple[int, int, int]]) -> Image.Image:
    """A soft textured 1280x720 frame with the logo pasted at each ``(width, x, y)`` of *places*."""
    rng = np.random.default_rng(seed)
    coarse = Image.fromarray((rng.random((90, 160, 3)) * 255).astype(np.uint8))
    frame = coarse.resize((1280, 720), Image.Resampling.BILINEAR)
    for width, x, y in places:
        shown = _logo().resize((width, width // 4), Image.Resampling.LANCZOS)
        frame.paste(shown, (x, y), shown)
    return frame


@pytest.mark.parametrize("size", [(100, 25), (300, 75), (60, 15)])
def test_the_shared_spectra_score_as_the_direct_correlation(size):
    pixels = np.asarray(_frame(1, [(300, 100, 100)]).resize((640, 360), Image.Resampling.BOX), dtype=np.float64)
    spectra = logos._FrameSpectra(pixels)
    direct = logos._colour_correlation(pixels, _logo(), size)
    shared = spectra.colour(_logo(), size)
    assert direct is not None and shared is not None
    assert shared.shape == direct.shape
    assert np.abs(shared - direct).max() < 1e-6


def test_the_shared_spectra_score_a_flat_mark_as_the_direct_correlation():
    pixels = np.asarray(_frame(2, []).resize((640, 360), Image.Resampling.BOX), dtype=np.float64)
    spectra = logos._FrameSpectra(pixels)
    mark = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    ImageDraw.Draw(mark).rectangle((10, 10, 110, 50), fill=(255, 255, 255, 255))
    direct = logos._correlation(spectra.grey, logos._grey_over_neutral(mark, (80, 40)))
    shared = spectra.shape(mark, (80, 40))
    assert np.abs(shared - direct).max() < 1e-6


def test_two_logos_are_still_two_places_and_a_bare_frame_none():
    places = logos.brand_marks_on(_frame(3, [(300, 100, 100), (200, 800, 500)]), {"logo": _logo()})
    assert len(places) == 2
    lefts = sorted(box[0] for _role, box, _score in places)
    assert lefts[0] == pytest.approx(100 / 1280, abs=0.01) and lefts[1] == pytest.approx(800 / 1280, abs=0.01)
    assert logos.brand_marks_on(_frame(4, []), {"logo": _logo()}) == []


@pytest.mark.parametrize(
    "places", [[(300, 100, 100), (200, 800, 500)], [(120, 50, 600)], [], [(900, 100, 300), (100, 1100, 50)]]
)
def test_the_half_size_screen_finds_what_the_full_search_finds(monkeypatch, places):
    frame = _frame(5, places)
    screened = logos.brand_marks_on(frame, {"logo": _logo()})
    monkeypatch.setattr(logos, "MARK_HALF_MARGIN", 10.0)  # no size screened out: every coarse size matched in full
    assert screened == logos.brand_marks_on(frame, {"logo": _logo()})


@pytest.mark.parametrize("size", [(100, 25), (300, 75), (600, 150), (20, 20)])
def test_the_marks_transformed_once_for_the_pass_score_as_the_direct_correlation(size):
    """The kept template spectra (one FFT shape, the frame's own) give the direct correlations' scores, colour and
    shape alike, on a second frame too."""
    templates = logos.MarkTemplates()
    logo = _logo()
    flat = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    ImageDraw.Draw(flat).rectangle((10, 10, 110, 50), fill=(255, 255, 255, 255))
    for seed in (8, 9):
        pixels = np.asarray(_frame(seed, [(300, 100, 100)]).resize((640, 360), Image.Resampling.BOX), dtype=np.float64)
        spectra = logos._FrameSpectra(pixels, templates)
        direct = logos._colour_correlation(pixels, logo, size)
        kept = spectra.colour(logo, size)
        if direct is None:
            assert kept is None
        else:
            assert np.abs(kept - direct).max() < 1e-6
        shape = logos._correlation(spectra.grey, logos._grey_over_neutral(flat, size))
        assert np.abs(spectra.shape(flat, size) - shape).max() < 1e-6


def test_a_pass_keeping_the_templates_finds_the_same_places():
    templates = logos.MarkTemplates()
    marks = {"logo": _logo()}
    for seed, places in ((10, [(300, 100, 100), (200, 800, 500)]), (11, []), (12, [(120, 50, 600)])):
        frame = _frame(seed, places)
        assert logos.brand_marks_on(frame, marks, templates=templates) == logos.brand_marks_on(frame, marks)
    assert templates.used > 0
    assert logos.MarkTemplates(0).get("colour", _logo(), (10, 10), (8, 8), lambda: (np.ones(4),)) is not None


def test_a_sample_costs_a_bounded_number_of_transforms(monkeypatch):
    """Per-sample work bound (#3451 reopened, about 1.5 s a sample on build 8bdeef1), counted in FFTs rather than timed
    so a busy test worker cannot fail it: once the pass's templates are kept, a 1280x720 frame with two logos costs
    under half the forward transforms of a frame read without them (the marks are not transformed again), the same
    inverse transforms, and at most 160 forward transforms. That work is about 0.25 s a sample on one core, under
    2 min for the 261 samples of a 41,000-frame draft."""
    from scipy import fft

    counts = {"rfft2": 0, "irfft2": 0}
    forward, inverse = fft.rfft2, fft.irfft2

    def counted_forward(*args, **kwargs):
        counts["rfft2"] += 1
        return forward(*args, **kwargs)

    def counted_inverse(*args, **kwargs):
        counts["irfft2"] += 1
        return inverse(*args, **kwargs)

    monkeypatch.setattr(fft, "rfft2", counted_forward)
    monkeypatch.setattr(fft, "irfft2", counted_inverse)
    mark = Image.new("RGBA", (150, 150), (0, 0, 0, 0))
    ImageDraw.Draw(mark).ellipse((0, 0, 149, 149), fill=(15, 188, 255, 255))
    marks = {"logo": _logo(), "logo_mark": mark}
    frames = [_frame(20 + seed, [(300, 100, 100), (200, 800, 500)]) for seed in range(4)]
    templates = logos.MarkTemplates()
    logos.brand_marks_on(frames[0], marks, templates=templates)
    kept = []
    for frame in frames[1:]:
        counts.update(rfft2=0, irfft2=0)
        assert len(logos.brand_marks_on(frame, marks, templates=templates)) == 2
        kept.append(dict(counts))
    counts.update(rfft2=0, irfft2=0)
    assert len(logos.brand_marks_on(frames[1], marks)) == 2
    alone = dict(counts)
    for sample in kept:
        assert sample["rfft2"] <= 160
        assert sample["rfft2"] < alone["rfft2"] / 2
        assert sample["irfft2"] == alone["irfft2"]


def test_samples_are_read_together_only_while_it_pays():
    pace = render._SamplePace(4)
    assert pace.workers == 1
    pace.took(1, 3.0)  # the first sample transforms the marks for the pass
    pace.took(1, 0.4)  # alone
    assert pace.workers == 4
    pace.took(4, 4 * 0.6)  # four at once, each slower than one alone: contended cores
    assert pace.workers == 1
    pace.took(1, 0.1)
    assert pace.workers == 1
    paying = render._SamplePace(4)
    for count, seconds in ((1, 3.0), (1, 0.4), (4, 0.6)):
        paying.took(count, seconds)
    assert paying.workers == 4
    assert render._SamplePace(1).workers == 1


def test_the_stage_line_says_the_time_left_at_its_own_pace():
    where = ReadbackWhere(title=DUPLICATE_LOGO_STAGE)
    where.at("footage frames", now=0.0)
    where.count_samples(10, 162, now=0.0)
    where.sample = 11
    assert "left" not in where.stage_words(5.0)
    where.sample = 30  # 20 samples in 40 s: 132 left at 2 s each, 264 s
    said = where.stage_words(40.0)
    assert "sample 30 of 162, about 5 min left" in said
    where.sample = 160  # 150 samples in 300 s: 2 left, 4 s
    assert "sample 160 of 162, about 4 s left" in where.stage_words(300.0)


def _run(tmp_path: Path, monkeypatch, document: dict, card: Image.Image) -> tuple[list, list[int]]:
    logo_path = tmp_path / "logo.png"
    _logo().save(logo_path)
    picture = tmp_path / "frame.png"
    card.save(picture)

    async def extract_frames(path, numbers, *, fps, out_dir):
        return dict.fromkeys(numbers, str(picture))

    read: list[int] = []
    real = logos.brand_marks_on

    def counted(frame, marks, **kept):
        read.append(1)
        return real(frame, marks, **kept)

    monkeypatch.setattr(render.encoder, "extract_frames", extract_frames)
    monkeypatch.setattr(render.logos, "brand_marks_on", counted)
    media = SimpleNamespace(assets=SimpleNamespace(images={"logo": str(logo_path)}), kept_regions={})
    found = asyncio.run(
        render._duplicate_logos(
            SimpleNamespace(scenes=[]),
            document,
            media,
            str(tmp_path / "v.mp4"),
            tmp_path,
            fps=FPS,
            span=None,
            scene_id=None,
            notes=[],
        )
    )
    return found, read


def _document(*, watermark: bool) -> dict:
    scene = {"id": "s1", "type": "clip", "start": 0.0, "end": 8.0, **({} if watermark else {"watermark": False})}
    return {"watermark": "bottom-right", "height": 1080, "duration": 8.0, "fps": FPS, "scenes": [scene]}


def test_a_scene_the_page_draws_no_brand_over_is_read_on_its_first_sample_only(tmp_path, monkeypatch):
    found, read = _run(tmp_path, monkeypatch, _document(watermark=False), _frame(6, [(300, 100, 100)]))
    assert found == []
    assert len(read) == 1
    assert len(render._duplicate_logo_moments(_document(watermark=False), 0)) > 1


def test_an_unchanged_frame_is_not_matched_again(tmp_path, monkeypatch):
    card = _frame(7, [(300, 100, 100)])
    _found, first = _run(tmp_path, monkeypatch, _document(watermark=True), card)
    assert first
    _found, again = _run(tmp_path, monkeypatch, _document(watermark=True), card)
    assert again == []
