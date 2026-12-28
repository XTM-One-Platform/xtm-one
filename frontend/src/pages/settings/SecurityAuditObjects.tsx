// SPDX-License-Identifier: Apache-2.0

import { Link } from "react-router-dom";

import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useFormatter } from "@/i18n";
import type { SecurityAuditFinding, SecurityAuditFindingObject } from "@/types";

import { ConfigCode } from "./ConfigText";

/** Where the object is configured, `null` when there is nothing to open. */
function objectPath(object: SecurityAuditFindingObject, flowPages: boolean): string | null {
  if (!object.id) return null;
  const id = encodeURIComponent(object.id);
  switch (object.kind) {
    case "integration":
      return `/integrations/${id}`;
    case "assignment":
      return `/agents/assignments/${id}`;
    case "flow":
      return flowPages ? `/flows/library/${id}` : null;
    case "channel_bot":
      return `/settings/integrations/channels?bot=${id}`;
    default:
      return null;
  }
}

/** The objects a finding is about, each one linking to where it is fixed, with what to do there. */
export function SecurityAuditObjects({ finding }: { finding: SecurityAuditFinding }) {
  const { t_i18n } = useFormatter();
  const flowPages = useFeatureFlag("FLOW_BUILDER");
  const objects = finding.objects ?? [];
  const hidden = (finding.objects_total ?? objects.length) - objects.length;
  if (objects.length === 0 && hidden <= 0) return null;
  return (
    <ul
      className="list-disc space-y-1 pl-5 content-compact leading-relaxed text-default-secondary"
      data-testid="security-audit-objects"
    >
      {objects.map((object, index) => {
        const path = objectPath(object, flowPages);
        const name =
          object.name ?? (object.kind === "assignment" ? t_i18n("Deleted assignment") : t_i18n("Deleted integration"));
        return (
          <li key={object.id ?? `deleted-${index}`} className="break-words">
            {path ? (
              <Link
                to={path}
                className="rounded-sm font-medium text-accent hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus"
              >
                {name}
              </Link>
            ) : (
              <span className="font-medium text-default-primary">{name}</span>
            )}
            {object.type && ` (${object.type})`}
            {object.field && (
              <span className="block">
                {t_i18n("Field to fill in:")} <span className="font-medium text-default-primary">{t_i18n(object.field)}</span>
              </span>
            )}
            {object.path_to_block && (
              <span className="block">
                {t_i18n("Path to block:")} <ConfigCode>{object.path_to_block}</ConfigCode>
              </span>
            )}
          </li>
        );
      })}
      {hidden > 0 && <li>{t_i18n("{count, plural, one {# more} other {# more}}", { count: hidden })}</li>}
    </ul>
  );
}
