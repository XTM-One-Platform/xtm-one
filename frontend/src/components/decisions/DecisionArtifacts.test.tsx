// The decision card reads its context as one Markdown document and shows each drafted rule it
// approves as an artifact (#5742): title, technique, language, code with its indentation, copy and
// download.

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";

import { artifactFileName, DecisionArtifacts } from "@/components/decisions/DecisionArtifacts";
import { contextMarkdown, DecisionCard } from "@/components/decisions/DecisionCard";
import { workItemDecisionView } from "@/components/work-items/WorkItemDecisionCard";
import { renderWithProviders } from "@/testing/providers";
import type { DecisionArtifact, WorkItem } from "@/types";

const t = (s: string) => s;
const KQL = 'DeviceProcessEvents\n| where FileName =~ "nmap.exe"\n|   project Timestamp, DeviceName';
const RULE: DecisionArtifact = { key: "", title: "Production change: T1046", technique: "T1046", language: "kql", code: KQL };

afterEach(cleanup);

describe("decision context as one Markdown document", () => {
  it("keeps a string whole and joins a list of lines as paragraphs", () => {
    const text = "Why:\n\n- first\n- second\n\n```kql\nDeviceProcessEvents\n|   project A\n```";
    expect(contextMarkdown(text)).toBe(text);
    // Two plain prose lines stay two paragraphs, as before; a fence keeps its lines whole.
    expect(contextMarkdown("one\ntwo")).toBe("one\n\ntwo");
    expect(contextMarkdown("```\na\nb\n```")).toBe("```\na\nb\n```");
    expect(contextMarkdown(["  a ", "", "b"])).toBe("a\n\nb");
    expect(contextMarkdown("  \n ")).toBe("");
    expect(contextMarkdown(null)).toBe("");
  });

  it("renders a fenced KQL block as code with its indentation and a bullet list as a list", () => {
    const item = {
      id: "w1",
      title: "T",
      ask: {
        question: "Deploy the rule?",
        options: [],
        context: "Short.",
        context_full: "Two checks:\n\n- the rule compiles\n- it fires on the test\n\n```kql\nDeviceProcessEvents\n|   project Timestamp\n```",
      },
    } as unknown as WorkItem;
    renderWithProviders(<DecisionCard view={workItemDecisionView(item, t)} canAnswer onAnswer={vi.fn()} testId="md" />);
    const full = screen.getByTestId("md-full-context");
    expect(full.querySelectorAll("li")).toHaveLength(2);
    // The fence is one code block (ChatMarkdown's), its indentation kept.
    expect(full.querySelectorAll("[data-testid='chat-code-block']")).toHaveLength(1);
    expect(full.textContent).toContain("|   project Timestamp");
    expect(full.textContent).toContain("DeviceProcessEvents");
  });
});

describe("a stored ask context with Markdown", () => {
  it("renders the nested list nested and the fence line with its indentation", () => {
    // The context as the backend stores it since #5742 (decision_ask._context_text keeps it as written).
    const stored = "Two hosts:\n- the DMZ web server\n  - including the backup copy\n- the jump host\n\nThe query:\n```kql\nDeviceNetworkEvents\n    by DeviceId, RemotePort\n```";
    const item = { id: "w4", title: "T", ask: { question: "Apply?", options: [], context: stored } } as unknown as WorkItem;
    renderWithProviders(<DecisionCard view={workItemDecisionView(item, t)} canAnswer onAnswer={vi.fn()} testId="st" />);
    const context = screen.getByTestId("st-context");
    expect(context.querySelectorAll("ul ul li")).toHaveLength(1);
    expect(context.querySelectorAll("[data-testid='chat-code-block']")).toHaveLength(1);
    expect(screen.getByTestId("chat-code-block-code").textContent).toContain("    by DeviceId, RemotePort");
    expect(screen.getByText("The query:").closest("li")).toBeNull();
  });
});

describe("drafted rules as artifacts", () => {
  it("names the file after the rule and its language", () => {
    expect(artifactFileName(RULE)).toBe("production-change-t1046-kql.kql");
    expect(artifactFileName({ key: "k", title: "", technique: "T1059", language: "sigma", code: "x" })).toBe("t1059-sigma.yml");
    expect(artifactFileName({ key: "k", title: "", code: "x" })).toBe("drafted-rule.txt");
    // A long title is cut, never the language.
    const long = artifactFileName({ key: "k", title: "Network service discovery on the DMZ segment with a deliberately long rule title", language: "kql", code: "x" });
    expect(long.endsWith("-kql.kql")).toBe(true);
    expect(long.length).toBeLessThanOrEqual(80 + ".kql".length);
  });

  it("shows one artifact per draft with title, technique, language, code, copy and download", async () => {
    const writeText = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const second: DecisionArtifact = { key: "gap:T1059", title: "Gap T1059", technique: "T1059", language: "sigma", code: "title: x\n  detection: y" };
    renderWithProviders(<DecisionArtifacts artifacts={[RULE, second]} testId="ar" />);
    expect(screen.getByTestId("ar-0-title").textContent).toBe("Production change: T1046");
    expect(screen.getByTestId("ar-0-technique").textContent).toBe("T1046");
    expect(screen.getByTestId("ar-0-language").textContent).toBe("kql");
    expect(screen.getByTestId("ar-0-code").textContent).toBe(KQL);
    expect(screen.getByTestId("ar-1-code").textContent).toBe("title: x\n  detection: y");
    expect(screen.getByTestId("ar-1-download").getAttribute("aria-label")).toContain("gap-t1059-sigma.yml");
    fireEvent.click(screen.getByTestId("ar-0-copy"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(KQL));
  });

  it("shows nothing when the decision drafts no rule, and the card renders unchanged", () => {
    renderWithProviders(<DecisionArtifacts artifacts={[]} testId="none" />);
    expect(screen.queryByTestId("none")).toBeNull();
    const item = { id: "w2", title: "T", ask: { question: "Ship?", options: [], context: "line 1\nline 2" } } as unknown as WorkItem;
    renderWithProviders(<DecisionCard view={workItemDecisionView(item, t)} canAnswer onAnswer={vi.fn()} testId="old" />);
    expect(screen.queryByTestId("old-artifacts")).toBeNull();
    expect(screen.getByTestId("old-context").textContent).toContain("line 2");
  });

  it("reads the work item's artifacts onto its card", () => {
    const item = {
      id: "w3",
      title: "Production change",
      ask: { question: "Deploy?", options: [], context: "Drafted text of this change (kql T1046): shown as an artifact on this card." },
      decision_artifacts: [RULE],
    } as unknown as WorkItem;
    renderWithProviders(<DecisionCard view={workItemDecisionView(item, t)} canAnswer onAnswer={vi.fn()} testId="wi" />);
    expect(screen.getByTestId("wi-artifacts-0-code").textContent).toBe(KQL);
    expect(screen.getByTestId("wi-context").textContent).not.toContain("nmap.exe");
  });
});
