// SPDX-License-Identifier: Apache-2.0

/**
 * The port scans read on an asset OpenAEV listed as exposed (#6698), from the signal's `port_scan_reads`
 * evidence: what each one answered and how wide it was, so a waiting signal says what was already tried.
 */
import { formatList } from "@/lib/format-list";
import { exactCount, formatCount } from "@/lib/number-format";

/** The evidence key the block draws, left out of the raw evidence list. */
export const PORT_SCAN_ROW_KEYS = ["port_scan_reads"] as const;

/** Bookkeeping of the scans still to read and the OpenAEV ids a finding is matched on: never a fact on screen. */
export const PORT_SCAN_INTERNAL_KEYS = ["port_scans_due", "port_scans_looked_at", "open_port_unnamed", "finding_asset_ids"] as const;

/** The sentence of a scan's result. @i18n-keys */
const PORT_SCAN_RESULT = {
  none_open: "No port open: {count, plural, one {{shown} port} other {{shown} ports}} scanned over {protocols}",
  none_open_unsized: "No port open among the ports scanned",
  open: "Port open",
  open_unnamed: "Port open, not named by OpenAEV yet",
  no_answer: "No conclusive answer: the host did not respond or was not scanned",
} as const;

export interface PortScanFact {
  /** Unique in the list: several scans read in one pass carry one date. */
  key: string;
  at: string;
  id: string;
  params: { count: number; shown: string; protocols: string };
  /** The same params with the exact count, for the tooltip. */
  exact: { count: number; shown: string; protocols: string };
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.map(String) : [];
}

/** The scans read, the newest first (pure). An entry of another shape is left out. */
export function portScanFacts(evidence: Record<string, unknown> | null | undefined, locale = "en"): PortScanFact[] {
  const reads = evidence?.port_scan_reads;
  if (!Array.isArray(reads)) return [];
  const due = strings(evidence?.port_scans_due);
  const noPortNamed = evidence?.open_port_unnamed === true && strings(evidence?.ports).length === 0;
  return reads
    .flatMap((read: Record<string, unknown> | null, index) => {
      if (typeof read?.read_at !== "string") return [];
      const count = Number(read.count) || 0;
      let result = String(read.result);
      if (result === "open" && (noPortNamed || due.includes(String(read.inject_id)))) result = "open_unnamed";
      if (result === "none_open" && count === 0) result = "none_open_unsized";
      const id = PORT_SCAN_RESULT[result as keyof typeof PORT_SCAN_RESULT];
      if (!id) return [];
      const protocols = formatList(strings(read.protocols).map((p) => p.toUpperCase()), locale);
      const base = { count, protocols };
      return [
        {
          key: `${index}-${read.read_at}`,
          at: read.read_at,
          id,
          params: { ...base, shown: formatCount(locale, count) },
          exact: { ...base, shown: exactCount(locale, count) },
        },
      ];
    })
    .reverse();
}
