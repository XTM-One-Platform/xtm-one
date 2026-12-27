// SPDX-License-Identifier: Apache-2.0

/**
 * What a person does to accepted risks (#6744): end one, change its end date, its reason, its owner or what it covers,
 * add one of no case, end or re-date several at once. Every dialog says what will happen with the figures the server
 * read for that very change, before it is confirmed; the toast says what happened. Nothing is deleted: a risk ends and
 * stays readable. The server decides who may act (`can_change`) and refuses a change made on an older read.
 */
import { useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, Icon, Textarea } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { TOOLBAR_CONTROL_HEIGHT } from "@/components/ui/data-table";
import { DateFilterInput } from "@/components/ui/date-filter-input";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { EntityHeaderMoreActions } from "@/components/ui/entity-page-header";
import { Input } from "@/components/ui/input";
import { MultiSelect } from "@/components/ui/multi-select";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { Switch } from "@/components/ui/switch";
import { TagInput } from "@/components/ui/tag-input";
import { useToast } from "@/components/ui/toast";
import {
  useAcceptedRiskImpact,
  useAddAcceptedRisk,
  useChangeAcceptedRisk,
  useChangeAcceptedRisks,
  type AcceptedRiskChange,
  type AcceptedRiskDetail,
  type AcceptedRiskImpact,
  type BulkRiskChange,
  type BulkRiskImpact,
  type CoveredItem,
} from "@/hooks/api/useCtemAcceptedRisksApi";
import { useDebounce } from "@/hooks/useDebounce";
import { useFormatter } from "@/i18n";
import { formatEndDay } from "@/lib/accepted-risk-end-day";
import { exactCount, formatCount } from "@/lib/number-format";
import { acceptedRiskPath } from "@/lib/organization-profile-tabs";
import { OwnerPicker, ownerFields, type CaseOwnerChoice } from "./CasesBulkActions";
import { defaultEndDay, firstEndDay, reopensItsCase } from "./accepted-risks-model";
import { acceptanceEndOfDay } from "./case-acceptance";
import { ExactSentence } from "./loop/ExactSentence";

type Formatter = Pick<ReturnType<typeof useFormatter>, "t_i18n" | "intl">;
export type RiskChangeKind = "end" | "date" | "reason" | "owner" | "covers";

const REASON_MAX = 2000;
const TYPING_MS = 400;

/** The end a person gives: a day, or none. */
interface EndChoice {
  day: string;
  none: boolean;
}
const endFields = (end: EndChoice) => (end.none ? { no_end_date: true } : { expires_at: acceptanceEndOfDay(end.day) });

/** The refusal of a change, translated when it is the one a person meets by no fault of theirs. */
function refusalText(error: Error, t_i18n: Formatter["t_i18n"]): string {
  return (error as Error & { status?: number }).status === 409
    ? t_i18n("Somebody changed this accepted risk while you had it open. Nothing was saved: close this window and read it again.")
    : error.message;
}

/** What happens on the end date chosen: to the case of one risk, to the `of` cases of several, or to signals alone. */
function endDateLine(end: EndChoice, of: "case" | "signals" | number, { t_i18n, intl }: Formatter): string {
  if (end.none) return t_i18n("It never ends by itself: a person ends it.");
  const date = formatEndDay(intl, acceptanceEndOfDay(end.day));
  if (of === "case") return t_i18n("On {date} the case reopens as New and the signals held are judged again.", { date });
  if (typeof of === "number" && of > 0)
    return t_i18n("{count, plural, one {On {date}, # case reopens as New and the signals held are judged again.} other {On {date}, # cases reopen as New and the signals held are judged again.}}", { count: of, date });
  return t_i18n("On {date} the signals held are judged again.", { date });
}

/** A sentence of the effect; `exact` is it with its whole figure, when the one drawn is compacted. */
type ImpactLine = string | { text: string; exact: string };
const lineText = (line: ImpactLine) => (typeof line === "string" ? line : line.text);

