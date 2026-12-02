"""The brand card's tiles never stand over its words, in a real Chromium (#3385, reopened twice).

Each frame of a brand title or outro card is drawn by the compositor page itself, its logo and product marks
served late (decoded after the card is built, as a render's driver serves them), and read back: every tile of
the three depth layers the frame shows (far tiles, outlined squares, near tiles) must stand outside the box the
card draws (its logo, kicker, both headline lines with the accent word, its product marks) on every frame of the
scene, whatever its alignment and the frame's shape. The kicker's first pixel comes at least two frames after the
logo is final.

Skipped where Playwright's Chromium is not installed; the ``Browser tool (Chromium)`` CI job installs it and
sets ``REQUIRE_CHROMIUM=1``, which turns the skip into a failure.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from app.services.video_studio.themes import build_theme

pytestmark = pytest.mark.chromium

FPS = 30
LENGTH = 4.0

#: A wide wordmark (5:1), the shape a square stand-in measured wrong.
_LOGO = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="600" height="120" viewBox="0 0 600 120">'
    b'<rect width="600" height="120" rx="12" fill="#f5f7ff"/></svg>'
)
_MARK = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="320" height="80" viewBox="0 0 320 80">'
    b'<rect width="320" height="80" rx="8" fill="#9fb3ff"/></svg>'
)

_LONG = "Know every exposure across your *attack surface*"

#: name, frame, scene fields.
_CASES = [
    ("intro-16x9-centre-long", (1920, 1080), {"type": "title", "title": _LONG, "align": "center"}),
    (
        "intro-16x9-left-kicker",
        (1920, 1080),
        {"type": "title", "title": "Meet *XTM One*", "align": "left", "kicker": "XTM Platform"},
    ),
    (
        "intro-9x16-kicker",
        (1080, 1920),
        {"type": "title", "title": "Meet *XTM One*", "align": "center", "kicker": "XTM Platform"},
    ),
    ("outro-9x16", (1080, 1920), {"type": "outro", "title": "Know your *adversaries*", "url": "filigran.io"}),
    ("outro-16x9", (1920, 1080), {"type": "outro", "title": "Know your *adversaries*", "url": "filigran.io"}),
]


def _document(size: tuple[int, int], fields: dict) -> dict:
    width, height = size
    scene = {
        "id": "card",
        "transition_in": {"type": "cut", "duration": 0},
        "overlays": [],
        "start": 0,
        "end": LENGTH,
        "style": "brand",
        "show_logo": True,
        "kicker": None,
        **fields,
    }
    return {
        "version": 1,
        "width": width,
        "height": height,
        "fps": FPS,
        "duration": LENGTH,
        "frames": int(LENGTH * FPS),
        "fade_in": 0.0,
        "fade_out": 0.0,
        "theme": build_theme(mode="dark", background_style="aurora", has_logo=True, products=4),
        "captions": {"enabled": False, "style": "pill", "position": "bottom", "cues": []},
        "watermark": "none",
        "scenes": [scene],
    }


# What the frame draws: the card's box as drawn (every block, at its place this frame), the tiles shown and how
# far each enters it, the logo's state and the kicker's opacity.
_READ = """
() => {
  const layer = [...document.querySelectorAll('.layer')].find(n => n.style.display !== 'none' && n.querySelector('.card'));
  const card = layer.querySelector('.card');
  const rects = [];
  for (const child of card.children) {
    if (child.classList.contains('products')) { for (const img of child.children) rects.push(img.getBoundingClientRect()); continue; }
    if (child.tagName === 'IMG') { rects.push(child.getBoundingClientRect()); continue; }
    const walk = document.createTreeWalker(child, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    for (let t = walk.nextNode(); t; t = walk.nextNode()) {
      if (!t.textContent.trim()) continue;
      range.selectNodeContents(t);
      rects.push(...range.getClientRects());
    }
    for (const g of child.querySelectorAll('.grad')) rects.push(...g.getClientRects());
  }
  const ink = rects.filter(r => r.width >= 1 && r.height >= 1);
  const box = { x0: Math.min(...ink.map(r => r.left)), y0: Math.min(...ink.map(r => r.top)),
    x1: Math.max(...ink.map(r => r.right)), y1: Math.max(...ink.map(r => r.bottom)) };
  const hits = [];
  layer.querySelectorAll('.blayer').forEach((host, depth) => {
    for (const node of host.children) {
      if (parseFloat(getComputedStyle(node).opacity) <= 0.01) continue;
      const r = node.getBoundingClientRect();
      const w = Math.min(r.right, box.x1) - Math.max(r.left, box.x0), h = Math.min(r.bottom, box.y1) - Math.max(r.top, box.y0);
      if (w > 0.5 && h > 0.5) hits.push({ depth, kind: node.className, rect: [r.left, r.top, r.right, r.bottom].map(Math.round), inside: [Math.round(w), Math.round(h)] });
    }
  });
  const logo = card.querySelector('img.logo');
  const kicker = card.querySelector('.kicker');
  const tiles = layer.querySelectorAll('.blayer > *').length;
  return {
    box: [box.x0, box.y0, box.x1, box.y1].map(Math.round), hits, tiles,
    logo: logo ? { opacity: logo.style.opacity, transform: logo.style.transform, clip: logo.style.clipPath, h: logo.getBoundingClientRect().height } : null,
    kicker: kicker ? parseFloat(kicker.style.opacity || '0') : null,
  };
}
"""


async def _frames(document: dict) -> list[dict]:
    from playwright.async_api import async_playwright

    from app.services.builtin_tools.html_render import font_face_css
    from app.services.headless_render import RENDER_CHROMIUM_ARGS
    from app.services.video_studio.compositor_page import ORIGIN, page_html

    html = page_html(font_face_css()).encode("utf-8")
    index_url = f"{ORIGIN}/index.html"

    async def handle(route) -> None:
        url = route.request.url
        if url == index_url:
            await route.fulfill(status=200, body=html, content_type="text/html; charset=utf-8")
        elif url == f"{ORIGIN}/logo" or url.startswith(f"{ORIGIN}/product/"):
            # Served late: decoded after the card is built and measured.
            await asyncio.sleep(0.25)
            await route.fulfill(
                status=200, body=_LOGO if url.endswith("/logo") else _MARK, content_type="image/svg+xml"
            )
        else:
            await route.abort("blockedbyclient")

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True, args=list(RENDER_CHROMIUM_ARGS))
            try:
                context = await browser.new_context(viewport={"width": document["width"], "height": document["height"]})
                await context.route("**/*", handle)
                page = await context.new_page()
                await page.goto(index_url, wait_until="load")
                await page.evaluate("doc => window.__xtm.load(doc)", document)
                read = []
                for index in range(int(document["frames"])):
                    await page.evaluate("i => window.__xtm.render(i)", index)
                    read.append(await page.evaluate(_READ))
                return read
            finally:
                await browser.close()
    except Exception as exc:
        text = str(exc)
        if "Executable doesn't exist" not in text and "playwright install" not in text.lower():
            raise
        if os.environ.get("REQUIRE_CHROMIUM") == "1":
            pytest.fail(f"Playwright's Chromium is required here and is not installed: {exc}")
        pytest.skip("Playwright's Chromium is not installed (python -m playwright install chromium)")


def _logo_final(logo: dict | None) -> bool:
    if not logo or logo["opacity"] not in ("1", "") or logo["h"] < 1:
        return False
    transform = logo["transform"] or "none"
    settled = transform in ("none", "translateX(0px)", "translateY(0px)", "scale(1)")
    clip = logo["clip"] or "none"
    return settled and (clip == "none" or clip.startswith("inset(-10% 0% "))


@pytest.mark.parametrize(("name", "size", "fields"), _CASES, ids=[case[0] for case in _CASES])
async def test_no_tile_stands_over_the_brand_card_on_any_frame(name, size, fields):
    frames = await _frames(_document(size, fields))
    assert all(frame["tiles"] > 0 for frame in frames), f"{name}: the brand card drew no tile"
    over = {index: frame["hits"] for index, frame in enumerate(frames) if frame["hits"]}
    assert not over, (
        f"{name}: tiles inside the card's box {frames[min(over)]['box']} on {len(over)} frame(s), first {min(over)}: {over[min(over)]}"
    )


@pytest.mark.parametrize(
    ("name", "size", "fields"),
    [case for case in _CASES if case[2].get("kicker")],
    ids=[case[0] for case in _CASES if case[2].get("kicker")],
)
async def test_the_kicker_comes_two_frames_after_the_logo_is_final(name, size, fields):
    frames = await _frames(_document(size, fields))
    logo_final = next(index for index, frame in enumerate(frames) if _logo_final(frame["logo"]))
    kicker_first = next(index for index, frame in enumerate(frames) if (frame["kicker"] or 0) > 0)
    assert kicker_first - logo_final >= 2, (
        f"{name}: logo final on frame {logo_final}, kicker's first pixel on frame {kicker_first}"
    )
