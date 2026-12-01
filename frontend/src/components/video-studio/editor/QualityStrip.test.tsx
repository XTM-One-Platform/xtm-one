// The quality strip shows what the audience would see go wrong, and the pictures and
// the sound: those findings are read without a browser, so they stay when the layout
// could not be measured, with their own severity words. `Fix with my assistant` primes
// the studio with them in the words the agent reads after a save (`format_quality_report`).

import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { VideoQualityFinding, VideoQualityReport } from "@/types";
import { QualityStrip } from "./QualityStrip";

const platform = vi.hoisted(() => ({ aiEnabled: true }));
vi.mock("@/hooks/usePlatformConfig", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePlatformConfig")>()),
  useAiEnabled: () => platform.aiEnabled,
}));

const SHOT_FAILED: VideoQualityFinding = {
  scene_index: 0,
  scene_id: "broken",
  scene_type: "clip",
  label: "",
  kind: "shot_state",
  severity: "overloaded",
  message: 'its AI shot "Opening drone shot" failed - generate it again in place',
  group: "content",
};

function report(changes: Partial<VideoQualityReport>): VideoQualityReport {
  return { scene_count: 3, skipped: null, revision: 2, findings: [SHOT_FAILED], ...changes };
}

describe("QualityStrip", () => {
  beforeEach(() => {
    platform.aiEnabled = true;
  });

  it("shows the pictures' findings when the layout was not measured", () => {
    const open = vi.fn();
    renderWithProviders(<QualityStrip report={report({ skipped: "the headless browser is not available" })} onOpenScene={open} />);
    fireEvent.click(screen.getByText("Quality check: 1 thing the audience would see"));
    expect(screen.getByText("Blocks the render")).toBeInTheDocument();
    fireEvent.click(screen.getByText(/Opening drone shot/));
    expect(open).toHaveBeenCalledWith("broken");
  });

  it("keeps the layout's own severity words for a layout finding", () => {
    // The backend says which group a finding is in: the editor keeps no list of kinds of its own.
    const layout: VideoQualityFinding = { ...SHOT_FAILED, group: "layout", message: "the badge covers the title" };
    renderWithProviders(<QualityStrip report={report({ findings: [layout] })} onOpenScene={() => undefined} />);
    fireEvent.click(screen.getByText("Quality check: 1 thing the audience would see"));
    expect(screen.getByText("Unreadable")).toBeInTheDocument();
  });

  it("shows nothing for a clean report", () => {
    renderWithProviders(<QualityStrip report={report({ findings: [] })} onOpenScene={() => undefined} />);
    expect(screen.queryByTestId("video.editor.quality")).toBeNull();
  });

  it("hands the findings to the assistant as the agent's own report names them, without opening the list", () => {
    const fix = vi.fn();
    const outro: VideoQualityFinding = {
      scene_index: null,
      scene_id: null,
      scene_type: "outro",
      label: "Thank you",
      kind: "overlap",
      severity: "dense",
      message: "the watermark covers the logo",
      group: "layout",
    };
    renderWithProviders(
      <QualityStrip
        report={report({ findings: [{ ...SHOT_FAILED, label: "Opening" }, outro] })}
        onOpenScene={() => undefined}
        onFixWithAssistant={fix}
      />,
    );
    fireEvent.click(screen.getByTestId("video.editor.quality.fix"));
    expect(fix).toHaveBeenCalledWith(
      [
        "Fix this video. The quality check found these issues; fix them and save again:",
        // `test_video_studio_quality.py` checks these are the lines `format_quality_report` writes.
        `- scene 0 [broken] clip "Opening" (overloaded): its AI shot "Opening drone shot" failed - generate it again in place`,
        `- the template's outro scene "Thank you" (dense): the watermark covers the logo`,
      ].join("\n"),
    );
    expect(screen.getByRole("button", { expanded: false })).toBeInTheDocument();
  });

  it("primes at most the findings the agent's report lists, and says how many more", () => {
    const fix = vi.fn();
    const findings = Array.from({ length: 10 }, (_, i) => ({ ...SHOT_FAILED, scene_index: i, scene_id: `s${i}` }));
    renderWithProviders(<QualityStrip report={report({ findings })} onOpenScene={() => undefined} onFixWithAssistant={fix} />);
    fireEvent.click(screen.getByTestId("video.editor.quality.fix"));
    const lines = (fix.mock.calls[0][0] as string).split("\n");
    expect(lines).toHaveLength(1 + 8 + 1);
    expect(lines[8]).toContain("scene 7 [s7]");
    expect(lines[9]).toBe("- ...and 2 more; fix the above and save, the next check lists the rest.");
  });

  it("offers no fix without a studio to hand it to", () => {
    renderWithProviders(<QualityStrip report={report({})} onOpenScene={() => undefined} />);
    expect(screen.queryByTestId("video.editor.quality.fix")).toBeNull();
  });

  it("disables the fix when AI is disabled on the platform", () => {
    platform.aiEnabled = false;
    const fix = vi.fn();
    renderWithProviders(<QualityStrip report={report({})} onOpenScene={() => undefined} onFixWithAssistant={fix} />);
    const button = screen.getByTestId("video.editor.quality.fix");
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(fix).not.toHaveBeenCalled();
  });

  // Issue #3357: a pace advisory kept on purpose is dismissed; a finding that holds the render never is.
  const LONG_TAKE: VideoQualityFinding = {
    ...SHOT_FAILED,
    scene_id: "take",
    scene_type: "recording",
    kind: "pace",
    severity: "advisory",
    message: "it lasts 52.0 s, over 45 s: say less over it, or keep it as one take (dismiss this advisory)",
  };

  it("offers Dismiss on a pace advisory and never on a finding that holds the render", () => {
    const dismiss = vi.fn();
    renderWithProviders(
      <QualityStrip report={report({ findings: [SHOT_FAILED, LONG_TAKE] })} onOpenScene={() => undefined} onDismiss={dismiss} />,
    );
    fireEvent.click(screen.getByText("Quality check: 2 things the audience would see"));
    const buttons = screen.getAllByTestId("video.editor.quality.dismiss");
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    expect(dismiss).toHaveBeenCalledWith(LONG_TAKE);
  });

  it("leaves a dismissed advisory out of the strip and of the primed fix", () => {
    const fix = vi.fn();
    renderWithProviders(
      <QualityStrip
        report={report({ findings: [SHOT_FAILED, LONG_TAKE] })}
        onOpenScene={() => undefined}
        onFixWithAssistant={fix}
        onDismiss={() => undefined}
        isDismissed={(finding) => finding.scene_id === "take"}
      />,
    );
    fireEvent.click(screen.getByText("Quality check: 1 thing the audience would see"));
    expect(screen.queryByText(/over 45 s/)).toBeNull();
    fireEvent.click(screen.getByTestId("video.editor.quality.fix"));
    expect(fix.mock.calls[0][0]).not.toContain("over 45 s");
  });

  // UX round 1 of #3358: B1 a dismiss is reversible, B2 a bulk dismiss, B3 the button names what it does.
  const STILL: VideoQualityFinding = { ...LONG_TAKE, scene_index: 2, scene_id: "still", scene_type: "statement" };

  it("names each Dismiss by its scene", () => {
    renderWithProviders(
      <QualityStrip report={report({ findings: [LONG_TAKE, STILL] })} onOpenScene={() => undefined} onDismiss={() => undefined} />,
    );
    fireEvent.click(screen.getByTestId("video.editor.quality.toggle"));
    expect(screen.getByRole("button", { name: "Dismiss: Scene 1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss: Scene 3" })).toBeInTheDocument();
  });

  it("dismisses every dismissible advisory at once, never a finding that holds the render", () => {
    const dismissAll = vi.fn();
    renderWithProviders(
      <QualityStrip
        report={report({ findings: [SHOT_FAILED, LONG_TAKE, STILL] })}
        onOpenScene={() => undefined}
        onDismiss={() => undefined}
        onDismissAll={dismissAll}
      />,
    );
    fireEvent.click(screen.getByTestId("video.editor.quality.dismiss-all"));
    expect(dismissAll).toHaveBeenCalledWith([LONG_TAKE, STILL]);
  });

  it("offers no Dismiss all for a single dismissible advisory", () => {
    renderWithProviders(
      <QualityStrip report={report({ findings: [SHOT_FAILED, LONG_TAKE] })} onOpenScene={() => undefined} onDismissAll={() => undefined} />,
    );
    expect(screen.queryByTestId("video.editor.quality.dismiss-all")).toBeNull();
  });

  it("never cuts its title: the header wraps its actions under it on a narrow editor", () => {
    // jsdom lays nothing out: this pins the whole title and every header action together; the 700 px layout is checked in the lab.
    renderWithProviders(
      <div style={{ width: 700 }}>
        <QualityStrip
          report={report({ findings: [SHOT_FAILED, LONG_TAKE, STILL] })}
          onOpenScene={() => undefined}
          onDismiss={() => undefined}
          onDismissAll={() => undefined}
          onFixWithAssistant={() => undefined}
        />
      </div>,
    );
    expect(screen.getByText("Quality check: 3 things the audience would see")).toBeVisible();
    expect(screen.getByRole("button", { name: "Dismiss all" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Fix with my assistant/ })).toBeInTheDocument();
  });

  it("lists the dismissed advisories and restores one or all, even when nothing else is left to show", () => {
    const restore = vi.fn();
    const restoreAll = vi.fn();
    const dismissed = [
      { kind: "pace", scene_id: "take", scene_index: 0 },
      { kind: "demo_camera", scene_id: "still", scene_index: 2 },
    ];
    renderWithProviders(
      <QualityStrip
        report={report({ findings: [] })}
        onOpenScene={() => undefined}
        dismissed={dismissed}
        onRestore={restore}
        onRestoreAll={restoreAll}
      />,
    );
    fireEvent.click(screen.getByText("Show dismissed (2)"));
    expect(screen.getByTestId("video.editor.quality.dismissed")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Restore: Scene 3" }));
    expect(restore).toHaveBeenCalledWith(dismissed[1]);
    fireEvent.click(screen.getByTestId("video.editor.quality.restore-all"));
    expect(restoreAll).toHaveBeenCalled();
  });

  it("does not list a dismissal whose advisory the check says again, nor one whose scene is gone", () => {
    renderWithProviders(
      <QualityStrip
        report={report({ findings: [LONG_TAKE] })}
        onOpenScene={() => undefined}
        dismissed={[
          { kind: "pace", scene_id: "take", scene_index: 0 },
          { kind: "pace", scene_id: "gone", scene_index: -1 },
        ]}
        onRestore={() => undefined}
      />,
    );
    expect(screen.queryByTestId("video.editor.quality.show-dismissed")).toBeNull();
  });

  it("shows nothing once every finding is a dismissed advisory", () => {
    renderWithProviders(
      <QualityStrip report={report({ findings: [LONG_TAKE] })} onOpenScene={() => undefined} isDismissed={() => true} />,
    );
    expect(screen.queryByTestId("video.editor.quality")).toBeNull();
  });
});
