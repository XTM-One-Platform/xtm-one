import { screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { renderWithProviders } from "@/testing/providers";
import type { HeldOutScoring } from "@/types";
import { HeldOutScoringCards } from "./HeldOutScoringCards";

const BASE: HeldOutScoring = {
  status: "waiting",
  error: null,
  evaluation_id: "ev-1",
  evaluation_name: "STIX extraction",
  entries: 12,
  answered: { fine_tuned: 0, base: 0 },
  cut: { fine_tuned: 0, base: 0 },
};

function show(scoring: HeldOutScoring | null, locale = "en") {
  return renderWithProviders(
    <MemoryRouter>
      <HeldOutScoringCards scoring={scoring} />
    </MemoryRouter>,
    { locale },
  );
}

describe("HeldOutScoringCards", () => {
  it("draws nothing for a job that does not score its held-out entries", () => {
    const { container } = show(null);
    expect(container).toBeEmptyDOMElement();
  });

  it("waits for the answers, with a link to the evaluation", () => {
    show(BASE);
    expect(screen.getByRole("link", { name: /STIX extraction/ })).toHaveAttribute("href", "/evaluations/ev-1");
    expect(screen.getByRole("img", { name: "No verdict yet" })).toBeInTheDocument();
  });

  it("shows both scores, the runs and a big face for the verdict", () => {
    show({
      ...BASE,
      status: "scored",
      answered: { fine_tuned: 12, base: 12 },
      cut: { fine_tuned: 1, base: 0 },
      runs: {
        fine_tuned: { id: "run-ft", status: "completed", score: 78.25 },
        base: { id: "run-base", status: "completed", score: 61 },
      },
      comparison: {
        verdict: "much_better",
        mean_delta: 17.25,
        entries: 12,
        improved: 10,
        regressed: 1,
        swings_up: 6,
        swings_down: 0,
      },
    });
    expect(screen.getByText("78.3")).toBeInTheDocument();
    expect(screen.getByText("61")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the run: Fine-tuned" })).toHaveAttribute("href", "/evaluations/runs/run-ft");
    expect(screen.getByRole("img", { name: "Much better" })).toHaveTextContent("🤩");
    expect(screen.getByText("+17.3 pts")).toBeInTheDocument();
    expect(screen.getByText(/Improved on 10 and regressed on 1 of 12 entries/)).toBeInTheDocument();
    expect(screen.getByText(/1 answer hit the length limit/)).toBeInTheDocument();
  });

  it("says why there is no score, in the app language", () => {
    show({ ...BASE, status: "unanswered", error: "The job did not complete." }, "fr");
    expect(screen.getByText("Les entrées mises de côté n'ont pas reçu de réponse")).toBeInTheDocument();
    expect(screen.getByText("The job did not complete.")).toBeInTheDocument();
  });
});
