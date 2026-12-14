/**
 * Unit tests for the state of the Enterprise Edition card (#3595) - `yarn test:unit`.
 */

import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

import { CONNECTED_PRODUCT_IDENTIFIERS, connectedPlatforms, enterpriseEditionState, type EnterpriseEditionInput } from "./enterprise-edition.ts";

const license = (overrides: Partial<NonNullable<EnterpriseEditionInput["license"]>> = {}) => ({
  valid: true,
  expired: false,
  expiration_prevention: false,
  extra_expiration: false,
  extra_expiration_days: 0,
  license_source: "database" as const,
  ...overrides,
});

const input = (overrides: Partial<EnterpriseEditionInput> = {}): EnterpriseEditionInput => ({
  edition: "enterprise",
  license: license(),
  agenticSource: "xtm_license",
  hasDbLicense: true,
  hasEnvLicense: false,
  ...overrides,
});

const CASES: Array<{
  name: string;
  input: EnterpriseEditionInput;
  expected: Partial<ReturnType<typeof enterpriseEditionState>>;
}> = [
  {
    name: "Copilot mode (edition empty) has no card",
    input: input({ edition: "", license: null, hasDbLicense: false }),
    expected: { kind: "none", source: null },
  },
  {
    name: "a valid database license is Enterprise Edition, active",
    input: input(),
    expected: { kind: "enterprise_license", health: "active", source: "database", storedButInactive: false, envFailed: false },
  },
  {
    name: "a valid environment license names its source",
    input: input({ license: license({ license_source: "env_var" }), hasDbLicense: false, hasEnvLicense: true }),
    expected: { kind: "enterprise_license", health: "active", source: "env_var", envFailed: false },
  },
  {
    name: "a license that expires within three months is expiring",
    input: input({ license: license({ expiration_prevention: true }) }),
    expected: { kind: "enterprise_license", health: "expiring", graceDays: 0 },
  },
  {
    name: "an expired license inside its grace period is grace, with the days left",
    input: input({ license: license({ expired: true, extra_expiration: true, extra_expiration_days: 12 }) }),
    expected: { kind: "enterprise_license", health: "grace", graceDays: 12 },
  },
  {
    name: "a negative count of grace days reads as none left",
    input: input({ license: license({ expired: true, extra_expiration: true, extra_expiration_days: -3 }) }),
    expected: { health: "grace", graceDays: 0 },
  },
  {
    name: "an expired license with no grace left is not active",
    input: input({ license: license({ expired: true, extra_expiration: false }) }),
    expected: { kind: "enterprise_license", health: "not_active", graceDays: 0 },
  },
  {
    name: "a connected Enterprise Edition platform with no license of its own is Enterprise Edition, never Community",
    input: input({ license: null, agenticSource: "ee_platform", hasDbLicense: false }),
    expected: { kind: "ee_platform", health: "active", source: "ee_platform", storedButInactive: false },
  },
  {
    name: "a refused license does not hide the connected platform",
    input: input({ license: license({ valid: false }), agenticSource: "ee_platform", hasDbLicense: true }),
    expected: { kind: "ee_platform", source: "ee_platform", storedButInactive: true },
  },
  {
    name: "Community Edition is what the backend says, with no license",
    input: input({ edition: "community", license: null, agenticSource: "none", hasDbLicense: false }),
    expected: { kind: "community", health: "not_active", source: null, storedButInactive: false, envFailed: false },
  },
  {
    name: "a stored license that is not in force is flagged on Community Edition",
    input: input({ edition: "community", license: license({ valid: false }), agenticSource: "none" }),
    expected: { kind: "community", storedButInactive: true, envFailed: false },
  },
  {
    name: "an environment license that failed validation is flagged on Community Edition",
    input: input({ edition: "community", license: null, agenticSource: "none", hasDbLicense: false, hasEnvLicense: true }),
    expected: { kind: "community", storedButInactive: false, envFailed: true },
  },
  {
    name: "an Enterprise Edition the backend does not explain is shown as reported, claiming no source",
    input: input({ license: null, agenticSource: "none", hasDbLicense: false }),
    expected: { kind: "enterprise_license", health: "active", source: null },
  },
  {
    name: "a license with no source is shown with none",
    input: input({ license: license({ license_source: "none" }) }),
    expected: { kind: "enterprise_license", source: null },
  },
];

