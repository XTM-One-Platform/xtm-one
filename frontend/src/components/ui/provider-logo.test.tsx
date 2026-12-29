// SPDX-License-Identifier: Apache-2.0
// Every CTEM signal source names a provider with its own logo, never the Plug2 fallback (#2987).

import { existsSync, readFileSync, readdirSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";

import { BASE_PATH } from "@/lib/base-path";
import { INTEGRATION_PROVIDER_NAMES, PROVIDER_LOGOS } from "@/lib/constants";
import { ProviderLogo } from "./provider-logo";

const PUBLIC = resolve(process.cwd(), "public");
const BACKEND = resolve(process.cwd(), "../backend/app");
const SIGNAL_SOURCES = resolve(BACKEND, "services/ctem/signals/signal_sources.py");
const PROVIDERS = resolve(BACKEND, "integrations/providers");

/** The file a `PROVIDER_LOGOS` entry points at, under `public/`. */
function logoFile(src: string): string {
  return resolve(PUBLIC, `.${src.slice(BASE_PATH.length)}`);
}

/** The providers of the backend `PATH_SOURCES`: each provider package that declares sources, and XTM One's own platforms. */
function signalSourceProviders(): string[] {
  const declared = readdirSync(PROVIDERS, { recursive: true, encoding: "utf8" })
    .filter((file) => file.endsWith(".py"))
    .flatMap((file) => [...readFileSync(resolve(PROVIDERS, file), "utf8").matchAll(/^register_signal_sources\(\s*"([a-z0-9_]+)"/gm)])
    .map((m) => m[1]);
  const text = readFileSync(SIGNAL_SOURCES, "utf8");
  const own = [...text.matchAll(/Source\(\s*"([a-z0-9_]+)"/g)].map((m) => m[1]);
  const passes = [/^EVIDENCE_HEALTH_PROVIDERS: .* = \(([^)]*)\)/m, /^INVENTORY_PASS: .* = \(("[a-z0-9_]+")/m].flatMap((literal) => {
    const tuple = literal.exec(text);
    if (!tuple) throw new Error(`${literal.source} is no longer a literal tuple in ctem_signal_sources.py`);
    return [...tuple[1].matchAll(/"([a-z0-9_]+)"/g)].map((m) => m[1]);
  });
  return [...new Set([...declared, ...own, ...passes])].sort();
}

describe("provider logos", () => {
  it("reads the signal sources of every path, Aikido included", () => {
    const providers = signalSourceProviders();
    expect(providers).toEqual(expect.arrayContaining(["aikido", "github", "opencti", "openaev", "opencrq", "shodan", "gti", "wiz", "xtm_one"]));
  });

  it("gives every CTEM signal source provider a curated logo whose file exists", () => {
    const missing = signalSourceProviders().filter((p) => !PROVIDER_LOGOS[p] || !existsSync(logoFile(PROVIDER_LOGOS[p])));
    expect(missing).toEqual([]);
  });

  it("curates every named provider whose logo file exists", () => {
    const uncurated = Object.keys(INTEGRATION_PROVIDER_NAMES).filter(
      (p) => !PROVIDER_LOGOS[p] && existsSync(resolve(PUBLIC, "logos", `${p}.svg`)),
    );
    expect(uncurated).toEqual([]);
  });

  it("renders the Aikido mark, not the plug fallback", () => {
    const { container } = render(<ProviderLogo provider="aikido" className="size-4" decorative />);
    const img = container.querySelector("img");
    expect(img?.getAttribute("src")).toBe(`${BASE_PATH}/logos/aikido.svg`);
    expect(container.querySelector("svg")).toBeNull();
  });
});
