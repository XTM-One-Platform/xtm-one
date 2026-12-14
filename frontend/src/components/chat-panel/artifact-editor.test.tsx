// The Edit mode of an artifact (#5194, slice 7): editable only where a save
// is wired, saved as a new version, the unsaved edit guarded on cancel.
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import { ArtifactDialog } from "./ArtifactPanel";
import type { ArtifactsState } from "@/pages/chat/artifacts";

function stateOf(content: string, fileId: string | null = "f1"): ArtifactsState {
  return {
    artifacts: [
      {
        id: "rule.sigma",
        filename: "rule.sigma",
        language: "sigma",
        versions: [{ fileId, toolCallId: null, content, complete: true, tooLarge: false }],
      },
    ],
    activeId: "rule.sigma",
    versionIndex: null,
    dismissed: false,
  };
}

const noop = () => undefined;

function renderDialog(onSaveVersion?: (v: unknown, c: string) => Promise<void>, onClose: () => void = noop) {
  return renderWithProviders(
    <ArtifactDialog
      state={stateOf("title: one")}
      placement="dialog"
      onOpen={noop}
      onSelectVersion={noop}
      onClose={onClose}
      onSaveVersion={onSaveVersion}
    />,
  );
}

describe("artifact Edit mode", () => {
  it("offers no Edit action where the reader may not change the artifact", () => {
    renderDialog(undefined);
    expect(screen.queryByTestId("artifact-edit")).toBeNull();
  });

  it("saves the edited text as a new version", async () => {
    const save = vi.fn(async (_version: unknown, _content: string) => undefined);
    renderDialog(save);
    fireEvent.click(screen.getByTestId("artifact-edit"));
    const input = screen.getByTestId("artifact-editor-input") as HTMLTextAreaElement;
    expect(input.value).toBe("title: one");
    expect((screen.getByTestId("artifact-edit-save") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(input, { target: { value: "title: two" } });
    fireEvent.click(screen.getByTestId("artifact-edit-save"));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save.mock.calls[0][1]).toBe("title: two");
    await waitFor(() => expect(screen.queryByTestId("artifact-editor")).toBeNull());
  });

  it("asks before dropping an unsaved edit, and keeps it when the reader stays", async () => {
    renderDialog(vi.fn(async () => undefined));
    fireEvent.click(screen.getByTestId("artifact-edit"));
    fireEvent.change(screen.getByTestId("artifact-editor-input"), { target: { value: "changed" } });
    fireEvent.click(screen.getByTestId("artifact-edit-cancel"));
    expect(await screen.findByText("Discard your changes?")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText("Discard your changes?")).toBeNull());
    expect((screen.getByTestId("artifact-editor-input") as HTMLTextAreaElement).value).toBe("changed");
  });

  // UX round 1, B5: every dismiss path of the editor goes through its discard confirm.
  it("asks before Escape drops an unsaved edit in the dialog", async () => {
    const onClose = vi.fn();
    renderDialog(vi.fn(async () => undefined), onClose);
    fireEvent.click(screen.getByTestId("artifact-edit"));
    fireEvent.change(screen.getByTestId("artifact-editor-input"), { target: { value: "changed" } });
    fireEvent.keyDown(screen.getByTestId("artifact-dialog"), { key: "Escape" });
    expect(await screen.findByText("Discard your changes?")).toBeTruthy();
    expect(onClose).not.toHaveBeenCalled();
  });

  // UX round 1, B4: a header close inside a dialog hides the dialog close.
  it("shows one close in the dialog placement", () => {
    renderDialog(undefined);
    const dialog = screen.getByTestId("artifact-dialog");
    const closes = Array.from(dialog.querySelectorAll("button")).filter((b) =>
      /close/i.test(b.getAttribute("aria-label") ?? ""),
    );
    expect(closes).toHaveLength(1);
  });
});
