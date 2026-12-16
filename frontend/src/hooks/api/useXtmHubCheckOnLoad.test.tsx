// The XTM Hub check a page load makes (#3599), run against the QueryClient
// defaults of main.tsx (outage retries, the 30 s stale time, every error
// thrown to the nearest ErrorBoundary): a failed check is the card's message,
// never the page's, and a later visit asks again whatever the app-wide stale
// time is.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { cleanup, screen, waitFor } from "@testing-library/react";

import { ErrorBoundary } from "@/components/ui/error-boundary";
import { api } from "@/lib/api";
import { REFETCH_INTERVAL_SLOW } from "@/lib/constants";
import { retryQuery, throwQueryError } from "@/lib/query-outage-policy";
import { renderWithProviders } from "@/testing/providers";
import type { XtmHubRegistration } from "@/types";

import { useXtmHubCheckOnLoad } from "./useXtmHubApi";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  api: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

const post = vi.mocked(api.post);
const checks = () => post.mock.calls.filter(([path]) => path === "/xtm-hub/registration/check");

const registration = { status: "unregistered", hub_url: null } as unknown as XtmHubRegistration;

/** The client of main.tsx: the same query defaults, with no mutation cache. */
function appQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: { queries: { retry: retryQuery, staleTime: REFETCH_INTERVAL_SLOW, throwOnError: throwQueryError } },
  });
}

function Card() {
  const check = useXtmHubCheckOnLoad();
  if (check.isError) return <p>{check.error.message}</p>;
  return <p>{check.isPending ? "checking" : "checked"}</p>;
}

function visit(client: QueryClient) {
  return renderWithProviders(
    <ErrorBoundary fallback={<p>page replaced</p>}>
      <Card />
    </ErrorBoundary>,
    client,
  );
}

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  post.mockReset();
  vi.mocked(api.get).mockReset();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe("useXtmHubCheckOnLoad under the app's query defaults", () => {
  it("asks again on a second visit made within the app-wide stale time", async () => {
    post.mockResolvedValue(registration);
    const client = appQueryClient();

    const first = visit(client);
    expect(await screen.findByText("checked")).toBeTruthy();
    first.unmount();

    visit(client);
    await waitFor(() => expect(checks()).toHaveLength(2));
    expect(await screen.findByText("checked")).toBeTruthy();
  });

  it("keeps the page when the check fails, and hands the error to the card", async () => {
    post.mockRejectedValue(Object.assign(new Error("The XTM Hub check failed"), { status: 500 }));

    visit(appQueryClient());

    expect(await screen.findByText("The XTM Hub check failed")).toBeTruthy();
    expect(screen.queryByText("page replaced")).toBeNull();
    expect(checks()).toHaveLength(1);
  });
});
