// SPDX-License-Identifier: Apache-2.0

/**
 * Validation sample groups (#3023): the OpenAEV asset group each platform's validation sample runs on. A broad case's
 * validation offers it as the Sample scope ("N assets: names"); a platform without one keeps the agent's pick of three
 * assets. The groups offered are the OpenAEV groups the inventory syncs (`GET /inventory/asset-groups`),
 * each with its member count and a link to OpenAEV. Read for everyone; Edit and Save for administrators, the field
 * patched alone (#1752). While editing, Refresh from OpenAEV imports the OpenAEV asset groups now (#3051), so a group
 * created in OpenAEV since the last sync is offered at once.
 */
import { useState } from "react";
import { Icon, Spinner } from "@filigran/design-system";

import { Button } from "@/components/ui/button";
import { SearchableSelect } from "@/components/ui/searchable-select";
import { SettingsCard, SettingsSaveBar } from "@/components/ui/settings-form";
import { useToast } from "@/components/ui/toast";
import { useAssetGroups } from "@/hooks/api/useInventoryApi";
import { useOrganizationContext, usePatchOrganizationContext, useRefreshOpenAevAssetGroups } from "@/hooks/api/useOrganizationContextApi";
import { useAuth } from "@/hooks/useAuth";
import { useModuleBaseUrls } from "@/hooks/useModuleBaseUrls";
import { useFormatter } from "@/i18n";
import { modulePivotUrl } from "@/lib/module-pivot";
import { VALIDATION_SAMPLE_PLATFORMS } from "@/lib/organization-profile";
import { NO_SAMPLE_GROUP as NONE, type SamplePlatform as Platform, openaevGroups, platformLabel, samplesOf } from "./validation-sample";

/** The card's title icon, as the other cards of Validation & Risk (#5511 UX r1 A1). */
const SampleIcon = ({ className }: { className?: string }) => <Icon name="flask-conical" size={16} className={className} aria-hidden />;

