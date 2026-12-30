// SPDX-License-Identifier: Apache-2.0

/**
 * A person opens a case by hand (#7337), from the two dialogs of this file:
 *
 * - `OpenCaseFromSignalsDialog`: from the signals selected on Signals, or the one whose trace is open. It says
 *   first what will happen, read from the server: the cases opened (one per fix), the open cases joined, and the
 *   signals that open none with their reason.
 * - `OpenCaseButton`: from what no source reported, on the Cases header (a title, a severity, the affected assets,
 *   an owner). It lands on the case.
 *
 * Both ask for the reason, which goes on the case's history. Nothing here is drawn without the CTEM decide right.
 */
import { useLayoutEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Icon, Textarea } from "@filigran/design-system";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useCtemCaseOpeningPreview,
  useOpenCtemCases,
  type CtemCaseOpeningResult,
  type CtemCasePriority,
  type CtemCaseSeverity,
  type CtemOpeningRefusal,
} from "@/hooks/api/useCtemCasesApi";
import { useCanonicalAssets } from "@/hooks/api/useInventoryApi";
import { useCtemRights } from "@/hooks/useCtemRights";
import { useDebounce } from "@/hooks/useDebounce";
import { useFormatter } from "@/i18n";
import { CASE_SEVERITIES } from "@/lib/organization-profile";
import { CASE_PRIORITY_LABEL } from "./cases-shared";
import { OwnerPicker, ownerFields, type CaseOwnerChoice } from "./CasesBulkActions";
import { caseDetailPath } from "./cases-kanban";

const REASON_MAX = 1000;
const TITLE_MAX = 300;
/** The assets one case names, as the server accepts them (manual_opening.MAX_ASSETS). */
const ASSETS_MAX = 50;
/** The signals one request opens cases from (manual_opening.MAX_SIGNALS); the sentence below spells it. */
const SIGNALS_MAX = 100;
/** The rows a list of the dialog draws before it says how many more. */
const LISTED = 5;

/** The priority the list shows for the severity a case is stored with (backend cases_view.SEVERITY_PRIORITY). */
const PRIORITY_OF = { P1: "critical", P2: "high", P3: "medium" } as const satisfies Record<CtemCaseSeverity, CtemCasePriority>;

/** Why a signal opens no case. @i18n-keys */
const REFUSAL_LABEL = {
  already_in_case: "Already in a case",
  accepted_risk: "Its risk is accepted",
  asset_not_running_product: "Its assets do not run the product of the case",
} as const satisfies Record<CtemOpeningRefusal, string>;

/** What the server refused, in the person's language when it is a known refusal. */
function useOpeningError() {
  const { t_i18n } = useFormatter();
  return (error: Error): string => {
    const code = (error as { detail?: { code?: string } }).detail?.code;
    if (code === "case_opening_paused") return t_i18n("An administrator turned case opening off. No case can be opened until it is on again.");
    if (code === "accepted_risk") return t_i18n("This risk is already accepted. Withdraw it in Accepted risks to open a case.");
    return error.message;
  };
}

function OpeningGroup({ title, rows, testId }: { title: string; rows: { key: string; name: string; note?: string }[]; testId: string }) {
  const { t_i18n } = useFormatter();
  if (rows.length === 0) return null;
  return (
    <div className="flex min-w-0 flex-col gap-1" data-testid={testId}>
      <p className="content-base font-medium">{title}</p>
      <ul className="flex min-w-0 flex-col gap-0.5">
        {rows.slice(0, LISTED).map((row) => (
          <li key={row.key} className="flex min-w-0 items-baseline gap-2 content-compact">
            <TruncatedText text={row.name} className="min-w-0" />
            {row.note && <span className="shrink-0 text-default-secondary">{row.note}</span>}
          </li>
        ))}
      </ul>
      {rows.length > LISTED && (
        <p className="content-compact text-default-secondary">{t_i18n("and {count} more", { count: rows.length - LISTED })}</p>
      )}
    </div>
  );
}

