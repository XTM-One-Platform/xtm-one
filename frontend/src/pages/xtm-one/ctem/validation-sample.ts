// SPDX-License-Identifier: Apache-2.0

/**
 * Validation sample groups and the scope of a validation (#3023): the pure helpers the settings card and the case
 * page read, kept apart from the components so fast refresh keeps working.
 */
import type { AssetGroupRecord } from "@/hooks/api/useInventoryApi";
import { VALIDATION_SAMPLE_PLATFORMS, type ValidationSampleGroup } from "@/lib/organization-profile";

export type SamplePlatform = ValidationSampleGroup["platform"];

/** The value of the "no sample group" option: the agent picks three assets. */
export const NO_SAMPLE_GROUP = "none";

/** The OpenAEV groups the inventory holds, by their OpenAEV id. */
export function openaevGroups(groups: readonly AssetGroupRecord[] | undefined): Map<string, AssetGroupRecord> {
  const out = new Map<string, AssetGroupRecord>();
  for (const group of groups ?? []) {
    if (group.source === "openaev" && group.external_id) out.set(group.external_id, group);
  }
  return out;
}

/**
 * The saved list from a per-platform draft: one entry per platform set, its name kept. The name is the inventory's,
 * else the one already saved for that group (#3037: a group not synced yet, or gone from OpenAEV, keeps its name),
 * else empty.
 */
export function samplesOf(
  draft: Partial<Record<SamplePlatform, string>>,
  groups: Map<string, AssetGroupRecord>,
  saved: readonly ValidationSampleGroup[],
): ValidationSampleGroup[] {
  const savedNames = new Map(saved.filter((g) => g.name).map((g) => [g.asset_group_id, g.name]));
  return VALIDATION_SAMPLE_PLATFORMS.flatMap((platform) => {
    const id = draft[platform];
    if (!id || id === NO_SAMPLE_GROUP) return [];
    return [{ platform, asset_group_id: id, name: groups.get(id)?.name || savedNames.get(id) || "" }];
  });
}

/** The display name of a platform, translated where drawn; the stored value is unchanged. @i18n-keys */
const PLATFORM_LABEL = {
  Windows: "Windows",
  Linux: "Linux",
  MacOS: "macOS",
  Generic: "Generic",
} as const satisfies Record<SamplePlatform, string>;

/** The row label of a platform, through the catalog. */
export function platformLabel(platform: SamplePlatform, t_i18n: (key: string) => string): string {
  return t_i18n(PLATFORM_LABEL[platform]);
}

/** The scope word of a validation, translated where drawn. @i18n-keys */
const SCOPE_LABEL = {
  case_assets: "case assets",
  default: "whole group",
  sample: "sample",
  custom: "assets named",
} as const;

/** The scope with its label, one catalog phrase each (no string join); the whole group reads its label alone. @i18n-keys */
const SCOPE_WITH_LABEL = {
  case_assets: "case assets: {label}",
  sample: "sample: {label}",
  custom: "assets named: {label}",
} as const;

/** A markdown list item line: "- ", "* " or "1. ". */
const LIST_ITEM = /^\s*(?:[-*]|\d+\.)\s+/;

/**
 * A validation note split for the case page (#4805, change 9): a structured note (a bold outcome line or a list)
 * shows its outcome and first `visible` bullets, the rest behind Details; a plain note (written before the
 * contract) is `structured: false` and reads as it was typed.
 */
export function splitValidationNote(note: string, visible = 3): { structured: boolean; head: string; rest: string } {
  const lines = note.split(/\r?\n/);
  const structured = lines.some((line) => LIST_ITEM.test(line)) || /^\s*\*\*[^*]+\*\*/.test(note);
  if (!structured) return { structured: false, head: note, rest: "" };
  let bullets = 0;
  let cut = lines.length;
  for (let index = 0; index < lines.length; index += 1) {
    if (LIST_ITEM.test(lines[index])) {
      bullets += 1;
      if (bullets > visible) {
        cut = index;
        break;
      }
    }
  }
  return { structured: true, head: lines.slice(0, cut).join("\n").trim(), rest: lines.slice(cut).join("\n").trim() };
}

/** A raw object id (a UUID), which the case page never prints (#4805). */
const RAW_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The named groups of a run, in order: blanks and raw ids left out (#4805). */
export function namedRunGroups(order: readonly string[] | undefined): string[] {
  return (order ?? []).map((g) => g.trim()).filter((g) => g && !RAW_ID.test(g));
}

/** What a validation says of its machines: it ran on them, it runs on them, or nobody confirmed that it started (#6849). */
export type ValidationProgress = "done" | "running" | "unconfirmed";

/** The progress of a validation reference: `run.state` is written by a re-test launched from the case (#6849). */
export function validationProgress(v: { result: string; run?: { state?: string } | null }): ValidationProgress {
  if (v.result !== "pending") return "done";
  return v.run?.state === "unknown" || v.run?.state === "launching" ? "unconfirmed" : "running";
}

/**
 * Where a validation ran: "Validated on 1 asset (sample: Windows sample)". A validation recorded before the scope
 * fields (#3050) that names its groups reads "Scope not recorded (groups: A, B)"; null when it names neither. The
 * label names the group or the sample; without one, the scope word alone. One without a result never reads as
 * validated: "Runs on 1 asset", or "Planned on 1 asset" while its start is not confirmed (#6849).
 */
export function validationScopeLine(
  v: { asset_count?: number; scope?: string; scope_label?: string; run_order?: readonly string[] },
  t_i18n: (key: string, values?: Record<string, string | number>) => string,
  progress: ValidationProgress = "done",
): string | null {
  if (typeof v.asset_count !== "number") {
    const groups = namedRunGroups(v.run_order);
    return groups.length > 0 ? t_i18n("Scope not recorded (groups: {groups})", { groups: groups.join(", ") }) : null;
  }
  const known = v.scope && v.scope in SCOPE_LABEL ? (v.scope as keyof typeof SCOPE_LABEL) : null;
  let where = "";
  // A label that already opens with its scope word ("Case assets: 3 laptops") reads alone, never "case assets: Case
  // assets: 3 laptops" (#4805).
  const label = (v.scope_label ?? "").trim();
  const bare = known ? label.replace(new RegExp(`^${SCOPE_LABEL[known]}\\s*:\\s*`, "i"), "") : label;
  if (label && bare !== label) {
    where = bare;
  } else if (label) {
    where = known && known !== "default" ? t_i18n(SCOPE_WITH_LABEL[known], { label }) : label;
  } else if (known) {
    where = t_i18n(SCOPE_LABEL[known]);
  }
  const count = v.asset_count;
  if (progress === "running") {
    return where
      ? t_i18n("{count, plural, =0 {Runs on no asset ({where})} one {Runs on # asset ({where})} other {Runs on # assets ({where})}}", { count, where })
      : t_i18n("{count, plural, =0 {Runs on no asset} one {Runs on # asset} other {Runs on # assets}}", { count });
  }
  if (progress === "unconfirmed") {
    return where
      ? t_i18n("{count, plural, =0 {Planned on no asset ({where})} one {Planned on # asset ({where})} other {Planned on # assets ({where})}}", { count, where })
      : t_i18n("{count, plural, =0 {Planned on no asset} one {Planned on # asset} other {Planned on # assets}}", { count });
  }
  return where
    ? t_i18n("{count, plural, =0 {Validated on no asset ({where})} one {Validated on # asset ({where})} other {Validated on # assets ({where})}}", { count, where })
    : t_i18n("{count, plural, =0 {Validated on no asset} one {Validated on # asset} other {Validated on # assets}}", { count });
}
