// SPDX-License-Identifier: Apache-2.0

/**
 * The "assigned items" pattern of a group page tab (#5157): an intro card with
 * an "Add a ..." picker, then the assigned items as removable rows. The Managers
 * and Roles tabs of a group draw it through this one component, so the row, its
 * padding and the remove button (one icon size, a Tip) never drift apart; a
 * third tab of the same shape reuses it (guarded by GroupRolesSection.test.ts).
 * Every text it draws keeps words whole in ja (lang + word-break keep-all).
 */
import type { ReactNode } from "react";
import { Icon } from "@filigran/design-system";
import { Card, CardContent } from "@/components/ui/card";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Tip } from "@/components/ui/tooltip";
import { useFormatter } from "@/i18n";

interface AssignedItem {
  id: string;
  /** The row's body: name, secondary line, badges. */
  content: ReactNode;
  /** The accessible name and tip of the remove button, already translated. */
  removeLabel: string;
  onRemove: () => void;
}

export interface AssignedItemsSectionProps {
  /** The tab's glyph, drawn at 16 px on the intro card and 24 px on the empty state. */
  icon: (props: { size: 16 | 24; className: string }) => ReactNode;
  /** Intro card title and text, translation keys. */
  title: string;
  text: string;
  /** Picker: translation keys and the options still addable. */
  addLabel: string;
  addPlaceholder: string;
  addEmpty: string;
  options: { value: string; label: string }[];
  onAdd: (value: string) => void;
  pending?: boolean;
  isLoading: boolean;
  /** Empty state, a translation key. */
  emptyText: string;
  items: AssignedItem[];
  testId?: string;
}

export function AssignedItemsSection({
  icon,
  title,
  text,
  addLabel,
  addPlaceholder,
  addEmpty,
  options,
  onAdd,
  pending = false,
  isLoading,
  emptyText,
  items,
  testId,
}: AssignedItemsSectionProps) {
  const { t_i18n, intl } = useFormatter();
  return (
    <div className="space-y-4" data-testid={testId}>
      <Card>
        <CardContent className="flex flex-wrap items-start gap-4 p-4">
          <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-sm bg-accent/10">
            {icon({ size: 16, className: "text-accent" })}
          </div>
          <div className="min-w-0 flex-1 space-y-1">
            <p className="content-base font-medium">{t_i18n(title)}</p>
            <p lang={intl.locale} className="content-compact text-default-secondary break-words [word-break:keep-all]">
              {t_i18n(text)}
            </p>
          </div>
          <SearchableSelect
            aria-label={t_i18n(addLabel)}
            className="w-72"
            options={options}
            value=""
            onValueChange={(value) => value && onAdd(value)}
            placeholder={t_i18n(addPlaceholder)}
            emptyMessage={t_i18n(addEmpty)}
            disabled={pending}
          />
        </CardContent>
      </Card>

      {isLoading ? (
        <div className="flex items-center justify-center py-12">
          <div className="h-6 w-6 animate-spin rounded-full border-2 border-accent border-t-transparent" />
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-sm border border-dashed border-elevation-subtle-soft layer-1 bg-elevation-default p-8 text-center">
          {icon({ size: 24, className: "mx-auto mb-2 text-default-disabled" })}
          <p lang={intl.locale} className="content-base text-default-secondary break-words [word-break:keep-all]">
            {t_i18n(emptyText)}
          </p>
        </div>
      ) : (
        <ul className="space-y-2">
          {items.map((item) => (
            <li
              key={item.id}
              data-testid="assigned-item-row"
              className="flex items-center gap-3 rounded-sm border border-elevation-subtle-soft layer-1 bg-elevation-default px-4 py-2.5"
            >
              {item.content}
              <Tip content={item.removeLabel}>
                <button
                  type="button"
                  aria-label={item.removeLabel}
                  className="flex h-6 w-6 shrink-0 items-center justify-center rounded-sm text-default-secondary transition-colors hover:text-feedback-error-primary"
                  disabled={pending}
                  onClick={item.onRemove}
                >
                  <Icon name="x" size={16} aria-hidden />
                </button>
              </Tip>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