/** What opening these signals does: the cases opened, the ones joined, the signals that open none. */
function OpeningPreview({ result }: { result: CtemCaseOpeningResult }) {
  const { t_i18n } = useFormatter();
  const row = (c: CtemCaseOpeningResult["cases"][number], index: number) => ({
    key: c.id ?? `new-${index}`,
    name: c.title,
    note: t_i18n("{count, plural, one {# signal} other {# signals}}", { count: c.signal_ids.length }),
  });
  const opened = result.cases.filter((c) => c.created);
  const joined = result.cases.filter((c) => !c.created);
  return (
    <div className="flex min-w-0 flex-col gap-3" data-testid="ctem-open-case-preview">
      <OpeningGroup testId="ctem-open-case-preview-opened" title={t_i18n("{count, plural, one {Opens # case} other {Opens # cases}}", { count: opened.length })} rows={opened.map(row)} />
      <OpeningGroup testId="ctem-open-case-preview-joined" title={t_i18n("{count, plural, one {Joins # open case} other {Joins # open cases}}", { count: joined.length })} rows={joined.map(row)} />
      <OpeningGroup
        testId="ctem-open-case-preview-refused"
        title={t_i18n("{count, plural, one {# signal opens no case} other {# signals open no case}}", { count: result.refused.length })}
        rows={result.refused.map((r) => ({ key: r.signal_id, name: r.label, note: t_i18n(REFUSAL_LABEL[r.code] ?? r.code) }))}
      />
    </div>
  );
}

