"""The brand card: the opening and closing cards the Filigran and XTM One templates add, at the brand's level.

What is proven:

* ``brand`` is a card style the spec takes on a title and an outro, and a template may preset it;
* the Filigran Product Video, Filigran Brand Film and XTM One Product Video templates draw their title and outro
  in it, and THREAD keeps its own mosaic card;
* the page draws it: the logo sized on the frame's width (a fifth in landscape, more in portrait) and the accent
  word swept on every brand card, and nothing around the words: no tile, no outlined square, no light layer
  (Sam, 2 Dec 2026, #3434);
* the Filigran videos wear the Filigran Brand Deck palette, the accent gradient brand blue to cyan, and the
  XTM One product mark is the brand purple on both schemes;
* the products row: the template's product logos (XTM One, OpenCTI, OpenAEV, OpenCRQ, the light variants on a
  light video) are read for a video with a brand card only, never the card's own logo twice, served to the page
  as ``product/<n>`` and drawn staggered under the title.
"""

from __future__ import annotations

import uuid

import pytest
from app.services.template_container_seed import BUILTIN_TEMPLATE_CONTAINERS
from app.services.video_studio import (compositor_page, motion_design,
                                       templates, themes)
from app.services.video_studio.spec import parse_video_spec

_BRAND_TEMPLATES = ("filigran-video", "filigran-brand-film", "xtm-one-video")


def _scene_defaults(slug: str) -> dict:
    entry = next(e for e in BUILTIN_TEMPLATE_CONTAINERS if e["kind"] == "video" and e["slug"] == slug)
    return entry["extra_metadata"]["video"]["scene_defaults"]


@pytest.mark.parametrize("kind", ["title", "outro"])
def test_a_card_takes_the_brand_style(kind):
    spec = parse_video_spec(
        {
            "title": "Brand card",
            "scenes": [{"type": kind, "title": "Meet *XTM One*", "style": "brand", "duration": 3.5}],
        }
    )
    assert spec.scenes[0].style == "brand"


@pytest.mark.parametrize("slug", _BRAND_TEMPLATES)
def test_the_filigran_and_xtm_one_templates_open_and_close_on_the_brand_card(slug):
    defaults = _scene_defaults(slug)
    assert defaults["title"]["style"] == "brand"
    assert defaults["outro"]["style"] == "brand"
    assert defaults["title"]["show_logo"] is True


def test_thread_keeps_its_own_card():
    assert _scene_defaults("thread-video")["title"]["style"] != "brand"


def test_the_page_draws_the_brand_card_large_and_swept_with_no_tiles():
    js = compositor_page.PAGE_JS
    css = compositor_page.PAGE_CSS
    assert "const brandCard = sc.style === 'brand';" in js
    # The logo on the frame's width: a fifth of a landscape frame, a third of a portrait one.
    assert "S.W * (S.H > S.W ? 0.36 : 0.2)" in js
    # The accent word swept on every brand card, whatever the motion personality says.
    assert "cm.accent === 'sweep' || brandCard" in js
    assert ".card .logo.big" in css
    # No decoration layer is left: no tiles, outlined squares or light sweep layer, no keep-out to place them.
    for gone in ("buildBrandLayers", "cardKeepOut", "BRAND_DRIFT", "'blayer'", "'bframe'", "'bsweep'"):
        assert gone not in js, gone
    for gone in (".blayer", ".bframe", ".bsweep"):
        assert gone not in css, gone


def _palette(slug: str) -> tuple[dict, dict]:
    entry = next(e for e in BUILTIN_TEMPLATE_CONTAINERS if e["slug"] == slug)
    return entry["theme_config"], entry["extra_metadata"]["theme_variants"]


def test_the_filigran_video_wears_the_brand_deck_palette():
    video, video_variants = _palette("filigran-video")
    deck, deck_variants = _palette("filigran-brand")
    # Every colour is the deck's, the accent gradient alone runs brand blue to cyan (never cyan to Aqua green).
    assert {k: v for k, v in video.items() if not k.startswith("gradient_")} == {
        k: v for k, v in deck.items() if not k.startswith("gradient_")
    }
    assert (video["background"], video["surface"], video["accent"]) == ("#0a0c1c", "#0d172b", "#0fbcff")
    assert (video["gradient_from"], video["gradient_to"]) == (deck["chart_3"], deck["accent"]) == ("#3378ff", "#0fbcff")
    assert video_variants["light"] == deck_variants["light"]
    assert (video_variants["light"]["gradient_from"], video_variants["light"]["gradient_to"]) == ("#001bda", "#0fbcff")


def test_the_filigran_video_theme_draws_no_green_backdrop():
    video, _ = _palette("filigran-video")
    theme = themes.build_theme(mode="dark", background_style="aurora", template_palette=video)
    # The aurora's blobs are the accent and accent_2: both brand blue or cyan.
    assert theme["accent"] == "#0fbcff" and theme["accent_2"] == "#0fbcff"
    assert theme["background"] == "#0a0c1c"
    # The deck's 8-digit muted ink is kept as written.
    assert theme["muted"] == "#fbfbfb99"


