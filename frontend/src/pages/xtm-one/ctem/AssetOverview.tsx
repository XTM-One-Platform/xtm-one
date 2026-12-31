// SPDX-License-Identifier: Apache-2.0

/**
 * The parts of one asset's page in CTEM > Inventory (#1367, Sam 23 Nov 2026, points 6 and 8b): every section in a
 * raised card (the design system's Paper through Card), a section with nothing to list says so on ONE line under its
 * title (no empty table with its toolbar), and the overview card shows every field the inventory stores for the
 * asset with its mark, an empty field hidden, never a "-".
 *
 * What the store holds per source today (the PR body lists it): Microsoft Intune sends the serial, the Entra device
 * id, the hostname and FQDN, the Wi-Fi and Ethernet MAC addresses, the OS family and version, the last sync and the
 * device user; Microsoft Defender adds the IP addresses and the OS build; OpenAEV sends the category, criticality,
 * internet facing, last seen and status. Architecture, manufacturer, model and the agents or executors are not
 * captured yet, so they are not drawn.
 */
import { useState, type ComponentProps, type ReactNode } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Icon } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { InfoTip } from "@/components/ui/info-tip";
import { Tip } from "@/components/ui/tooltip";
import { useEffectiveOwners } from "@/hooks/api/useAssetOwnersApi";
import { useAuth } from "@/hooks/useAuth";
import type { AssetFieldOrigin, AssetPerson, AssetSourceRecord, CanonicalAssetDetail } from "@/hooks/api/useInventoryApi";
import { useFormatter } from "@/i18n";
import { formatCount } from "@/lib/number-format";
import { cn } from "@/lib/utils";
import { assetCriticality, criticalityLines, groupLevel, groupLevelLine } from "./criticality-origin";
import { INVENTORY_PATH, assetCategoryLabel, assetFieldLabel, sourceLabel } from "./inventory";
import { CategoryMark, OsMark, SourceLogo } from "./inventory-icons";
import { OwnerPicker, assetPickerOwners, ownerDetail, ownerName, ownerOrigin } from "./AssetOwner";

/**
 * A person the asset names (#5583): the inventory identity it matches, linked to its page with its account status,
 * else the free text its source sent. Never an owner a case is routed to.
 */
function personValue(person: AssetPerson | undefined, t_i18n: (key: string) => string): ReactNode[] {
  if (!person?.name) return [];
  const identity = person.identity;
  if (!identity) return [person.name];
  const inactive = identity.status === "inactive" || identity.status === "disabled";
  return [
    <RouterLink key="identity" to={`${INVENTORY_PATH}/assets/${identity.id}`} className="text-accent hover:underline">
      {identity.name || person.name}
    </RouterLink>,
    ...(inactive ? [<span key="inactive" className="font-normal text-default-secondary">{t_i18n("Account inactive")}</span>] : []),
  ];
}

/**
 * The CTEM owner of one asset (#5152, named #5583): the team or person its cases are routed to, where it comes from,
 * and for an administrator a Change action opening the team and people picker. Every inventory reader sees it;
 * nobody owning the asset says so.
 */
function AssetOwnerFact({ assetId }: { assetId: string }) {
  const { t_i18n } = useFormatter();
  const { isAdmin } = useAuth();
  const [editing, setEditing] = useState(false);
  const read = useEffectiveOwners([assetId]);
  const effective = read.data?.items[assetId];
  const labelId = `asset-owner-${assetId}`;
  const name = ownerName(effective?.owner, t_i18n);
  const values: ReactNode[] = read.isError
    ? [<span key="unknown" className="text-default-secondary">{t_i18n("Owner unknown")}</span>]
    : name
      ? [name, <span key="detail" className="font-normal text-default-secondary">{[ownerDetail(effective?.owner, t_i18n), ownerOrigin(effective, t_i18n)].filter(Boolean).join(" \u00b7 ")}</span>]
      : [<span key="none" className="font-normal text-default-secondary">{t_i18n("No owner")}</span>];
  return (
    <div className="min-w-0 space-y-2" data-testid="ctem-asset-owner">
      <div className="flex min-w-0 items-start justify-between gap-2">
        <span id={labelId} className="min-w-0">
          <Fact icon="user" label={t_i18n("CTEM owner")} values={values} info={t_i18n(PEOPLE_INFO.ctem_owner)} />
        </span>
        {isAdmin && !editing && (
          <Button variant="ghost" size="sm" onClick={() => setEditing(true)} aria-describedby={labelId} disabled={read.isLoading}>
            {t_i18n("Change")}
          </Button>
        )}
      </div>
      {editing && (
        <OwnerPicker
          subject="asset"
          id={assetId}
          {...assetPickerOwners(effective)}
          labelledBy={labelId}
          onDone={() => setEditing(false)}
        />
      )}
    </div>
  );
}