function ReasonField({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const { t_i18n } = useFormatter();
  return (
    <SettingsField id="open-case-reason" label={t_i18n("Reason")} helper={t_i18n("Kept in the history of the case.")} required>
      <Textarea
        id="open-case-reason"
        aria-labelledby={settingsFieldLabelId("open-case-reason")}
        rows={3}
        maxLength={REASON_MAX}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
    </SettingsField>
  );
}

function FormError({ text }: { text: string | null }) {
  if (!text) return null;
  return (
    <p className="content-compact text-feedback-error-primary" role="alert">
      {text}
    </p>
  );
}

/** Open the cases of *signalIds*; mounted while it is open, `onOpened` once the cases are there. */
export function OpenCaseFromSignalsDialog({ signalIds, onClose, onOpened }: { signalIds: string[]; onClose: () => void; onOpened?: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const errorText = useOpeningError();
  // The signals the dialog was opened on: a list refreshed behind it changes nothing here.
  const [ids] = useState(signalIds);
  const [reason, setReason] = useState("");
  // Past the limit nothing is asked of the server: the dialog says how to go on instead.
  const tooMany = ids.length > SIGNALS_MAX;
  const preview = useCtemCaseOpeningPreview(tooMany ? [] : ids);
  const open = useOpenCtemCases();
  const result = preview.data;
  const count = result?.cases.length ?? 0;
  // The button counts the cases it opens; the ones joined are listed above it.
  const toOpen = result?.cases.filter((c) => c.created).length ?? 0;
  const onlyJoins = count > 0 && toOpen === 0;
  const openLabel = toOpen === 0 ? t_i18n("Open a case") : t_i18n("{count, plural, one {Open # case} other {Open # cases}}", { count: toOpen });
  const confirmLabel = onlyJoins ? t_i18n("{count, plural, one {Join # case} other {Join # cases}}", { count }) : openLabel;

  const confirm = () =>
    open.mutate(
      { signal_ids: ids, reason: reason.trim() },
      {
        onSuccess: (done) => {
          const created = done.cases.filter((c) => c.created).length;
          const joined = done.cases.length - created;
          const only = done.cases.length === 1 ? done.cases[0].id : null;
          const title =
            created > 0
              ? t_i18n("{count, plural, one {# case opened} other {# cases opened}}", { count: created })
              : joined > 0
                ? t_i18n("{count, plural, one {# open case joined} other {# open cases joined}}", { count: joined })
                : t_i18n("No case opened");
          toast({
            title,
            description: done.refused.length
              ? t_i18n("{count, plural, one {# signal opens no case} other {# signals open no case}}", { count: done.refused.length })
              : undefined,
            variant: done.cases.length > 0 ? "success" : "info",
            action: only ? { label: t_i18n("Open case"), onClick: () => navigate(caseDetailPath(only)) } : undefined,
          });
          onClose();
          onOpened?.();
        },
      },
    );

  const error = open.error ?? preview.error;
  return (
    <Dialog open onOpenChange={(o) => !o && !open.isPending && onClose()}>
      <DialogContent size="md" data-testid="ctem-open-case-dialog">
        <DialogHeader>
          <DialogTitle>{t_i18n("Open a case")}</DialogTitle>
          <DialogDescription>{t_i18n("Signals with the same fix share one case.")}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          {tooMany && <FormError text={t_i18n("You can open cases from 100 signals at most. {count} are selected: select fewer.", { count: ids.length })} />}
          {!tooMany && preview.isPending && (
            <p role="status" className="content-compact text-default-secondary">
              {t_i18n("Checking...")}
            </p>
          )}
          {result && <OpeningPreview result={result} />}
          {count > 0 && <ReasonField value={reason} onChange={setReason} />}
          <FormError text={error ? errorText(error) : null} />
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={open.isPending}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={confirm} disabled={count === 0 || !reason.trim() || open.isPending} data-testid="ctem-open-case-confirm">
            {confirmLabel}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

interface PickedAsset {
  id: string;
  name: string;
}

/**
 * The affected assets: a search over the inventory, run by the server, and the ones picked under it. A search that
 * fails says so in the field, with a retry: the form and what was typed in it stay.
 */
function AssetsField({ value, onChange }: { value: PickedAsset[]; onChange: (next: PickedAsset[]) => void }) {
  const { t_i18n } = useFormatter();
  const [query, setQuery] = useState("");
  const q = useDebounce(query, 300);
  const { data, isError, isPlaceholderData, isPending, refetch } = useCanonicalAssets({ q, offset: 0, limit: 20 }, { throwOnError: false });
  // Until the server answers what is typed, no row is offered: Enter never picks an asset the field does not match.
  const searching = query !== q || isPending || isPlaceholderData;
  const picked = new Set(value.map((a) => a.id));
  const options = searching || isError ? [] : (data?.items ?? []).filter((a) => !picked.has(a.id));
  // Each pick starts an empty field again (its key), which takes the focus back for the next one.
  const [picks, setPicks] = useState(0);
  useLayoutEffect(() => {
    if (picks > 0) document.getElementById("open-case-assets")?.focus();
  }, [picks]);
  return (
    <SettingsField
      id="open-case-assets"
      label={t_i18n("Affected assets")}
      helper={t_i18n("Leave empty when no asset of the inventory is concerned.")}
      error={
        isError && (
          <>
            {t_i18n("The assets could not be read")}{" "}
            <button type="button" className="underline" onClick={() => void refetch()}>
              {t_i18n("Retry")}
            </button>
          </>
        )
      }
    >
      <div className="flex min-w-0 flex-col gap-2">
        <SearchableSelect
          key={picks}
          id="open-case-assets"
          aria-labelledby={settingsFieldLabelId("open-case-assets")}
          aria-describedby={settingsFieldHintId("open-case-assets")}
          aria-invalid={isError}
          className="w-full"
          placeholder={t_i18n("Search an asset")}
          emptyMessage={isError ? t_i18n("The assets could not be read") : searching ? t_i18n("Searching…") : t_i18n("No asset matches")}
          disabled={value.length >= ASSETS_MAX}
          options={options.map((a) => ({ value: a.id, label: a.name }))}
          onSearchChange={setQuery}
          value=""
          onValueChange={(id) => {
            const asset = options.find((a) => a.id === id);
            if (!asset) return;
            onChange([...value, { id: asset.id, name: asset.name }]);
            setQuery("");
            setPicks((n) => n + 1);
          }}
        />
        {value.length > 0 && (
          <ul className="flex max-h-40 min-w-0 flex-col overflow-y-auto" data-testid="ctem-open-case-assets">
            {value.map((asset) => (
              <li key={asset.id} className="flex min-w-0 items-center justify-between gap-2 content-base">
                <TruncatedText text={asset.name} className="min-w-0" />
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-8 shrink-0"
                  aria-label={t_i18n("Remove {name}", { name: asset.name })}
                  onClick={() => onChange(value.filter((a) => a.id !== asset.id))}
                >
                  <Icon name="x" size={16} aria-hidden />
                </Button>
              </li>
            ))}
          </ul>
        )}
      </div>
    </SettingsField>
  );
}

/** The form of a case no source reported; mounted while it is open. */
function ReportCaseDialog({ onClose }: { onClose: () => void }) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const navigate = useNavigate();
  const errorText = useOpeningError();
  const open = useOpenCtemCases();
  const [title, setTitle] = useState("");
  const [severity, setSeverity] = useState<CtemCaseSeverity>("P3");
  const [assets, setAssets] = useState<PickedAsset[]>([]);
  const [owner, setOwner] = useState<CaseOwnerChoice | null>(null);
  const [reason, setReason] = useState("");

  const confirm = () =>
    open.mutate(
      { title: title.trim(), severity, asset_ids: assets.map((a) => a.id), reason: reason.trim(), ...(owner ? ownerFields(owner) : {}) },
      {
        onSuccess: ({ cases: [found] }) => {
          toast({ title: found?.created ? t_i18n("{count, plural, one {# case opened} other {# cases opened}}", { count: 1 }) : t_i18n("This case is already open"), variant: found?.created ? "success" : "info" });
          onClose();
          if (found?.id) navigate(caseDetailPath(found.id));
        },
      },
    );

  return (
    <Dialog open onOpenChange={(o) => !o && !open.isPending && onClose()}>
      <DialogContent size="md" data-testid="ctem-report-case-dialog">
        <DialogHeader>
          <DialogTitle>{t_i18n("Open a case")}</DialogTitle>
          <DialogDescription>{t_i18n("For an exposure no source reported.")}</DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-4">
          <SettingsField id="open-case-title" label={t_i18n("Case title")} required>
            <Input
              id="open-case-title"
              aria-labelledby={settingsFieldLabelId("open-case-title")}
              maxLength={TITLE_MAX}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </SettingsField>
          <SettingsField id="open-case-severity" label={t_i18n("Priority")} helper={t_i18n("Sets the due date, from your response times.")} required>
            <Select value={severity} onValueChange={(next) => setSeverity(next as CtemCaseSeverity)}>
              <SelectTrigger id="open-case-severity" className="w-full" aria-labelledby={settingsFieldLabelId("open-case-severity")}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {CASE_SEVERITIES.map((level) => (
                  <SelectItem key={level} value={level}>
                    {t_i18n(CASE_PRIORITY_LABEL[PRIORITY_OF[level]])}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </SettingsField>
          <AssetsField value={assets} onChange={setAssets} />
          <SettingsField id="open-case-owner" label={t_i18n("CTEM owner")} helper={t_i18n("Leave empty to follow your routing rules, else the case is yours.")}>
            <OwnerPicker id="open-case-owner" value={owner} onChange={setOwner} />
          </SettingsField>
          <ReasonField value={reason} onChange={setReason} />
          <FormError text={open.error ? errorText(open.error) : null} />
        </DialogBody>
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={open.isPending}>
            {t_i18n("Cancel")}
          </Button>
          <Button onClick={confirm} disabled={!title.trim() || !reason.trim() || open.isPending} data-testid="ctem-report-case-confirm">
            {t_i18n("Open a case")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** The primary action of the Cases header: open a case no source reported. */
export function OpenCaseButton() {
  const { t_i18n } = useFormatter();
  const { decide } = useCtemRights();
  const [open, setOpen] = useState(false);
  if (!decide) return null;
  return (
    <>
      <Button className="gap-1.5" onClick={() => setOpen(true)} data-testid="ctem-cases-open-case">
        <Icon name="plus" size={16} aria-hidden /> {t_i18n("Open a case")}
      </Button>
      {open && <ReportCaseDialog onClose={() => setOpen(false)} />}
    </>
  );
}

/** Open the case of one signal, from its trace. */
export function OpenSignalCaseButton({ signalId }: { signalId: string }) {
  const { t_i18n } = useFormatter();
  const { decide } = useCtemRights();
  const [open, setOpen] = useState(false);
  if (!decide) return null;
  return (
    <>
      <Button variant="secondary" size="sm" className="shrink-0" onClick={() => setOpen(true)} data-testid="ctem-loop-trace-open-a-case">
        {t_i18n("Open a case")}
      </Button>
      {open && <OpenCaseFromSignalsDialog signalIds={[signalId]} onClose={() => setOpen(false)} />}
    </>
  );
}