def test_the_xtm_one_product_mark_is_brand_purple_on_the_dark_scheme():
    import re
    from pathlib import Path

    pack = Path(__file__).resolve().parents[1] / "app" / "agents" / "seed_data" / "brand_assets" / "filigran"
    for name in ("xtm-one-logo.svg", "xtm-one-mark.svg"):
        fills = [f.upper() for f in re.findall(r'<path d="[^"]*"[^>]*\bfill="([^"]*)"', (pack / name).read_text())]
        assert fills[:4] == ["#A47AF0"] * 4, name
    # OpenCTI, OpenAEV and OpenCRQ keep the shared brand cyan.
    for name in ("opencti-logo.svg", "openaev-logo.svg", "opencrq-logo.svg"):
        assert "#0FBCFF" in (pack / name).read_text().upper(), name


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Db:
    """The template's image assets as ``(id, filename, role)`` rows, whatever the query."""

    def __init__(self, rows):
        self.rows = rows

    async def execute(self, _query):
        return _Rows(self.rows)


def _asset(name: str, role: str = "product_logo") -> tuple[uuid.UUID, str, str]:
    return uuid.uuid4(), name, role


_PACK = [
    _asset("opencti-logo.svg"),
    _asset("opencti-logo-light.svg"),
    _asset("openaev-logo.svg"),
    _asset("openaev-logo-light.svg"),
    _asset("xtm-one-logo.svg"),
    _asset("xtm-hub-logo.svg"),
    _asset("opencrq-logo.svg"),
    _asset("opencrq-mark.svg"),
    _asset("filigran-logo.svg", "logo"),
]


def _ids(names: list[str], rows=_PACK) -> list[str]:
    by_name = {name: str(file_id) for file_id, name, _role in rows}
    return [by_name[name] for name in names]


async def test_the_products_row_lines_up_the_four_products_in_order():
    found = await templates.card_product_logos(_Db(_PACK), uuid.uuid4(), light=False)
    assert found == _ids(["xtm-one-logo.svg", "opencti-logo.svg", "openaev-logo.svg", "opencrq-logo.svg"])


async def test_a_light_video_takes_the_light_variant_where_the_template_has_one():
    found = await templates.card_product_logos(_Db(_PACK), uuid.uuid4(), light=True)
    # OpenCTI and OpenAEV have their light twin; XTM One and OpenCRQ fall back to their only logo.
    assert found == _ids(["xtm-one-logo.svg", "opencti-logo-light.svg", "openaev-logo-light.svg", "opencrq-logo.svg"])


async def test_the_cards_own_logo_is_never_drawn_twice():
    # The XTM One template draws the XTM One logo itself: a borrowed copy under the same file name.
    own = _asset("xtm-one-logo.svg", "logo")
    rows = [*_PACK, own]
    found = await templates.card_product_logos(_Db(rows), uuid.uuid4(), light=False, skip_files=[str(own[0])])
    assert found == _ids(["opencti-logo.svg", "openaev-logo.svg", "opencrq-logo.svg"], rows)


async def test_no_template_no_products():
    assert await templates.card_product_logos(_Db(_PACK), None, light=False) == []


def test_only_a_video_with_a_brand_card_reads_the_products():
    branded = parse_video_spec(
        {"title": "T", "scenes": [{"type": "title", "title": "Hello", "style": "brand", "duration": 3.0}]}
    )
    plain = parse_video_spec({"title": "T", "scenes": [{"type": "title", "title": "Hello", "duration": 3.0}]})
    assert templates.draws_brand_card(branded) is True
    assert templates.draws_brand_card(plain) is False


def test_the_theme_tells_the_page_how_many_products_are_served():
    assert themes.build_theme(mode="dark", background_style="aurora", products=4)["products"] == 4
    assert themes.build_theme(mode="dark", background_style="aurora")["products"] == 0


def test_the_page_draws_the_products_staggered_under_the_title():
    js = compositor_page.PAGE_JS
    assert "const products = brandCard ? buildProducts(card, maxW) : [];" in js
    assert "setAsset(img, `product/${i}`)" in js
    # About 4.5 % of a landscape frame's height each, one after the other.
    assert "S.H * (S.H > S.W ? 0.032 : 0.045)" in js
    assert "i * PRODUCT_STAGGER * T" in js
    # The check waits for the last product before it measures the card.
    assert "products.length ? after + (0.85 + (products.length - 1) * PRODUCT_STAGGER) * T : 0" in js
    assert ".products img" in compositor_page.PAGE_CSS


def _motion(composition: str, **extra) -> object:
    return parse_video_spec(
        {"title": "T", "scenes": [{"type": "motion", "composition": composition, "title": "Meet *XTM One*", **extra}]}
    ).scenes[0]


