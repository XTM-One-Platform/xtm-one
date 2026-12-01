/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * The quality check in the editor: what the audience would see go
 * wrong in the saved video - text covering text, text past the frame or
 * shrunk to fit, words on screen too briefly to read, subtitles too fast -
 * measured by playing the video in the render's compositor after each save,
 * the check the assistant reads in its tool result - and the pictures and the
 * sound: a shot failed or still being made, a locked-off shot whose
 * camera moved, an image smaller than the frame, a screen insert leaving the
 * frame, music ending early, a narration with no voice, a shot or a recording
 * still holding its last frame under a longer narration. One line until
 * opened; a finding opens its scene. Nothing when the video is clean or the
 * check is switched off; without a browser on the server, only the pictures'
 * and the sound's findings. `Fix with my assistant` hands the findings
 * to the studio rail as a primed message, like the deck's layout check.
 * An advisory of a pace or demo kind can be dismissed (`Dismiss`, or `Dismiss all`): seen and
 * kept on purpose, it leaves the strip and the primed message, and the save
 * signs it so the check says it again once its scene changes (issue #3357).
 * `Show dismissed` lists the dismissals with `Restore` and `Restore all`: a
 * dismiss is reversible without touching the scene.
 */
import { useRef, useState } from "react";
import { ChevronDown, ScanEye, Sparkles } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Tip } from "@/components/ui/tooltip";
import { useAiDisabledReason } from "@/hooks/useAiDisabled";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import type { VideoQualityFinding, VideoQualityReport } from "@/types";

import { canDismiss } from "./video-editor-model";

/** @i18n-keys */
const SEVERITY_LABELS = { overloaded: "Unreadable", dense: "Hard to read", advisory: "Could be better" } as const;
/** The findings about the pictures and the sound (`group: "content"`): kept even when the layout was not measured. @i18n-keys */
const CONTENT_SEVERITY_LABELS = { overloaded: "Blocks the render", dense: "Shows in the video", advisory: "To check" } as const;
/** The dismissible kinds (`spec.DISMISSIBLE_FINDING_KINDS`) as the dismissed list names them. @i18n-keys */
const DISMISSED_KIND_LABELS = { pace: "Pace", demo_narration: "Narration", demo_camera: "Camera", demo_speed: "Speed" } as const;
/** `MAX_REPORTED_FINDINGS` in `services/video_studio/quality.py`: the primed message keeps the agent's bound. */
const MAX_PRIMED_FINDINGS = 8;

/** A dismissal of the draft (`quality.dismissed`) with its scene's index in the draft (-1: the scene is gone). */
export interface DismissedEntry {
  kind: string;
  scene_id: string;
  scene_index: number;
}

/** A finding's scene as `_where` in `services/video_studio/quality.py` names it: the spec index operations use and the id. */
function sceneReference(finding: VideoQualityFinding): string {
  const kind = finding.scene_type || "scene";
  const where = finding.scene_index === null ? `the template's ${kind} scene` : `scene ${finding.scene_index} [${finding.scene_id}] ${kind}`;
  return finding.label ? `${where} "${finding.label}"` : where;
}

/** The findings as a message for the studio, in the words of the `Quality check` section the agent reads after a save. */
function primedMessage(findings: VideoQualityFinding[], intro: string, more: (hidden: number) => string): string {
  const lines = findings
    .slice(0, MAX_PRIMED_FINDINGS)
    .map((finding) => `- ${sceneReference(finding)} (${finding.severity}): ${finding.message}`);
  const hidden = findings.length - MAX_PRIMED_FINDINGS;
  if (hidden > 0) lines.push(`- ${more(hidden)}`);
  return `${intro}\n${lines.join("\n")}`;
}

