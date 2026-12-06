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
 * integration takes a neutral question-mark glyph, so it never looks like a
 * configured integration.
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
import { cn } from "@/lib/utils";

/**
 * The providers a signal source key names (#4016): an attack surface pass over several providers
 * records `shodan+censys`, which is two sources, each with its own name and logo.
 */
export function signalSourceKeys(source: string): string[] {
  return source
    .split("+")
    .map((part) => part.trim())
    .filter(Boolean);
}

/** A machine key no catalog names (`attack_surface`), title-cased; free text (`red team notes`) as written (#4016). */
export function machineKeyName(key: string): string {
  if (!/^[a-z0-9][a-z0-9_-]*$/.test(key)) return key;
  return key
    .split(/[_-]+/)
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

/** The name a source is shown under: a module, an integration, else the given label or the key. */
function sourceDisplayName(source: string, label?: string | null): string {
  const key = pivotModuleOf(source) ?? source;
  return INTEGRATION_PROVIDER_NAMES[key] ?? label ?? machineKeyName(source);
}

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

/** True when a source key is not built in and names no module and no known integration (#2971, #2972). */
export function isUnknownSource(source: string): boolean {
  const key = pivotModuleOf(source) ?? source;
  return !builtInGlyph(key) && !PROVIDER_LOGOS[key] && !(key in INTEGRATION_PROVIDER_NAMES);
}

/**
 * The mark of a free-text source (#2971): the integration's logo when it has one, the built-in
 * source's own glyph (#2972), else a neutral question-mark glyph; decorative, the name sits beside it.
 */
export function SourceMark({ source, className }: { source: string; className?: string }) {
  const key = pivotModuleOf(source) ?? source;
  if (PROVIDER_LOGOS[key]) return <ProviderLogo provider={key} decorative className={cn("size-4 shrink-0", className)} />;
  return (
    <Icon
      name={builtInGlyph(key) ?? (isUnknownSource(key) ? "circle-question-mark" : "pencil")}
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
  const keys = signalSourceKeys(source);
  if (keys.length > 1) {
    // #4016: one mark per provider, then the names together (Shodan, Censys).
    const names = keys.map((part) => sourceDisplayName(part));
    return (
      <span
        className={cn("inline-flex min-w-0 max-w-full items-center gap-1.5 align-top", className)}
        data-testid={testId}
        data-source={keys.join(" ")}
      >
        <span className="inline-flex shrink-0 items-center gap-0.5">
          {keys.map((part) => {
            const key = pivotModuleOf(part) ?? part;
            return markUnknown ? (
              <SourceMark key={key} source={key} />
            ) : (
              PROVIDER_LOGOS[key] && <ProviderLogo key={key} provider={key} decorative className="size-4 shrink-0" />
            );
          })}
        </span>
        <TruncatedText text={names.join(", ")} />
      </span>
    );
  }
  const key = pivotModuleOf(source) ?? source;
  const name = sourceDisplayName(source, label);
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
