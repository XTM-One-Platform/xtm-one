// SPDX-License-Identifier: Apache-2.0

/**
 * A source named with its emblem (#1357): the module's official mark (the
 * canonical assets of `PROVIDER_LOGOS`, drawn per theme by `ProviderLogo`) then
 * its name. A source with no official asset keeps its name alone: no fallback
 * plug glyph next to a brand-less source.
 *
 * A free-text source (a signal provider key, #2971) opts in with `markUnknown`:
 * a built-in source takes its own glyph (`manual` the pencil, `api` the code
 * glyph, #2972) and a key that is neither built in, a module nor a known
 * integration takes the neutral sources glyph (#5629: never a question mark),
 * so it never looks like a configured integration.
 *
 * A written provider is read through `providerKey` (#5629): a vendor or
 * product form (`microsoft_defender_tvm`, `mde`) draws the integration's own
 * name and logo (Microsoft Defender XDR), never the raw string.
 *
 * A cut name is named whole by the design-system tooltip (`TruncatedText`, UX r1
 * B1 on #1358). The badge sits on the top of its line box (`align-top`), never on
 * the emblem's bottom edge, so its name shares the baseline of the neighbouring
 * cells and labels (UX r1 B3 on #1358).
 */
import { Icon } from "@filigran/design-system";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { TruncatedText } from "@/components/ui/truncated-text";
import { INTEGRATION_PROVIDER_NAMES, PROVIDER_LOGOS } from "@/lib/constants";
import { pivotModuleOf } from "@/lib/module-pivot";
import { canonicalProvider } from "@/lib/provider-key";
import { cn } from "@/lib/utils";

/**
 * The providers a stored source names, in order and once each (#4013): the attack-surface pass
 * records the providers of one pass joined with "+" (`shodan+censys`); a single key reads as itself.
 */
export function sourceKeys(source: string): string[] {
  const keys: string[] = [];
  for (const part of source.split("+")) {
    const key = part.trim().toLowerCase();
    if (key && !keys.includes(key)) keys.push(key);
  }
  return keys.length > 1 ? keys : [source];
}

/** The key a single source is drawn under: its module, its integration (#5629), else as written. */
function drawnKey(source: string): string {
  return pivotModuleOf(source) ?? canonicalProvider(source);
}

/** The name a source is shown under: a module, an integration, else the given label or the key. */
function sourceDisplayName(source: string, label?: string | null): string {
  const keys = sourceKeys(source);
  if (keys.length > 1) return keys.map((k) => sourceDisplayName(k)).join(", ");
  return INTEGRATION_PROVIDER_NAMES[drawnKey(source)] ?? label ?? source;
}

/**
 * The product name of a stored source, or null when no part of it names a module or a known
 * integration (#5777 UX r1 B1): a sentence that names a source draws this, never the stored key.
 */
export function knownSourceName(source: string | null | undefined): string | null {
  const written = (source ?? "").trim();
  if (!written) return null;
  const names = sourceKeys(written)
    .map((k) => INTEGRATION_PROVIDER_NAMES[drawnKey(k)])
    .filter((name): name is string => Boolean(name));
  return names.length ? [...new Set(names)].join(", ") : null;
}

/** The marks a several-provider source draws before its names: the first two, then "+N" (#4013). */
const MAX_SOURCE_MARKS = 2;

/**
 * The sources a signal is recorded through without a provider integration, in words (#2972): one
 * table for the Signals page, the trace, the case page and the assignment trigger tile. @i18n-keys
 */
export const BUILT_IN_SIGNAL_SOURCE_LABEL = { manual: "Manual", api: "API" } as const;

/** The design-system glyph of each built-in source (#2972, UX round 3 B1 on #2984). */
const BUILT_IN_SIGNAL_SOURCE_GLYPH = {
  manual: "pencil",
  api: "code-xml",
} as const satisfies Record<keyof typeof BUILT_IN_SIGNAL_SOURCE_LABEL, string>;

function builtInGlyph(key: string) {
  return Object.prototype.hasOwnProperty.call(BUILT_IN_SIGNAL_SOURCE_GLYPH, key)
    ? BUILT_IN_SIGNAL_SOURCE_GLYPH[key as keyof typeof BUILT_IN_SIGNAL_SOURCE_GLYPH]
    : undefined;
}

/** The neutral glyph of a source the platform does not know (#5629): the sources glyph, never a question mark. */
const UNKNOWN_SOURCE_GLYPH = "satellite-dish";

/** True when a source key is not built in and names no module and no known integration (#2971, #2972). */
export function isUnknownSource(source: string): boolean {
  const keys = sourceKeys(source);
  if (keys.length > 1) return keys.every((k) => isUnknownSource(k));
  const key = drawnKey(source);
  return !builtInGlyph(key) && !PROVIDER_LOGOS[key] && !(key in INTEGRATION_PROVIDER_NAMES);
}

/**
 * The mark of a free-text source (#2971): the integration's logo when it has one, the built-in
 * source's own glyph (#2972), else the neutral sources glyph (#5629); decorative, the name sits beside it.
 */
export function SourceMark({ source, className }: { source: string; className?: string }) {
  const key = drawnKey(source);
  if (PROVIDER_LOGOS[key]) return <ProviderLogo provider={key} decorative className={cn("size-4 shrink-0", className)} />;
  return (
    <Icon
      name={builtInGlyph(key) ?? (isUnknownSource(key) ? UNKNOWN_SOURCE_GLYPH : "pencil")}
      size={16}
      className={cn("shrink-0 text-default-secondary", className)}
      aria-hidden
    />
  );
}

export function SourceBadge({
  source,
  label,
  className,
  testId = "source-badge",
  markUnknown = false,
}: {
  /** The source key: opencti, openaev, opencrq, an integration provider, or any other. */
  source: string;
  /** The name to show for a source with no known name, already translated (a module or provider name is a brand, never translated). */
  label?: string | null;
  className?: string;
  testId?: string;
  /** A free-text key (a signal provider): `manual` and an unknown key get a neutral glyph (#2971). */
  markUnknown?: boolean;
}) {
  const keys = sourceKeys(source);
  const name = sourceDisplayName(source, label);
  if (keys.length > 1) {
    // Several providers saw it (#4013): each by its own mark and name, never the joined key.
    const extra = keys.length - MAX_SOURCE_MARKS;
    return (
      <span
        className={cn("inline-flex min-w-0 max-w-full items-center gap-1.5 align-top", className)}
        data-testid={testId}
        data-source={keys.join(",")}
        data-unknown-source={markUnknown && isUnknownSource(source) ? "true" : undefined}
      >
        <span className="inline-flex shrink-0 items-center gap-0.5">
          {keys.slice(0, MAX_SOURCE_MARKS).map((k) =>
            markUnknown ? <SourceMark key={k} source={k} /> : PROVIDER_LOGOS[k] ? <ProviderLogo key={k} provider={k} decorative className="size-4 shrink-0" /> : null,
          )}
          {extra > 0 && <span className="text-xs text-default-secondary">+{extra}</span>}
        </span>
        <TruncatedText text={name} />
      </span>
    );
  }
  const key = drawnKey(source);
  return (
    <span
      className={cn("inline-flex min-w-0 max-w-full items-center gap-1.5 align-top", className)}
      data-testid={testId}
      data-source={key}
      data-unknown-source={markUnknown && isUnknownSource(key) ? "true" : undefined}
    >
      {markUnknown ? <SourceMark source={key} /> : PROVIDER_LOGOS[key] && <ProviderLogo provider={key} decorative className="size-4 shrink-0" />}
      <TruncatedText text={name} />
    </span>
  );
}
