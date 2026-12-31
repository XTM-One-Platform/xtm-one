// SPDX-License-Identifier: Apache-2.0

/**
 * Who carries the cost of an agent or a fleet (#6669): the person who carries
 * it now, what decides it, and the dialog that charges someone else, from now
 * or from a past day, with the quota of the runs nobody starts when chosen
 * (#7490). Saved by the dialog, apart from the form around it. Administrators
 * only: the caller renders it for them.
 */
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Spinner } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { DateFilterInput } from "@/components/ui/date-filter-input";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { userSelectOption } from "@/components/ui/entity-select-options";
import { Input } from "@/components/ui/input";
import { RefusalAlert } from "@/components/ui/refusal-alert";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SettingsField, settingsFieldHintId, settingsFieldLabelId, SettingsSwitchField } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useUserDirectory } from "@/hooks/api/useAuthApi";
import { useCostCarrier, useSetCostCarrier } from "@/hooks/api/useInsightsApi";
import { useFormatter } from "@/i18n";
import type { CostCarrierView, UserDirectoryItem } from "@/types";

type Scope = "agent" | "fleet";

const nameOf = (person: { full_name: string | null; email: string | null }) => person.full_name || person.email;

/** The last day the API takes: today, as its calendar (UTC) reads it. */
const today = () => new Date().toISOString().slice(0, 10);