export function QualityStrip({
  report,
  onOpenScene,
  onFixWithAssistant,
  onDismiss,
  onDismissAll,
  isDismissed,
  dismissed,
  onRestore,
  onRestoreAll,
}: {
  report: VideoQualityReport | undefined;
  onOpenScene: (sceneId: string) => void;
  /** Open the studio rail with this message in its composer (editors only). Absent: no button. */
  onFixWithAssistant?: (message: string) => void;
  /** Dismiss an advisory (editors only): written into the draft's `quality.dismissed`. Absent: no action. */
  onDismiss?: (finding: VideoQualityFinding) => void;
  /** Dismiss every dismissible advisory shown (`Dismiss all`, editors only). Absent: no bulk action. */
  onDismissAll?: (findings: VideoQualityFinding[]) => void;
  /** Whether the draft already dismissed this finding: left out until the next check. */
  isDismissed?: (finding: VideoQualityFinding) => boolean;
  /** The draft's dismissals, listed under `Show dismissed` with `Restore`. */
  dismissed?: DismissedEntry[];
  /** Remove one dismissal from the draft: the next save checks its scene again. Absent: no dismissed list. */
  onRestore?: (entry: DismissedEntry) => void;
  /** Remove every dismissal from the draft. */
  onRestoreAll?: () => void;
}) {
  const { t_i18n } = useFormatter();
  const aiOffReason = useAiDisabledReason();
  const [open, setOpen] = useState(false);
  const [showDismissed, setShowDismissed] = useState(false);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const all = report ? report.findings : [];
  // A report whose layout was not measured still carries the pictures' and the sound's findings.
  const findings = all.filter((f) => !(isDismissed && canDismiss(f) && isDismissed(f)));
  // A signed dismissal whose advisory the check says again belongs to a changed scene: it is shown, not listed.
  const listed = onRestore
    ? (dismissed ?? []).filter(
        (entry) => entry.scene_index >= 0 && !findings.some((f) => f.kind === entry.kind && f.scene_id === entry.scene_id),
      )
    : [];
  if (!findings.length && !listed.length) return null;
  const blocking = findings.some((f) => f.severity !== "advisory");
  const dismissible = findings.filter(canDismiss);
  const sceneName = (index: number | null) => (index === null ? t_i18n("Template scene") : t_i18n("Scene {n}", { n: index + 1 }));
  // Focus never drops to the page once a row leaves the list: it goes back to the strip's toggle.
  const refocus = () => requestAnimationFrame(() => toggleRef.current?.focus());
  return (
    <div
      className={cn(
        "border-b px-3 py-1.5 text-[11px]",
        blocking ? "border-feedback-alert-primary/30 bg-feedback-alert-primary/10" : "border-elevation-subtle-soft bg-elevation-hover",
      )}
      data-testid="video.editor.quality"
    >
      {/* The header wraps its actions under the title on a narrow editor, so the title is never cut (1080: 700 px strip). */}
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <button
          ref={toggleRef}
          type="button"
          className="flex min-w-64 flex-1 items-center gap-2 text-left"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          data-testid="video.editor.quality.toggle"
        >
          <ScanEye className={cn("h-3.5 w-3.5 shrink-0", blocking ? "text-feedback-warning-primary" : "text-default-secondary")} />
          <span className="min-w-0 flex-1 break-words font-medium">
            {t_i18n("Quality check: {count, plural, one {# thing} other {# things}} the audience would see", { count: findings.length })}
          </span>
          <ChevronDown className={cn("h-3.5 w-3.5 shrink-0 transition-transform", open && "rotate-180")} />
        </button>
        <div className="ml-auto flex shrink-0 items-center gap-2">
          {listed.length > 0 && (
            <Button
              variant="ghost"
              size="sm"
              className="shrink-0"
              aria-expanded={showDismissed}
              onClick={() => setShowDismissed((v) => !v)}
              data-testid="video.editor.quality.show-dismissed"
            >
              {showDismissed ? t_i18n("Hide dismissed") : t_i18n("Show dismissed ({count})", { count: listed.length })}
            </Button>
          )}
          {onDismissAll && dismissible.length > 1 && (
            <Tip content={t_i18n("Keep these scenes as they are: the check says it again once a scene changes")}>
              <Button
                variant="outline"
                size="sm"
                className="shrink-0"
                onClick={() => {
                  onDismissAll(dismissible);
                  refocus();
                }}
                data-testid="video.editor.quality.dismiss-all"
              >
                {t_i18n("Dismiss all")}
              </Button>
            </Tip>
          )}
          {onFixWithAssistant && findings.length > 0 && (
            <Tip content={aiOffReason ?? t_i18n("Open the studio with these findings ready to send")} wrap={!!aiOffReason}>
              <Button
                variant="outline"
                size="sm"
                className="shrink-0 gap-1"
                disabled={!!aiOffReason}
                onClick={() =>
                  onFixWithAssistant(
                    primedMessage(
                      findings,
                      t_i18n("Fix this video. The quality check found these issues; fix them and save again:"),
                      (hidden) => t_i18n("...and {count} more; fix the above and save, the next check lists the rest.", { count: hidden }),
                    ),
                  )
                }
                data-testid="video.editor.quality.fix"
              >
                <Sparkles className="h-3 w-3 text-accent" />
                {t_i18n("Fix with my assistant")}
              </Button>
            </Tip>
          )}
        </div>
      </div>
      {open && findings.length > 0 && (
        <ul className="mt-1.5 space-y-1">
          {findings.map((finding, index) => (
            <li key={`${finding.scene_id}-${finding.kind}-${index}`}>
              <FindingRow
                finding={finding}
                where={sceneName(finding.scene_index)}
                onOpenScene={onOpenScene}
                onDismiss={
                  onDismiss && canDismiss(finding)
                    ? () => {
                        onDismiss(finding);
                        refocus();
                      }
                    : undefined
                }
                label={t_i18n((finding.group === "content" ? CONTENT_SEVERITY_LABELS : SEVERITY_LABELS)[finding.severity])}
              />
            </li>
          ))}
        </ul>
      )}
      {showDismissed && listed.length > 0 && (
        <div className="mt-1.5 border-t border-elevation-subtle-soft pt-1.5" data-testid="video.editor.quality.dismissed">
          <div className="flex items-center gap-2">
            <span className="min-w-0 flex-1 font-medium text-default-secondary">{t_i18n("Dismissed advisories")}</span>
            {onRestoreAll && listed.length > 1 && (
              <Button
                variant="outline"
                size="sm"
                className="shrink-0"
                onClick={() => {
                  onRestoreAll();
                  setShowDismissed(false);
                  refocus();
                }}
                data-testid="video.editor.quality.restore-all"
              >
                {t_i18n("Restore all")}
              </Button>
            )}
          </div>
          <ul className="mt-1 space-y-1">
            {listed.map((entry) => {
              const scene = sceneName(entry.scene_index);
              return (
                <li key={`${entry.kind}-${entry.scene_id}`} className="flex items-center gap-2">
                  <span className="min-w-0 flex-1 truncate text-default-primary">
                    <span className="font-medium">{scene}</span>
                    <span className="text-default-secondary"> - {t_i18n(DISMISSED_KIND_LABELS[entry.kind as keyof typeof DISMISSED_KIND_LABELS] ?? "Pace")}</span>
                  </span>
                  {onRestore && (
                    <Button
                      variant="ghost"
                      size="sm"
                      className="shrink-0"
                      aria-label={t_i18n("Restore: {scene}", { scene })}
                      onClick={() => {
                        onRestore(entry);
                        refocus();
                      }}
                      data-testid="video.editor.quality.restore"
                    >
                      {t_i18n("Restore")}
                    </Button>
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </div>
  );
}

function FindingRow({
  finding,
  where,
  label,
  onOpenScene,
  onDismiss,
}: {
  finding: VideoQualityFinding;
  where: string;
  label: string;
  onOpenScene: (sceneId: string) => void;
  /** Present on a dismissible advisory: the row's `Dismiss` action. */
  onDismiss?: () => void;
}) {
  const { t_i18n } = useFormatter();
  return (
    <div className="flex items-start gap-1">
      <button
        type="button"
        disabled={!finding.scene_id}
        onClick={() => finding.scene_id && onOpenScene(finding.scene_id)}
        className="flex min-w-0 flex-1 items-start gap-2 rounded-sm px-1 py-0.5 text-left hover:bg-elevation-hover disabled:cursor-default"
      >
        <span
          className={cn(
            "mt-px shrink-0 rounded-sm px-1 text-[10px] font-medium",
            finding.severity === "advisory" ? "bg-elevation-hover text-default-secondary" : "bg-feedback-alert-primary/20 text-feedback-warning-tertiary",
          )}
        >
          {label}
        </span>
        <span className="min-w-0 flex-1 text-default-primary">
          <span className="font-medium">{where}</span>
          {finding.label ? <span className="text-default-secondary"> - {finding.label}</span> : null}: {finding.message}
        </span>
      </button>
      {onDismiss && (
        <Tip content={t_i18n("Keep this scene as it is: the check says it again once the scene changes")}>
          <Button
            variant="ghost"
            size="sm"
            className="shrink-0"
            aria-label={t_i18n("Dismiss: {scene}", { scene: where })}
            onClick={onDismiss}
            data-testid="video.editor.quality.dismiss"
          >
            {t_i18n("Dismiss advisory")}
          </Button>
        </Tip>
      )}
    </div>
  );
}
