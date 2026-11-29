import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { ImportAnswersDialog } from "@/components/evaluation/import-answers-dialog";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { AnswerSheetEntry, EvaluationExternalSubject } from "@/types";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

/**
 * Importing answers collected in a vendor's chat application (#2508): the dialog shows
 * each entry's prompt and files, takes the answers pasted for some of them, and sends
 * only those, with where they come from.
 */

const SUBJECT: EvaluationExternalSubject = {
  id: "s-1",
  kind: "imported_answers",
  name: "ChatGPT app",
  system_prompt: null,
  temperature: null,
};

const SHEET: AnswerSheetEntry[] = [
  { dataset_id: "d-1", dataset_name: "Reports", position: 0, description: "Q3 report", input_prompt: "Summarise it.", files: [{ id: "f-1", filename: "q3.pdf" }] },
  { dataset_id: "d-1", dataset_name: "Reports", position: 1, description: null, input_prompt: "List the risks.", files: [] },
];

beforeEach(() => {
  vi.mocked(api.get).mockReset().mockResolvedValue(SHEET);
  vi.mocked(api.post).mockReset().mockResolvedValue({ id: "r-1" });
});

describe("ImportAnswersDialog", () => {
  it("shows each entry's prompt and files and sends only the answers given", async () => {
    const user = userEvent.setup();
    renderWithProviders(<ImportAnswersDialog evaluationId="e-1" subject={SUBJECT} open onOpenChange={vi.fn()} />);

    expect(await screen.findByText("Summarise it.")).toBeInTheDocument();
    expect(screen.getByText("Files: q3.pdf")).toBeInTheDocument();
    const importButton = screen.getByRole("button", { name: "Import and score" });
    expect(importButton).toBeDisabled();

    await user.type(screen.getByRole("textbox", { name: "Where the answers come from" }), "ChatGPT app, GPT-5");
    await user.type(screen.getByRole("textbox", { name: "Answer to Entry 2" }), "Supply chain");
    expect(screen.getByText("1 of 2 entries answered")).toBeInTheDocument();
    await user.click(importButton);

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/evaluations/e-1/external-subjects/s-1/answers", {
        label: "ChatGPT app, GPT-5",
        answers: [{ dataset_id: "d-1", position: 1, answer: "Supply chain" }],
      }),
    );
    expect(api.get).toHaveBeenCalledWith("/evaluations/e-1/external-subjects/s-1/answer-sheet");
  });
});
