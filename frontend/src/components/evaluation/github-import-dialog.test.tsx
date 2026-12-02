import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router-dom";

import { GitHubImportDialog } from "@/components/evaluation/github-import-dialog";
import { api } from "@/lib/api";
import { chatDraftStorageKey } from "@/lib/chat-launch";
import { CHAT_AUTOSEND_STORAGE_KEY, CHAT_GENERAL_AGENT_PARAM, CHAT_PENDING_AGENT_STORAGE_KEY } from "@/lib/constants";
import { renderWithProviders } from "@/testing/providers";
import type { GitHubTreeResponse } from "@/types";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const toolAgents = vi.hoisted(() => ({
  agents: [] as unknown[],
  generalAssistantOffered: true,
  linkedAgentId: null as string | null,
  none: false,
  resolving: false,
  defaultAgentId: null as string | null,
}));
vi.mock("@/hooks/useToolAgents", () => ({ useToolAgents: () => toolAgents }));

const platform = vi.hoisted(() => ({ codeInterpreter: true }));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useCodeInterpreterEnabled: () => platform.codeInterpreter,
}));

/**
 * Importing a dataset from GitHub (#3420): the dialog reads the repository at one
 * commit, shows its folders and license, then hands that commit to the assistant
 * carrying the import tools, which converts and imports it in the chat.
 */

const COMMIT = "0123456789abcdef0123456789abcdef01234567";

const TREE: GitHubTreeResponse = {
  repository: "Mhackiori/STIXnet",
  ref: "main",
  commit: COMMIT,
  default_branch: "main",
  license: null,
  truncated: false,
  files: [
    { path: "README.md", size: 1200 },
    { path: "data/reports/r1.txt", size: 4000 },
    { path: "data/reports/r2.txt", size: 4100 },
    { path: "data/labels.json", size: 900 },
    { path: "src/main.py", size: 300 },
  ],
};

function LocationProbe() {
  return <span data-testid="location">{useLocation().pathname}</span>;
}

function renderDialog(onClose = vi.fn()) {
  renderWithProviders(
    <MemoryRouter initialEntries={["/evaluations/datasets"]}>
      <GitHubImportDialog open onClose={onClose} />
      <LocationProbe />
    </MemoryRouter>,
  );
  return onClose;
}

beforeEach(() => {
  vi.mocked(api.get).mockReset().mockResolvedValue(TREE);
  sessionStorage.clear();
  toolAgents.generalAssistantOffered = true;
  toolAgents.defaultAgentId = null;
  platform.codeInterpreter = true;
});

describe("GitHubImportDialog", () => {
  it("reads the repository at a ref, warns of a missing license and hands the commit to the General Assistant", async () => {
    const user = userEvent.setup();
    const onClose = renderDialog();
    const convert = screen.getByRole("button", { name: "Convert with the assistant" });
    expect(convert).toBeDisabled();

    await user.type(screen.getByRole("textbox", { name: "Repository" }), "https://github.com/Mhackiori/STIXnet");
    await user.type(screen.getByRole("textbox", { name: "Branch, tag or commit" }), "main");
    await user.click(screen.getByRole("button", { name: "Read the repository" }));

    expect(await screen.findByText("This repository states no license")).toBeInTheDocument();
    expect(api.get).toHaveBeenCalledWith(
      "/datasets/github-tree?repository=https%3A%2F%2Fgithub.com%2FMhackiori%2FSTIXnet&ref=main",
    );
    expect(screen.getByText("5 files")).toBeInTheDocument();
    expect(screen.getByText("main @ 0123456")).toBeInTheDocument();

    await user.click(convert);

    const draft = sessionStorage.getItem(chatDraftStorageKey(null)) ?? "";
    expect(draft).toContain("Mhackiori/STIXnet");
    expect(draft).toContain(COMMIT);
    expect(sessionStorage.getItem(CHAT_PENDING_AGENT_STORAGE_KEY)).toBe(CHAT_GENERAL_AGENT_PARAM);
    expect(sessionStorage.getItem(CHAT_AUTOSEND_STORAGE_KEY)).toBe("1");
    expect(onClose).toHaveBeenCalled();
    expect(screen.getByTestId("location")).toHaveTextContent("/chat");
  });

  it("hands off to the agent that carries the import tools when the user's chat opens on it", async () => {
    toolAgents.defaultAgentId = "agent-7";
    const user = userEvent.setup();
    renderDialog();
    await user.type(screen.getByRole("textbox", { name: "Repository" }), "Mhackiori/STIXnet{Enter}");
    await screen.findByText("5 files");
    await user.click(screen.getByRole("button", { name: "Convert with the assistant" }));
    expect(sessionStorage.getItem(CHAT_PENDING_AGENT_STORAGE_KEY)).toBe("agent-7");
  });

  it("shows the server's refusal and keeps the hand-off closed", async () => {
    vi.mocked(api.get).mockReset().mockRejectedValue(new Error("Repository not found"));
    const user = userEvent.setup();
    renderDialog();
    await user.type(screen.getByRole("textbox", { name: "Repository" }), "nobody/nothing{Enter}");
    expect(await screen.findByText("Repository not found")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Convert with the assistant" })).toBeDisabled();
  });

  it("says the conversion needs the code interpreter and keeps the hand-off closed while it is off", async () => {
    platform.codeInterpreter = false;
    const user = userEvent.setup();
    renderDialog();
    await user.type(screen.getByRole("textbox", { name: "Repository" }), "Mhackiori/STIXnet{Enter}");
    expect(await screen.findByText("The code interpreter is off")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Turn it on in the security options" })).toHaveAttribute(
      "href",
      "/settings/security/options",
    );
    expect(screen.getByRole("button", { name: "Convert with the assistant" })).toBeDisabled();
  });

  it("says no assistant can import when none carries the tools", async () => {
    toolAgents.generalAssistantOffered = false;
    const user = userEvent.setup();
    renderDialog();
    await user.type(screen.getByRole("textbox", { name: "Repository" }), "Mhackiori/STIXnet{Enter}");
    expect(await screen.findByText("No assistant can import datasets")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Convert with the assistant" })).toBeDisabled();
    await waitFor(() => expect(sessionStorage.getItem(chatDraftStorageKey(null))).toBeNull());
  });
});