@pytest.mark.parametrize("size", [(1920, 1080), (1080, 1920)])
def test_a_kinetic_title_with_the_logo_opens_at_the_brand_s_level(size):
    tokens = motion_design.resolve_motion({"personality": "calm"})
    frame = motion_design.Frame(*size)
    drawn = motion_design.compose(
        _motion("kinetic_title", show_logo=True), tokens, frame=frame, theme={"logo": True}, length=5
    )
    by_id = {element["id"]: element for element in drawn["elements"]}
    # The logo at a fifth of a landscape frame's width, more in portrait.
    assert by_id["logo"]["w"] >= (0.36 if frame.portrait else 0.18)
    # No tiles around the words.
    assert not any(element["id"].startswith("tile-") for element in drawn["elements"])
    # The accent word swept even when the personality does not sweep it.
    assert by_id["title"]["loop"]["preset"] == "shimmer"


def test_a_kinetic_title_without_the_logo_stays_plain():
    tokens = motion_design.resolve_motion({"personality": "calm"})
    drawn = motion_design.compose(
        _motion("kinetic_title"), tokens, frame=motion_design.Frame(1920, 1080), theme={"logo": True}, length=5
    )
    assert not any(element["id"].startswith("tile-") or element["id"] == "logo" for element in drawn["elements"])


def test_a_logo_reveal_draws_no_tiles():
    drawn = motion_design.compose(
        _motion("logo_reveal"),
        motion_design.resolve_motion(None),
        frame=motion_design.Frame(1920, 1080),
        theme={"logo": True},
        length=4,
    )
    assert not any(element["id"].startswith("tile-") for element in drawn["elements"])
    assert any(element["id"] == "logo" for element in drawn["elements"])


# ── Retest of 2 Dec 2026 (#3385 reopened): logo before the headline, the accent swept ──


def test_the_card_starts_its_kicker_and_headline_once_the_logo_is_in():
    js = compositor_page.PAGE_JS
    # One start for the logo, and the words wait for the end of its reveal.
    assert "const lead = logo ? CARD_LOGO_AT * T + logoSeconds + CARD_LOGO_SETTLE : 0;" in js
    assert "const kickerAt = logo ? lead : 0.12 * T, titleAt = logo ? lead + 0.1 * T : 0.22 * T;" in js
    assert "drawLogo(logo, cm.logo, prog(t, CARD_LOGO_AT * T, logoSeconds), E, P)" in js
    assert "prog(t, titleAt + i * ti.stagger, ti.duration)" in js
    assert "E(prog(t, kickerAt, 0.55 * T))" in js
    # The old shared start (headline at 0.22 T beside a logo still being drawn) is gone.
    assert "prog(t, 0.22 * T + i * ti.stagger" not in js


@pytest.mark.parametrize("size", [(1920, 1080), (1080, 1920)])
@pytest.mark.parametrize("align", ["center", "left"])
@pytest.mark.parametrize("personality", ["precise", "calm", "cinematic"])
def test_a_kinetic_title_writes_nothing_before_its_logo_is_in(size, align, personality):
    tokens = motion_design.resolve_motion({"personality": personality, "logo": "mask"})
    drawn = motion_design.compose(
        _motion("kinetic_title", show_logo=True, kicker="Filigran", align=align),
        tokens,
        frame=motion_design.Frame(*size),
        theme={"logo": True},
        length=5,
    )
    by_id = {element["id"]: element for element in drawn["elements"]}
    logo_in = by_id["logo"]["enter"]["at"] + by_id["logo"]["enter"]["duration"]
    assert by_id["kicker"]["enter"]["at"] >= logo_in - 1e-6
    assert by_id["title"]["enter"]["at"] > logo_in


def test_a_kinetic_title_without_the_logo_keeps_its_timing():
    tokens = motion_design.resolve_motion({"personality": "precise"})
    drawn = motion_design.compose(
        _motion("kinetic_title"), tokens, frame=motion_design.Frame(1920, 1080), theme={"logo": True}, length=5
    )
    title = next(element for element in drawn["elements"] if element["id"] == "title")
    assert title["enter"]["at"] == round(0.22 * tokens["time"], 4)


def test_a_logo_reveal_sweeps_its_tagline_accent():
    drawn = motion_design.compose(
        _motion("logo_reveal"),
        motion_design.resolve_motion({"personality": "calm"}),
        frame=motion_design.Frame(1920, 1080),
        theme={"logo": True},
        length=4,
    )
    tagline = next(element for element in drawn["elements"] if element["id"] == "tagline")
    assert tagline["loop"]["preset"] == "shimmer"
    assert tagline["loop"]["at"] > tagline["enter"]["at"]


def test_the_shimmer_crosses_an_accent_word_drawn_in_its_own_colour():
    js = compositor_page.PAGE_JS
    # An accent word (`.hl`) paints var(--accent) over the span: the light is painted through its own glyphs.
    assert "function sweepAccent(word, on, x, strength)" in js
    assert "for (const w of it.textSpan.querySelectorAll('.hl')) sweepAccent(w, on, x, strength);" in js