/** The signals held that go back to the gate: a minimum when not all were compared, never a zero that was not read. */
function judgedLine(read: Pick<AcceptedRiskImpact, "held" | "judged_again" | "more">, { t_i18n, intl }: Formatter): ImpactLine {
  const count = read.judged_again;
  if (!count) {
    if (read.more) return t_i18n("Too many signals are held to compare them all: some may be judged again.");
    return read.held ? t_i18n("No signal held is judged again.") : t_i18n("No signal is held now.");
  }
  const say = (shown: string) =>
    read.more
      ? t_i18n("{count, plural, one {At least {shown} signal held is judged again: another case may open.} other {At least {shown} signals held are judged again: other cases may open.}}", { count, shown })
      : t_i18n("{count, plural, one {{shown} signal held is judged again: another case may open.} other {{shown} signals held are judged again: other cases may open.}}", { count, shown });
  return { text: say(formatCount(intl.locale, count)), exact: say(exactCount(intl.locale, count)) };
}

/** The current signals a wider risk concerns, said as `judgedLine` says its own. */
function reachedLines(read: AcceptedRiskImpact, { t_i18n }: Formatter): string[] {
  const { reaches: count, reaches_cases: cases, reaches_more: more } = read;
  return [
    !more
      ? t_i18n("{count, plural, =0 {No current signal is concerned.} one {# current signal is concerned.} other {# current signals are concerned.}}", { count })
      : count
        ? t_i18n("{count, plural, one {At least # current signal is concerned.} other {At least # current signals are concerned.}}", { count })
        : t_i18n("There are too many current signals to compare them all: some may be concerned."),
    ...(cases
      ? [
          more
            ? t_i18n("{count, plural, one {At least # open case holds them: it stays open.} other {At least # open cases hold them: they stay open.}}", { count: cases })
            : t_i18n("{count, plural, one {# open case holds them: it stays open.} other {# open cases hold them: they stay open.}}", { count: cases }),
        ]
      : []),
    t_i18n("It applies to what arrives from now on."),
  ];
}

/** What a change does, in sentences, from the figures the server read for it. */
function impactLines(kind: RiskChangeKind | "add", read: AcceptedRiskImpact, end: EndChoice, onCase: boolean, formatter: Formatter): ImpactLine[] {
  const { t_i18n } = formatter;
  if (kind === "end") return [read.reopens_case_id ? t_i18n("The case reopens as New.") : t_i18n("No case reopens."), judgedLine(read, formatter)];
  if (kind === "date") return [t_i18n("Nothing reopens now."), endDateLine(end, onCase ? "case" : "signals", formatter)];
  if (kind === "covers") return [judgedLine(read, formatter), ...(read.widens ? reachedLines(read, formatter) : [])];
  if (kind === "add") return [...reachedLines(read, formatter), endDateLine(end, "signals", formatter)];
  return [t_i18n("Signals and cases do not change.")];
}

/** The figures of a change to come: read, refused, or what it does. */
function Impact({ query, lines }: { query: { isLoading: boolean; error: Error | null }; lines: ImpactLine[] | null }) {
  const { t_i18n } = useFormatter();
  if (query.error) {
    return (
      <p className="content-compact text-feedback-error-primary" role="alert">
        {refusalText(query.error, t_i18n)}
      </p>
    );
  }
  if (!lines && !query.isLoading) return null;
  return (
    <div className="space-y-1 rounded-sm bg-elevation-hover px-3 py-2.5" aria-live="polite" data-testid="ctem-accepted-risk-impact">
      <p className="content-caption text-default-secondary">{t_i18n("What this does")}</p>
      {lines ? (
        lines.map((line) => {
          const text = lineText(line);
          return (
            <p key={text} className="content-base">
              <ExactSentence text={text} exact={typeof line === "string" ? line : line.exact} />
            </p>
          );
        })
      ) : (
        <p className="content-base text-default-secondary">{t_i18n("Loading…")}</p>
      )}
    </div>
  );
}

