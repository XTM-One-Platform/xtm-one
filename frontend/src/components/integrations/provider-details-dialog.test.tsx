/**
 * Provider details dialog, Webhooks fact: a provider whose catalog entry lists
 * webhook events reads "Supported", even when it sets none of the webhook
 * flags (WorkRamp, issue #4077); a provider with polled events only reads
 * "Not supported".
 */
import { describe, expect, it } from "vitest";
import { screen } from "@testing-library/react";

import { renderWithProviders } from "@/testing/providers";
import type { ProviderCatalogItem } from "@/types";
import { ProviderDetailsDialog } from "./provider-details-dialog";

const provider = (mechanism: "webhook" | "hybrid" | "polling") =>
  ({
    provider: "workramp",
    name: "WorkRamp",
    description: "Learning platform",
    integration_category: "business_operations",
    integration_types: [],
    available_events: [
      {
        event: "workramp_assignment_completed_guide",
        label: "Guide completed",
        description: "Triggers on this event.",
        mechanism,
      },
    ],
    available_tools: [],
    auth_type: "api_key",
    supported_auth_types: ["api_key"],
    is_custom: false,
    logo: null,
  }) as unknown as ProviderCatalogItem;

describe("ProviderDetailsDialog Webhooks fact", () => {
  it.each(["webhook", "hybrid"] as const)("reads Supported for %s events with no webhook flag", (mechanism) => {
    renderWithProviders(<ProviderDetailsDialog item={provider(mechanism)} open onOpenChange={() => {}} />);
    expect(screen.getByText("Supported")).toBeTruthy();
    expect(screen.queryByText("Not supported")).toBeNull();
  });

  it("reads Not supported for polled events only", () => {
    renderWithProviders(<ProviderDetailsDialog item={provider("polling")} open onOpenChange={() => {}} />);
    expect(screen.getByText("Not supported")).toBeTruthy();
  });
});
