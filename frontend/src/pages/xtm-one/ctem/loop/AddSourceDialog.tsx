// SPDX-License-Identifier: Apache-2.0

/**
 * The Add source dialog of the signals configuration (#4686, S1c refinement of 10 Dec 2026): a guided flow in three
 * steps, one direction, never a stacked drawer.
 *
 * 1. Provider: search the catalog of providers that produce signals (logo, kinds produced, compatible paths, how many
 *    of its integrations are added, else a "Connected" badge when one is connected). A provider that takes no
 *    integration and is already added opens its source page.
 * 2. Integration: pick the integrations of that provider to add (several at once), or connect a new one on the
 *    Integrations page, which brings the person back here (`?return=`). A provider that takes no integration skips it.
 *    One already added is ticked and disabled, with a link to its source page, where its paths are changed (#6853).
 * 3. Paths: the compatible trigger paths with their purpose, the suggested ones ticked since the person adds the
 *    source on purpose; then the summary and Add.
 *
 * Shared by the Sources tab and, in slice 3, the path page's "Add a new source" (`initialPath` ticks that path and
 * `onAdded` hands the new sources back so the picker can tick them).
 *
 * Nothing is offered as new until the added sources are read (#6853): going through a source again wrote back the
 * paths a person had taken it off.
 */
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Checkbox, Icon } from "@filigran/design-system";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { ProviderLogo } from "@/components/ui/provider-logo";
import { SearchInput } from "@/components/ui/search-input";
import { useToast } from "@/components/ui/toast";
import { ToneBadge } from "@/components/ui/tone-badge";
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useAddCtemSources,
  useCtemSignalPaths,
  useCtemSourceCatalog,
  useEveryCtemAddedSource,
  type CtemAddedSource,
  type CtemCatalogProvider,
  type CtemSourceRef,
} from "@/hooks/api/useCtemSignalsApi";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { signalSourceHref } from "./signals-configuration";
import { producedItemLabel } from "./produced-items";
import { ProducedIcons } from "./ProducedItems";
import {
  ADDED_SOURCE_STATE_LABEL,
  addedSourceKey,
  addedSourceState,
  addSourceRoutes,
  catalogMatches,
  providerDisplayName,
  SOURCE_STATE_TONE,
  suggestedPaths,
} from "./signals-sources-model";

type Step = "provider" | "integration" | "paths";

const PROVIDER_CARD_CLASS =
  "flex w-full min-w-0 items-start gap-3 rounded-md border border-elevation-subtle p-3 text-left hover:bg-elevation-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus";

/** "Already added", and the source's state when it is not reading signals: an added source can be paused or in error. */
function AlreadyAdded({ source, id }: { source: CtemAddedSource; id?: string }) {
  const { t_i18n } = useFormatter();
  const state = addedSourceState(source);
  return (
    <span id={id} className="inline-flex flex-wrap items-center gap-1.5">
      <Badge variant="outline" className="whitespace-nowrap">
        {t_i18n("Already added")}
      </Badge>{" "}
      {state !== "reading" && (
        <ToneBadge tone={SOURCE_STATE_TONE[state]} className="whitespace-nowrap">
          {t_i18n(ADDED_SOURCE_STATE_LABEL[state])}
        </ToneBadge>
      )}
    </span>
  );
}

export interface AddSourceDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** A path to tick from the start (the path page's picker). */
  initialPath?: string;
  /** The sources just added, once the write is read back. */
  onAdded?: (sources: CtemSourceRef[]) => void;
}