type IconName = ComponentProps<typeof Icon>["name"];

/** What each of the three people of an asset is for (#5583 UX r2 B1), the "i" beside its label. @i18n-keys */
const PEOPLE_INFO = {
  ctem_owner: "Who receives the cases and tickets of this asset.",
  asset_owner: "Who is accountable for this asset. Information only: it does not route cases.",
  device_user: "Who uses this device, as Intune or Defender reports it. Information only.",
} as const;

/** One section of the asset page: a raised card, its title and actions on one row, its body or one empty line. */
export function AssetSection({
  id,
  title,
  count,
  actions,
  empty,
  emptyLabel,
  children,
}: {
  id: string;
  title: string;
  /** A figure after the title (rows held), drawn only when there are rows. */
  count?: number;
  actions?: ReactNode;
  /** The section has nothing to list: its empty line replaces the body. */
  empty: boolean;
  emptyLabel: string;
  children?: ReactNode;
}) {
  const { intl } = useFormatter();
  return (
    <Card aria-labelledby={id} role="region" data-testid={`ctem-asset-section-${id}`} className="p-4">
      <div className="flex min-h-8 items-center justify-between gap-3">
        <h2 id={id} className="title-xs flex items-center gap-2">
          {title}
          {!empty && count != null && <span className="content-caption text-default-secondary">{formatCount(intl.locale, count)}</span>}
        </h2>
        {actions}
      </div>
      {empty ? (
        <p className="pt-1 content-compact text-default-secondary" data-testid={`ctem-asset-section-${id}-empty`}>
          {emptyLabel}
        </p>
      ) : (
        <div className="pt-3">{children}</div>
      )}
    </Card>
  );
}

/**
 * One fact of an overview card (asset or software page): its mark, its label above, its value (several values on their
 * own lines). `info` explains what the fact is for in an "i" beside its label (#5583 UX r2 B1: the three people of an
 * asset each say who they are).
 */
export function Fact({ icon, mark, label, values, hint, info }: { icon?: IconName; mark?: ReactNode; label: string; values: ReactNode[]; hint?: string; info?: string }) {
  const body = (
    <div className="flex min-w-0 items-start gap-2" data-testid="ctem-asset-fact">
      <span className="mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center text-default-secondary">
        {mark ?? (icon ? <Icon name={icon} size={16} aria-hidden /> : null)}
      </span>
      <div className="min-w-0">
        <div className="flex min-w-0 items-center gap-1 content-caption text-default-secondary">
          <span className="truncate">{label}</span>
          {info && <InfoTip content={info} label={label} />}
        </div>
        {values.map((value, i) => (
          <div key={i} className="truncate content-compact font-medium">
            {value}
          </div>
        ))}
      </div>
    </div>
  );
  return hint ? <Tip content={hint}>{body}</Tip> : body;
}

/** The distinct values of one identifier kind across the asset's records, in record order. */
export function identifierValues(records: readonly AssetSourceRecord[], kind: string): string[] {
  const out: string[] = [];
  for (const record of records) {
    const raw = record.identifiers?.[kind];
    for (const value of Array.isArray(raw) ? raw : raw != null ? [raw] : []) {
      const text = String(value ?? "").trim();
      if (text && !out.includes(text)) out.push(text);
    }
  }
  return out;
}

/** A field's value as text; empty or unknown says nothing (hidden). */
export function fieldText(fields: Record<string, AssetFieldOrigin> | undefined, name: string): string {
  const value = fields?.[name]?.value;
  if (value == null) return "";
  const text = Array.isArray(value) ? value.filter(Boolean).join(", ") : String(value).trim();
  return text.toLowerCase() === "unknown" ? "" : text;
}

/**
 * The EDR records of the asset whose sensor is silent (#5617): the EDR still sees the device check in (its
 * `last_seen`), but the sensor sends no activity (Defender `NoSensorData`). `since` is the sensor's last known
 * activity (`sensor_active_at`), empty when the source never reported one.
 */
