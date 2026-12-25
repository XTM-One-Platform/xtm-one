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
 * What a fleet transfer would stop, read before it is made (`POST
 * /fleets/{id}/transfer` with `check_only`): the workspace the new owner cannot
 * open, every integration no longer lent with the agents that use it, the
 * handovers switched off, the automations that stop hearing their events, what
 * stays with the former owner, and the new owner's quota beside the agents'
 * recent runs. Every name is listed; a long group is folded, never cut.
 */
import { useId, useState, type ReactNode } from "react";
import { Icon, Spinner } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { CompactFigure } from "@/components/ui/compact-figure";
import { DisclosureSummary } from "@/components/ui/disclosure";
import { InfoTip } from "@/components/ui/info-tip";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { describeTransferRefusal } from "@/components/ui/transfer-ownership-form";
import type { FleetTransferImpact as Impact, FleetTransferResult } from "@/hooks/api/useFleetApi";
import { useNumberFormat } from "@/hooks/useNumberFormat";
import { useFormatter } from "@/i18n";
import { formatList } from "@/lib/format-list";

/** A group with more entries than this opens folded, its count in its title. */
const UNFOLDED_ENTRIES = 5;

/** The quota period by the length of its key (`2026`, `2026-02`, `2026-02-18`). @i18n-keys */
const PERIODS = { 4: "this year", 7: "this month", 10: "today" } as const;

function periodLabel(key: string): string {
  return PERIODS[key.length as keyof typeof PERIODS] ?? PERIODS[7];
}

/** Whether the transfer itself would be refused for the reason the check was. */
export function isTransferRefusal(error: unknown): boolean {
  const status = (error as { status?: number } | null)?.status;
  return status !== undefined && [400, 403, 404, 422].includes(status);
}

function stopsNothing(impact: Impact): boolean {
  return (
    !impact.workspace &&
    impact.integrations.length === 0 &&
    impact.handovers.length === 0 &&
    impact.automations.length === 0 &&
    impact.open_work_items === 0 &&
    impact.shared_states === 0
  );
}

/** A sentence with its count compact, the same sentence with the exact count on hover. */
function CountedText({ count, text }: { count: number; text: (shown: string) => string }) {
  const nf = useNumberFormat();
  return (
    <CompactFigure className="whitespace-normal" exact={text(nf.exactCount(count))}>
      {text(nf.count(count))}
    </CompactFigure>
  );
}

function Group({ title, count, children }: { title: (shown: string) => string; count: number; children: ReactNode }) {
  return (
    <details open={count <= UNFOLDED_ENTRIES}>
      <DisclosureSummary className="font-medium text-default-primary">
        <CountedText count={count} text={title} />
      </DisclosureSummary>
      <ul className="mt-1 space-y-1.5 pl-5">{children}</ul>
    </details>
  );
}

function Losses({ impact }: { impact: Impact }) {
  const { t_i18n, locale } = useFormatter();
  const unnamed = t_i18n("an agent you cannot open");
  const losesIntegrations = impact.integrations.length > 0;
  // Names only what is listed above it.
  let shareFirst: string | null = null;
  if (impact.workspace && losesIntegrations) {
    shareFirst = t_i18n("Nothing is shared for you: share the integrations and the workspace listed here with the new owner first.");
  } else if (impact.workspace) {
    shareFirst = t_i18n("Nothing is shared for you: share the workspace with the new owner first.");
  } else if (losesIntegrations) {
    shareFirst = t_i18n("Nothing is shared for you: share the integrations listed here with the new owner first.");
  }
  return (
    <div className="space-y-2 content-compact">
      {impact.workspace && (
        <p className="break-words">{t_i18n("The new owner cannot open the workspace \"{name}\".", { name: impact.workspace })}</p>
      )}
      {losesIntegrations && (
        <Group
          count={impact.integrations.length}
          title={(shown) =>
            t_i18n("{count, plural, one {{shown} integration can no longer be used} other {{shown} integrations can no longer be used}}", {
              count: impact.integrations.length,
              shown,
            })
          }
        >
          {impact.integrations.map((lost) => (
            <li key={lost.id} className="flex items-start gap-2">
              <ProviderLogo provider={lost.provider} decorative className="mt-0.5 h-4 w-4 shrink-0" />
              <div className="min-w-0 break-words">
                <p>{lost.name}</p>
                <p className="text-default-secondary">{t_i18n("Used by {names}", { names: formatList(lost.agents, locale) })}</p>
              </div>
            </li>
          ))}
        </Group>
      )}
      {impact.handovers.length > 0 && (
        <Group
          count={impact.handovers.length}
          title={(shown) =>
            t_i18n("{count, plural, one {{shown} handover is switched off} other {{shown} handovers are switched off}}", {
              count: impact.handovers.length,
              shown,
            })
          }
        >
          {impact.handovers.map((lost, index) => (
            // Two handovers may read the same: an agent the reader cannot open has no name.
            <li key={index} className="break-words">
              {t_i18n("From {from} to {to}", { from: lost.from_agent ?? unnamed, to: lost.to_agent ?? unnamed })}
            </li>
          ))}
        </Group>
      )}
      {impact.automations.length > 0 && (
        <Group
          count={impact.automations.length}
          title={(shown) =>
            t_i18n("{count, plural, one {{shown} automation stops hearing its events} other {{shown} automations stop hearing their events}}", {
              count: impact.automations.length,
              shown,
            })
          }
        >
          {impact.automations.map((cut, index) => (
            <li key={index} className="break-words">
              <p>{cut.automation}</p>
              <p className="text-default-secondary">
                {cut.reason === "integration"
                  ? t_i18n("{agent}: the integration it listens to can no longer be used.", { agent: cut.agent })
                  : t_i18n("{agent}: only an administrator's automation hears every event.", { agent: cut.agent })}
              </p>
            </li>
          ))}
        </Group>
      )}
      {impact.open_work_items > 0 && (
        <p>
          <CountedText
            count={impact.open_work_items}
            text={(shown) =>
              t_i18n(
                "{count, plural, one {{shown} open work item stays with the former owner: the agents can no longer read it.} other {{shown} open work items stay with the former owner: the agents can no longer read them.}}",
                { count: impact.open_work_items, shown },
              )
            }
          />
        </p>
      )}
      {impact.shared_states > 0 && (
        <p>
          <CountedText
            count={impact.shared_states}
            text={(shown) =>
              t_i18n(
                "{count, plural, one {{shown} shared state entry stays with the former owner: the agents can no longer read it.} other {{shown} shared state entries stay with the former owner: the agents can no longer read them.}}",
                { count: impact.shared_states, shown },
              )
            }
          />
        </p>
      )}
      {shareFirst && <p className="text-default-secondary">{shareFirst}</p>}
    </div>
  );
}