export function CostCarrierField({ scope, entityId, entityName }: { scope: Scope; entityId: string; entityName: string }) {
  const { t_i18n, intl } = useFormatter();
  const id = useId();
  const { toast } = useToast();
  const [open, setOpen] = useState(false);
  const [ConfirmEl, confirm] = useConfirm();
  const { data: view, isError, isLoading } = useCostCarrier(scope, entityId);
  const save = useSetCostCarrier();
  const carrier = view?.carrier ?? null;
  const changeRef = useRef<HTMLButtonElement>(null);
  const valueRef = useRef<HTMLInputElement>(null);
  const [tip, setTip] = useState(false);

  // Clear goes away with the choice it cleared: the focus stays on the field.
  useEffect(() => {
    if (save.isSuccess) changeRef.current?.focus();
  }, [save.isSuccess]);

  const { value, helper } = describe(view ?? null);

  /** A past day is stored as its midnight UTC and read as that day everywhere; a "now" is read in the person's zone. */
  function startDay(since: string): string {
    const start = new Date(since);
    const wholeDay = start.getTime() % 86_400_000 === 0;
    return intl.formatDate(start, { dateStyle: "medium", ...(wholeDay ? { timeZone: "UTC" } : {}) });
  }

  function whoPaysMeanwhile(current: CostCarrierView): string {
    if (scope === "fleet") {
      return t_i18n("This account is deactivated: until you choose someone else, each home agent counts for its owner, a built-in one for whoever uses it.");
    }
    return current.payer
      ? t_i18n("This account is deactivated: the owner pays until you choose someone else.")
      : t_i18n("This account is deactivated: whoever uses the agent pays until you choose someone else.");
  }

  function describe(current: CostCarrierView | null): { value: string; helper: React.ReactNode } {
    if (!current) return { value: "", helper: undefined };
    if (current.carrier && !current.carrier.active) {
      return {
        value: nameOf(current.carrier) ?? t_i18n("A deleted account"),
        helper: <span className="text-feedback-warning-tertiary">{whoPaysMeanwhile(current)}</span>,
      };
    }
    if (current.carrier) {
      return {
        value: nameOf(current.carrier) ?? "",
        helper: current.carrier.quota
          ? t_i18n("Since {date}. Their department carries the whole cost, and their quota the runs nobody starts.", { date: startDay(current.carrier.since) })
          : t_i18n("Since {date}. Their department carries the whole cost. The quota does not follow.", { date: startDay(current.carrier.since) }),
      };
    }
    if (scope === "fleet") {
      return { value: t_i18n("Nobody chosen"), helper: t_i18n("Each home agent counts for its owner, a built-in one for whoever uses it.") };
    }
    if (current.payer?.via === "fleet") {
      return {
        value: nameOf(current.payer) ?? "",
        helper: current.payer.quota
          ? t_i18n("Chosen on its fleet, with the quota of the runs nobody starts. A choice here wins over it.")
          : t_i18n("Chosen on its fleet. A choice here wins over it."),
      };
    }
    if (current.payer) return { value: nameOf(current.payer) ?? "", helper: t_i18n("The owner, as no active person is chosen.") };
    return { value: t_i18n("Whoever uses it"), helper: t_i18n("A built-in agent has no owner: each use counts for the person behind it.") };
  }

  const clear = async (current: NonNullable<CostCarrierView["carrier"]>) => {
    const person = nameOf(current) ?? t_i18n("A deleted account");
    const cost =
      scope === "agent"
        ? t_i18n(
            "From now on, the cost of {name} goes back to the person chosen on its fleet, else to its owner, or to whoever uses it for a built-in agent. Past usage does not change.",
            { name: entityName },
          )
        : t_i18n(
            "From now on, the cost of each home agent of {name} goes back to its owner, or to whoever uses it for a built-in agent. Past usage does not change.",
            { name: entityName },
          );
    const confirmed = await confirm({
      title: t_i18n("Stop charging this person?"),
      description: current.quota ? `${cost} ${t_i18n("The quota of the runs nobody starts no longer follows this choice.")}` : cost,
      confirmLabel: t_i18n("Stop charging"),
    });
    if (!confirmed) return;
    save.mutate(
      { kind: scope, id: entityId, person: null, since: null, quota: false },
      {
        onSuccess: () => toast({ title: t_i18n("{name} is no longer charged to {person}", { name: entityName, person }), variant: "success" }),
        onError: (error) => toast({ title: t_i18n("Nothing was changed"), description: error.message, variant: "error" }),
      },
    );
  };

  return (
    <SettingsField
      id={id}
      label={t_i18n("Cost charged to")}
      info={t_i18n(
        "The person whose department carries the whole cost: chats, automations, agent accounts and calls from other agents. Example: a fleet you own for oversight, charged to the head of Finance. An agent's own choice wins over its fleet's, then the owner pays, or whoever uses it for a built-in agent. The quota is separate: a run counts for the person who starts it, and a run nobody starts for the owner, unless you move it with the cost. Ownership, access and the account its runs act as do not change. Saved at once, apart from this form.",
      )}
      helper={helper}
      error={isError ? t_i18n("Who pays could not be read. Try again later.") : undefined}
    >
      <div className="flex min-w-0 items-center gap-2" data-testid={`cost-carrier.${scope}`}>
        {/* A name longer than the field ends in an ellipsis and is whole in the tooltip. */}
        <TooltipProvider delayDuration={300}>
          <Tooltip
            open={tip}
            onOpenChange={(next) => setTip(next && valueRef.current !== null && valueRef.current.scrollWidth > valueRef.current.clientWidth)}
          >
            <TooltipTrigger asChild>
              <Input
                ref={valueRef}
                id={id}
                readOnly
                className="min-w-0 flex-1 [&_input]:text-ellipsis"
                aria-labelledby={settingsFieldLabelId(id)}
                aria-describedby={settingsFieldHintId(id)}
                aria-invalid={isError || undefined}
                value={isLoading ? t_i18n("Loading...") : value}
              />
            </TooltipTrigger>
            <TooltipContent>{value}</TooltipContent>
          </Tooltip>
        </TooltipProvider>
        <Button
          ref={changeRef}
          type="button"
          variant="secondary"
          className="shrink-0"
          disabled={!view || save.isPending}
          onClick={() => setOpen(true)}
        >
          {t_i18n("Change")}
        </Button>
        {carrier && (
          <Button type="button" variant="ghost" className="shrink-0" disabled={save.isPending} onClick={() => void clear(carrier)}>
            {t_i18n("Clear")}
          </Button>
        )}
      </div>
      {ConfirmEl}
      {open && (
        <CostCarrierDialog
          scope={scope}
          entityId={entityId}
          entityName={entityName}
          current={carrier?.active ? carrier : null}
          onClose={() => setOpen(false)}
        />
      )}
    </SettingsField>
  );
}

