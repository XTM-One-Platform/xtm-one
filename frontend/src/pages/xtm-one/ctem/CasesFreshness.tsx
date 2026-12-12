// SPDX-License-Identifier: Apache-2.0

/**
 * A product that did not answer the last CTEM case recompute (dev-docs/ctem-cases.md s.4.3).
 * Cases are inferred from OpenCTI and OpenAEV and recompute by themselves, so the Cases header carries no
 * "Updated ..." line any more (#5131, Sam 12 Dec 2026: useless); only an outage is said, as a muted line
 * naming the product with a link to the integration the reader can fix. Nothing drawn otherwise. Never a
 * toast or a modal for a routine refresh.
 */
import { Link } from "react-router-dom";
import type { CtemCasesFreshness } from "@/hooks/api/useCtemCasesApi";
import { useIntegrations } from "@/hooks/api/useIntegrationApi";
import { useFormatter } from "@/i18n";
import { missingProductKeys, missingProducts, outageIsCurrent, outageLink } from "./cases-freshness";

export function CasesFreshness({ freshness }: { freshness: CtemCasesFreshness | undefined }) {
  const { t_i18n, intl } = useFormatter();
  const { data: integrations } = useIntegrations();
  if (!freshness || !outageIsCurrent(freshness) || !freshness.missing_at) return null;
  const products = missingProducts(freshness);
  return (
    <p className="content-caption text-default-secondary" data-testid="ctem-cases-freshness">
      {t_i18n(
        "{count, plural, one {{products} did not answer at {time}, cases unchanged.} other {{products} did not answer at {time}, cases unchanged.}}",
        {
          count: products.length,
          products: intl.formatList(products, { type: "conjunction" }),
          time: intl.formatTime(freshness.missing_at, { timeStyle: "short" }),
        },
      )}{" "}
      <Link to={outageLink(missingProductKeys(freshness), integrations)} className="underline">
        {products.length === 1 ? t_i18n("Open the {product} integration", { product: products[0] }) : t_i18n("Integrations")}
      </Link>
    </p>
  );
}
