import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useConfirm } from "@/components/ui/confirm-dialog";
import { useToast } from "@/components/ui/toast";
import { useAuth } from "@/hooks/useAuth";
import { useModelAnnouncementStatus } from "@/hooks/api/useSettingsApi";
import {
  type FeedConsole,
  useLinkIntegrationProvider,
  useUnlinkIntegrationProvider,
  useUpdateIntegrationProviderModels,
} from "@/hooks/api/useIntegrationFeedApi";
import { useFormatter } from "@/i18n";
import { canEmailUsers } from "@/lib/model-announcements";
import { ModelChangesDialog } from "@/pages/settings/ModelAnnouncements";
import type { IntegrationFeedStatus, LLMProvider, ModelCatalogChange } from "@/types";
import { orderedSelection, selectionChanged } from "../openrouter/openrouter-console";
import type { FeedCopy } from "./feed-copy";

/** The platform LLM provider an integration feeds, as a Models tab edits it. */
export interface ProviderFeed {
  /** The config this integration feeds, if any. */
  provider: LLMProvider | undefined;
  /** The viewer may create, adopt, unlink it and pick its models. */
  canLink: boolean;
  /** The models offered can be changed here (not pinned by the environment). */
  editable: boolean;
  selected: ReadonlySet<string>;
  defaultModel: string | null;
  /** The selection differs from what the provider offers. */
  dirty: boolean;
  busy: boolean;
  toggle: (modelId: string, on: boolean) => void;
  setDefaultModel: (modelId: string) => void;
  create: () => void;
  adopt: (configId: string) => Promise<void>;
  unlink: () => Promise<void>;
  save: () => void;
  discard: () => void;
  /** The confirmation dialog and the model-change announcement offer, rendered once by the tab. */
  dialogs: ReactNode;
}

/**
 * The selection of the models the platform provider offers, and the calls that
 * create, adopt, save and unlink it - with their confirmations, toasts and the
 * offer to email users about the models added or removed. `catalogOrder` is
 * the ids in the tab's catalog order, which orders the models a save adds.
 */
export function useProviderFeed(
  console: FeedConsole,
  integrationId: string,
  status: IntegrationFeedStatus | undefined,
  catalogOrder: readonly string[],
  copy: FeedCopy,
): ProviderFeed {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const [ConfirmEl, confirm] = useConfirm();
  const link = useLinkIntegrationProvider(console, integrationId);
  const updateModels = useUpdateIntegrationProviderModels(console, integrationId);
  const unlinkProvider = useUnlinkIntegrationProvider(console, integrationId);
  const { data: announcementStatus, refetch: refetchAnnouncementStatus } = useModelAnnouncementStatus(isAdmin);
  const [catalogChange, setCatalogChange] = useState<ModelCatalogChange | null>(null);

  const provider = status?.llm_providers[0];
  const canLink = !!status?.can_link_provider;
  const editable = canLink && !provider?.models_env_locked;
  const savedModels = useMemo(() => provider?.available_models ?? [], [provider]);

  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [defaultModel, setDefaultModel] = useState<string | null>(null);
  // The selection starts from what the provider offers, and starts again from
  // it after every save (the provider answer replaces it).
  useEffect(() => {
    setSelected(new Set(savedModels));
    setDefaultModel(provider?.default_model ?? null);
  }, [savedModels, provider?.default_model]);

  const dirty = !!provider && (selectionChanged(savedModels, selected) || defaultModel !== (provider.default_model ?? null));

  const offerCatalogChange = async (change: ModelCatalogChange | null | undefined) => {
    if (!isAdmin || !change || !canEmailUsers(announcementStatus)) return;
    await refetchAnnouncementStatus();
    setCatalogChange(change);
  };

  const failed = (title: string) => (error: Error) => toast({ title: t_i18n(title), description: error.message, variant: "error" });
  const order = () => orderedSelection(savedModels, selected, catalogOrder);

  const toggle = (modelId: string, on: boolean) => {
    setSelected((current) => {
      const next = new Set(current);
      if (on) next.add(modelId);
      else next.delete(modelId);
      return next;
    });
    if (!on && defaultModel === modelId) setDefaultModel(null);
  };

  const save = () => {
    if (!provider) return;
    updateModels.mutate(
      { configId: provider.id, available_models: order(), default_model: defaultModel },
      {
        onSuccess: (saved) => {
          toast({ title: t_i18n("Models saved"), variant: "success" });
          void offerCatalogChange(saved.model_catalog_change);
        },
        onError: failed("The models could not be saved"),
      },
    );
  };

  const create = () => {
    const availableModels = order();
    link.mutate(
      { available_models: availableModels, default_model: defaultModel ?? availableModels[0] ?? null },
      {
        onSuccess: (created) => {
          toast({ title: t_i18n(copy.created), variant: "success" });
          void offerCatalogChange(created.model_catalog_change);
        },
        onError: failed("The provider could not be created"),
      },
    );
  };

  const adopt = async (configId: string) => {
    const confirmed = await confirm({
      title: "Feed this provider from the integration?",
      description: copy.adoptConfirm,
      confirmLabel: "Link",
      variant: "warning",
    });
    if (!confirmed) return;
    link.mutate(
      { provider_config_id: configId },
      {
        onSuccess: () => toast({ title: t_i18n("Provider linked"), variant: "success" }),
        onError: failed("The provider could not be linked"),
      },
    );
  };

  const unlink = async () => {
    if (!provider) return;
    const confirmed = await confirm({
      title: "Unlink the provider?",
      description: copy.unlinkConfirm,
      confirmLabel: "Unlink",
      variant: "warning",
    });
    if (!confirmed) return;
    unlinkProvider.mutate(provider.id, {
      onSuccess: () => toast({ title: t_i18n("Provider unlinked"), variant: "success" }),
      onError: failed("The provider could not be unlinked"),
    });
  };

  const discard = () => {
    setSelected(new Set(savedModels));
    setDefaultModel(provider?.default_model ?? null);
  };

  const dialogs = (
    <>
      {catalogChange && announcementStatus && (
        <ModelChangesDialog
          key={catalogChange.id}
          change={catalogChange}
          status={announcementStatus}
          afterSave
          onClose={() => setCatalogChange(null)}
        />
      )}
      {ConfirmEl}
    </>
  );

  return {
    provider,
    canLink,
    editable,
    selected,
    defaultModel,
    dirty,
    busy: link.isPending || updateModels.isPending || unlinkProvider.isPending,
    toggle,
    setDefaultModel,
    create,
    adopt,
    unlink,
    save,
    discard,
    dialogs,
  };
}
