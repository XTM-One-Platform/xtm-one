import { Icon, type IconName } from "@filigran/design-system";
import type { ComponentProps } from "react";
import { CompactFigure } from "@/components/ui/compact-figure";
import type { StatCard } from "@/components/ui/stat-card";
import { useNumberFormat } from "@/hooks/useNumberFormat";

/** A StatCard glyph rendered by the library `<Icon name>`. */
export const glyph = (name: IconName) =>
  (({ className }: { className?: string }) => <Icon name={name} size={16} className={className} aria-hidden />) as unknown as ComponentProps<
    typeof StatCard
  >["icon"];

/** A part of the page the gateway refused: the server's fixed sentence, in place of the figures. */
export function GatewayErrorNote({ message }: { message: string }) {
  return <p className="rounded-sm bg-feedback-error-primary/10 px-3 py-2 content-compact text-feedback-error-primary">{message}</p>;
}

/** A count, compact from 1,000, its exact value on hover; a dash when unknown. */
export function Count({ value }: { value: number | null }) {
  const nf = useNumberFormat();
  if (value === null) return <span className="text-default-secondary">—</span>;
  return <CompactFigure exact={nf.exactCount(value)}>{nf.count(value)}</CompactFigure>;
}