function ReasonField({ id, label, helper, value, onChange }: { id: string; label: string; helper?: string; value: string; onChange: (value: string) => void }) {
  return (
    <SettingsField id={id} label={label} helper={helper} required>
      <Textarea
        id={id}
        aria-labelledby={settingsFieldLabelId(id)}
        aria-describedby={helper ? settingsFieldHintId(id) : undefined}
        rows={3}
        maxLength={REASON_MAX}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
    </SettingsField>
  );
}

function EndField({ id, value, onChange }: { id: string; value: EndChoice; onChange: (value: EndChoice) => void }) {
  const { t_i18n } = useFormatter();
  return (
    <div className="space-y-3">
      <label className="flex items-center justify-between gap-4 content-base" htmlFor={`${id}-none`}>
        {t_i18n("No end date")}
        <Switch id={`${id}-none`} checked={value.none} onCheckedChange={(none) => onChange({ ...value, none })} />
      </label>
      {!value.none && (
        <SettingsField id={id} label={t_i18n("End date")} required>
          <DateFilterInput id={id} aria-labelledby={settingsFieldLabelId(id)} min={firstEndDay()} value={value.day} onChange={(day) => onChange({ ...value, day })} />
        </SettingsField>
      )}
    </div>
  );
}

/** What is accepted and where: flaws, products or findings by name, everywhere or on the places named. */
function CoveredFields({ id, value, onChange, required = false }: { id: string; value: CoveredItem; onChange: (value: CoveredItem) => void; required?: boolean }) {
  const { t_i18n } = useFormatter();
  return (
    <>
      <SettingsField id={`${id}-what`} label={t_i18n("Flaws, products or findings")} helper={t_i18n("A CVE id, or a name exactly as your sources write it. Press Enter after each.")} required={required}>
        <TagInput
          id={`${id}-what`}
          aria-labelledby={settingsFieldLabelId(`${id}-what`)}
          aria-describedby={settingsFieldHintId(`${id}-what`)}
          value={value.what}
          onChange={(what) => onChange({ ...value, what })}
          placeholder=""
          preserveCase
          suggestFromPlatformTags={false}
        />
      </SettingsField>
      <label className="flex items-center justify-between gap-4 content-base" htmlFor={`${id}-everywhere`}>
        {t_i18n("Everywhere")}
        <Switch id={`${id}-everywhere`} checked={value.everywhere} onCheckedChange={(everywhere) => onChange({ ...value, everywhere })} />
      </label>
      {!value.everywhere && (
        <SettingsField id={`${id}-places`} label={t_i18n("Devices, assets or groups")} helper={t_i18n("By name. Press Enter after each.")} required={required}>
          <TagInput
            id={`${id}-places`}
            aria-labelledby={settingsFieldLabelId(`${id}-places`)}
            aria-describedby={settingsFieldHintId(`${id}-places`)}
            value={value.places}
            onChange={(places) => onChange({ ...value, places })}
            placeholder=""
            preserveCase
            suggestFromPlatformTags={false}
          />
        </SettingsField>
      )}
      {value.what.some((what) => !/^CVE-\d{4}-\d{4,}$/i.test(what)) && (
        <Alert severity="warning" title={t_i18n("A name covers what comes later too")} description={t_i18n("A product accepted by its name covers every future flaw of that product, until the end date.")} />
      )}
      {value.what.length > 0 && value.everywhere && (
        <Alert severity="warning" title={t_i18n("Everywhere covers future devices too")} description={t_i18n("Every device found with it from now on is accepted, until the end date.")} />
      )}
    </>
  );
}

