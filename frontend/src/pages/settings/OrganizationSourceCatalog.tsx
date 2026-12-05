// SPDX-License-Identifier: Apache-2.0

/**
 * The source step of the sync setup dialog as a catalog (#3942): a search field focused on open
 * (name, key or category: "edr", "cmdb"), a status filter (All, Connected, Not connected) and a
 * category pill, then the readable sources grouped by category in a compact 2 or 3 column tile
 * grid, and the sources this administrator cannot read under one collapsed "Not connected (N)"
 * group, each with a direct link to connect it. The category of a source is declared once, in
 * `IMPORT_SOURCE_CATEGORY` (lib/organization-profile), so a new source lands in its group.
 *
 * Keyboard: the readable tiles are one radio group (arrow keys move the choice, one tab stop);
 * "/" or a printable key typed outside the search focuses it; Enter on a tile, or in the search
 * when exactly one readable source matches, picks it and goes to the next step.
 */
import { useEffect, useMemo, useRef, useState, type ElementType, type KeyboardEvent } from "react";
import { Icon } from "@filigran/design-system";
import { Link } from "react-router-dom";

import { CategoryFilter } from "@/components/ui/category-filter";
import { OptionCard } from "@/components/ui/option-card";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SearchInput } from "@/components/ui/search-input";
import { SegmentedFilter } from "@/components/ui/segmented-filter";
import type { ImportSourceKey } from "@/hooks/api/useOrganizationContextApi";
import { useFormatter } from "@/i18n";
import {
  IMPORT_SOURCE_CATEGORY_LABELS,
  IMPORT_SOURCE_CATEGORY_ORDER,
  IMPORT_SOURCE_NAMES,
  IMPORT_SOURCE_PROVIDER,
  importSourceCategory,
  importSourceMatches,
  type ImportSourceCategory,
} from "@/lib/organization-profile";

export interface CatalogSourceEntry {
  source: ImportSourceKey;
  available: boolean;
  reason: string;
  reason_code?: string;
}

type StatusFilter = "all" | "connected" | "not_connected";

interface OrganizationSourceCatalogProps {
  entries: CatalogSourceEntry[];
  selected: ImportSourceKey | null;
  onSelect: (source: ImportSourceKey) => void;
  /** Drops the choice once a search or a filter hides its tile: the footer never acts on a hidden choice. */
  onClear: () => void;
  /** Picks the source and goes to the next step (Enter). */
  onConfirm: (source: ImportSourceKey) => void;
  outbound: boolean;
  /** The id of a source's tile, shared with the dialog's tests and its arrow-key helper. */
  choiceId: (source: string) => string;
  /** The accessible name of the radio group (the step's title). */
  label: string;
}

/** The product's own logo on a tile; the tile's title names it. */
function SourceLogo({ source }: { source: string }) {
  return <ProviderLogo provider={IMPORT_SOURCE_PROVIDER[source] ?? source} decorative className="h-4 w-4" />;
}
const logoOf = (source: string): ElementType => {
  const Logo = () => <SourceLogo source={source} />;
  return Logo;
};

/** Where a source that is not readable gets connected: the integration's own form when the route takes it. */
function connectHref(source: string): string {
  const provider = IMPORT_SOURCE_PROVIDER[source] ?? source;
  return `/integrations/new?provider=${encodeURIComponent(provider)}`;
}

/** A key typed outside the search that should land in it: "/" or a printable character with no modifier. */
function typesIntoSearch(event: KeyboardEvent<HTMLElement>): boolean {
  if (event.metaKey || event.ctrlKey || event.altKey) return false;
  const target = event.target as HTMLElement;
  if (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable) return false;
  return event.key === "/" || (event.key.length === 1 && event.key !== " ");
}

