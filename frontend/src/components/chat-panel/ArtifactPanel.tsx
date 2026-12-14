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
 * The artifact panel of the chat: the text file an agent writes, beside the
 * transcript while it streams, then readable, versioned and exportable.
 *
 * Two placements of one view: the right drawer (a resizable split with the
 * transcript, the chat column shrinking as the panel slides in) and the
 * dialog (the same view, full width). Rendering per language: Markdown
 * through the chat's own renderer, HTML in a sandboxed runnable iframe (its
 * scripts run, opaque origin, no network), CSV as a table, JSON pretty, code
 * highlighted line by line;
 * Preview / Source tabs where a rendered view exists.
 */
import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  RUNNABLE_FRAME_SANDBOX,
  RUNNABLE_FRAME_URL,
  isFrameReady,
  runnablePageMessage,
} from "@/components/chat-panel/artifact-runnable-page";
import { ArtifactEditor } from "@/components/chat-panel/ArtifactEditor";
import {
  PANEL_MAX_FRACTION,
  PANEL_MIN_WIDTH,
  artifactDrawerFits,
  artifactDrawerMaxWidth,
} from "@/components/chat-panel/artifact-drawer-bound";
import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { Icon as DsIcon, IconButton } from "@filigran/design-system";
import { ChatMarkdown } from "@/components/chat/ChatMarkdown";
import { writeToClipboard } from "@/components/ui/copy-icon-button";
import { Dialog, DialogContent, DialogTitle } from "@/components/ui/dialog";
import { OverflowMenu, type OverflowMenuItem } from "@/components/ui/overflow-menu";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useToast } from "@/components/ui/toast";
import { useResizableWidth } from "@/hooks/useResizableWidth";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import {
  activeArtifact,
  exportFilename,
  hasPreview,
  parseCsv,
  prettyJson,
  sourceExtension,
  tokenizeLine,
  type Artifact,
  type ArtifactLanguage,
  type ArtifactsState,
  type ArtifactVersion,
  type TokenKind,
} from "@/pages/chat/artifacts";

const PANEL_DEFAULT_WIDTH = 560;
const PANEL_WIDTH_KEY = "xtm-chat-artifact-panel-width";

const TOKEN_CLASS: Record<TokenKind, string> = {
  plain: "text-default-primary",
  comment: "text-default-secondary italic",
  string: "text-feedback-success-primary",
  number: "text-feedback-warning-primary",
  keyword: "text-accent font-medium",
  key: "text-feedback-info-primary",
  operator: "text-default-secondary",
};

export type ArtifactPlacement = "drawer" | "dialog";

interface ArtifactPanelProps {
  state: ArtifactsState;
  placement: ArtifactPlacement;
  /** Switches between the drawer and the dialog; absent where the dialog is the only placement (a case page). */
  onPlacementChange?: (placement: ArtifactPlacement) => void;
  onOpen: (id: string) => void;
  onSelectVersion: (index: number) => void;
  onClose: () => void;
  /** Exports a rendered copy (PDF, DOCX) through the platform's renderer, when wired. */
  onExportRendered?: (version: ArtifactVersion, format: "pdf" | "docx") => void;
  /**
   * Saves the person's edit of *version* as the artifact's next version; absent
   * where the reader may not change it (a shared or read-only view), which
   * hides the Edit action.
   */
  onSaveVersion?: (version: ArtifactVersion, content: string) => Promise<void>;
  /**
   * Opens the Share dialog of *version*'s artifact; absent where the reader may
   * not share it (only the conversation's owner or an admin shares).
   */
  onShare?: (version: ArtifactVersion) => void;
  /**
   * The Chat action: a conversation about *version*'s artifact, the artifact
   * pinned beside it; absent where the page cannot open one (chat off).
   */
  onChat?: (artifact: Artifact, version: ArtifactVersion) => void;
}

/* ---------- Rendering ---------- */

const HighlightedCode = memo(function HighlightedCode({
  text,
  language,
}: {
  text: string;
  language: ArtifactLanguage;
}) {
  const lines = useMemo(() => text.split("\n"), [text]);
  return (
    <pre
      data-testid="artifact-code"
      className="m-0 min-w-max p-4 text-[13px] leading-[1.7] font-mono-plex"
    >
      {lines.map((line, n) => (
        // eslint-disable-next-line react/no-array-index-key -- a line has no identity but its place
        <div key={n} className="flex">
          <span aria-hidden="true" className="w-10 shrink-0 select-none pr-4 text-right text-default-secondary tabular-nums">
            {n + 1}
          </span>
          <code className="whitespace-pre">
            {tokenizeLine(line, language).map((tok, i) => (
              // eslint-disable-next-line react/no-array-index-key -- tokens of one line, in order
              <span key={i} className={TOKEN_CLASS[tok.kind]}>
                {tok.text}
              </span>
            ))}
          </code>
        </div>
      ))}
    </pre>
  );
});