const NOTHING_COVERED: CoveredItem = { what: [], everywhere: false, places: [] };
const isCovered = (item: CoveredItem) => item.what.length > 0 && (item.everywhere || item.places.length > 0);
/** As the API takes it: no place beside "everywhere". */
const sentItem = (item: CoveredItem): CoveredItem => ({ ...item, places: item.everywhere ? [] : item.places });

function RiskDialog({ title, description, confirmLabel, disabled, pending, error, onClose, onConfirm, children }: {
  title: string;
  description: string;
  confirmLabel: string;
  disabled: boolean;
  pending: boolean;
  error: Error | null;
  onClose: () => void;
  onConfirm: () => void;
  children: ReactNode;
}) {
  const { t_i18n } = useFormatter();
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent size="md" data-testid="ctem-accepted-risk-dialog">
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>{description}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {children}
          {error && <p className="content-compact text-feedback-error-primary" role="alert">{refusalText(error, t_i18n)}</p>}
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{t_i18n("Cancel")}</Button>
          <Button onClick={onConfirm} disabled={disabled || pending} data-testid="ctem-accepted-risk-confirm">{confirmLabel}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The words of each change of one risk: its menu entry, the title and the button of its dialog. */
function changeLabel(kind: RiskChangeKind, risk: AcceptedRiskDetail, t_i18n: Formatter["t_i18n"]): string {
  if (kind === "end") return reopensItsCase(risk) ? t_i18n("End and reopen the case") : t_i18n("End now");
  if (kind === "date") return t_i18n("Change the end date");
  if (kind === "reason") return t_i18n("Edit the reason");
  return kind === "owner" ? t_i18n("Change the owner") : t_i18n("Change what it covers");
}

function RiskChangeDialog({ risk, kind, onClose }: { risk: AcceptedRiskDetail; kind: RiskChangeKind; onClose: () => void }) {
  const formatter = useFormatter();
  const { t_i18n } = formatter;
  const { toast } = useToast();
  const save = useChangeAcceptedRisk(risk.id);
  // The revision the person read: a refresh behind the dialog never slips a newer one in.
  const [revision] = useState(risk.revision);
  const [why, setWhy] = useState("");
  const [reason, setReason] = useState(risk.reason);
  const [owner, setOwner] = useState<CaseOwnerChoice | null>(null);
  const [end, setEnd] = useState<EndChoice>({ day: risk.expires_at?.slice(0, 10) ?? defaultEndDay(), none: risk.expires_at === null });
  const [remove, setRemove] = useState<{ what: string[]; places: string[] }>({ what: [], places: [] });
  const [add, setAdd] = useState<CoveredItem>(NOTHING_COVERED);
  const onCase = reopensItsCase(risk);

  const change: AcceptedRiskChange | null =
    kind === "end"
      ? { end: true }
      : kind === "date"
        ? end.none || end.day ? endFields(end) : null
        : kind === "reason"
          ? reason.trim() && reason.trim() !== risk.reason.trim() ? { reason: reason.trim() } : null
          : kind === "owner"
            ? owner && ownerFields(owner)
            : remove.what.length + remove.places.length > 0 || isCovered(add)
              ? { ...(remove.what.length + remove.places.length > 0 ? { remove } : {}), ...(isCovered(add) ? { add: [sentItem(add)] } : {}) }
              : null;
  // A half-typed addition is never dropped in silence: it is finished or cleared before the change is saved.
  const half = kind === "covers" && !isCovered(add) && add.what.length + add.places.length > 0;
  const effect = kind === "end" || kind === "date" || kind === "covers";
  const impact = useAcceptedRiskImpact<AcceptedRiskImpact>(`/${risk.id}/impact`, useDebounce(effect ? JSON.stringify(change) : "null", TYPING_MS) === JSON.stringify(change) ? change : null);
  const lines = effect ? (impact.data && change ? impactLines(kind, impact.data, end, onCase, formatter) : null) : [t_i18n("Signals and cases do not change.")];

  const confirm = () => {
    if (!change) return;
    // The new reason is itself why the reason changes.
    save.mutate(
      { ...change, why: kind === "reason" ? reason.trim() : why.trim(), revision },
      {
        onSuccess: ({ impact: done }) => {
          toast({
            title: kind === "end" ? t_i18n("Accepted risk ended") : t_i18n("Accepted risk changed"),
            description: impactLines(kind, done, end, onCase, formatter).map(lineText).join(" "),
            variant: "success",
          });
          onClose();
        },
      },
    );
  };
  const label = changeLabel(kind, risk, t_i18n);

  return (
    <RiskDialog
      title={label}
      description={risk.title}
      confirmLabel={kind === "end" ? label : t_i18n("Save")}
      disabled={!change || half || (kind !== "reason" && !why.trim()) || (effect && !impact.data)}
      pending={save.isPending}
      error={save.error}
      onClose={onClose}
      onConfirm={confirm}
    >
      {kind === "date" && <EndField id="risk-end" value={end} onChange={setEnd} />}
      {kind === "reason" && <ReasonField id="risk-reason" label={t_i18n("Reason")} helper={t_i18n("The history keeps the previous reason.")} value={reason} onChange={setReason} />}
      {kind === "owner" && (
        <SettingsField id="risk-owner" label={t_i18n("Owner")} required>
          <OwnerPicker id="risk-owner" value={owner} onChange={setOwner} />
        </SettingsField>
      )}
      {kind === "covers" && (
        <>
          <SettingsField id="risk-remove-what" label={t_i18n("Flaws, products or findings to remove")} helper={t_i18n("Alone: removed everywhere. With devices: removed on those devices only.")}>
            <MultiSelect
              id="risk-remove-what"
              options={[...risk.cves, ...risk.subjects].map((value) => ({ value, label: value }))}
              selected={remove.what}
              onChange={(what) => setRemove({ ...remove, what })}
              placeholder={t_i18n("None")}
              searchPlaceholder={t_i18n("Search...")}
              emptyOptionsLabel={t_i18n("No match")}
              noMatchLabel={t_i18n("No match")}
              aria-label={t_i18n("Flaws, products or findings to remove")}
            />
          </SettingsField>
          {risk.covers.names.length > 0 && (
            <SettingsField id="risk-remove-places" label={t_i18n("Devices, assets or groups to remove")}>
              <MultiSelect
                id="risk-remove-places"
                options={risk.covers.names.map((value) => ({ value, label: value }))}
                selected={remove.places}
                onChange={(places) => setRemove({ ...remove, places })}
                placeholder={t_i18n("None")}
                searchPlaceholder={t_i18n("Search...")}
                emptyOptionsLabel={t_i18n("No match")}
                noMatchLabel={t_i18n("No match")}
                aria-label={t_i18n("Devices, assets or groups to remove")}
              />
            </SettingsField>
          )}
          <p className="border-t border-elevation-subtle pt-4 font-medium content-base">{t_i18n("Accept more")}</p>
          <CoveredFields id="risk-add" value={add} onChange={setAdd} />
        </>
      )}
      {kind !== "reason" && <ReasonField id="risk-why" label={t_i18n("Why this change")} helper={t_i18n("Kept in its history.")} value={why} onChange={setWhy} />}
      <Impact query={impact} lines={lines} />
    </RiskDialog>
  );
}

const MENU: readonly RiskChangeKind[] = ["reason", "owner", "covers"];

/** The actions of one accepted risk in force, drawn for a person who may change it; `menuOnly` puts them all in the menu. */
export function AcceptedRiskActions({ risk, menuOnly = false }: { risk: AcceptedRiskDetail; menuOnly?: boolean }) {
  const { t_i18n } = useFormatter();
  const [kind, setKind] = useState<RiskChangeKind | null>(null);
  if (!risk.can_change || risk.status !== "active") return null;
  const items = (kinds: readonly RiskChangeKind[]) =>
    kinds.map((each) => ({ id: `ctem-accepted-risk-${each}`, label: changeLabel(each, risk, t_i18n), onSelect: () => setKind(each) }));
  return (
    <>
      {!menuOnly &&
        (["date", "end"] as const).map((each) => (
          <Button key={each} variant={each === "end" ? "default" : "outline"} onClick={() => setKind(each)} data-testid={`ctem-accepted-risk-${each}`}>
            {changeLabel(each, risk, t_i18n)}
          </Button>
        ))}
      <EntityHeaderMoreActions items={[]} menuOnly={items(menuOnly ? ["date", ...MENU, "end"] : MENU)} />
      {kind && <RiskChangeDialog key={kind} risk={risk} kind={kind} onClose={() => setKind(null)} />}
    </>
  );
}

/** Accept a risk that comes from no case (administrators). */
export function AddAcceptedRisk() {
  const { t_i18n } = useFormatter();
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button className="gap-1.5" onClick={() => setOpen(true)} data-testid="ctem-accepted-risks-add">
        <Icon name="plus" size={16} aria-hidden /> {t_i18n("Add an accepted risk")}
      </Button>
      {open && <AddRiskDialog onClose={() => setOpen(false)} />}
    </>
  );
}

