// SPDX-License-Identifier: Apache-2.0

/**
 * The Add source dialog of the signals configuration (#4686, S1c refinement of 10 Dec 2026): a guided flow in three
 * steps, one direction, never a stacked drawer.
 *
 * 1. Provider: search the catalog of providers that produce signals (logo, kinds produced, compatible paths, a
 *    "Connected" badge when an integration of that provider exists).
 * 2. Integration: pick the integrations of that provider to add (several at once), or connect a new one on the
 *    Integrations page, which brings the person back here (`?return=`). A provider that takes no integration skips it.
 * 3. Paths: the compatible trigger paths with their purpose, the suggested ones ticked since the person adds the
 *    source on purpose; then the summary and Add.
 *
 * Shared by the Sources tab and, in slice 3, the path page's "Add a new source" (`initialPath` ticks that path and
 * `onAdded` hands the new sources back so the picker can tick them).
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
import { TruncatedText } from "@/components/ui/truncated-text";
import {
  useAddCtemSources,
  useCtemSignalPaths,
  useCtemSourceCatalog,
  type CtemCatalogProvider,
  type CtemRouteRef,
  type CtemSourceRef,
} from "@/hooks/api/useCtemSignalsApi";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { cn } from "@/lib/utils";
import { addSourceRoutes, catalogMatches, providerDisplayName, suggestedPaths } from "./signals-sources-model";

type Step = "provider" | "integration" | "paths";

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
  const { data: integrations } = useIntegrations();
  const { data: pathData } = useCtemSignalPaths();
  const add = useAddCtemSources();
  const [step, setStep] = useState<Step>("provider");
  const [query, setQuery] = useState("");
  const [provider, setProvider] = useState<CtemCatalogProvider | null>(null);
  const [picked, setPicked] = useState<string[]>([]);
  const [paths, setPaths] = useState<string[]>([]);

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
    catalogMatches(p, query, providerDisplayName(p.provider), p.paths.map(labelOf)),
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
  const routes: CtemRouteRef[] = provider ? addSourceRoutes(provider, sources, paths) : [];

  const submit = () => {
    if (!provider || sources.length === 0) return;
    add.mutate(
      { sources, routes },
      {
        onSuccess: () => {
          toast({
            title: t_i18n("{count, plural, =0 {No source added} one {Source added} other {# sources added}}", { count: sources.length }),
            variant: "success",
          });
          onAdded?.(sources);
          close(false);
        },
        onError: (err) => toast({ title: t_i18n("The source was not added"), description: err.message, variant: "error" }),
      },
    );
  };

  const name = provider ? providerDisplayName(provider.provider) : "";
  const returnTo = typeof window === "undefined" ? "" : `${window.location.pathname}${window.location.search}`;
  const own = provider ? connected.get(provider.provider) ?? [] : [];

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
              <ul className="grid grid-cols-1 gap-2 @container sm:grid-cols-2" aria-busy={catalog.isLoading} data-testid="ctem-add-source-catalog">
                {catalog.isLoading &&
                  Array.from({ length: 6 }, (_, i) => <li key={i} className="h-16 animate-pulse rounded-md bg-elevation-hover" aria-hidden />)}
                {providers.map((p) => {
                  const has = (connected.get(p.provider) ?? []).length > 0 || !p.needs_integration;
                  return (
                    <li key={p.provider}>
                      <button
                        type="button"
                        onClick={() => choose(p)}
                        className="flex w-full min-w-0 items-start gap-3 rounded-md border border-elevation-subtle p-3 text-left hover:bg-elevation-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
                        data-testid="ctem-add-source-provider"
                        data-provider={p.provider}
                      >
                        <ProviderLogo provider={p.provider} className="mt-0.5 size-5 shrink-0" decorative />
                        <span className="min-w-0 flex-1">
                          <span className="flex min-w-0 items-center gap-2">
                            <TruncatedText text={providerDisplayName(p.provider)} className="font-medium" />
                            {has && p.needs_integration && (
                              <Badge variant="outline" className="shrink-0 whitespace-nowrap">
                                {t_i18n("Connected")}
                              </Badge>
                            )}
                          </span>
                          <TruncatedText
                            text={p.paths.map(labelOf).join(", ")}
                            className="block content-compact text-default-secondary"
                          />
                          <span className="block content-compact text-default-secondary">
                            {t_i18n("{count, plural, =0 {No compatible path} one {# compatible path} other {# compatible paths}}", { count: p.paths.length })}
                          </span>
                        </span>
                      </button>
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
              {own.map((i) => (
                <Checkbox
                  key={i.id}
                  id={`ctem-add-source-integration-${i.id}`}
                  label={i.name}
                  checked={picked.includes(i.id)}
                  onCheckedChange={(on) => setPicked((list) => toggle(list, i.id, on === true))}
                />
              ))}
              <Link
                to={`/integrations/new?provider=${encodeURIComponent(provider.provider)}&return=${encodeURIComponent(returnTo)}`}
                className="inline-flex items-center gap-1.5 content-base text-accent hover:underline"
                data-testid="ctem-add-source-connect"
              >
                <Icon name="plus" size={16} aria-hidden />
                {t_i18n("Connect a new {name} integration", { name })}
              </Link>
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
            <Button disabled={picked.length === 0} onClick={() => setStep("paths")} data-testid="ctem-add-source-next">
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
