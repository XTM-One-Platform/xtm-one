// SPDX-License-Identifier: Apache-2.0

/** One numbered step of a case section, read top to bottom (#5346): Remediation and Validation draw the same one (#7475). */
import type * as React from "react";

export function CaseFlowStep({ index, title, testId, children }: { index: number; title: string; testId: string; children: React.ReactNode }) {
  return (
    <li className="flex min-w-0 gap-3" data-testid={testId}>
      <span
        aria-hidden
        className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-full border border-elevation-subtle content-caption text-default-secondary"
      >
        {index}
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-2">
        <span className="font-medium">{title}</span>
        {children}
      </div>
    </li>
  );
}