export function AddSourceDialog({ open, onOpenChange, initialPath, onAdded }: AddSourceDialogProps) {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const catalog = useCtemSourceCatalog(open);
  const every = useEveryCtemAddedSource(open);
  const { data: integrations } = useIntegrations();
  const { data: pathData } = useCtemSignalPaths();
  const add = useAddCtemSources();
  const [step, setStep] = useState<Step>("provider");
  const [query, setQuery] = useState("");
  const [provider, setProvider] = useState<CtemCatalogProvider | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [paths, setPaths] = useState<string[]>([]);

  // Known only once every added source is read: until then nothing is selectable.
  const added = useMemo(() => (every.data && !every.isError ? new Map(every.data.map((s) => [addedSourceKey(s), s])) : null), [every.data, every.isError]);
  const addedOf = (providerKey: string, integrationId: string) => added?.get(addedSourceKey({ provider: providerKey, integration_id: integrationId }));
  const pathById = useMemo(() => new Map((pathData?.paths ?? []).map((p) => [p.id, p])), [pathData]);
  const connected = useMemo(() => {
    const out = new Map<string, { id: string; name: string; status: string }[]>();
    for (const i of Array.isArray(integrations) ? integrations : []) {
      const list = out.get(i.provider) ?? [];
      list.push({ id: i.id, name: i.name, status: i.status });
      out.set(i.provider, list);
    }
    return out;
  }, [integrations]);
  const labelOf = (id: string) => {
    const label = pathById.get(id)?.label;
    return label ? t_i18n(label) : id;
  };
  const providers = (catalog.data?.providers ?? []).filter((p) =>
    catalogMatches(p, query, providerDisplayName(p.provider), [...p.paths.map(labelOf), ...(p.produces ?? []).map((item) => t_i18n(producedItemLabel(item)))]),
  );

  const reset = () => {
    setStep("provider");
    setQuery("");
    setProvider(null);
    setPicked([]);
    setPaths([]);
  };
  const close = (next: boolean) => {
    if (!next) reset();
    onOpenChange(next);
  };
  const choose = (p: CtemCatalogProvider) => {
    setProvider(p);
    setPicked([]);
    const suggested = suggestedPaths(p);
    setPaths(initialPath && p.paths.includes(initialPath) ? Array.from(new Set([...suggested, initialPath])) : suggested);
    setStep(p.needs_integration ? "integration" : "paths");
  };
  const toggle = (list: string[], value: string, on: boolean) => (on ? Array.from(new Set([...list, value])) : list.filter((v) => v !== value));

  const sources: CtemSourceRef[] = provider
    ? provider.needs_integration
      ? picked.map((id) => ({ provider: provider.provider, integration_id: id }))
      : [{ provider: provider.provider, integration_id: "" }]
    : [];

  const submit = () => {
    if (!provider || sources.length === 0) return;
    add.mutate(
      { sources, routesOf: (wrote) => addSourceRoutes(provider, wrote, paths) },
      {
        onSuccess: ({ sources: wrote, routesError }) => {
          const already = sources.length - wrote.length;
          const notes: string[] = [];
          if (already > 0) {
            notes.push(
              t_i18n(
                "{count, plural, one {# source was already added: its paths were not changed.} other {# sources were already added: their paths were not changed.}}",
                { count: already },
              ),
            );
          }
          if (routesError !== null) notes.push(t_i18n("The trigger paths were not set. Set them on the source page."), routesError);
          toast({
            title: t_i18n("{count, plural, =0 {No source added} one {Source added} other {# sources added}}", { count: wrote.length }),
            description: notes.length > 0 ? notes.join("\n") : undefined,
            variant: routesError !== null ? "warning" : wrote.length > 0 ? "success" : "info",
          });
          // Only a source added with its paths feeds the caller's path: otherwise the path page's picker stays open.
          if (wrote.length > 0 && routesError === null) onAdded?.(wrote);
          close(false);
        },
        onError: (err) => toast({ title: t_i18n("The source was not added"), description: err.message, variant: "error" }),
      },
    );
  };

  const name = provider ? providerDisplayName(provider.provider) : "";
  const returnTo = typeof window === "undefined" ? "" : `${window.location.pathname}${window.location.search}`;
  const integrationsOf = (key: string) => connected.get(key) ?? [];
  // The integrations still to add first: an added one is only there to say so.
  const own = provider
    ? integrationsOf(provider.provider)
        .map((i) => ({ ...i, source: addedOf(provider.provider, i.id) }))
        .sort((a, b) => Number(Boolean(a.source)) - Number(Boolean(b.source)))
    : [];
  const allAdded = own.length > 0 && own.every((i) => i.source);
  // A picked integration someone else adds meanwhile leaves the pick.
  const selectable = added ? picked.filter((id) => own.some((i) => i.id === id && !i.source)) : [];
  const connectLink = provider && (
    <Link
      to={`/integrations/new?provider=${encodeURIComponent(provider.provider)}&return=${encodeURIComponent(returnTo)}`}
      className={allAdded ? undefined : "inline-flex items-center gap-1.5 content-base text-accent hover:underline"}
      data-testid="ctem-add-source-connect"
    >
      <Icon name="plus" size={16} aria-hidden />
      {t_i18n("Connect a new {name} integration", { name })}
    </Link>
  );
  const addedError = every.isError && (
    <p role="alert" className="content-base text-feedback-error-primary" data-testid="ctem-add-source-added-error">
      {t_i18n("The signal sources could not be read. Try again in a moment.")}{" "}
      <button type="button" className="underline" onClick={() => every.refetch()}>
        {t_i18n("Retry")}
      </button>
    </p>
  );
  const providerBadge = (p: CtemCatalogProvider) => {
    if (!p.needs_integration) {
      const source = addedOf(p.provider, "");
      return source ? <AlreadyAdded source={source} /> : null;
    }
    const all = integrationsOf(p.provider);
    const count = all.filter((i) => addedOf(p.provider, i.id)).length;
    const label =
      count > 0
        ? count === all.length
          ? t_i18n("All added")
          : t_i18n("{added} of {total} added", { added: count, total: all.length })
        : all.some((i) => i.status === "connected" || i.status === "active")
          ? t_i18n("Connected")
          : null;
    return label ? (
      <Badge variant="outline" className="shrink-0 whitespace-nowrap" data-testid="ctem-add-source-provider-badge">
        {label}
      </Badge>
    ) : null;
  };

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent size="lg" data-testid="ctem-add-source-dialog" data-step={step}>
        <DialogHeader>
          <DialogTitle>{provider ? t_i18n("Add {name} as a source", { name }) : t_i18n("Add source")}</DialogTitle>
          <DialogDescription>
            {step === "provider" && t_i18n("Pick a provider that produces signals. Only the sources you add feed the trigger paths.")}
            {step === "integration" && t_i18n("Pick the integrations to read signals from. Each one is its own source.")}
            {step === "paths" && t_i18n("Route the source to the trigger paths it should feed. You can change it later on each path.")}
          </DialogDescription>
        </DialogHeader>
        <DialogBody className="space-y-3">
          {step === "provider" && (
            <>
              <SearchInput placeholder={t_i18n("Search providers")} value={query} onChange={setQuery} />
              {catalog.isError && (
                <p role="alert" className="content-base text-feedback-error-primary">
                  {t_i18n("The catalog could not be read.")}{" "}
                  <button type="button" className="underline" onClick={() => catalog.refetch()}>
                    {t_i18n("Retry")}
                  </button>
                </p>
              )}
              {addedError}
              <ul className="grid grid-cols-1 gap-2 @container sm:grid-cols-2" aria-busy={catalog.isLoading} data-testid="ctem-add-source-catalog">
                {catalog.isLoading &&
                  Array.from({ length: 6 }, (_, i) => <li key={i} className="h-16 animate-pulse rounded-md bg-elevation-hover" aria-hidden />)}
                {providers.map((p) => {
                  const card = (
                    <>
                      <ProviderLogo provider={p.provider} className="mt-0.5 size-5 shrink-0" decorative />
                      <span className="min-w-0 flex-1">
                        <span className={cn("flex min-w-0 items-center gap-2", !p.needs_integration && "flex-wrap")}>
                          <TruncatedText text={providerDisplayName(p.provider)} className="font-medium" />
                          {providerBadge(p)}
                        </span>
                        {/* #7468: what it can produce, with the icons of the source page. */}
                        <ProducedIcons items={(p.produces ?? []).map((item) => ({ item, state: "on" as const }))} className="py-1" />
                        <span className="block content-compact text-default-secondary">
                          {t_i18n("{count, plural, =0 {No compatible path} one {# compatible path} other {# compatible paths}}", { count: p.paths.length })}
                        </span>
                      </span>
                    </>
                  );
                  const shared = { className: PROVIDER_CARD_CLASS, "data-testid": "ctem-add-source-provider", "data-provider": p.provider };
                  const source = p.needs_integration ? undefined : addedOf(p.provider, "");
                  return (
                    <li key={p.provider}>
                      {source ? (
                        <Link to={signalSourceHref(addedSourceKey(source))} {...shared}>
                          {card}
                        </Link>
                      ) : (
                        <button type="button" disabled={!p.needs_integration && !added} onClick={() => choose(p)} {...shared}>
                          {card}
                        </button>
                      )}
                    </li>
                  );
                })}
              </ul>
              {!catalog.isLoading && !catalog.isError && providers.length === 0 && (
                <p className="content-base text-default-secondary">{t_i18n("No provider matches the search")}</p>
              )}
            </>
          )}
          {step === "integration" && provider && (
            <div className="space-y-2" data-testid="ctem-add-source-integrations">
              {own.length === 0 && <p className="content-base text-default-secondary">{t_i18n("No {name} integration is connected yet.", { name })}</p>}
              {own.length > 0 && addedError}
              {own.length > 0 && every.isLoading && (
                <div className="h-16 animate-pulse rounded-md bg-elevation-hover" role="status" aria-label={t_i18n("Loading")} data-testid="ctem-add-source-loading" />
              )}
              {allAdded && <p className="content-base text-default-secondary">{t_i18n("Every {name} integration is already added. Connect a new one to add it as a source.", { name })}</p>}
              {added &&
                own.map((i) => {
                  const id = `ctem-add-source-integration-${i.id}`;
                  if (!i.source) {
                    return (
                      <Checkbox
                        key={i.id}
                        id={id}
                        label={i.name}
                        checked={picked.includes(i.id)}
                        onCheckedChange={(on) => setPicked((list) => toggle(list, i.id, on === true))}
                      />
                    );
                  }
                  return (
                    <div key={i.id} className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1" data-testid="ctem-add-source-already" data-integration={i.id}>
                      <Checkbox id={id} label={<span id={`${id}-name`}>{i.name}</span>} checked disabled aria-describedby={`${id}-added`} />
                      <AlreadyAdded source={i.source} id={`${id}-added`} />
                      <Link
                        id={`${id}-open`}
                        to={signalSourceHref(addedSourceKey(i.source))}
                        className="content-compact text-accent hover:underline"
                        // A disabled checkbox takes no focus: the link says which source it opens and why the row is disabled.
                        aria-labelledby={`${id}-open ${id}-name`}
                        aria-describedby={`${id}-added`}
                      >
                        {t_i18n("Open the source")}
                      </Link>
                    </div>
                  );
                })}
              {allAdded ? <Button asChild>{connectLink}</Button> : connectLink}
            </div>
          )}
          {step === "paths" && provider && (
            <div className="space-y-2" data-testid="ctem-add-source-paths">
              {provider.paths.map((id) => {
                const p = pathById.get(id);
                return (
                  <div key={id} className="min-w-0">
                    <Checkbox
                      id={`ctem-add-source-path-${id}`}
                      label={p?.label ? t_i18n(p.label) : id}
                      checked={paths.includes(id)}
                      onCheckedChange={(on) => setPaths((list) => toggle(list, id, on === true))}
                    />
                    {p?.description && <p className="ml-6 content-compact text-default-secondary">{t_i18n(p.description)}</p>}
                  </div>
                );
              })}
              <p className={cn("content-base", paths.length === 0 ? "text-default-secondary" : "")} data-testid="ctem-add-source-summary">
                {t_i18n(
                  "{sources, plural, one {# source} other {# sources}} routed to {paths, plural, =0 {no path yet} one {# path} other {# paths}}",
                  { sources: sources.length, paths: paths.length },
                )}
              </p>
            </div>
          )}
        </DialogBody>
        <DialogFooter className="flex flex-wrap justify-end gap-2">
          {step !== "provider" && (
            <Button variant="secondary" onClick={() => setStep(step === "paths" && provider?.needs_integration ? "integration" : "provider")}>
              {t_i18n("Back")}
            </Button>
          )}
          <Button variant="secondary" onClick={() => close(false)}>
            {t_i18n("Cancel")}
          </Button>
          {step === "integration" && (
            <Button
              disabled={selectable.length === 0}
              onClick={() => {
                setPicked(selectable);
                setStep("paths");
              }}
              data-testid="ctem-add-source-next"
            >
              {t_i18n("Next")}
            </Button>
          )}
          {step === "paths" && (
            <Button disabled={sources.length === 0 || add.isPending} onClick={submit} data-testid="ctem-add-source-submit">
              {t_i18n("Add source")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
