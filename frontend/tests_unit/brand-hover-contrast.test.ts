// @vitest-environment node
import { readFile } from "node:fs/promises";
import path from "node:path";
import { describe, it, expect } from "vitest";

/**
 * A hovered link and a hovered primary button read at AA in both themes and both product modes.
 *
 * The design system paints both from one token, `--color-filigran-brand-tertiary`: the text of a
 * hovered `Link` (`hover:text-filigran-brand-tertiary`) and the surface of a hovered or pressed
 * primary `Button` (`hover:bg-filigran-brand-tertiary`, under `--text-negative-primary`).
 * index.css repoints that token in XTM One mode, on the page and on each subtree that carries a
 * `dark` or `light` class of its own (the deck stage, the flow canvas), and corrects the dark step
 * of Copilot mode. This test reads the steps index.css chose and the library's own tokens, then
 * computes the link on the elevation surfaces and the button's label on the hovered fill.
 *
 * The icon of a tertiary button is held beside it, on a dark subtree of a light page: its token,
 * `--icon-highlight`, is declared by the library on `:root` only and inherited as a value. The
 * `--text-input-*` family, which paints menu rows and fields, has the same shape.
 */

const FRONTEND = path.resolve(__dirname, "..");
const APP_CSS = path.join(FRONTEND, "src/index.css");
const DIST = path.join(FRONTEND, "node_modules/@filigran/design-system/dist");

type Rgb = [number, number, number];
type Scope = Record<string, string>;
type Rule = { selectors: string[]; scope: Scope };

const TOKEN = "color-filigran-brand-tertiary";
const PAGE_DARK = '.dark[data-theme="xtm-one"]';
const PAGE_LIGHT = '.light[data-theme="xtm-one"]';
const STAGE_DARK = ':where([data-theme="xtm-one"]) [data-mode="dark"].dark';
const FLOW_DARK = ':where([data-theme="xtm-one"]) .react-flow.dark';
const FLOW_LIGHT = ':where([data-theme="xtm-one"]) .react-flow.light';

/** The flat rules of a stylesheet that declare custom properties, comments left out. */
function rules(css: string): Rule[] {
  return [...css.replace(/\/\*[\s\S]*?\*\//g, "").matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, selectors, body]) => ({
    selectors: selectors.split(",").map((selector) => selector.trim()),
    scope: Object.fromEntries([...body.matchAll(/--([\w-]+):\s*([^;]+);/g)].map(([, name, value]) => [name, value.trim()])),
  }));
}

/** Every declaration made on exactly `selector`, in source order. */
function declared(sheet: Rule[], selector: string): Scope {
  return Object.assign({}, ...sheet.filter((rule) => rule.selectors.includes(selector)).map((rule) => rule.scope));
}

function resolve(value: string, scope: Scope): Rgb {
  const variable = value.match(/^var\(--([\w-]+)\)$/);
  if (variable) {
    expect(scope[variable[1]], `--${variable[1]} is not declared`).toBeDefined();
    return resolve(scope[variable[1]], scope);
  }
  expect(value, "a plain colour").toMatch(/^#[0-9a-fA-F]{6}$/);
  return [1, 3, 5].map((i) => parseInt(value.slice(i, i + 2), 16)) as Rgb;
}

function luminance([r, g, b]: Rgb): number {
  const linear = (c: number) => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b);
}

