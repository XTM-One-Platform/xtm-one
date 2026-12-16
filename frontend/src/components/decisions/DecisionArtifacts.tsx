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
 * The drafted rules a decision approves, each shown as an artifact (#5742): its title, technique and
 * rule language, the rule as code with its indentation kept, Copy and Download (a file named after
 * the rule and its language). Fed by the decision's own `rule_draft` / `approved_artefact` and each
 * entry of `folded_artefacts`, as the backend reads them (`decision_artifacts.py`); the card's
 * context names each one in a line instead of repeating its text. Shared by the decision card
 * (Waiting for you, the work item card) and the case page.
 */
import { useState } from "react";
import { Icon } from "@filigran/design-system";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useFormatter } from "@/i18n";
import { saveBlobAs } from "@/lib/utils";
import type { DecisionArtifact } from "@/types";

const COPY_FEEDBACK_MS = 2000;

/** The file extension of a rule language; `txt` for one not known. Pure: tests read it. */
export function artifactExtension(language: string | null | undefined): string {
  const lang = (language ?? "").trim().toLowerCase();
  const known: Record<string, string> = { kql: "kql", spl: "spl", sigma: "yml", yara: "yar", eql: "eql", esql: "esql", lucene: "txt", sql: "sql" };
  return known[lang] ?? "txt";
}

/** The download name: the title (else the technique) and the language, as a safe file name. Pure: tests read it. */
export function artifactFileName(artifact: DecisionArtifact): string {
  const base = [artifact.title || artifact.technique || "drafted-rule", artifact.language ?? ""]
    .map((part) => part.trim())
    .filter(Boolean)
    .join("-")
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 80);
  return `${base || "drafted-rule"}.${artifactExtension(artifact.language)}`;
}

function ArtifactCard({ artifact, testId }: { artifact: DecisionArtifact; testId: string }) {
  const { t_i18n } = useFormatter();
  const [copied, setCopied] = useState(false);
  const fileName = artifactFileName(artifact);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(artifact.code);
      setCopied(true);
      setTimeout(() => setCopied(false), COPY_FEEDBACK_MS);
    } catch {
      setCopied(false);
    }
  };

  return (
    <div data-testid={testId} className="overflow-hidden rounded-sm border border-elevation-subtle-soft bg-elevation-hover">
      <div className="flex flex-wrap items-center gap-2 border-b border-elevation-subtle-soft px-4 py-2">
        <Icon name="file-text" size={16} aria-hidden className="shrink-0 text-default-secondary" />
        <span className="content-compact min-w-0 flex-1 break-words font-medium text-default-primary" data-testid={`${testId}-title`}>
          {artifact.title || t_i18n("Drafted rule")}
        </span>
        {artifact.technique && (
          <Badge variant="secondary" className="content-caption shrink-0" data-testid={`${testId}-technique`}>
            {artifact.technique}
          </Badge>
        )}
        {artifact.language && (
          <Badge variant="outline" className="content-caption shrink-0 font-mono-plex" data-testid={`${testId}-language`}>
            {artifact.language}
          </Badge>
        )}
        <Button type="button" variant="ghost" size="sm" className="gap-1.5" onClick={copy} data-testid={`${testId}-copy`}>
          <Icon name={copied ? "check" : "copy"} size={16} aria-hidden />
          {copied ? t_i18n("Copied") : t_i18n("Copy")}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="gap-1.5"
          aria-label={t_i18n("Download {name}", { name: fileName })}
          onClick={() => saveBlobAs(new Blob([artifact.code], { type: "text/plain;charset=utf-8" }), fileName)}
          data-testid={`${testId}-download`}
        >
          <Icon name="download" size={16} aria-hidden />
          {t_i18n("Download")}
        </Button>
      </div>
      <div className="max-h-96 overflow-auto p-4">
        <pre className="m-0">
          <code className="block whitespace-pre font-mono-plex text-[13px] leading-[1.7] text-default-secondary" data-testid={`${testId}-code`}>
            {artifact.code}
          </code>
        </pre>
      </div>
    </div>
  );
}

/** Every drafted rule a decision approves, one artifact each; nothing when there is none. */
export function DecisionArtifacts({ artifacts, testId = "decision-artifacts" }: { artifacts?: readonly DecisionArtifact[] | null; testId?: string }) {
  const { t_i18n } = useFormatter();
  const shown = (artifacts ?? []).filter((artifact) => artifact.code.trim());
  if (shown.length === 0) return null;
  return (
    <section className="space-y-2" data-testid={testId} aria-label={t_i18n("Drafted rules")}>
      <h4 className="content-caption font-medium text-default-secondary">
        {t_i18n("{count, plural, one {Drafted rule to approve} other {# drafted rules to approve}}", { count: shown.length })}
      </h4>
      {shown.map((artifact, index) => (
        <ArtifactCard key={`${artifact.key}-${index}`} artifact={artifact} testId={`${testId}-${index}`} />
      ))}
    </section>
  );
}