function CsvTable({ text }: { text: string }) {
  const rows = useMemo(() => parseCsv(text), [text]);
  if (rows.length === 0) return null;
  const [head, ...body] = rows;
  return (
    <div className="overflow-auto p-4">
      <table data-testid="artifact-csv" className="min-w-full border-collapse content-compact">
        <thead>
          <tr>
            {head.map((cell, i) => (
              // eslint-disable-next-line react/no-array-index-key -- columns in order
              <th key={i} className="border-b border-elevation-subtle-soft px-3 py-2 text-left font-medium text-default-primary">
                {cell}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {body.map((row, r) => (
            // eslint-disable-next-line react/no-array-index-key -- rows in order
            <tr key={r} className="odd:bg-elevation-hover">
              {row.map((cell, i) => (
                // eslint-disable-next-line react/no-array-index-key -- cells in order
                <td key={i} className="border-b border-elevation-subtle-soft px-3 py-1.5 text-default-secondary">
                  {cell}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function HtmlPreview({ html, title }: { html: string; title: string }) {
  // Runnable and isolated: the reasoning is in artifact-runnable-page.ts (#5248).
  // A new frame per text, so a page that navigated its own frame never receives the next one.
  return <RunnableFrame key={html} html={html} title={title} />;
}

function RunnableFrame({ html, title }: { html: string; title: string }) {
  const frame = useRef<HTMLIFrameElement>(null);
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      const target = frame.current?.contentWindow;
      if (!target || event.source !== target || !isFrameReady(event.data)) return;
      target.postMessage(runnablePageMessage(html), "*");
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [html]);
  return (
    <iframe
      ref={frame}
      data-testid="artifact-html"
      title={title}
      sandbox={RUNNABLE_FRAME_SANDBOX}
      src={RUNNABLE_FRAME_URL}
      referrerPolicy="no-referrer"
      className="h-full w-full border-0"
    />
  );
}

function ArtifactBody({
  version,
  language,
  filename,
  view,
}: {
  version: ArtifactVersion;
  language: ArtifactLanguage;
  filename: string;
  view: "preview" | "source";
}) {
  const { t_i18n } = useFormatter();
  if (version.tooLarge) {
    return (
      <p data-testid="artifact-too-large" className="p-6 content-base text-default-secondary">
        {t_i18n("This artifact is too large to show here. Download it from its file card.")}
      </p>
    );
  }
  const text = version.content;
  if (view === "preview" && hasPreview(language)) {
    if (language === "markdown") {
      return (
        <div data-testid="artifact-markdown" className="px-6 py-4">
          <ChatMarkdown content={text} />
        </div>
      );
    }
    if (language === "html") return <HtmlPreview html={text} title={filename} />;
    if (language === "csv") return <CsvTable text={text} />;
  }
  const shown = language === "json" && version.complete ? prettyJson(text) : text;
  return <HighlightedCode text={shown} language={language === "markdown" ? "text" : language} />;
}

/* ---------- Header ---------- */

function useArtifactExport(version: ArtifactVersion) {
  const { toast } = useToast();
  const { t_i18n } = useFormatter();
  const save = (content: string, filename: string, type: string) => {
    const blob = new Blob([content], { type });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  };
  const copy = async () => {
    try {
      await writeToClipboard(version.content);
      toast({ title: t_i18n("Copied to the clipboard"), variant: "success" });
    } catch {
      toast({ title: t_i18n("Copy failed"), variant: "error" });
    }
  };
  return { save, copy };
}

function ArtifactHeader({
  artifact,
  version,
  index,
  state,
  placement,
  view,
  onView,
  onPlacementChange,
  onOpen,
  onSelectVersion,
  onClose,
  onExportRendered,
  onShare,
  onChat,
  editing,
}: {
  artifact: Artifact;
  version: ArtifactVersion;
  index: number;
  state: ArtifactsState;
  placement: ArtifactPlacement;
  view: "preview" | "source";
  onView: (view: "preview" | "source") => void;
  /** The Edit mode: its state and actions, absent where the reader may not edit. */
  editing?: { active: boolean; dirty: boolean; saving: boolean; onEdit: () => void; onSave: () => void; onCancel: () => void };
} & Omit<ArtifactPanelProps, "state" | "placement" | "onSaveVersion">) {
  const { t_i18n } = useFormatter();
  const { save, copy } = useArtifactExport(version);
  const count = artifact.versions.length;
  const ext = sourceExtension(artifact.filename);
  const exportItems: OverflowMenuItem[] = [
    {
      id: "artifact-export-source",
      label: t_i18n("Download as .{extension}", { extension: ext }),
      glyph: "download",
      onSelect: () => save(version.content, artifact.filename, "text/plain;charset=utf-8"),
      disabled: version.tooLarge,
    },
  ];
  if (artifact.language === "markdown") {
    exportItems.push({
      id: "artifact-export-html",
      label: t_i18n("Download as .{extension}", { extension: "html" }),
      glyph: "download",
      onSelect: () => {
        const node = document.querySelector('[data-testid="artifact-markdown"]');
        const html = `<!doctype html><meta charset="utf-8"><title>${artifact.filename}</title>${node?.innerHTML ?? ""}`;
        save(html, exportFilename(artifact.filename, "html"), "text/html;charset=utf-8");
      },
      disabled: !version.complete || view !== "preview",
    });
    if (onExportRendered) {
      for (const format of ["pdf", "docx"] as const) {
        exportItems.push({
          id: `artifact-export-${format}`,
          label: t_i18n("Download as .{extension}", { extension: format }),
          glyph: "download",
          onSelect: () => onExportRendered(version, format),
          // The platform renders the stored copy: a version still streaming has none yet.
          disabled: !version.complete || !version.fileId || version.tooLarge,
        });
      }
    }
  }
  if (artifact.language === "json" && version.complete) {
    exportItems.push({
      id: "artifact-export-pretty",
      label: t_i18n("Download formatted JSON"),
      glyph: "download",
      onSelect: () => save(prettyJson(version.content), artifact.filename, "application/json"),
    });
  }
  const switchItems: OverflowMenuItem[] = state.artifacts.map((a) => ({
    id: `artifact-switch-${a.id}`,
    label: a.filename,
    onSelect: () => onOpen(a.id),
    checked: a.id === artifact.id,
  }));

  return (
    <div className="flex shrink-0 flex-col gap-2 border-b border-elevation-subtle-soft px-4 py-3">
      <div className="flex min-w-0 items-center gap-2">
        <DsIcon name="file" size={16} aria-hidden className="shrink-0 text-default-secondary" />
        {state.artifacts.length > 1 ? (
          <OverflowMenu
            items={switchItems}
            label={t_i18n("Switch artifact")}
            // The library Button wraps its children in a span that keeps its content width:
            // without min-w-0 on it the name overflows across the header actions (UX r2 probe).
            className="min-w-0 max-w-full [&>span]:min-w-0 [&>span]:max-w-full"
            trigger={<TruncatedText text={artifact.filename} className="content-base font-medium text-default-primary" />}
          />
        ) : (
          <span data-testid="artifact-title" className="min-w-0">
            <TruncatedText text={artifact.filename} className="content-base font-medium text-default-primary" />
          </span>
        )}
        <div className="ml-auto flex shrink-0 items-center gap-1">
          {editing?.active ? (
            <>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                data-testid="artifact-edit-cancel"
                onClick={editing.onCancel}
                disabled={editing.saving}
              >
                {t_i18n("Cancel")}
              </Button>
              <Button
                type="button"
                size="sm"
                data-testid="artifact-edit-save"
                onClick={editing.onSave}
                disabled={!editing.dirty || editing.saving}
              >
                {editing.saving ? t_i18n("Saving…") : t_i18n("Save as a new version")}
              </Button>
            </>
          ) : (
            editing && (
              <Tip content={t_i18n("Edit")}>
                <IconButton
                  type="button"
                  variant="default"
                  priority="tertiary"
                  size="sm"
                  data-testid="artifact-edit"
                  aria-label={t_i18n("Edit {filename}", { filename: artifact.filename })}
                  onClick={editing.onEdit}
                  disabled={!version.complete || version.tooLarge}
                  icon={<DsIcon name="pencil" size={16} aria-hidden />}
                />
              </Tip>
            )
          )}
          <Tip content={t_i18n("Copy")}>
            <IconButton
              type="button"
              variant="default"
              priority="tertiary"
              size="sm"
              aria-label={t_i18n("Copy {filename}", { filename: artifact.filename })}
              onClick={copy}
              disabled={version.tooLarge}
              icon={<DsIcon name="copy" size={16} aria-hidden />}
            />
          </Tip>
          <OverflowMenu
            items={exportItems}
            label={t_i18n("Export {filename}", { filename: artifact.filename })}
            size="sm"
            className="size-6 p-0"
            trigger={<DsIcon name="download" size={16} aria-hidden />}
          />
          {onChat && !editing?.active && (
            <Tip content={t_i18n("Chat about it")}>
              <IconButton
                type="button"
                variant="default"
                priority="tertiary"
                size="sm"
                data-testid="artifact-chat"
                aria-label={t_i18n("Chat about {filename}", { filename: artifact.filename })}
                onClick={() => onChat(artifact, version)}
                // A version still streaming is not written yet: the chat opens on a whole text.
                disabled={!version.complete || version.tooLarge}
                icon={<DsIcon name="message-square" size={16} aria-hidden />}
              />
            </Tip>
          )}
          {onShare && !editing?.active && (
            <Tip content={t_i18n("Share")}>
              <IconButton
                type="button"
                variant="default"
                priority="tertiary"
                size="sm"
                data-testid="artifact-share"
                aria-label={t_i18n("Share {filename}", { filename: artifact.filename })}
                onClick={() => onShare(version)}
                // The share names the stored artifact: a version still streaming has none yet.
                disabled={!version.complete || !version.fileId}
                icon={<DsIcon name="share-2" size={16} aria-hidden />}
              />
            </Tip>
          )}
          {onPlacementChange && (
          <Tip content={placement === "drawer" ? t_i18n("Open in a dialog") : t_i18n("Open beside the chat")}>
            <IconButton
              type="button"
              variant="default"
              priority="tertiary"
              size="sm"
              data-testid="artifact-placement"
              aria-label={placement === "drawer" ? t_i18n("Open in a dialog") : t_i18n("Open beside the chat")}
              onClick={() => onPlacementChange(placement === "drawer" ? "dialog" : "drawer")}
              icon={<DsIcon name={placement === "drawer" ? "maximize-2" : "shrink"} size={16} aria-hidden />}
            />
          </Tip>
          )}
          <Tip content={t_i18n("Close")}>
            <IconButton
              type="button"
              variant="default"
              priority="tertiary"
              size="sm"
              data-testid="artifact-close"
              aria-label={t_i18n("Close the artifact")}
              onClick={onClose}
              icon={<DsIcon name="x" size={16} aria-hidden />}
            />
          </Tip>
        </div>
      </div>
      <div className="flex min-w-0 items-center gap-2">
        {hasPreview(artifact.language) && !editing?.active && (
          <div role="tablist" aria-label={t_i18n("Artifact view")} className="flex items-center gap-1">
            {(["preview", "source"] as const).map((v) => (
              <button
                key={v}
                type="button"
                role="tab"
                aria-selected={view === v}
                data-testid={`artifact-view-${v}`}
                onClick={() => onView(v)}
                className={cn(
                  "rounded-sm px-2 py-1 content-compact transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus",
                  view === v ? "bg-elevation-hover text-default-primary" : "text-default-secondary hover:text-default-primary",
                )}
              >
                {v === "preview" ? t_i18n("Preview") : t_i18n("Source")}
              </button>
            ))}
          </div>
        )}
        <span className="content-compact text-default-secondary">{artifact.language}</span>
        {/* The state sits on the tab row, so the title keeps the header's width (self-check, fr at 1080). */}
        {artifact.updating ? (
          <span data-testid="artifact-updating" className="shrink-0 animate-pulse content-compact text-accent">
            {t_i18n("Updating…")}
          </span>
        ) : (
          !version.complete && (
            // Nothing written yet: the model is still preparing the call (#5248).
            <span data-testid="artifact-writing" className="shrink-0 animate-pulse content-compact text-accent">
              {version.content.length === 0 ? t_i18n("Preparing…") : t_i18n("Writing…")}
            </span>
          )
        )}
        {count > 1 && !editing?.active && (
          <div className="ml-auto flex items-center gap-1" data-testid="artifact-versions">
            <IconButton
              type="button"
              variant="default"
              priority="tertiary"
              size="sm"
              aria-label={t_i18n("Previous version")}
              disabled={index === 0}
              onClick={() => onSelectVersion(index - 1)}
              icon={<DsIcon name="chevron-left" size={16} aria-hidden />}
            />
            <span className="content-compact tabular-nums text-default-secondary">
              {t_i18n("Version {current} of {total}", { current: index + 1, total: count })}
            </span>
            <IconButton
              type="button"
              variant="default"
              priority="tertiary"
              size="sm"
              aria-label={t_i18n("Next version")}
              disabled={index === count - 1}
              onClick={() => onSelectVersion(index + 1)}
              icon={<DsIcon name="chevron-right" size={16} aria-hidden />}
            />
          </div>
        )}
      </div>
    </div>
  );
}

/* ---------- The panel ---------- */

function ArtifactView(
  props: ArtifactPanelProps & {
    fill?: boolean;
    /** Receives the view's close, the discard confirm included, for a dismiss the view does not own (Escape, the overlay). */
    closeRef?: { current: (() => Promise<void>) | null };
  },
) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const shown = activeArtifact(props.state);
  const [view, setView] = useState<"preview" | "source">("preview");
  // The Edit mode: the draft of the version on screen, null when not editing.
  const [draft, setDraft] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [confirmEl, confirm] = useConfirm();
  const shownKey = shown ? `${shown.artifact.id}#${shown.index}` : "";
  // Another artifact or version on screen ends the edit of the previous one.
  useEffect(() => {
    setDraft(null);
  }, [shownKey]);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const streaming = !!shown && !shown.version.complete;
  // While the agent writes, the view follows the end of the text unless the
  // reader scrolled up to read.
  const content = shown?.version.content;
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !streaming) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 120) el.scrollTop = el.scrollHeight;
  }, [content, streaming]);
  if (!shown) return null;
  const { artifact, version, index } = shown;
  // Source while streaming HTML: a half-written page in an iframe flickers.
  const effectiveView = streaming && artifact.language === "html" ? "source" : view;
  const { onSaveVersion, onClose, closeRef, ...headerProps } = props;
  const dirty = draft !== null && draft !== version.content;
  const leaveEdit = async (): Promise<boolean> => {
    if (!dirty) return true;
    return confirm({
      title: t_i18n("Discard your changes?"),
      description: t_i18n("Your edit of {filename} is not saved.", { filename: artifact.filename }),
      confirmLabel: t_i18n("Discard"),
      variant: "warning",
    });
  };
  const editing = onSaveVersion
    ? {
        active: draft !== null,
        dirty,
        saving,
        onEdit: () => setDraft(version.content),
        onCancel: async () => {
          if (await leaveEdit()) setDraft(null);
        },
        onSave: async () => {
          if (draft === null || !dirty) return;
          setSaving(true);
          try {
            await onSaveVersion(version, draft);
            setDraft(null);
            toast({ title: t_i18n("Saved as a new version"), variant: "success" });
          } catch {
            // One translated toast: the server's own text is English (UX round 2, B1).
            toast({ title: t_i18n("Save failed"), variant: "error" });
          } finally {
            setSaving(false);
          }
        },
      }
    : undefined;
  const close = async () => {
    if (await leaveEdit()) {
      setDraft(null);
      onClose();
    }
  };
  if (closeRef) closeRef.current = close;
  return (
    <div className="flex h-full min-h-0 flex-col bg-elevation-default">
      <ArtifactHeader
        {...headerProps}
        onClose={close}
        artifact={artifact}
        version={version}
        index={index}
        view={effectiveView}
        onView={setView}
        editing={editing}
      />
      <div
        ref={scrollRef}
        className={cn(
          "min-h-0 flex-1 overflow-auto",
          ((artifact.language === "html" && effectiveView === "preview") || draft !== null) && "overflow-hidden",
        )}
      >
        {draft !== null ? (
          <ArtifactEditor
            draft={draft}
            onDraft={setDraft}
            language={artifact.language}
            filename={artifact.filename}
            preview={
              <ArtifactBody
                version={{ ...version, content: draft }}
                language={artifact.language}
                filename={artifact.filename}
                view="preview"
              />
            }
          />
        ) : (
          <ArtifactBody version={version} language={artifact.language} filename={artifact.filename} view={effectiveView} />
        )}
      </div>
      {confirmEl}
    </div>
  );
}

/**
 * The drawer placement: a resizable column on the right of the chat. It
 * slides in (width from 0) the moment an artifact opens, so the transcript
 * column resizes smoothly instead of jumping.
 */
function ArtifactDrawer(props: ArtifactPanelProps & { available: number | null; onAvailable: (width: number) => void }) {
  const { t_i18n } = useFormatter();
  const { available, onAvailable, ...viewProps } = props;
  const open = props.placement === "drawer" && !!activeArtifact(props.state);
  const asideRef = useRef<HTMLElement | null>(null);
  // The chat area the drawer shares (its parent row): the drawer never takes
  // what the chat column needs (B1), whatever the viewport and the sidebar.
  useEffect(() => {
    const row = asideRef.current?.parentElement;
    if (!row) return;
    const measure = () => onAvailable(row.clientWidth);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(row);
    return () => observer.disconnect();
  }, [onAvailable]);
  const panel = useResizableWidth({
    defaultWidth: PANEL_DEFAULT_WIDTH,
    minWidth: PANEL_MIN_WIDTH,
    maxWidth: (viewport) =>
      available === null ? Math.floor(viewport * PANEL_MAX_FRACTION) : artifactDrawerMaxWidth(available),
    storageKey: PANEL_WIDTH_KEY,
    edge: "start",
  });
  return (
    <aside
      ref={asideRef}
      aria-label={t_i18n("Artifact")}
      aria-hidden={!open}
      data-testid="artifact-drawer"
      data-open={open ? "true" : "false"}
      className={cn(
        "relative h-full shrink-0 overflow-hidden border-l border-elevation-subtle-soft",
        !panel.isResizing && "transition-[width] duration-300 ease-out motion-reduce:transition-none",
        panel.isResizing && "select-none",
        !open && "border-l-0",
      )}
      style={{ width: open ? panel.width : 0 }}
    >
      {open && panel.canResize && (
        <Tip content={t_i18n("Drag to resize the panel - double-click to reset")} side="left">
          <div
            {...panel.handleProps}
            aria-label={t_i18n("Resize the artifact panel")}
            data-testid="artifact-resize"
            className="group absolute inset-y-0 left-0 z-20 w-2 cursor-col-resize touch-none outline-none"
          >
            <span
              aria-hidden="true"
              className={cn(
                "absolute inset-y-0 left-0 w-px transition-[width,background-color] duration-150",
                panel.isResizing ? "w-0.5 bg-accent" : "bg-transparent group-hover:w-0.5 group-hover:bg-accent/70 group-focus-visible:w-0.5 group-focus-visible:bg-accent",
              )}
            />
          </div>
        </Tip>
      )}
      {open && (
        <div className="h-full" style={{ width: panel.width }}>
          <ArtifactView {...viewProps} />
        </div>
      )}
    </aside>
  );
}

/** The dialog placement: the same view, wide, over the chat (or over a case page, alone). */
export function ArtifactDialog(props: ArtifactPanelProps) {
  const shown = activeArtifact(props.state);
  const open = props.placement === "dialog" && !!shown;
  // Escape and the overlay go through the view's close, so an unsaved edit
  // asks before it is discarded (B5), like the header's close.
  const closeRef = useRef<(() => Promise<void>) | null>(null);
  const dismiss = () => {
    if (closeRef.current) void closeRef.current();
    else props.onClose();
  };
  return (
    <Dialog open={open} onOpenChange={(next) => !next && dismiss()}>
      {/* The header carries the one close of this view (B4): the dialog's own is hidden. */}
      <DialogContent
        data-testid="artifact-dialog"
        hideCloseButton
        className="flex h-[85vh] max-w-[min(1200px,92vw)] flex-col gap-0 overflow-hidden p-0"
      >
        <DialogTitle className="sr-only">{shown?.artifact.filename ?? ""}</DialogTitle>
        {open && <ArtifactView {...props} closeRef={closeRef} />}
      </DialogContent>
    </Dialog>
  );
}

/**
 * Both placements; the page puts this beside the chat panel. Where the chat
 * area is too narrow for the drawer beside a usable chat column, the artifact
 * opens in the dialog, and the placement switch is left out.
 */
export function ArtifactSurface(props: ArtifactPanelProps): ReactNode {
  const [available, setAvailable] = useState<number | null>(null);
  const onAvailable = useCallback((width: number) => setAvailable(width), []);
  const narrow = available !== null && !artifactDrawerFits(available);
  const placement: ArtifactPlacement = narrow ? "dialog" : props.placement;
  const onPlacementChange = narrow ? undefined : props.onPlacementChange;
  return (
    <>
      <ArtifactDrawer
        {...props}
        placement={placement}
        onPlacementChange={onPlacementChange}
        available={available}
        onAvailable={onAvailable}
      />
      <ArtifactDialog {...props} placement={placement} onPlacementChange={onPlacementChange} />
    </>
  );
}