export function silentSensors(records: readonly AssetSourceRecord[]): { record: AssetSourceRecord; since: string }[] {
  return records
    .filter((r) => String(r.fields?.sensor_status ?? "").toLowerCase() === "silent")
    .map((record) => ({ record, since: String(record.fields?.sensor_active_at ?? "").trim() }));
}

/**
 * One line per silent EDR record (#5617, UX round 1 B1): the source's name first, the way "Last seen" names each
 * source, then the sentence, so two silent EDRs on one asset never read as two identical lines.
 */
export function silentSensorLines(
  records: readonly AssetSourceRecord[],
  t: (text: string, values?: Record<string, string>) => string,
  formatDate: (value: string) => string,
): { key: string; source: string; sourceName: string; sentence: string }[] {
  return silentSensors(records).map(({ record, since }) => ({
    key: `${record.source}|${record.external_id}`,
    source: record.source,
    sourceName: sourceLabel(t, record.source),
    sentence: since
      ? t("The EDR still sees this device check in, but its sensor has sent no activity since {date}.", { date: formatDate(since) })
      : t("The EDR still sees this device check in, but its sensor sends no activity."),
  }));
}

/**
 * The record that gives the asset its first or last seen date (#7460): the earliest first seen, the latest last seen
 * over its sources, the rule the store applies (`asset_identity.seen_span`). Undefined when no source gives the date.
 */
export function seenRecord(records: readonly AssetSourceRecord[], key: "first_seen" | "last_seen"): AssetSourceRecord | undefined {
  const at = (r: AssetSourceRecord) => Date.parse(r[key] ?? "");
  const sign = key === "first_seen" ? 1 : -1;
  return records.filter((r) => !Number.isNaN(at(r))).sort((a, b) => sign * (at(a) - at(b)))[0];
}

/** The words of the identifier kinds the overview shows. @i18n-keys */
const IDENTIFIER_LABELS = {
  hostname: "Hostname",
  fqdn: "FQDN",
  ip: "IP addresses",
  mac: "MAC addresses",
  serial: "Serial number",
  device_id: "Device id",
} as const;

/** The identifier kinds the overview shows, in reading order, each with its mark. */
const IDENTIFIER_FACTS: { kind: keyof typeof IDENTIFIER_LABELS; icon: IconName }[] = [
  { kind: "hostname", icon: "server" },
  { kind: "fqdn", icon: "earth" },
  { kind: "ip", icon: "network" },
  { kind: "mac", icon: "router" },
  { kind: "serial", icon: "tag" },
  { kind: "device_id", icon: "key-round" },
];

