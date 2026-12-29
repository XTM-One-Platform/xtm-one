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

// An entry's answer as read on the run detail: rendered, copied, downloaded, and its extracted prediction.

import { Icon } from "@filigran/design-system";
import { useState, useCallback, useMemo } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import remarkBreaks from "remark-breaks";
import { Badge } from "@/components/ui/badge";
import { Tip } from "@/components/ui/tooltip";
import { InfoLabel } from "@/components/ui/info-tip";
import { judgeSubScoreDescription } from "@/lib/evaluation-glossary";
import { EXTRACTED_PREVIEW_CHARS, renderExtractedPrediction } from "@/lib/extracted-prediction";
import { cn, pluralize } from "@/lib/utils";
import { useFormatter } from "@/i18n";
import { COPY_FEEDBACK_DELAY } from "@/lib/constants";
import type { ExtractedPrediction } from "@/types";
import { RUN_PAGE_NOTES, outputKindNote } from "./notes";
import { detectOutputFormat, type OutputFormat } from "./output-format";

export function DownloadButton({ text, format, filename }: { text: string; format: OutputFormat; filename: string }) {
  const { t_i18n } = useFormatter();
  const ext = format === "json" ? "json" : "md";
  const mime = format === "json" ? "application/json" : "text/markdown";
  const handleDownload = useCallback(() => {
    const blob = new Blob([text], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${filename}.${ext}`;
    a.click();
    URL.revokeObjectURL(url);
  }, [text, mime, ext, filename]);

  return (
    <Tip content={t_i18n("Download")}>
      <button aria-label={t_i18n("Download")}
        type="button"
        onClick={handleDownload}
        className="h-6 w-6 flex items-center justify-center rounded-sm text-default-secondary hover:text-default-primary hover:bg-elevation-hover transition-colors"
      >
        <Icon name="download" className="h-3 w-3" />
      </button>
    </Tip>
  );
}

export function CopyButton({ text }: { text: string }) {
  const { t_i18n } = useFormatter();
  const [copied, setCopied] = useState(false);
  const handleCopy = useCallback(() => {
    navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), COPY_FEEDBACK_DELAY);
  }, [text]);

  return (
    <Tip content={t_i18n("Copy")}>
      <button
        aria-label={t_i18n("Copy")}
        type="button"
        onClick={handleCopy}
        className="h-6 w-6 flex items-center justify-center rounded-sm text-default-secondary hover:text-default-primary hover:bg-elevation-hover transition-colors"
      >
        {copied ? <Icon name="check" className="h-3 w-3 text-feedback-success-primary" /> : <Icon name="copy" className="h-3 w-3" />}
      </button>
    </Tip>
  );
}

export function AgentOutput({ text }: { text: string }) {
  const format = useMemo(() => detectOutputFormat(text), [text]);

  if (format === "json") {
    let formatted: string;
    try { formatted = JSON.stringify(JSON.parse(text.trim()), null, 2); } catch { formatted = text; }
    return (
      <pre className="bg-elevation-hover rounded-sm p-3 max-h-48 overflow-auto content-compact font-mono-plex text-feedback-success-primary whitespace-pre-wrap break-words">
        {formatted}
      </pre>
    );
  }

  if (format === "markdown") {
    return (
      <div className="bg-elevation-hover rounded-sm p-3 max-h-48 overflow-auto prose prose-invert prose-sm max-w-none prose-p:text-default-secondary prose-p:my-2 prose-p:whitespace-pre-line prose-headings:text-default-primary prose-headings:mt-3 prose-headings:mb-1 prose-strong:text-default-primary prose-li:text-default-secondary prose-li:whitespace-pre-line prose-ul:my-2 prose-ol:my-2">
        <ReactMarkdown remarkPlugins={[remarkGfm, remarkBreaks]}>{text}</ReactMarkdown>
      </div>
    );
  }

  return (
    <pre className="bg-elevation-hover rounded-sm p-3 max-h-48 overflow-auto content-base text-default-secondary whitespace-pre-wrap break-words">
      {text}
    </pre>
  );
}

/** The extracted value, pretty-printed when it is JSON and bounded either way. */
export function ExtractedPredictionPanel({
  extracted,
  filename,
}: {
  extracted: ExtractedPrediction;
  filename: string;
}) {
  const { t_i18n } = useFormatter();
  const { text, hidden } = useMemo(
    () => renderExtractedPrediction(extracted.prediction),
    [extracted.prediction],
  );

  return (
    <div className="flex flex-col">
      <div className="flex items-center justify-between mb-1 gap-2">
        <h4 className="content-compact font-medium text-accent/90 uppercase tracking-wider truncate">
          <InfoLabel content={t_i18n(RUN_PAGE_NOTES.extracted)}>{t_i18n("Extracted: scored")}</InfoLabel>
        </h4>
        <div className="flex items-center gap-2 shrink-0">
          {extracted.output_kind && (
            <InfoLabel content={t_i18n(outputKindNote(extracted.output_kind))}>
              <Badge variant="outline" className="text-[9px]">{extracted.output_kind}</Badge>
            </InfoLabel>
          )}
          {extracted.item_count !== null && extracted.item_count !== undefined && (
            <span className="content-caption text-default-secondary">
              {extracted.item_count} {pluralize(extracted.item_count, "item")}
            </span>
          )}
          <DownloadButton text={extracted.prediction} format="json" filename={filename} />
          <CopyButton text={extracted.prediction} />
        </div>
      </div>
      <div className="flex-1">
        <pre className="bg-accent/[0.04] border border-accent/20 rounded-sm p-3 max-h-48 overflow-auto content-compact font-mono-plex text-accent/90 whitespace-pre-wrap break-words">
          {text}
        </pre>
        {hidden > 0 && (
          <p className="content-caption text-default-secondary mt-1">
            {t_i18n("Bounded to the first {count} characters.", {
              count: EXTRACTED_PREVIEW_CHARS.toLocaleString(),
            })}{" "}
            {t_i18n("The stored value is whole: copy or download it.")}
          </p>
        )}
      </div>
    </div>
  );
}

export function SubScoreBar({ subScoreKey, label, value, color }: { subScoreKey: string; label: string; value: number; color: string }) {
  const { t_i18n } = useFormatter();
  const description = judgeSubScoreDescription(subScoreKey);
  return (
    <div className="flex items-center gap-2 content-compact">
      <span className={cn("w-40 shrink-0", color)}>
        {description ? <InfoLabel content={t_i18n(description)}>{label}</InfoLabel> : label}
      </span>
      <div className="flex-1 h-1.5 bg-elevation-hover rounded-full overflow-hidden">
        <div
          className="h-full bg-accent rounded-full transition-all"
          style={{ width: `${value}%` }}
        />
      </div>
      <span className="w-8 text-right text-default-secondary">{value}</span>
    </div>
  );
}
