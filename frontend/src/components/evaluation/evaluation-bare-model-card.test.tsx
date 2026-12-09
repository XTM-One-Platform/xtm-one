import { beforeEach, describe, expect, it, vi } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

import { EvaluationBareModelCard } from "@/components/evaluation/evaluation-bare-model-card";
import { api } from "@/lib/api";
import { renderWithProviders } from "@/testing/providers";
import type { EvaluationExternalSubject } from "@/types";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

/**
 * The Bare models card of an evaluation's Configuration tab (#2508): the entry
 * alone, handed to a model. It lists what each bare model sends, adds one with
 * an optional system prompt, temperature and JSON output, removes one and makes
 * one the baseline.
 */

const GPT: EvaluationExternalSubject = {
  id: "s-1",
  kind: "bare_model",
  name: "GPT bare",
  system_prompt: null,
  temperature: null,
  is_baseline: false,
};

beforeEach(() => {
  vi.mocked(api.post).mockReset().mockResolvedValue({});
  vi.mocked(api.put).mockReset().mockResolvedValue({});
  vi.mocked(api.delete).mockReset().mockResolvedValue(undefined);
});

describe("EvaluationBareModelCard", () => {
  it("says what each bare model sends", () => {
    renderWithProviders(
      <EvaluationBareModelCard
        evaluationId="e-1"
        subjects={[
          GPT,
          { ...GPT, id: "s-2", name: "Claude, briefed", system_prompt: "Answer in French.", temperature: 0.2 },
          { ...GPT, id: "s-3", name: "Foundation-Sec, JSON", temperature: 0, output_format: "json" },
        ]}
        canManage
        editing={false}
      />,
    );

    expect(screen.getByText("No system prompt · Temperature 1")).toBeInTheDocument();
    expect(screen.getByText("System prompt: Answer in French. · Temperature 0.2")).toBeInTheDocument();
    expect(screen.getByText("No system prompt · Temperature 0 · JSON output")).toBeInTheDocument();
    // Read-only: no form, no removal.
    expect(screen.queryByRole("button", { name: "Add bare model" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Remove from the evaluation/ })).toBeNull();
  });

  it("adds a bare model with no system message when the prompt is blank", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationBareModelCard evaluationId="e-1" subjects={[]} canManage editing />);

    const add = screen.getByRole("button", { name: "Add bare model" });
    expect(add).toBeDisabled();
    await user.type(screen.getByRole("textbox", { name: "Bare model name" }), "GPT bare");
    await user.type(screen.getByRole("textbox", { name: "System prompt" }), "   ");
    await user.click(add);

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/evaluations/e-1/external-subjects", {
        kind: "bare_model",
        name: "GPT bare",
        system_prompt: null,
        temperature: null,
        output_format: null,
      }),
    );
  });

  it("adds a bare model with JSON output", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationBareModelCard evaluationId="e-1" subjects={[]} canManage editing />);

    await user.type(screen.getByRole("textbox", { name: "Bare model name" }), "Foundation-Sec, JSON");
    const jsonOutput = screen.getByRole("switch", { name: "JSON output" });
    expect(jsonOutput).not.toBeChecked();
    await user.click(jsonOutput);
    await user.click(screen.getByRole("button", { name: "Add bare model" }));

    await waitFor(() =>
      expect(api.post).toHaveBeenCalledWith("/evaluations/e-1/external-subjects", {
        kind: "bare_model",
        name: "Foundation-Sec, JSON",
        system_prompt: null,
        temperature: null,
        output_format: "json",
      }),
    );
    // Reset for the next one, as the other fields are.
    await waitFor(() => expect(screen.getByRole("switch", { name: "JSON output" })).not.toBeChecked());
  });

  it("refuses a temperature outside 0 to 2", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationBareModelCard evaluationId="e-1" subjects={[]} canManage editing />);

    await user.type(screen.getByRole("textbox", { name: "Bare model name" }), "GPT hot");
    await user.type(screen.getByRole("spinbutton", { name: "Temperature" }), "3");

    expect(screen.getByRole("button", { name: "Add bare model" })).toBeDisabled();
  });

  it("removes a bare model and makes one the baseline", async () => {
    const user = userEvent.setup();
    renderWithProviders(<EvaluationBareModelCard evaluationId="e-1" subjects={[GPT]} canManage editing />);

    await user.click(screen.getByRole("button", { name: "Set as baseline GPT bare" }));
    await user.click(screen.getByRole("button", { name: "Remove from the evaluation GPT bare" }));

    await waitFor(() => expect(api.delete).toHaveBeenCalledWith("/evaluations/e-1/external-subjects/s-1"));
    expect(api.put).toHaveBeenCalledWith("/evaluations/e-1/baseline", { external_subject_id: "s-1" });
  });
});
