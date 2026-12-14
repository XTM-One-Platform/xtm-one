// The artifacts shared with the user (#5194, slice 8): they follow the
// sidebar's search by name, show the tier the share gives, open by their
// latest version, and the section is left out when none matches.

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { SharedArtifactsSection } from "@/pages/chat-panel/SharedArtifactsSection";
import { renderWithProviders } from "@/testing/providers";

const shared = vi.hoisted(() => [
  { file_id: "f-1", filename: "lateral-movement.sigma", conversation_id: "c-1", owner_id: "u-1", shared_at: null, permission: "read_only" },
  { file_id: "f-2", filename: "triage-notes.md", conversation_id: "c-2", owner_id: "u-2", shared_at: null, permission: "config" },
]);

vi.mock("@/hooks/api/useChatApi", () => ({ useSharedArtifacts: () => ({ data: shared }) }));

describe("SharedArtifactsSection", () => {
  it("lists every shared artifact with the tier its share gives", () => {
    renderWithProviders(<SharedArtifactsSection query="" onOpen={() => {}} />);
    const rows = screen.getAllByTestId("shared-artifact");
    expect(rows.map((row) => row.textContent)).toEqual(["lateral-movement.sigmaCan view", "triage-notes.mdCan edit"]);
  });

  it("follows the search by name, whatever the case", () => {
    renderWithProviders(<SharedArtifactsSection query="SIGMA" onOpen={() => {}} />);
    expect(screen.getAllByTestId("shared-artifact")).toHaveLength(1);
  });

  it("opens the artifact by its latest version", () => {
    const onOpen = vi.fn();
    renderWithProviders(<SharedArtifactsSection query="" onOpen={onOpen} />);
    fireEvent.click(screen.getAllByTestId("shared-artifact")[1]);
    expect(onOpen).toHaveBeenCalledWith(expect.objectContaining({ file_id: "f-2", filename: "triage-notes.md" }));
  });

  // UX round 1, B7: one sidebar section component, never a copy of its heading.
  it("renders through the shared sidebar section, no copied heading markup", () => {
    const heading = "px-3 pb-1.5 pt-2 content-caption font-medium uppercase tracking-wide";
    for (const file of ["SharedArtifactsSection.tsx", "ConversationBanner.tsx"]) {
      const source = readFileSync(resolve(__dirname, file), "utf8");
      expect(source).not.toContain(heading);
      expect(source).toContain("<SidebarSection");
    }
  });

  it("leaves the section out when no shared artifact matches", () => {
    renderWithProviders(<SharedArtifactsSection query="nothing like it" onOpen={() => {}} />);
    expect(screen.queryByTestId("shared-artifacts")).toBeNull();
  });
});
