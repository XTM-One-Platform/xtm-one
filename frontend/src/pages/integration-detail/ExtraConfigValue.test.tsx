// @vitest-environment jsdom
import type { ReactElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { renderWithProviders, type RenderWithProvidersOptions } from "@/testing/providers";
import type { ManagedWebhook } from "@/types";
import { ExtraConfigField } from "./ExtraConfigValue";
import { humanizeConfigKey, isEmptyConfigValue } from "./extra-config-value";

vi.mock("@/hooks/api/useAssignmentApi", () => ({
  useAssignment: (id: string) =>
    id === "a-gone" ? { data: undefined, isError: true } : { data: { id, name: "Triage Dependabot alerts" }, isError: false },
}));

const renderField = (ui: ReactElement, options?: RenderWithProvidersOptions) =>
  renderWithProviders(<MemoryRouter>{ui}</MemoryRouter>, options);

const hook = (over: Partial<ManagedWebhook> = {}): ManagedWebhook => ({
  hook_id: 581234,
  repo: "acme/api",
  events: ["dependabot_alert", "code_scanning_alert"],
  target: "integration",
  assignment_id: null,
  webhook_url: "https://one.example/api/v1/webhooks/github/int-1",
  created_at: "2026-12-01T10:00:00Z",
  ...over,
});

const labels = { dependabot_alert: "Dependabot alert" };

describe("ExtraConfigField managed_webhooks", () => {
  it("lists a repository webhook with the shared read-only row: events as words, never JSON, no hook id line", () => {
    const { container } = renderField(<ExtraConfigField configKey="managed_webhooks" value={[hook()]} eventLabels={labels} />);
    expect(screen.getByText("Managed webhooks")).toBeTruthy();
    expect(screen.queryByText("managed_webhooks")).toBeNull();
    expect(screen.getAllByTestId("managed-webhook-row")).toHaveLength(1);
    expect(screen.getByTestId("managed-webhook-name").textContent).toBe("acme/api");
    const meta = screen.getByTestId("managed-webhook-meta").textContent ?? "";
    expect(meta.startsWith("Dependabot alert, Code scanning alert · Integration · ")).toBe(true);
    expect(screen.getByTestId("managed-webhook-open").getAttribute("href")).toBe("https://github.com/acme/api/settings/hooks/581234");
    expect(screen.queryByTestId("managed-webhook-remove")).toBeNull();
    expect(screen.queryByTestId("managed-webhook-item")).toBeNull();
    expect(container.textContent).not.toContain("581234");
    expect(container.textContent).not.toContain("{");
    expect(container.textContent).not.toContain("hook_id");
  });

  it("marks an organization webhook as one and links its organization settings", () => {
    renderField(<ExtraConfigField configKey="managed_webhooks" value={[hook({ repo: "acme-labs", org: true })]} />);
    expect(screen.getByTestId("managed-webhook-name").textContent).toBe("acme-labs");
    expect(screen.getByText("Organization")).toBeTruthy();
    expect(screen.getByTestId("managed-webhook-open").getAttribute("href")).toBe("https://github.com/organizations/acme-labs/settings/hooks/581234");
  });

  it("names and links the assignment a per-assignment webhook feeds, and says what to do for a deleted one", () => {
    renderField(
      <ExtraConfigField
        configKey="managed_webhooks"
        value={[hook({ hook_id: 1, target: "assignment", assignment_id: "a-1" }), hook({ hook_id: 2, target: "assignment", assignment_id: "a-gone" })]}
      />,
    );
    for (const meta of screen.getAllByTestId("managed-webhook-meta")) expect(meta.textContent).toContain("Assignment");
    const link = screen.getByTestId("managed-webhook-assignment");
    expect(link.textContent).toBe("Triage Dependabot alerts");
    expect(link.getAttribute("href")).toBe("/agents/assignments/a-1");
    expect(screen.getByTestId("managed-webhook-assignment-deleted").textContent).toBe("Deleted assignment");
  });

  it("renders nothing, label included, for an empty list", () => {
    const { container } = renderField(<ExtraConfigField configKey="managed_webhooks" value={[]} />);
    expect(container.textContent).toBe("");
  });

  it("translates the label", () => {
    renderField(<ExtraConfigField configKey="managed_webhooks" value={[hook()]} eventLabels={labels} />, { locale: "fr-fr" });
    expect(screen.getByText("Webhooks gérés")).toBeTruthy();
  });
});

describe("ExtraConfigField generic fallback", () => {
  it("never stringifies an array of objects, and humanises an unknown key", () => {
    const { container } = renderField(
      <ExtraConfigField configKey="jira_sites" value={[{ site_url: "https://acme.atlassian.net", cloud_id: "c-1" }]} />,
    );
    expect(screen.getByText("Jira sites")).toBeTruthy();
    expect(screen.getByText("Site url")).toBeTruthy();
    expect(screen.getByText("https://acme.atlassian.net")).toBeTruthy();
    expect(screen.getByTestId("extra-config-records")).toBeTruthy();
    expect(container.textContent).not.toContain("{");
    expect(container.textContent).not.toContain("jira_sites");
  });

  it("reads an array of scalars as chips and a boolean as words", () => {
    renderWithProviders(
      <>
        <ExtraConfigField configKey="allowed_domains" value={["acme.com", "acme.io"]} />
        <ExtraConfigField configKey="verify_ssl" value={true} catalogLabel="Verify SSL" />
      </>,
    );
    expect(screen.getByTestId("extra-config-chips").textContent).toBe("acme.comacme.io");
    expect(screen.getByText("Verify SSL")).toBeTruthy();
    expect(screen.getByText("Yes")).toBeTruthy();
  });

  it("hides empty values", () => {
    const { container } = renderWithProviders(
      <>
        <ExtraConfigField configKey="a" value={null} />
        <ExtraConfigField configKey="b" value="" />
        <ExtraConfigField configKey="c" value={{}} />
      </>,
    );
    expect(container.textContent).toBe("");
  });
});

describe("helpers", () => {
  it("humanizeConfigKey", () => {
    expect(humanizeConfigKey("code_scanning_alert")).toBe("Code scanning alert");
    expect(humanizeConfigKey("baseUrl")).toBe("Base url");
  });
  it("isEmptyConfigValue", () => {
    expect(isEmptyConfigValue([null, ""])).toBe(true);
    expect(isEmptyConfigValue(false)).toBe(false);
    expect(isEmptyConfigValue(0)).toBe(false);
  });
});
