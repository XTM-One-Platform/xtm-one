// SPDX-License-Identifier: Apache-2.0

/**
 * One routing chain of CTEM > Cases > Configuration > Response, drawn the same way by every routing card (#5151, UX r1
 * B2 on #5195): a bordered list, one row per step with its number, its name, a one-line source and, when the card has
 * one, a count at the end. The Case owner routing and the Decision routing cards both render through it; no routing
 * card renders its own `<ol>` (routing-steps.test.ts).
 */
import type { ReactNode } from "react";

import { cn } from "@/lib/utils";

export interface RoutingStep {
  /** The stable key of the step, part of its test id. */
  key: string;
  /** The step's name, already translated. */
  name: ReactNode;
  /** Where the step is set or what it does, in one line, already translated; a control may follow it. */
  source: ReactNode;
  /** The value at the end of the row (a count), when the card has one. */
  trailing?: ReactNode;
}

/** The id of a step's name, for a control of the row named by aria-labelledby. */
export const routingStepLabelId = (testId: string, key: string) => `${testId}-${key}`;

export function RoutingSteps({ steps, testId }: { steps: readonly RoutingStep[]; testId: string }) {
  const withTrailing = steps.some((step) => step.trailing !== undefined);
  return (
    <ol
      className={cn(
        "grid divide-y divide-[var(--border-elevation-subtle)] rounded-sm border border-elevation-subtle sm:gap-x-2",
        withTrailing ? "sm:grid-cols-[2rem_14rem_1fr_auto]" : "sm:grid-cols-[2rem_14rem_1fr]",
      )}
      data-testid={`${testId}.steps`}
    >
      {steps.map((step, index) => (
        <li
          key={step.key}
          className={cn("grid items-start gap-2 px-3 py-2 sm:grid-cols-subgrid", withTrailing ? "sm:col-span-4" : "sm:col-span-3")}
          data-testid={`${testId}.step-${step.key}`}
        >
          <span className="text-default-secondary" aria-hidden>
            {index + 1}.
          </span>
          <span id={routingStepLabelId(testId, step.key)} className="font-medium">
            {step.name}
          </span>
          <span className="min-w-0 space-y-2">{step.source}</span>
          {withTrailing && (
            <span className="whitespace-nowrap tabular-nums sm:text-right" data-testid={`${testId}.count-${step.key}`}>
              {step.trailing}
            </span>
          )}
        </li>
      ))}
    </ol>
  );
}