export function ValidationSampleCard() {
  const { t_i18n } = useFormatter();
  const { toast } = useToast();
  const { isAdmin } = useAuth();
  const { data: context } = useOrganizationContext();
  const save = usePatchOrganizationContext();
  const importGroups = useRefreshOpenAevAssetGroups();
  const groupsQuery = useAssetGroups({ throwOnError: false });
  const openaevUrl = useModuleBaseUrls().openaev;
  const [draft, setDraft] = useState<Partial<Record<Platform, string>> | null>(null);

  const groups = openaevGroups(groupsQuery.data?.items);
  const saved = context?.profile.validation_sample_groups ?? [];
  const savedByPlatform = Object.fromEntries(saved.map((g) => [g.platform, g.asset_group_id])) as Partial<Record<Platform, string>>;
  const next = draft ? samplesOf(draft, groups, saved) : null;
  const dirty = next !== null && JSON.stringify(next.map((g) => [g.platform, g.asset_group_id])) !== JSON.stringify(saved.map((g) => [g.platform, g.asset_group_id]));

  const onSave = () => {
    if (!context || !next) return;
    save.mutate(
      { fields: { validation_sample_groups: next }, revision: context.revision ?? null },
      {
        onSuccess: () => {
          setDraft(null);
          toast({ title: t_i18n("Validation sample groups saved."), variant: "success" });
        },
        onError: (err) => toast({ title: t_i18n("Validation sample groups were not saved"), description: err.message, variant: "error" }),
      },
    );
  };

  // The asset group import of OpenAEV, run now (#3051): no filter, nothing removed, then the groups read again.
  // OpenAEV unreadable (unreachable, a permission missing) answers a plan carrying `error` and nothing saved: an error.
  const onRefresh = () => {
    importGroups.refresh(
      {
        onSuccess: async (result) => {
          if (result.plan.error) {
            toast({ title: t_i18n("OpenAEV asset groups were not refreshed"), description: result.plan.error_reason || result.plan.error, variant: "error" });
            return;
          }
          await groupsQuery.refetch();
          toast({
            title: t_i18n("{count, plural, =0 {OpenAEV asset groups refreshed: no new group} one {OpenAEV asset groups refreshed: # new group} other {OpenAEV asset groups refreshed: # new groups}}", {
              count: result.plan.counts.new,
            }),
            variant: "success",
          });
        },
        onError: (err) => toast({ title: t_i18n("OpenAEV asset groups were not refreshed"), description: err.message, variant: "error" }),
      },
    );
  };

  const groupLine = (id: string, fallbackName: string | undefined) => {
    const group = groups.get(id);
    const name = group?.name || fallbackName || id;
    const href = modulePivotUrl("openaev", openaevUrl, id, "asset_group");
    return (
      <span className="inline-flex min-w-0 flex-wrap items-center gap-x-2">
        <span className="font-medium">{name}</span>
        {group ? (
          <span className="text-default-secondary">
            {t_i18n("{count, plural, =0 {no asset} one {# asset} other {# assets}}", { count: group.member_count })}
          </span>
        ) : (
          <span className="text-default-secondary">{t_i18n("Not in the inventory: sync OpenAEV asset groups to see its assets")}</span>
        )}
        {href && (
          <a href={href} target="_blank" rel="noopener noreferrer" aria-label={t_i18n("Open {name} in OpenAEV", { name })} className="inline-flex items-center gap-1 text-accent hover:underline">
            {t_i18n("Open in OpenAEV")}
            <Icon name="external-link" size={16} aria-hidden />
          </a>
        )}
      </span>
    );
  };

  return (
    <SettingsCard
      data-testid="ctem-cases-configuration.validation-sample"
      icon={SampleIcon}
      title={t_i18n("Validation sample groups")}
      description={t_i18n("The OpenAEV asset group a validation runs on when a person chooses a sample on a broad case. A case with a short list of assets is validated on its own assets. Without a group, the agent samples 3 assets of the platform.")}
      action={
        !draft && isAdmin ? (
          <Button
            variant="secondary"
            className="gap-1.5"
            disabled={!context}
            aria-label={t_i18n("Edit {name}", { name: t_i18n("Validation sample groups") })}
            onClick={() => setDraft({ ...savedByPlatform })}
            data-testid="ctem-cases-configuration.validation-sample.edit"
          >
            <Icon name="pencil" size={16} aria-hidden /> {t_i18n("Edit")}
          </Button>
        ) : undefined
      }
    >
      {!context ? (
        <Spinner size="sm" label={t_i18n("Loading")} />
      ) : (
        <div className="space-y-4">
          <dl className="divide-y divide-[var(--border-elevation-subtle)] rounded-sm border border-elevation-subtle" data-testid="ctem-cases-configuration.validation-sample.rows">
            {VALIDATION_SAMPLE_PLATFORMS.map((platform) => {
              const current = savedByPlatform[platform];
              const labelId = `ctem-validation-sample-${platform}`;
              return (
                <div key={platform} className="grid items-center gap-2 px-3 py-2 sm:grid-cols-[12rem_1fr]">
                  <dt id={labelId} className="font-medium">
                    {platformLabel(platform, t_i18n)}
                  </dt>
                  <dd className="min-w-0">
                    {draft ? (
                      <SearchableSelect
                        aria-labelledby={labelId}
                        searchable="auto"
                        className="w-full"
                        options={[...groups.values()].map((group) => ({
                          value: group.external_id,
                          label: t_i18n("{name} ({count, plural, =0 {no asset} one {# asset} other {# assets}})", { name: group.name, count: group.member_count }),
                        }))}
                        pinned={[{ value: NONE, label: t_i18n("None: the agent samples 3 assets") }]}
                        value={draft[platform] ?? NONE}
                        onValueChange={(value) => setDraft({ ...draft, [platform]: value })}
                      />
                    ) : current ? (
                      groupLine(current, saved.find((g) => g.platform === platform)?.name)
                    ) : (
                      <span className="text-default-secondary">{t_i18n("None: the agent samples 3 assets")}</span>
                    )}
                  </dd>
                </div>
              );
            })}
          </dl>
          {draft && groupsQuery.isSuccess && groups.size === 0 && (
            <p className="text-default-secondary" data-testid="ctem-cases-configuration.validation-sample.no-groups">
              {t_i18n("The inventory holds no OpenAEV asset group yet. Refresh from OpenAEV to choose one.")}
            </p>
          )}
          {draft && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
              <Button
                variant="secondary"
                className="gap-1.5"
                disabled={importGroups.isPending}
                aria-busy={importGroups.isPending || undefined}
                onClick={onRefresh}
                data-testid="ctem-cases-configuration.validation-sample.refresh"
              >
                {/* The visible text names the button while busy: the spinner carries no second label. */}
                {importGroups.isPending && <Spinner size="sm" tone="inherit" />}
                {!importGroups.isPending && <Icon name="refresh-cw" size={16} aria-hidden />}
                {t_i18n("Refresh from OpenAEV")}
              </Button>
              <span className="text-default-secondary">{t_i18n("A group created in OpenAEV since the last sync appears here after a refresh.")}</span>
            </div>
          )}
          {draft && <SettingsSaveBar dirty={dirty} saving={save.isPending} saveDisabled={!dirty} onSave={onSave} onCancel={() => setDraft(null)} />}
        </div>
      )}
    </SettingsCard>
  );
}
