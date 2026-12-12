// @vitest-environment node
import { readFile } from "node:fs/promises";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * Every list of managed GitHub webhooks draws its rows with the shared ManagedWebhookRow (UX round 1 B4 of #2988,
 * #2962): the CTEM signal sources and Integrations > GitHub > Webhooks carried two row markups that already drew
 * differently (one a hover-only trash icon, the other labelled buttons that wrapped at 1080). Static, like the other
 * design-system guards.
 */

const SRC = path.resolve(__dirname, "../src");
const USERS = [
  "pages/xtm-one/ctem/loop/GitHubWebhookTargets.tsx",
  "pages/integration-detail/WebhooksCard.tsx",
  // Integrations > Configuration card, read-only where the Webhooks card does not list them (UX round 1 B1 on #5214).
  "pages/integration-detail/ExtraConfigValue.tsx",
];

describe("managed GitHub webhook rows", () => {
  it.each(USERS)("%s draws its rows with ManagedWebhookRow", async (file) => {
    const source = await readFile(path.join(SRC, file), "utf8");
    expect(source).toContain('from "@/components/integrations/ManagedWebhookRow"');
    expect(source).toContain("<ManagedWebhookRow");
  });

  it("the row never wraps and keeps every action reachable by name", async () => {
    const source = await readFile(path.join(SRC, "components/integrations/ManagedWebhookRow.tsx"), "utf8");
    expect(source).not.toContain("flex-wrap");
    expect(source).toContain('t_i18n("Remove {name}", { name: hook.repo })');
    expect(source).not.toContain("group-hover:opacity-100");
  });

  it("the row carries its own text size, so every list renders it at one size (UX round 2 B5)", async () => {
    const source = await readFile(path.join(SRC, "components/integrations/ManagedWebhookRow.tsx"), "utf8");
    expect(source).toMatch(/<li className="[^"]*\bcontent-compact\b[^"]*"/);
  });

  it("the name has priority over the meta: the meta is capped, the name group keeps a floor and clips (UX round 3 B6)", async () => {
    const source = await readFile(path.join(SRC, "components/integrations/ManagedWebhookRow.tsx"), "utf8");
    expect(source).toMatch(/"min-w-0 max-w-\[35%\] truncate"[\s\S]*data-testid="managed-webhook-meta"/);
    expect(source).toMatch(/<Tip content=\{meta\}>/);
    expect(source).toMatch(/className="[^"]*\bmin-w-\[30%\][^"]*\boverflow-hidden\b[^"]*" data-testid="managed-webhook-name-group"/);
  });

  it("the clipping name group leaves room for the name's focus ring (UX round 4 B7)", async () => {
    const source = await readFile(path.join(SRC, "components/integrations/ManagedWebhookRow.tsx"), "utf8");
    const group = source.match(/className="([^"]*)" data-testid="managed-webhook-name-group"/)?.[1].split(" ") ?? [];
    // ring-2 + ring-offset-2 = 4 px outside the name: the group pads 4 px (p-1) and cancels it in the layout (-m-1).
    expect(group).toContain("p-1");
    expect(group).toContain("-m-1");
    expect(source).toMatch(/data-testid="managed-webhook-name-group"[\s\S]*TIP_WRAP_FOCUS_RING[\s\S]*data-testid="managed-webhook-name"/);
  });
});
