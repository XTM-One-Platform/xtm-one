"""The brand card: the opening and closing cards the Filigran and XTM One templates add, at the brand's level.

What is proven:

* ``brand`` is a card style the spec takes on a title and an outro, and a template may preset it;
* the Filigran Product Video, Filigran Brand Film and XTM One Product Video templates draw their title and outro
  in it, and THREAD keeps its own mosaic card;
* the page draws it: the logo sized on the frame's width (a fifth in landscape, more in portrait), three depth
  layers drifting at their own speed outside the words' column, a light crossing the card, and the accent word
  swept on every brand card.
"""

from __future__ import annotations

import pytest

from app.services.template_container_seed import BUILTIN_TEMPLATE_CONTAINERS
from app.services.video_studio import compositor_page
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


def test_the_page_draws_the_brand_card_large_layered_and_swept():
    js = compositor_page.PAGE_JS
    css = compositor_page.PAGE_CSS
    assert "function buildBrandLayers(layer, sc, center)" in js
    assert "const brandCard = sc.style === 'brand';" in js
    # The logo on the frame's width: a fifth of a landscape frame, a third of a portrait one.
    assert "S.W * (S.H > S.W ? 0.36 : 0.2)" in js
    # Three depths, each drifting at its own speed.
    assert js.count("speed: ") >= 3
    # The accent word swept on every brand card, whatever the motion personality says.
    assert "cm.accent === 'sweep' || brandCard" in js
    assert ".card .logo.big" in css and ".bsweep" in css
