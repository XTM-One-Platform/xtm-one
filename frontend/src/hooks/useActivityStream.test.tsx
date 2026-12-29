import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { API_BASE, streamFetch } from "@/lib/api";
import { checkSession } from "@/hooks/api/useAuthApi";
import { testQueryClient, withProviders } from "@/testing/providers";
import { useActivityStream } from "./useActivityStream";
import { useClickerRelay } from "./api/usePresentationClicker";

vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api")>()),
  getToken: () => "session-token",
  streamFetch: vi.fn(),
}));

vi.mock("@/hooks/api/useAuthApi", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/api/useAuthApi")>()),
  checkSession: vi.fn(async () => {}),
}));

const DECK = "4f6c1d2e-0000-4000-8000-000000000001";

/** A stream the server accepted, sending `frames`, then ending when `ends`. */
function accepted(frames: string[] = [], ends = false): Response {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const frame of frames) controller.enqueue(new TextEncoder().encode(frame));
      if (ends) controller.close();
    },
  });
  return new Response(body, { status: 200, headers: { "content-type": "text/event-stream" } });
}

const refused = () => new Response("{}", { status: 503, headers: { "content-type": "application/json" } });

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

describe("the activity stream connection", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // The nominal delays of `streamRetry`.
    vi.spyOn(Math, "random").mockReturnValue(0.5);
  });

  afterEach(() => {
    vi.mocked(streamFetch).mockReset();
    vi.mocked(checkSession).mockClear();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  /** Every connection so far: the bare address, the token in the header. */
  function expectConnections(count: number) {
    const connections = vi.mocked(streamFetch).mock.calls;
    expect(connections).toHaveLength(count);
    for (const [input, init] of connections) {
      expect(String(input)).toBe(`${API_BASE}/activity/stream`);
      expect(new Headers(init?.headers).get("Authorization")).toBe("Bearer session-token");
    }
  }

  const surfaces = [
    ["the app stream", () => useActivityStream()],
    ["the clicker relay", () => useClickerRelay(DECK, true, () => {})],
  ] as const;

  it.each(surfaces)("%s sends the session token in the Authorization header", async (_name, useStream) => {
    vi.mocked(streamFetch).mockImplementation(async () => accepted());
    const { unmount } = renderHook(useStream, { wrapper: withProviders(testQueryClient()) });
    await advance(0);

    expectConnections(1);
    unmount();
    await advance(60_000);
    expectConnections(1);
  });

  it.each(surfaces)("%s reconnects after the usual delay when an open stream ends", async (_name, useStream) => {
    vi.mocked(streamFetch).mockImplementation(async () => accepted([], true));
    const { unmount } = renderHook(useStream, { wrapper: withProviders(testQueryClient()) });
    await advance(0);

    await advance(4_900);
    expectConnections(1);
    await advance(200);
    expectConnections(2);
    // An opened stream starts the wait over: the same delay again, not a longer one.
    await advance(5_100);
    expectConnections(3);
    unmount();
  });

  it.each(surfaces)("%s waits longer after each connection that never opened", async (_name, useStream) => {
    vi.mocked(streamFetch).mockImplementation(async () => refused());
    const { unmount } = renderHook(useStream, { wrapper: withProviders(testQueryClient()) });
    await advance(0);

    await advance(5_100);
    expectConnections(2);
    await advance(9_000);
    expectConnections(2);
    await advance(1_100);
    expectConnections(3);
    unmount();
  });

  it("the app stream checks the session after a connection that never opened", async () => {
    vi.mocked(streamFetch).mockImplementation(async () => refused());
    const { unmount } = renderHook(() => useActivityStream(), { wrapper: withProviders(testQueryClient()) });
    await advance(0);

    expect(checkSession).toHaveBeenCalledTimes(1);
    unmount();
  });

  it("the clicker relay obeys the commands of its presentation", async () => {
    const command = (presentation_id: string, name: string) =>
      `data: ${JSON.stringify({ type: "presentation_clicker_command", presentation_id, command: name })}\n\n`;
    vi.mocked(streamFetch).mockImplementation(async () =>
      accepted([command(DECK, "next"), command("another-deck", "next"), command(DECK, "prev")]),
    );
    const obeyed: string[] = [];
    const { unmount } = renderHook(() => useClickerRelay(DECK, true, (frame) => obeyed.push(frame.command)), {
      wrapper: withProviders(testQueryClient()),
    });
    await advance(0);

    expect(obeyed).toEqual(["next", "prev"]);
    unmount();
  });
});
