// SPDX-License-Identifier: Apache-2.0

/**
 * The Finding state column and filter of every findings table (#5287): the Findings of a signal source, of an
 * inventory asset and of an asset group. One definition, no copies: visible by default (never behind Columns),
 * sortable (open first), exported, filtered in the lifecycle order, drawn as the shared `FindingStateChip`. Its header
 * names the finding, so it never reads as the case state of the Case column.
 */
import type { DataTableColumn, DataTableFilter } from "@/components/ui/data-table";
import { FindingStateChip } from "./finding-state-chip";
import { FINDING_STATE_LABEL, type FindingState, type FindingStateFields, findingStateRank } from "./finding-state-model";

export function findingStateColumn<T extends FindingStateFields>(t_i18n: (key: string) => string): DataTableColumn<T> {
  return {
    key: "state",
    // The finding's state, never the case's.
    header: "Finding state",
    hint: t_i18n(
      "Open while its source still reports it; fixed once the source no longer lists it or names it resolved; ignored or deleted when the source dropped it, which proves no fix.",
    ),
    cell: (f) => <FindingStateChip finding={f} />,
    sortValue: (f) => findingStateRank(f.state),
    csv: (f) => f.state,
  };
}

/** An ordinal scale (open, ignored, deleted, then fixed): the filter keeps that order. */
export function findingStateFilter<T>(t_i18n: (key: string) => string): DataTableFilter<T> {
  return {
    key: "state",
    label: "Finding state",
    options: (Object.keys(FINDING_STATE_LABEL) as FindingState[]).map((value) => ({ value, label: t_i18n(FINDING_STATE_LABEL[value]) })),
    // Ordinal scale: open first, fixed last (the lifecycle order).
    ordered: true,
  };
}
