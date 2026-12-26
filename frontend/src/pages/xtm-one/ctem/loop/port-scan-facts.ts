// SPDX-License-Identifier: Apache-2.0

/**
 * The port scans read on an asset OpenAEV listed as exposed (#6698), from the signal's `port_scan_reads`
 * evidence: what each one answered and how wide it was, so a waiting signal says what was already tried.
 */

/** The evidence key the block draws, left out of the raw evidence list. */
export const PORT_SCAN_ROW_KEYS = ["port_scan_reads"] as const;

/** Bookkeeping of the scans still to read: never a fact on screen. */
export const PORT_SCAN_INTERNAL_KEYS = ["port_scans_due", "port_scans_looked_at", "open_port_unnamed"] as const;

/** The sentence of a scan's result. @i18n-keys */
const PORT_SCAN_RESULT = {
  none_open: "No port open: {count, plural, one {# port} other {# ports}} scanned over {protocols}",
  open: "Port open",
  no_answer: "No conclusive answer: the host did not respond or was not scanned",
} as const;

export interface PortScanFact {
  at: string;
  id: string;
  params: { count: number; protocols: string };
}

/** The scans read, the newest first (pure). An entry of another shape is left out. */
export function portScanFacts(evidence: Record<string, unknown> | null | undefined): PortScanFact[] {
  const reads = evidence?.port_scan_reads;
  if (!Array.isArray(reads)) return [];
  return reads
    .flatMap((read: Record<string, unknown> | null) => {
      const id = PORT_SCAN_RESULT[read?.result as keyof typeof PORT_SCAN_RESULT];
      if (!id || typeof read?.read_at !== "string") return [];
      const protocols = Array.isArray(read.protocols) ? read.protocols.map((p) => String(p).toUpperCase()).join(", ") : "";
      return [{ at: read.read_at, id, params: { count: Number(read.count) || 0, protocols } }];
    })
    .reverse();
}