/** The overview card: what the asset is, then how it is identified, then who sees it and when. */
export function AssetOverviewCard({ asset }: { asset: CanonicalAssetDetail }) {
  const { t_i18n, intl } = useFormatter();
  const fields = asset.fields;
  const origin = (name: string) => {
    const source = fields?.[name]?.source;
    return source ? t_i18n("From {source}", { source: sourceLabel(t_i18n, String(source)) }) : undefined;
  };
  const date = (value: string) => intl.formatDate(value, { dateStyle: "medium", timeStyle: "short" });
  const category = assetCategoryLabel(t_i18n, asset);
  const os = [fieldText(fields, "os_family"), fieldText(fields, "os_version")].filter(Boolean).join(" ");
  const build = fieldText(fields, "os_build");
  const facts: ReactNode[] = [];
  if (category)
    facts.push(
      <Fact key="category" mark={<CategoryMark category={asset.category} subcategory={asset.subcategory} />} label={t_i18n("Category")} values={[category]} hint={origin("category")} />,
    );
  if (os)
    facts.push(
      <Fact key="os" mark={<OsMark family={fieldText(fields, "os_family")} />} label={t_i18n("Operating system")} values={[build ? `${os} (${build})` : os]} hint={origin("os_family")} />,
    );
  for (const [name, icon, label] of [
    ["criticality", "triangle-alert", "Criticality"],
    ["internet_facing", "earth", "Internet facing"],
    ["environment", "layers", "Environment"],
  ] as const) {
    let text = assetFieldLabel(t_i18n, name, fieldText(fields, name));
    let lines: string[] = [];
    if (name === "criticality") {
      // #7355: where the level comes from, in words; an asset without one takes its group's (#1773).
      const given = text ? undefined : groupLevel(asset.groups);
      if (given) text = assetFieldLabel(t_i18n, name, given.level);
      lines = given ? [groupLevelLine(given.group, t_i18n)] : criticalityLines(assetCriticality(fields), t_i18n, intl.locale);
    }
    if (!text) continue;
    const values: ReactNode[] = [
      text,
      ...lines.map((line) => (
        <span key={line} className="whitespace-normal break-words font-normal text-default-secondary" data-testid="ctem-asset-criticality-origin">
          {line}
        </span>
      )),
    ];
    facts.push(<Fact key={name} icon={icon} label={t_i18n(label)} values={values} hint={lines.length ? undefined : origin(name)} />);
  }
  facts.push(<AssetOwnerFact key="owner" assetId={asset.id} />);
  // The asset owner and the device user (#5583): who is accountable and who uses it, informational, never routed to.
  for (const [name, label] of [
    ["asset_owner", "Asset owner"],
    ["device_user", "Device user"],
  ] as const) {
    const person = asset.people?.[name] ?? (fieldText(fields, name) ? { name: fieldText(fields, name), identity: null } : undefined);
    const values = personValue(person, t_i18n);
    if (values.length) facts.push(<Fact key={name} icon="user" label={t_i18n(label)} values={values} hint={origin(name)} info={t_i18n(PEOPLE_INFO[name])} />);
  }
  const group = fieldText(fields, "group");
  if (group) facts.push(<Fact key="group" icon="custom/asset-groups" label={t_i18n("Asset group")} values={[group]} hint={origin("group")} />);
  // What a person wrote on it, and its tags (#7355): both are set on the update form.
  for (const [name, icon, label] of [
    ["description", "text", "Description"],
    ["tags", "tag", "Tags"],
  ] as const) {
    const value = fieldText(fields, name);
    if (value) facts.push(<Fact key={name} icon={icon} label={t_i18n(label)} values={[<span key={name} className="whitespace-normal break-words">{value}</span>]} />);
  }
  for (const { kind, icon } of IDENTIFIER_FACTS) {
    const values = identifierValues(asset.records, kind);
    if (values.length) facts.push(<Fact key={kind} icon={icon} label={t_i18n(IDENTIFIER_LABELS[kind])} values={values} />);
  }
  // #7460: one date each, with the source that gives it; every source's own dates are in the Sources table below. No
  // first seen date is said as such: the day the asset was imported is never shown in its place.
  for (const [key, icon, label] of [
    ["first_seen", "calendar", "First seen"],
    ["last_seen", "clock", "Last seen"],
  ] as const) {
    const record = seenRecord(asset.records, key);
    if (!record && key === "last_seen") continue;
    const values: ReactNode[] = record
      ? [
          date(record[key]!),
          <span key="source" className="inline-flex items-center gap-1.5 font-normal text-default-secondary">
            <SourceLogo source={record.source} />
            {sourceLabel(t_i18n, record.source)}
          </span>,
        ]
      : [<span key="none" className="whitespace-normal font-normal text-default-secondary">{t_i18n("No source gives this date")}</span>];
    facts.push(<Fact key={key} icon={icon} label={t_i18n(label)} values={values} />);
  }
  // #5617: a check-in is not sensor activity; a silent sensor says so in plain words, with its last activity.
  const silent = silentSensorLines(asset.records, t_i18n, date);
  if (silent.length)
    facts.push(
      <Fact
        key="sensor_silent"
        icon="eye-off"
        label={t_i18n("EDR sensor")}
        values={silent.map(({ key, source, sourceName, sentence }) => (
          <span key={key} className="flex items-start gap-1.5 whitespace-normal" data-testid="ctem-asset-sensor-silent">
            <span className="mt-0.5 shrink-0">
              <SourceLogo source={source} />
            </span>
            <span className="min-w-0">
              {sourceName}: <span className="font-normal">{sentence}</span>
            </span>
          </span>
        ))}
      />,
    );
  return (
    <Card className="p-4" data-testid="ctem-asset-overview">
      {facts.length ? (
        <div className={cn("grid gap-x-6 gap-y-4", "grid-cols-1 md:grid-cols-2 xl:grid-cols-4")}>{facts}</div>
      ) : (
        <p className="content-compact text-default-secondary">{t_i18n("No source says more about this asset yet.")}</p>
      )}
    </Card>
  );
}
