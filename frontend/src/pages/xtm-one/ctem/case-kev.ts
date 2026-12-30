// SPDX-License-Identifier: Apache-2.0

/** The KEV reading of a case's asset: `null` when no module read it (#7338), said as such, never as a "No". */
export type KevReading = boolean | null;

/** @i18n-keys */
const KEV_LABEL = { yes: "Yes", no: "No", unknown: "Not known" } as const;

/** The value a filter holds and a file names. */
export function kevValue(kev: KevReading): keyof typeof KEV_LABEL {
  return kev == null ? "unknown" : kev ? "yes" : "no";
}

export function kevLabel(kev: KevReading) {
  return KEV_LABEL[kevValue(kev)];
}

/** Known exploited above not known, above a read "No". */
export function kevRank(kev: KevReading): number {
  return kev == null ? 1 : kev ? 2 : 0;
}

/** The CSV cell. */
export function kevCsv(kev: KevReading): string {
  return kev == null ? "not known" : kevValue(kev);
}
