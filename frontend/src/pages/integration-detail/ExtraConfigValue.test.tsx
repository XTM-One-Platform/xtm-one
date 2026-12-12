// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "@/testing/providers";
import type { ManagedWebhook } from "@/types";
import { ExtraConfigField } from "./ExtraConfigValue";
import { humanizeConfigKey, isEmptyConfigValue } from "./extra-config-value";

vi.mock("@/hooks/api/useAssignmentApi", () => ({
  useAssignment: (id: string) =>
    id === "a-gone" ? { data: undefined, isError: true } : { data: { id, name: "Triage Dependabot alerts" }, isError: false },
}));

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
  it("lists a repository webhook with its events as words, its hook id and its URL, never JSON", () => {
    const { container } = renderWithProviders(<ExtraConfigField configKey="managed_webhooks" value={[hook()]} eventLabels={labels} />);
    expect(screen.getByText("Managed webhooks")).toBeTruthy();
    expect(screen.queryByText("managed_webhooks")).toBeNull();
    expect(screen.getByTestId("managed-webhook-target").textContent).toBe("acme/api");
    const events = screen.getAllByTestId("managed-webhook-event").map((e) => e.textContent);
    expect(events).toEqual(["Dependabot alert", "Code scanning alert"]);
    expect(screen.getByTestId("managed-webhook-feeds").textContent).toBe("Integration");
    expect(screen.getByText("GitHub hook 581234")).toBeTruthy();
    expect(screen.getByText("https://one.example/api/v1/webhooks/github/int-1")).toBeTruthy();
    expect(screen.queryByText("Organization")).toBeNull();
    expect(container.textContent).not.toContain("{");
    expect(container.textContent).not.toContain("hook_id");
  });

  it("marks an organization webhook with its chip", () => {
    renderWithProviders(<ExtraConfigField configKey="managed_webhooks" value={[hook({ repo: "acme-labs", org: true })]} />);
    expect(screen.getByTestId("managed-webhook-target").textContent).toBe("acme-labs");
    expect(screen.getByText("Organization")).toBeTruthy();
  });

  it("names the assignment a per-assignment webhook feeds, and a deleted one", () => {
    renderWithProviders(
      <ExtraConfigField
        configKey="managed_webhooks"
        value={[hook({ hook_id: 1, target: "assignment", assignment_id: "a-1" }), hook({ hook_id: 2, target: "assignment", assignment_id: "a-gone" })]}
      />,
    );
    expect(screen.getAllByTestId("managed-webhook-feeds").map((e) => e.textContent)).toEqual(["Assignment", "Assignment"]);
    expect(screen.getByTestId("managed-webhook-assignment").textContent).toBe("Triage Dependabot alerts");
    expect(screen.getByText("Deleted assignment")).toBeTruthy();
  });

  it("renders nothing, label included, for an empty list", () => {
    const { container } = renderWithProviders(<ExtraConfigField configKey="managed_webhooks" value={[]} />);
    expect(container.textContent).toBe("");
  });

  it("translates the label and the catalog event labels", () => {
    renderWithProviders(<ExtraConfigField configKey="managed_webhooks" value={[hook()]} eventLabels={labels} />, { locale: "fr-fr" });
    expect(screen.getByText("Webhooks gérés")).toBeTruthy();
  });
});

describe("ExtraConfigField generic fallback", () => {
  it("never stringifies an array of objects, and humanises an unknown key", () => {
    const { container } = renderWithProviders(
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
