// SPDX-License-Identifier: Apache-2.0

/**
 * The people of the Departments screen (#6669): the department each active
 * person counts for, what decided it, and the main department an administrator
 * sets on one or many of them, which decides before the directory and the
 * group rules.
 */
import { useId, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { Icon, Spinner } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { DataTable, type DataTableColumn } from "@/components/ui/data-table";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { InfoTip } from "@/components/ui/info-tip";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsField, settingsFieldHintId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { Tip } from "@/components/ui/tooltip";
import { TruncatedText } from "@/components/ui/truncated-text";
import { useDepartmentPeople, useSetMainDepartment } from "@/hooks/api/useInsightsApi";
import { useFormatter } from "@/i18n";
import { readTableState, storedPageSize } from "@/lib/data-table-state";
import type { DepartmentDecider, DepartmentPerson } from "@/types";

const URL_KEY = "odpp_";
const STORAGE_KEY = "settings-organization-department-people";
const PAGE_SIZE = 25;
const DEFAULT_SORT = { key: "person", direction: "asc" } as const;
const NONE = "none";

/** What decided a person's department. @i18n-keys */
const DECIDED_BY = {
  main: "Main department",
  directory: "Directory department",
  groups: "Group rule",
} as const satisfies Record<DepartmentDecider, string>;

/** The people the dialog sets; `current` is the main department one person already has, empty for none or for a selection. */
type Target = { ids: string[]; name: string | null; current: string };

export function DepartmentPeopleCard({ departments }: { departments: { id: string; name: string }[] }) {
  const { t_i18n } = useFormatter();
  const [searchParams] = useSearchParams();
  const table = readTableState(searchParams, URL_KEY, { sort: DEFAULT_SORT, pageSize: storedPageSize(STORAGE_KEY, PAGE_SIZE) });
  const sort = table.sort ?? DEFAULT_SORT;
  const { data, isLoading, isError, refetch } = useDepartmentPeople({
    search: table.search.trim(),
    departments: [...(table.filters.department ?? [])],
    sources: [...(table.filters.source ?? [])],
    sort: sort.key,
    direction: sort.direction,
    limit: table.pageSize,
    offset: table.page * table.pageSize,
  });
  const [selected, setSelected] = useState<string[]>([]);
  /** The people whose main department is being set; null = the dialog is closed. */
  const [target, setTarget] = useState<Target | null>(null);

  const columns: DataTableColumn<DepartmentPerson>[] = [
    {
      key: "person",
      header: "Person",
      cell: (person) => (
        <span className="flex min-w-0 flex-col">
          <TruncatedText text={person.full_name || person.email} className="font-medium" />
          <TruncatedText text={person.email} className="content-compact text-default-secondary" />
        </span>
      ),
      sortValue: (person) => person.full_name || person.email,
    },
    {
      key: "department",
      header: "Department",
      cell: (person) =>
        person.department ? <TruncatedText text={person.department} /> : <span className="text-default-secondary">{t_i18n("Unassigned")}</span>,
      sortValue: (person) => person.department,
    },
    {
      key: "source",
      header: "Decided by",
      cell: (person) => (person.source ? <TruncatedText text={t_i18n(DECIDED_BY[person.source])} /> : <span className="text-default-secondary">{t_i18n("Nothing matches")}</span>),
      sortValue: (person) => person.source,
      hideable: true,
    },
    {
      key: "directory",
      header: "Directory department",
      cell: (person) =>
        person.directory_department ? <TruncatedText text={person.directory_department} /> : <span className="text-default-secondary">{t_i18n("Not set")}</span>,
      sortValue: (person) => person.directory_department,
      hideable: true,
      hideBelow: "xl",
    },
  ];

  return (
    <section aria-labelledby="department-people-title" className="mt-4 space-y-2 rounded-sm bg-elevation-default p-3.5 content-compact" data-testid="settings.departments.people">
      <h3 id="department-people-title" className="flex items-center gap-1.5 content-base font-medium">
        {t_i18n("People")}
        <InfoTip
          label={t_i18n("About the people list")}
          content={
            <div className="max-w-xs content-compact">
              {t_i18n("The department each active person counts for in LLM analytics, and what decided it. A main department you set here decides first, then the directory and the group rules. It applies to new usage.")}
            </div>
          }
        />
      </h3>
      <DataTable<DepartmentPerson>
        rows={data?.people ?? []}
        columns={columns}
        rowKey={(person) => person.user_id}
        rowLines={2}
        layout="fixed"
        urlKey={URL_KEY}
        storageKey={STORAGE_KEY}
        defaultSort={DEFAULT_SORT}
        defaultPageSize={PAGE_SIZE}
        server={{ total: data?.total ?? 0 }}
        totalAll={data?.total_all}
        searchPlaceholder={t_i18n("Search people...")}
        filters={[
          {
            key: "department",
            label: "Department",
            options: [{ value: "unassigned", label: t_i18n("Unassigned") }, ...departments.map((item) => ({ value: item.id, label: item.name }))],
          },
          {
            key: "source",
            label: "Decided by",
            options: Object.entries(DECIDED_BY).map(([value, label]) => ({ value, label: t_i18n(label) })),
          },
        ]}
        selection={{
          selected,
          onChange: setSelected,
          actions: (
            <Button variant="secondary" onClick={() => setTarget({ ids: selected, name: null, current: "" })}>
              {t_i18n("Set main department")}
            </Button>
          ),
        }}
        rowActions={(person) => (
          <Tip content={t_i18n("Set main department")}>
            <Button
              variant="ghost"
              size="icon"
              aria-label={t_i18n("Set the main department of {name}", { name: person.full_name || person.email })}
              onClick={() =>
                setTarget({
                  ids: [person.user_id],
                  name: person.full_name || person.email,
                  current: person.source === "main" ? (person.department_id ?? "") : "",
                })
              }
            >
              <Icon name="pencil" size={16} aria-hidden />
            </Button>
          </Tip>
        )}
        isLoading={isLoading}
        isError={isError}
        onRetry={() => void refetch()}
        emptyLabel={t_i18n("No active person yet.")}
        noResultsLabel={t_i18n("No one matches your filters.")}
        rowTestId="settings.departments.person-row"
      />
      {target && (
        <MainDepartmentDialog
          target={target}
          departments={departments}
          onClose={() => setTarget(null)}
          onSaved={() => {
            setTarget(null);
            setSelected([]);
          }}
        />
      )}
    </section>
  );
}

function MainDepartmentDialog({
  target,
  departments,
  onClose,
  onSaved,
}: {
  target: Target;
  departments: { id: string; name: string }[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const id = useId();
  const [choice, setChoice] = useState(target.current);
  const save = useSetMainDepartment();
  const submit = () =>
    save.mutate(
      { people: target.ids, department: choice === NONE ? null : choice },
      {
        onSuccess: () => {
          toast({ title: choice === NONE ? t_i18n("Main department cleared") : t_i18n("Main department set"), variant: "success" });
          onSaved();
        },
      },
    );
  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{t_i18n("Set main department")}</DialogTitle>
          <DialogDescription>
            {target.name ?? t_i18n("{count, plural, one {# person selected} other {# people selected}}", { count: target.ids.length })}
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault();
            if (choice) submit();
          }}
        >
          <SettingsField
            id={id}
            required
            label={t_i18n("Main department")}
            helper={t_i18n("Applies to new usage. Past usage keeps its department.")}
            info={t_i18n("The department their usage counts for, whatever the directory and the group rules say. Example: someone in two groups who works for Finance. No main department lets the directory and the group rules decide again.")}
          >
            <SearchableSelect
              id={id}
              aria-label={t_i18n("Main department")}
              aria-describedby={settingsFieldHintId(id)}
              options={[{ value: NONE, label: t_i18n("No main department") }, ...departments.map((item) => ({ value: item.id, label: item.name }))]}
              value={choice}
              onValueChange={(next) => {
                save.reset();
                setChoice(next);
              }}
              placeholder={t_i18n("Choose a department")}
              className="w-full"
            />
          </SettingsField>
          {save.isError && <RefusalAlert message={t_i18n("Nothing was changed")} detail={save.error.message} detailOpen />}
          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="secondary" onClick={onClose}>
              {t_i18n("Cancel")}
            </Button>
            <Button type="submit" className="gap-1.5" disabled={!choice || save.isPending} aria-busy={save.isPending || undefined}>
              {save.isPending && <Spinner size="sm" tone="inherit" />}
              {t_i18n("Save")}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
