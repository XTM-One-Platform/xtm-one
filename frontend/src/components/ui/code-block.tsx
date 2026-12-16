// SPDX-License-Identifier: Apache-2.0

/**
 * The one code block of the app (#5742): a header (an optional title, extra badges, the language
 * as an outline chip, Copy and any further actions) above the code, indentation kept. A fenced
 * block of a chat answer (`ChatMarkdown`) and a drafted rule of a decision (`DecisionArtifacts`)
 * both render it, so the two never drift apart; tests_unit/code-block-chrome.test.ts keeps any
 * other file from re-declaring this chrome.
 */
import { useState, type ReactNode } from "react";
import { Icon } from "@filigran/design-system";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { writeToClipboard } from "@/components/ui/copy-icon-button";
import { useFormatter } from "@/i18n";
import { COPY_FEEDBACK_DELAY } from "@/lib/constants";
import { cn } from "@/lib/utils";

interface CodeBlockProps {
  code: string;
  language?: string | null;
  /** A title on the left of the header (a drafted rule's name); none for a chat fence. */
  title?: ReactNode;
  /** Badges shown before the language chip (a technique). */
  badges?: ReactNode;
  /** Actions shown after Copy (Download). */
  actions?: ReactNode;
  /** Bound the code's height (a long rule scrolls inside its card). */
  bounded?: boolean;
  className?: string;
  testId?: string;
}

export function CodeBlock({ code, language, title, badges, actions, bounded = false, className, testId = "code-block" }: CodeBlockProps) {
  const { t_i18n } = useFormatter();
  const [copied, setCopied] = useState(false);

  const copy = async () => {
    try {
      await writeToClipboard(code);
      setCopied(true);
      setTimeout(() => setCopied(false), COPY_FEEDBACK_DELAY);
    } catch {
      setCopied(false);
    }
  };

  return (
    <div data-testid={testId} className={cn("overflow-hidden rounded-sm border border-elevation-subtle-soft bg-elevation-hover", className)}>
      <div className="flex flex-wrap items-center gap-2 border-b border-elevation-subtle-soft px-4 py-2">
        {title ? (
          <span className="content-compact min-w-0 flex-1 break-words font-medium text-default-primary" data-testid={`${testId}-title`}>
            {title}
          </span>
        ) : (
          <span className="flex-1" aria-hidden />
        )}
        {badges}
        <Badge variant="outline" className="content-caption shrink-0 font-mono-plex" data-testid={`${testId}-language`}>
          {language || "plaintext"}
        </Badge>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="gap-1.5"
          aria-label={copied ? t_i18n("Copied") : t_i18n("Copy code")}
          onClick={copy}
          data-testid={`${testId}-copy`}
        >
          <Icon name={copied ? "check" : "copy"} size={16} aria-hidden />
          {copied ? t_i18n("Copied") : t_i18n("Copy")}
        </Button>
        {actions}
      </div>
      <div className={cn("overflow-auto p-4", bounded && "max-h-96")}>
        <pre className="m-0">
          <code className="block whitespace-pre font-mono-plex text-[13px] leading-[1.7] text-default-secondary" data-testid={`${testId}-code`}>
            {code}
          </code>
        </pre>
      </div>
    </div>
  );
}