export function OrganizationSourceCatalog({ entries, selected, onSelect, onClear, onConfirm, outbound, choiceId, label }: OrganizationSourceCatalogProps) {
  const { t_i18n } = useFormatter();
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState<StatusFilter>("all");
  const [category, setCategory] = useState<ImportSourceCategory | null>(null);
  const [showUnavailable, setShowUnavailable] = useState(false);
  const searchRef = useRef<HTMLInputElement>(null);

  const categoryLabel = (key: ImportSourceCategory) => t_i18n(IMPORT_SOURCE_CATEGORY_LABELS[key]);
  const nameOf = (source: string) => IMPORT_SOURCE_NAMES[source] ?? source;

  // The categories present in this section, in the catalog's order: the category pill offers only those.
  const presentCategories = useMemo(
    () => IMPORT_SOURCE_CATEGORY_ORDER.filter((key) => entries.some((entry) => importSourceCategory(entry.source) === key)),
    [entries],
  );

  const shown = entries.filter(
    (entry) =>
      (category === null || importSourceCategory(entry.source) === category) &&
      importSourceMatches(entry.source, query, categoryLabel(importSourceCategory(entry.source))),
  );
  const readable = status === "not_connected" ? [] : shown.filter((entry) => entry.available);
  const unreadable = status === "connected" ? [] : shown.filter((entry) => !entry.available);
  // Grouped by category in the catalog's order, by name inside a group.
  const groups = IMPORT_SOURCE_CATEGORY_ORDER.map((key) => ({
    key,
    entries: readable.filter((entry) => importSourceCategory(entry.source) === key).sort((a, b) => nameOf(a.source).localeCompare(nameOf(b.source))),
  })).filter((group) => group.entries.length > 0);
  // The tab order and the arrow keys follow the tiles as drawn.
  const readableKeys = groups.flatMap((group) => group.entries.map((entry) => entry.source));
  const tabStop = selected && readableKeys.includes(selected) ? selected : readableKeys[0];
  // #3942 UX round 1 (B2): a choice the search or a filter hides is cleared, so Next never imports from a source the list does not show.
  const selectedHidden = selected !== null && !readableKeys.includes(selected);
  useEffect(() => {
    if (selectedHidden) onClear();
  }, [selectedHidden, onClear]);
  // The not-connected group opens by itself when nothing else is listed, or when the status filter asks for it.
  const unavailableOpen = showUnavailable || status === "not_connected" || readableKeys.length === 0;

  const statusOptions = [
    { key: "all" as const, label: t_i18n("All") },
    { key: "connected" as const, label: t_i18n("Connected") },
    { key: "not_connected" as const, label: t_i18n("Not connected") },
  ];

  const onGroupKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === "Enter") {
      const target = (event.target as HTMLElement).closest<HTMLElement>("[data-source]");
      const source = target?.dataset.source as ImportSourceKey | undefined;
      if (source && readableKeys.includes(source)) {
        event.preventDefault();
        onConfirm(source);
      }
      return;
    }
    const step = event.key === "ArrowDown" || event.key === "ArrowRight" ? 1 : event.key === "ArrowUp" || event.key === "ArrowLeft" ? -1 : 0;
    if (step === 0 || readableKeys.length === 0) return;
    event.preventDefault();
    const from = selected === null ? -1 : readableKeys.indexOf(selected);
    const next = readableKeys[(from + step + readableKeys.length) % readableKeys.length];
    onSelect(next);
    document.getElementById(choiceId(next))?.focus();
  };

  const onSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Enter" && readableKeys.length === 1) {
      event.preventDefault();
      onConfirm(readableKeys[0]);
    } else if (event.key === "ArrowDown" && tabStop) {
      event.preventDefault();
      document.getElementById(choiceId(tabStop))?.focus();
    }
  };

  const onCatalogKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!typesIntoSearch(event)) return;
    if (event.key === "/") event.preventDefault();
    searchRef.current?.focus();
  };

  const unavailableReason = (entry: CatalogSourceEntry) =>
    entry.reason_code === "not_connected"
      ? t_i18n("No {source} integration is connected.", { source: nameOf(entry.source) })
      : entry.reason_code === "no_token"
        ? t_i18n("The {source} integration has no token.", { source: nameOf(entry.source) })
        : entry.reason || t_i18n("not connected");

  return (
    <div className="space-y-3" data-testid="org-import.catalog" onKeyDown={onCatalogKeyDown}>
      <div className="flex flex-wrap items-center gap-2">
        <SearchInput
          value={query}
          onChange={setQuery}
          placeholder={t_i18n("Search platforms by name or category")}
          inputRef={searchRef}
          autoFocus
          onKeyDown={onSearchKeyDown}
          toolbar
        />
        <SegmentedFilter
          options={statusOptions}
          value={status}
          onChange={setStatus}
          selection="radio"
          ariaLabel={t_i18n("Filter by status")}
          testId="org-import.status-filter"
        />
        {presentCategories.length > 1 && (
          <CategoryFilter
            collapsed
            categories={presentCategories}
            selected={category}
            onChange={(next) => setCategory(next as ImportSourceCategory | null)}
            labels={IMPORT_SOURCE_CATEGORY_LABELS}
          />
        )}
      </div>

      {shown.length === 0 && (
        <p className="content-compact text-default-secondary" data-testid="org-import.no-match">
          {t_i18n("No platform matches “{query}”.", { query })}
        </p>
      )}

      {groups.length > 0 && (
        <div role="radiogroup" aria-label={label} className="space-y-3" onKeyDown={onGroupKeyDown} data-testid="org-import.readable">
          {groups.map((group) => (
            <section key={group.key} aria-labelledby={`org-import-category-${group.key}`} className="space-y-1.5" data-category={group.key}>
              <h3 id={`org-import-category-${group.key}`} className="content-compact font-medium text-default-secondary">
                {categoryLabel(group.key)}
              </h3>
              <div className="grid auto-rows-fr gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {group.entries.map((entry) => (
                  <div key={entry.source} data-source={entry.source} className="min-w-0">
                    <OptionCard
                      id={choiceId(entry.source)}
                      selected={selected === entry.source}
                      tabIndex={tabStop === entry.source ? 0 : -1}
                      onSelect={() => onSelect(entry.source)}
                      icon={logoOf(entry.source)}
                      title={nameOf(entry.source)}
                      description={outbound ? t_i18n("Writes with your account") : t_i18n("Readable with your account")}
                    />
                  </div>
                ))}
              </div>
            </section>
          ))}
        </div>
      )}

      {unreadable.length > 0 && (
        <section className="rounded-sm border border-elevation-subtle-soft" data-testid="org-import.not-connected">
          <button
            type="button"
            aria-expanded={unavailableOpen}
            aria-controls="org-import-not-connected-list"
            onClick={() => setShowUnavailable(!unavailableOpen)}
            className="flex w-full items-center gap-2 px-3 py-2 text-left content-compact font-medium text-default-secondary hover:bg-elevation-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
          >
            <Icon name={unavailableOpen ? "chevron-down" : "chevron-right"} size={16} className="size-3.5 shrink-0" />
            {t_i18n("Not connected ({count})", { count: unreadable.length })}
          </button>
          {unavailableOpen && (
            <ul id="org-import-not-connected-list" className="grid gap-x-4 gap-y-1 border-t border-elevation-subtle-soft p-2 sm:grid-cols-2">
              {unreadable
                .slice()
                .sort((a, b) => nameOf(a.source).localeCompare(nameOf(b.source)))
                .map((entry) => (
                  <li key={entry.source} id={choiceId(entry.source)} data-unavailable="true" className="flex min-w-0 items-center gap-2 px-1 py-1">
                    <SourceLogo source={entry.source} />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate content-compact font-medium text-default-primary" title={nameOf(entry.source)}>
                        {nameOf(entry.source)}
                      </span>
                      <span className="block truncate content-compact text-default-secondary" title={unavailableReason(entry)}>
                        {unavailableReason(entry)}
                      </span>
                    </span>
                    <Link
                      to={entry.reason_code === "no_token" ? "/integrations" : connectHref(entry.source)}
                      className="shrink-0 rounded-sm content-compact font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
                    >
                      {entry.reason_code === "no_token" ? t_i18n("Authorize again") : t_i18n("Connect")}
                    </Link>
                  </li>
                ))}
            </ul>
          )}
        </section>
      )}
    </div>
  );
}
