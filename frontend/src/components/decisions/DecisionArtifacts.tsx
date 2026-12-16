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
import { Icon } from "@filigran/design-system";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { CodeBlock } from "@/components/ui/code-block";
import { useFormatter } from "@/i18n";
import { saveBlobAs } from "@/lib/utils";
import type { DecisionArtifact } from "@/types";

/** Longest file name stem; the title part is cut, never the language. */
const MAX_STEM = 80;

/** The file extension of a rule language; `txt` for one not known. Pure. */
function artifactExtension(language: string | null | undefined): string {
  const lang = (language ?? "").trim().toLowerCase();
  const known: Record<string, string> = { kql: "kql", spl: "spl", sigma: "yml", yara: "yar", eql: "eql", esql: "esql", lucene: "txt", sql: "sql" };
  return known[lang] ?? "txt";
}

function slug(text: string): string {
  return text.trim().toLowerCase().replace(/[^a-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "");
}

/** The download name: the title (else the technique) and the language, as a safe file name. Pure: tests read it. */
export function artifactFileName(artifact: DecisionArtifact): string {
  const language = slug(artifact.language ?? "");
  const room = MAX_STEM - (language ? language.length + 1 : 0);
  const title = slug(artifact.title || artifact.technique || "drafted-rule").slice(0, Math.max(room, 1)).replace(/-+$/, "");
  const base = [title, language].filter(Boolean).join("-");
  return `${base || "drafted-rule"}.${artifactExtension(artifact.language)}`;
}

function ArtifactCard({ artifact, testId }: { artifact: DecisionArtifact; testId: string }) {
  const { t_i18n } = useFormatter();
  const fileName = artifactFileName(artifact);
  return (
    <CodeBlock
      code={artifact.code}
      language={artifact.language}
      title={artifact.title || t_i18n("Drafted rule")}
      bounded
      testId={testId}
      badges={
        artifact.technique ? (
          <Badge variant="outline" className="content-caption shrink-0" data-testid={`${testId}-technique`}>
            {artifact.technique}
          </Badge>
        ) : null
      }
      actions={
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
      }
    />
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
        {t_i18n("Drafted rules")}
      </h4>
      {shown.map((artifact, index) => (
        <ArtifactCard key={`${artifact.key}-${index}`} artifact={artifact} testId={`${testId}-${index}`} />
      ))}
    </section>
  );
}