function contrast(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

async function sheets() {
  const theme = await readFile(path.join(DIST, "tokens/theme.css"), "utf8");
  const primitives: Scope = Object.fromEntries(
    [...theme.matchAll(/--([a-z]+-\d+):\s*(#[0-9a-fA-F]{6})/g)].map(([, name, value]) => [name, value]),
  );
  return { primitives, library: rules(theme), app: rules(await readFile(APP_CSS, "utf8")) };
}

/** The tokens a surface reads: the library's set for its mode, then what index.css declares on it. */
async function scopeOf(mode: "dark" | "light", hosts: string[]): Promise<Scope> {
  const { primitives, library, app } = await sheets();
  return Object.assign(
    {},
    primitives,
    declared(library, ":root"),
    declared(library, `.${mode}`),
    ...hosts.map((selector) => declared(app, selector)),
  );
}

const SURFACES = [0, 1, 2, 3].map((layer) => `var(--bg-elevation-default-layer-${layer})`);

/** `surfaces`: where the hovered link is held, every elevation layer unless said otherwise. */
type Place = { name: string; mode: "dark" | "light"; hosts: string[]; step?: string; surfaces?: string[] };

const PLACES: Place[] = [
  // Copilot's dark step (blue-600) reads at 3.8:1 on layer 3, so it is held on layers 0 to 2 only.
  { name: "Copilot, dark", mode: "dark", hosts: [".dark"], surfaces: SURFACES.slice(0, 3) },
  { name: "Copilot, light", mode: "light", hosts: [".light"] },
  { name: "XTM One, dark", mode: "dark", hosts: [".dark", PAGE_DARK], step: "purple-200" },
  { name: "XTM One, light", mode: "light", hosts: [".light", PAGE_LIGHT], step: "purple-700" },
  { name: "XTM One, presented deck", mode: "dark", hosts: [".dark", STAGE_DARK], step: "purple-200" },
  { name: "XTM One, dark flow canvas", mode: "dark", hosts: [".dark", FLOW_DARK], step: "purple-200" },
  { name: "XTM One, light flow canvas", mode: "light", hosts: [".light", FLOW_LIGHT], step: "purple-700" },
];

describe("the hover step of links and primary buttons", () => {
  it("is what the library paints a hovered link and a hovered primary button with", async () => {
    const link = await readFile(path.join(DIST, "components/link/Link.mjs"), "utf8");
    const button = await readFile(path.join(DIST, "components/button/Button.mjs"), "utf8");
    expect(link).toContain("hover:text-filigran-brand-tertiary");
    expect(button).toMatch(/text-negative-primary hover:bg-filigran-brand-tertiary/);
  });

  it("is never the library's ia-tertiary, near white in light and too dark in dark", async () => {
    const { app } = await sheets();
    const values = app.map((rule) => rule.scope[TOKEN]).filter(Boolean);
    expect(values.length).toBeGreaterThan(0);
    expect(values).not.toContain("var(--color-filigran-ia-tertiary)");
  });

  for (const { name, mode, hosts, step, surfaces = SURFACES } of PLACES) {
    it(`reads at AA (${name})`, async () => {
      const scope = await scopeOf(mode, hosts);
      if (step) expect(scope[TOKEN], `the step of ${name}`).toBe(`var(--${step})`);
      const hover = resolve(`var(--${TOKEN})`, scope);
      for (const surface of surfaces) {
        expect(contrast(hover, resolve(surface, scope)), `hovered link on ${surface}`).toBeGreaterThanOrEqual(4.5);
      }
      const label = resolve("var(--text-negative-primary)", scope);
      expect(contrast(label, hover), "label of the hovered primary button").toBeGreaterThanOrEqual(4.5);
    });
  }
});

describe("the highlight icon on a dark subtree of a light page", () => {
  const ICON = "icon-highlight";
  const FORCED_DARK = '[data-mode="dark"]';
  const PRODUCTS = [
    { name: "Copilot", page: [".light"], subtree: [".dark", FORCED_DARK] },
    {
      name: "XTM One",
      page: [".light", '[data-theme="xtm-one"]', PAGE_LIGHT],
      subtree: [".dark", FORCED_DARK, `:where([data-theme="xtm-one"]) ${FORCED_DARK}`, STAGE_DARK],
    },
  ];

  for (const { name, page, subtree } of PRODUCTS) {
    it(`is the subtree's own brand colour, at 3:1 or more (${name})`, async () => {
      const { library, app } = await sheets();
      // The page resolves the token; the subtree inherits that colour unless it declares the token itself.
      const onPage = await scopeOf("light", page);
      const inherited = resolve(`var(--${ICON})`, onPage);
      const own = Object.assign({}, declared(library, ".dark"), ...subtree.map((selector) => declared(app, selector)))[ICON];
      const scope = await scopeOf("dark", subtree);
      const icon = own ? resolve(own, scope) : inherited;

      expect(icon).toEqual(resolve("var(--color-filigran-brand-primary)", scope));
      for (const surface of ["#000000", ...SURFACES]) {
        expect(contrast(icon, resolve(surface, scope)), `icon on ${surface}`).toBeGreaterThanOrEqual(3);
      }
    });
  }

  it("has the menu rows and field text of its own mode", async () => {
    const { library, app } = await sheets();
    const own = declared(app, FORCED_DARK);
    const scope = await scopeOf("dark", [".dark", FORCED_DARK]);
    const root = declared(library, ":root");
    for (const role of ["label", "value", "placeholder", "helper", "disabled"]) {
      const token = `text-input-${role}`;
      expect(own[token], `--${token} follows the library's own alias`).toBe(root[token]);
    }
    const row = resolve(own["text-input-value"], scope);
    for (const layer of [0, 1, 2, 3]) {
      const panel = resolve(`var(--bg-elevation-highlight-layer-${layer})`, scope);
      expect(contrast(row, panel), `menu row on layer ${layer}`).toBeGreaterThanOrEqual(4.5);
    }
  });

  // The library resolves `--bg-elevation-highlight`, the panel under a menu row, on a `layer-*` class.
  // Without one, the panel keeps the light page's surface under the dark set's near-white text.
  for (const [file, host] of [
    ["components/presentation/DeckStage.tsx", /"dark layer-0"/],
    ["pages/PresentationAudience.tsx", /deck-audience dark layer-0\b/],
    ["components/video-studio/CinemaPlayer.tsx", /cinema-player dark layer-0\b/],
    ["components/custom-dashboard/CustomDashboardView.tsx", /theme && \[theme, "layer-0 /],
  ] as const) {
    it(`resolves its surfaces on the host itself (${file})`, async () => {
      expect(await readFile(path.join(FRONTEND, "src", file), "utf8")).toMatch(host);
    });
  }
});
