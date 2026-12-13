// SPDX-License-Identifier: Apache-2.0

/**
 * The Software column of every findings table (#5293, Sam 13 Dec 2026): the software a finding hits, with its
 * installed version, and a package's ecosystem (`npm`, `pip`) as its caption. Sorted on the server (`software`),
 * found by the table search. A finding that names no software leaves the cell empty, never a dash.
 */
import type { DataTableColumn } from "@/components/ui/data-table";
import { TruncatedText } from "@/components/ui/truncated-text";
import { type FindingDetailFields, softwareName } from "./finding-detail";

type SoftwareFields = Pick<FindingDetailFields, "software" | "software_vendor" | "software_product" | "software_ecosystem" | "installed_version">;

/** The Software cell's line: the software then its installed version; empty when the finding names no software. */
function softwareLine(f: SoftwareFields): string {
  const name = softwareName(f);
  if (!name) return "";
  const version = (f.installed_version ?? "").trim();
  return version ? `${name} ${version}` : name;
}

export function findingSoftwareColumn<T extends SoftwareFields>(): DataTableColumn<T> {
  return {
    key: "software",
    header: "Software",
    cell: (f) => {
      const line = softwareLine(f);
      if (!line) return null;
      const ecosystem = (f.software_ecosystem ?? "").trim();
      return (
        // Narrower than the Finding column's floor: a long name cuts with its tooltip, never the CVE (UX r1 B1 on #5299).
        <div className="min-w-0 max-w-[9.5rem]">
          <TruncatedText text={line} className="block" />
          {ecosystem && <TruncatedText text={ecosystem} className="block content-caption text-default-secondary" />}
        </div>
      );
    },
    csv: (f) => softwareLine(f),
    sortValue: (f) => softwareName(f).toLowerCase(),
    hideable: true,
  };
}