for (const { name, input: given, expected } of CASES) {
  test(name, () => {
    assert.deepEqual({ ...enterpriseEditionState(given) }, { ...enterpriseEditionState(given), ...expected });
  });
}

test("never reads Community Edition from a missing license: only the backend's edition decides", () => {
  for (const license_ of [null, license({ valid: false }), license()]) {
    for (const agenticSource of ["none", "ee_platform", "xtm_license"]) {
      const state = enterpriseEditionState(input({ edition: "enterprise", license: license_, agenticSource, hasDbLicense: false }));
      assert.notEqual(state.kind, "community");
      assert.notEqual(state.kind, "none");
    }
  }
});

test("ee_platform reads the same source as the included-allowance hook", () => {
  const hook = readFileSync(new URL("../hooks/useEnterpriseUpsell.ts", import.meta.url), "utf8");
  assert.match(hook, /source === "ee_platform"/, "useOnIncludedAllowance must keep keying on agentic_source ee_platform");
  const state = enterpriseEditionState(input({ license: null, agenticSource: "ee_platform", hasDbLicense: false }));
  assert.equal(state.kind, "ee_platform");
});

const registration = (overrides: Record<string, unknown> = {}) => ({
  id: "r1",
  platform_identifier: "opencti",
  platform_title: "OpenCTI",
  healthy: true,
  status: "active",
  ...overrides,
});

test("the connected platforms are the registered products, XTM Hub never among them", () => {
  const platforms = connectedPlatforms([
    registration(),
    registration({ id: "r2", platform_identifier: "openaev", platform_title: "OpenAEV", healthy: false }),
    registration({ id: "r3", platform_identifier: "opencrq", platform_title: "OpenCRQ" }),
    registration({ id: "r4", platform_identifier: "xtm_hub", platform_title: "XTM Hub" }),
  ]);
  assert.deepEqual(
    platforms.map((p) => [p.title, p.healthy]),
    [
      ["OpenCTI", true],
      ["OpenAEV", false],
      ["OpenCRQ", true],
    ],
  );
});

test("an unregistered platform is not connected, whatever its heartbeat says", () => {
  const platforms = connectedPlatforms([
    registration({ id: "r1", status: "unregistered", healthy: false }),
    registration({ id: "r2", platform_identifier: "openaev", platform_title: "OpenAEV" }),
  ]);
  assert.deepEqual(
    platforms.map((p) => p.title),
    ["OpenAEV"],
  );
});

test("the connected products are the backend's product platform identifiers", () => {
  const backend = readFileSync(new URL("../../../backend/app/api/v1/platform.py", import.meta.url), "utf8");
  const block = /PRODUCT_PLATFORM_IDENTIFIERS = frozenset\(\s*\{([^}]*)\}/.exec(backend);
  assert.ok(block, "PRODUCT_PLATFORM_IDENTIFIERS must stay a frozenset literal in platform.py");
  const backendIds = [...block[1].matchAll(/"([a-z]+)"/g)].map((m) => m[1]);
  // The backend no longer lists a former identifier (#5257). The frontend still reads
  // `openbas` as OpenAEV until its own readers are removed: that is the only extra entry.
  const served = [...CONNECTED_PRODUCT_IDENTIFIERS].filter((id) => id !== "openbas").sort();
  assert.deepEqual(served, [...backendIds].sort());
});

test("no registrations, no connected platforms", () => {
  assert.deepEqual(connectedPlatforms(undefined), []);
  assert.deepEqual(connectedPlatforms([]), []);
});