function AddRiskDialog({ onClose }: { onClose: () => void }) {
  const formatter = useFormatter();
  const { t_i18n } = formatter;
  const { toast } = useToast();
  const navigate = useNavigate();
  const save = useAddAcceptedRisk();
  const [title, setTitle] = useState("");
  const [item, setItem] = useState<CoveredItem>(NOTHING_COVERED);
  const [reason, setReason] = useState("");
  const [owner, setOwner] = useState<CaseOwnerChoice | null>(null);
  const [end, setEnd] = useState<EndChoice>({ day: defaultEndDay(), none: false });
  const impact = useAcceptedRiskImpact<AcceptedRiskImpact>("/impact", isCovered(item) ? { covers: [sentItem(item)] } : null);
  const ready = title.trim() && isCovered(item) && reason.trim() && owner && (end.none || end.day) && impact.data;

  const confirm = () => {
    if (!owner) return;
    save.mutate(
      { title: title.trim(), covers: [sentItem(item)], reason: reason.trim(), ...ownerFields(owner), ...endFields(end) },
      {
        onSuccess: (risk) => {
          toast({
            title: t_i18n("Accepted risk added"),
            description: endDateLine(end, "signals", formatter),
            variant: "success",
            action: { label: t_i18n("Open the accepted risk"), onClick: () => navigate(acceptedRiskPath(risk.id)) },
          });
          onClose();
        },
      },
    );
  };

  return (
    <RiskDialog
      title={t_i18n("Add an accepted risk")}
      description={t_i18n("A risk you accept without a case. Its signals open no case until it ends.")}
      confirmLabel={t_i18n("Accept risk")}
      disabled={!ready}
      pending={save.isPending}
      error={save.error}
      onClose={onClose}
      onConfirm={confirm}
    >
      <SettingsField id="risk-title" label={t_i18n("Name")} required>
        <Input id="risk-title" aria-labelledby={settingsFieldLabelId("risk-title")} maxLength={300} value={title} onChange={(e) => setTitle(e.target.value)} />
      </SettingsField>
      <CoveredFields id="risk-covers" value={item} onChange={setItem} required />
      <ReasonField id="risk-reason" label={t_i18n("Reason")} value={reason} onChange={setReason} />
      <SettingsField id="risk-owner" label={t_i18n("Owner")} required>
        <OwnerPicker id="risk-owner" value={owner} onChange={setOwner} />
      </SettingsField>
      <EndField id="risk-end" value={end} onChange={setEnd} />
      <Impact query={impact} lines={impact.data ? impactLines("add", impact.data, end, false, formatter) : null} />
    </RiskDialog>
  );
}

