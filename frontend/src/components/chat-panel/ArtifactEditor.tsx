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
 * The Edit mode of an artifact: the person changes the text in place and
 * saves it as the artifact's next version (the agent's next edit starts from
 * it). A source editor for every format; Markdown and HTML show their
 * rendered preview beside it, live, so the edit is read as it will look.
 */
import { useId, type ReactNode } from "react";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { hasPreview, type ArtifactLanguage } from "@/pages/chat/artifacts";

export function ArtifactEditor({
  draft,
  onDraft,
  language,
  filename,
  preview,
}: {
  draft: string;
  onDraft: (text: string) => void;
  language: ArtifactLanguage;
  filename: string;
  /** The rendered view of the draft, for a format that has one. */
  preview: ReactNode;
}) {
  const { t_i18n } = useFormatter();
  const id = useId();
  const split = hasPreview(language) && language !== "csv";
  return (
    <div data-testid="artifact-editor" className={cn("grid h-full min-h-0", split ? "grid-cols-2" : "grid-cols-1")}>
      <label htmlFor={id} className="sr-only">
        {t_i18n("Edit {filename}", { filename })}
      </label>
      <textarea
        id={id}
        data-testid="artifact-editor-input"
        value={draft}
        onChange={(event) => onDraft(event.target.value)}
        spellCheck={language === "markdown" || language === "text"}
        className="h-full min-h-0 w-full resize-none border-0 bg-elevation-default p-4 font-mono-plex text-[13px] leading-[1.7] text-default-primary outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-focus"
      />
      {split && (
        <div
          data-testid="artifact-editor-preview"
          aria-label={t_i18n("Preview")}
          className="min-h-0 overflow-auto border-l border-elevation-subtle-soft"
        >
          {preview}
        </div>
      )}
    </div>
  );
}
