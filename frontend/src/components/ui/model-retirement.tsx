// SPDX-License-Identifier: Apache-2.0

import { Icon } from "@filigran/design-system";

import { retirementDescription, useRetirementDate } from "@/components/ui/model-select-options";
import { useFormatter } from "@/i18n";
import type { AvailableModel } from "@/types";

/** The warning line a Settings card shows under a retiring model in use (#3624). */
export function ModelRetirementNote({ model }: { model: AvailableModel | null | undefined }) {
  const { t_i18n } = useFormatter();
  const formatDate = useRetirementDate();
  if (!model?.deprecated) return null;
  return (
    <p className="content-compact flex items-center gap-1 text-feedback-warning-primary">
      <Icon name="triangle-alert" size={16} className="shrink-0" aria-hidden />
      {retirementDescription(model, t_i18n, formatDate)}
    </p>
  );
}