/** End several accepted risks, or give them one end date. */
export function AcceptedRisksBulkActions({ ids, onDone }: { ids: string[]; onDone: () => void }) {
  const { t_i18n } = useFormatter();
  const [kind, setKind] = useState<"end" | "date" | null>(null);
  return (
    <>
      <Button size="sm" variant="ghost" className={TOOLBAR_CONTROL_HEIGHT} onClick={() => setKind("date")} data-testid="ctem-accepted-risks-bulk-date">
        {t_i18n("Change the end date")}
      </Button>
      <Button size="sm" variant="ghost" className={TOOLBAR_CONTROL_HEIGHT} onClick={() => setKind("end")} data-testid="ctem-accepted-risks-bulk-end">
        {t_i18n("End now")}
      </Button>
      {kind && (
        <BulkDialog
          kind={kind}
          ids={ids}
          onClose={() => setKind(null)}
          onDone={() => {
            setKind(null);
            onDone();
          }}
        />
      )}
    </>
  );
}

function BulkDialog({ kind, ids, onClose, onDone }: { kind: "end" | "date"; ids: string[]; onClose: () => void; onDone: () => void }) {
  const formatter = useFormatter();
  const { t_i18n } = formatter;
  const { toast } = useToast();
  const save = useChangeAcceptedRisks();
  const [why, setWhy] = useState("");
  const [end, setEnd] = useState<EndChoice>({ day: defaultEndDay(), none: false });
  const change: BulkRiskChange | null = kind === "end" ? { ids, end: true } : end.none || end.day ? { ids, ...endFields(end) } : null;
  const impact = useAcceptedRiskImpact<BulkRiskImpact>("/bulk/impact", change);
  const read = impact.data;
  const lines: ImpactLine[] | undefined = read && [
    t_i18n("{count, plural, =0 {No accepted risk changes.} one {# accepted risk changes.} other {# accepted risks change.}}", { count: read.changes }),
    ...(kind === "end"
      ? [
          t_i18n("{count, plural, =0 {No case reopens.} one {# case reopens as New.} other {# cases reopen as New.}}", { count: read.reopens }),
          judgedLine(read, formatter),
        ]
      : [t_i18n("Nothing reopens now."), endDateLine(end, read.cases, formatter)]),
    ...read.refused.map((r) => t_i18n("Not changed: {title}. {reason}", { title: r.title || t_i18n("Accepted risk"), reason: r.reason })),
  ];

  const confirm = () => {
    if (!change) return;
    save.mutate(
      { ...change, why: why.trim() },
      {
        onSuccess: ({ changed, refused }) => {
          toast({
            title: t_i18n("{count, plural, =0 {No accepted risk was changed} one {# accepted risk changed} other {# accepted risks changed}}", { count: changed.length }),
            description: refused.map((r) => t_i18n("Not changed: {title}. {reason}", { title: r.title || t_i18n("Accepted risk"), reason: r.reason })).join("\n") || undefined,
            variant: refused.length ? "info" : "success",
          });
          onDone();
        },
      },
    );
  };
  const label = kind === "end" ? t_i18n("End now") : t_i18n("Change the end date");

  return (
    <RiskDialog
      title={label}
      description={t_i18n("{count, plural, one {Applies to # accepted risk} other {Applies to # accepted risks}}", { count: ids.length })}
      confirmLabel={kind === "end" ? label : t_i18n("Save")}
      disabled={!read?.changes || !why.trim()}
      pending={save.isPending}
      error={save.error}
      onClose={onClose}
      onConfirm={confirm}
    >
      {kind === "date" && <EndField id="risks-end" value={end} onChange={setEnd} />}
      <ReasonField id="risks-why" label={t_i18n("Why this change")} helper={t_i18n("Kept in its history.")} value={why} onChange={setWhy} />
      <Impact query={impact} lines={lines ?? null} />
    </RiskDialog>
  );
}