function CostCarrierDialog({
  scope,
  entityId,
  entityName,
  current,
  onClose,
}: {
  scope: Scope;
  entityId: string;
  entityName: string;
  /** The active person charged here now: the dialog opens on them, so the quota alone can change. */
  current: CostCarrierView["carrier"];
  onClose: () => void;
}) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const id = useId();
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState<Pick<UserDirectoryItem, "id" | "email" | "full_name"> | null>(
    current && { id: current.user_id, email: current.email ?? "", full_name: current.full_name ?? "" },
  );
  const [quota, setQuota] = useState(current?.quota ?? false);
  const [start, setStart] = useState<"now" | "past">("now");
  const [day, setDay] = useState("");
  const { data: people, isError } = useUserDirectory(query);
  const save = useSetCostCarrier();

  const options = useMemo(() => {
    const list = [...(people ?? [])];
    if (picked && !list.some((person) => person.id === picked.id)) list.unshift(picked);
    return list.map((person) => userSelectOption(person));
  }, [people, picked]);

  const changed = picked?.id !== current?.user_id || quota !== (current?.quota ?? false) || start === "past";
  const ready = picked !== null && changed && (start === "now" || day !== "");
  const submit = () => {
    if (!ready || !picked) return;
    save.mutate(
      { kind: scope, id: entityId, person: picked.id, since: start === "past" ? day : null, quota },
      {
        onSuccess: () => {
          toast({ title: t_i18n("{name} is now charged to {person}", { name: entityName, person: nameOf(picked) ?? "" }), variant: "success" });
          onClose();
        },
      },
    );
  };
  const personId = `${id}-person`;
  const startId = `${id}-start`;
  const dayId = `${id}-day`;
  const quotaId = `${id}-quota`;

  return (
    <Dialog open onOpenChange={(next) => !next && onClose()}>
      <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{t_i18n("Charge the cost")}</DialogTitle>
          <DialogDescription>
            {scope === "agent"
              ? t_i18n("The whole cost of {name} counts for this person's department, whoever uses it.", { name: entityName })
              : t_i18n("The whole cost of the home agents of {name} counts for this person's department, except an agent with its own choice.", { name: entityName })}
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            // The dialog is drawn in the settings form's React tree: its submit is its own.
            event.preventDefault();
            event.stopPropagation();
            submit();
          }}
        >
          <SettingsField
            id={personId}
            required
            label={t_i18n("Person")}
            helper={t_i18n("Search by name or email, two letters at least.")}
            info={t_i18n("Who carries the cost. Example: the head of the department that uses it. Only active accounts are listed.")}
            error={isError ? t_i18n("The search failed. Try again.") : undefined}
          >
            <SearchableSelect
              id={personId}
              aria-label={t_i18n("Person")}
              aria-describedby={settingsFieldHintId(personId)}
              options={options}
              value={picked?.id ?? ""}
              onValueChange={(next) => {
                save.reset();
                setPicked((people ?? []).find((person) => person.id === next) ?? (picked?.id === next ? picked : null));
              }}
              onSearchChange={setQuery}
              placeholder={t_i18n("Search by name or email")}
              emptyMessage={query.trim().length < 2 ? t_i18n("Type at least 2 characters") : t_i18n("No one found")}
            />
          </SettingsField>
          <SettingsField
            id={startId}
            label={t_i18n("Starts")}
            helper={
              start === "now"
                ? t_i18n("Past usage does not change.")
                : t_i18n("The cost of that day and after moves to this person. Quota already spent does not move.")
            }
            info={t_i18n("From now: only new usage counts for this person. From a past day: LLM analytics also moves the cost stored since that day, which can take a few hours; earlier days do not change.")}
          >
            <Select
              value={start}
              onValueChange={(next) => {
                save.reset();
                setStart(next as "now" | "past");
              }}
            >
              <SelectTrigger id={startId} className="w-full" aria-labelledby={settingsFieldLabelId(startId)} aria-describedby={settingsFieldHintId(startId)}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="now">{t_i18n("From now")}</SelectItem>
                <SelectItem value="past">{t_i18n("From a past day")}</SelectItem>
              </SelectContent>
            </Select>
          </SettingsField>
          {start === "past" && (
            <SettingsField
              id={dayId}
              required
              label={t_i18n("First day")}
              helper={t_i18n("Today or earlier, that day included.")}
              info={t_i18n("The first day whose cost counts for this person, in UTC. Example: the first of the month. A choice made after that day is replaced by this one.")}
            >
              <DateFilterInput
                id={dayId}
                aria-labelledby={settingsFieldLabelId(dayId)}
                aria-describedby={settingsFieldHintId(dayId)}
                className="w-full"
                value={day}
                max={today()}
                onChange={(next) => {
                  save.reset();
                  setDay(next);
                }}
              />
            </SettingsField>
          )}
          <SettingsSwitchField
            id={quotaId}
            label={t_i18n("Also move the quota of runs nobody starts")}
            helper={quota ? t_i18n("From now on, those runs count on this person's quota.") : t_i18n("Off: the quota of those runs does not move with the cost.")}
            info={t_i18n(
              "Runs nobody starts are the schedules, webhooks, events and work items an agent picks up. On: they count on this person's agentic quota. Off: on the owner's, or for a built-in agent on that of the account the run acts as. Check that this person's quota covers them: once it is spent, they start nothing until it resets. A run a person starts always counts on their own quota.",
            )}
            checked={quota}
            onCheckedChange={(next) => {
              save.reset();
              setQuota(next);
            }}
          />
          {save.isError && <RefusalAlert message={t_i18n("Nothing was changed")} detail={save.error.message} detailOpen />}
          <div className="flex justify-end gap-2 pt-2">
            <Button type="button" variant="secondary" onClick={onClose}>
              {t_i18n("Cancel")}
            </Button>
            <Button type="submit" className="gap-1.5" disabled={!ready || save.isPending} aria-busy={save.isPending || undefined}>
              {save.isPending && <Spinner size="sm" tone="inherit" />}
              {t_i18n("Charge this person")}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
