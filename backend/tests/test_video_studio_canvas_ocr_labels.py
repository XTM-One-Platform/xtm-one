"""A symbol OCR reads beside a title does not join the title's label."""

from app.services.video_studio import canvas_ocr


def _word(text: str, left: float, top: float, width: float, height: float) -> canvas_ocr.Word:
    return canvas_ocr.Word(text, left, top, width, height, 90.0)


def test_a_tall_symbol_beside_a_title_starts_its_own_label() -> None:
    graphic = _word("—~@", 1567, 351, 165, 123)
    title = _word("Madrid", 1656, 437, 88, 22)
    runs = canvas_ocr.labels([graphic, title])
    assert [[w.text for w in run] for run in runs] == [["—~@"], ["Madrid"]]


def test_a_dash_at_the_title_height_still_joins_its_label() -> None:
    dash = _word("—", 1567, 437, 20, 22)
    title = _word("Madrid", 1590, 437, 88, 22)
    runs = canvas_ocr.labels([dash, title])
    assert [[w.text for w in run] for run in runs] == [["—", "Madrid"]]