function Usage({ impact }: { impact: Impact }) {
  const { t_i18n } = useFormatter();
  const nf = useNumberFormat();
  const { quota } = impact;
  const period = quota ? t_i18n(periodLabel(quota.period)) : "";
  const quotaText = (count: (value: number) => string) => {
    if (!quota) return "";
    return quota.limit === null
      ? t_i18n("{used} used, no limit", { used: count(quota.used) })
      : t_i18n("{used} used of {total}", { used: count(quota.used), total: count(quota.limit) });
  };
  return (
    <dl className="space-y-1 border-t border-elevation-subtle pt-2 content-compact">
      <div className="flex items-baseline justify-between gap-4">
        <dt className="text-default-secondary">{t_i18n("Runs of these agents, last 30 days")}</dt>
        <dd>
          <CompactFigure exact={nf.exactCount(impact.recent_runs)}>{nf.count(impact.recent_runs)}</CompactFigure>
        </dd>
      </div>
      {quota && (
        <div className="flex items-baseline justify-between gap-4">
          <dt className="text-default-secondary">
            {quota.shared_pool
              ? t_i18n("Agentic quota shared by the whole platform, {period}", { period })
              : t_i18n("New owner's agentic quota, {period}", { period })}
          </dt>
          <dd>
            <CompactFigure exact={quotaText(nf.exactCount)}>{quotaText(nf.count)}</CompactFigure>
          </dd>
        </div>
      )}
    </dl>
  );
}

export function FleetTransferImpact({
  check,
  error,
  checking,
  onCheckAgain,
}: {
  /** The answer of the check, `undefined` until it is read. */
  check: FleetTransferResult | undefined;
  error: unknown;
  /** A check is being read, the first or another one. */
  checking: boolean;
  onCheckAgain: () => void;
}) {
  const { t_i18n } = useFormatter();
  const titleId = useId();
  // A failed check read again has no answer to show: the button pressed stays.
  const [askedAgain, setAskedAgain] = useState(false);
  const impact = check?.impact;
  const refusal = error
    ? isTransferRefusal(error)
      ? describeTransferRefusal(error, "fleet", t_i18n)
      : { message: t_i18n("What the transfer stops could not be checked."), detail: error instanceof Error ? error.message : null, detailOpen: false }
    : null;

  return (
    <section
      aria-labelledby={titleId}
      aria-busy={checking || undefined}
      className="space-y-2 rounded-sm border border-elevation-subtle px-3 py-2"
      data-testid="fleet-transfer-impact"
    >
      <div className="flex min-h-8 items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <h3 id={titleId} className="content-base font-medium">
            {t_i18n("What stops working")}
          </h3>
          <InfoTip
            label={t_i18n("What this check reads")}
            content={t_i18n("What the agents that move can no longer use, hear or read once they run for the new owner. Nothing has changed yet.")}
          />
        </div>
        {(check || refusal || askedAgain) && (
          // Never `disabled` while it reads: the keyboard focus would leave the button.
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="gap-1.5"
            aria-disabled={checking || undefined}
            aria-busy={checking || undefined}
            onClick={() => {
              if (checking) return;
              setAskedAgain(true);
              onCheckAgain();
            }}
          >
            {checking && <Spinner size="sm" tone="inherit" />}
            {!checking && <Icon name="refresh-cw" size={16} aria-hidden />}
            {t_i18n("Check again")}
          </Button>
        )}
      </div>
      <div role="status" className="space-y-2">
        {!check && !refusal && (
          <p className="flex items-center gap-2 content-compact text-default-secondary">
            {!askedAgain && <Spinner size="sm" tone="inherit" />}
            {t_i18n("Checking what the transfer would stop...")}
          </p>
        )}
        {!refusal && check && !impact && (
          <p className="content-compact">
            {t_i18n("{owner} already owns \"{name}\".", {
              owner: check.fleet.owner_name ?? t_i18n("The new owner"),
              name: check.fleet.name,
            })}
          </p>
        )}
        {!refusal && impact && (stopsNothing(impact) ? <p className="content-compact">{t_i18n("Nothing stops working.")}</p> : <Losses impact={impact} />)}
      </div>
      {refusal && <RefusalAlert message={refusal.message} detail={refusal.detail} detailOpen={refusal.detailOpen} />}
      {!refusal && impact && check.agents_transferred.length > 0 && <Usage impact={impact} />}
    </section>
  );
}
