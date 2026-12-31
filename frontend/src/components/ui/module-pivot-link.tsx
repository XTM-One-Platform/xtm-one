// SPDX-License-Identifier: Apache-2.0

/**
 * "Open in <Module>": the one pivot from an object XTM One shows to the same
 * entity in the module it came from (#1357). A new tab with the external-link
 * icon; nothing at all when the URL cannot be built (no base URL, no id), never
 * a broken or guessed link. `iconOnly` draws the icon alone, for a table row or
 * a widget row, with the action as its tooltip and accessible name. `href` is an
 * address already built for the object (a link its source delivered, #1357 on a
 * case signal row): it wins over the route built from `baseUrl` and `id`.
 * An entity page header draws its counterparts icon-only too (the finding
 * page, Sam 15 Dec 2026: no text button for a pivot).
 */
import { Icon } from "@filigran/design-system";
import { Tip, TIP_WRAP_FOCUS_RING } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";
import { SUITE_PRODUCT_NAMES } from "@/components/layout/product-switcher";
import { modulePivotUrl, type PivotKind, type PivotModule } from "@/lib/module-pivot";
import { safeHttpUrl } from "@/lib/safe-url";
import { cn } from "@/lib/utils";

/**
 * The one "Open in ..." link to an object where it lives, in a new tab: its icon, and its name beside it or, `iconOnly`,
 * as its tooltip and accessible name. Nothing at all without a plain http(s) address.
 */
export function OpenInLink({
  href: given,
  label,
  iconOnly = false,
  className,
  testId,
}: {
  href: string | null | undefined;
  /** Already translated. */
  label: string;
  iconOnly?: boolean;
  className?: string;
  testId?: string;
}) {
  const href = safeHttpUrl(given);
  if (!href) return null;
  const link = (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      aria-label={iconOnly ? label : undefined}
      data-testid={testId}
      // A click on the link inside a clickable row opens the object, not the row.
      onClick={(e) => e.stopPropagation()}
      className={cn(
        "inline-flex shrink-0 items-center gap-1 whitespace-nowrap content-compact text-accent hover:underline",
        iconOnly && "size-6 justify-center rounded-sm hover:bg-elevation-hover",
        TIP_WRAP_FOCUS_RING,
        className,
      )}
    >
      {!iconOnly && label}
      <Icon name="external-link" size={16} aria-hidden />
    </a>
  );
  return iconOnly ? <Tip content={label}>{link}</Tip> : link;
}

export function ModulePivotLink({
  module,
  baseUrl,
  id,
  href: given,
  kind = "entity",
  iconOnly = false,
  className,
  testId = "module-pivot-link",
}: {
  module: PivotModule | null | undefined;
  baseUrl: string | null | undefined;
  id: string | null | undefined;
  href?: string | null;
  kind?: PivotKind;
  iconOnly?: boolean;
  className?: string;
  testId?: string;
}) {
  const { t_i18n } = useFormatter();
  if (!module) return null;
  const href = given || modulePivotUrl(module, baseUrl, id, kind);
  const label = t_i18n("Open in {platform}", { platform: SUITE_PRODUCT_NAMES[module] });
  return <OpenInLink href={href} label={label} iconOnly={iconOnly} className={className} testId={testId} />;
}
