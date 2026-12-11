// The browser side of the XTM Hub reachability: a HEAD probe of the Hub's
// /health, a network failure or a 5 s silence reading unreachable, and a probe
// the page policy blocked reading unknown (never a lock).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";

import { useXtmHubBrowserReachable } from "./useXtmHubBrowserReachable";

const URL_A = "https://hub-a.example.com/health";
const URL_B = "https://hub-b.example.com/health";

const fetchMock = vi.fn();

beforeEach(() => {
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  fetchMock.mockReset();
});

/** A fetch that never answers and rejects when it is aborted, as a real one does. */
function hangingFetch(_url: string, init?: RequestInit) {
  return new Promise((_resolve, reject) => {
    init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
  });
}

function violation(blockedURI: string, directive = "connect-src", disposition?: "enforce" | "report") {
  const event = new Event("securitypolicyviolation");
  Object.assign(event, { blockedURI, violatedDirective: `${directive} 'self'`, effectiveDirective: directive });
  if (disposition) Object.assign(event, { disposition });
  return event;
}

describe("useXtmHubBrowserReachable", () => {
  it("probes the address with a no-cors HEAD and reads a reply as reachable, pending until then", async () => {
    fetchMock.mockResolvedValue({ type: "opaque" });
    const { result } = renderHook(() => useXtmHubBrowserReachable(URL_A));

    expect(result.current).toBe("pending");
    await waitFor(() => expect(result.current).toBe("reachable"));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(URL_A);
    expect(fetchMock.mock.calls[0][1]).toMatchObject({ method: "HEAD", mode: "no-cors" });
  });

  it("reads a network failure as unreachable", async () => {
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    const { result } = renderHook(() => useXtmHubBrowserReachable(URL_A));
    await waitFor(() => expect(result.current).toBe("unreachable"));
  });

  it("gives up after 5 seconds of silence: unreachable", async () => {
    vi.useFakeTimers();
    fetchMock.mockImplementation(hangingFetch);
    const { result } = renderHook(() => useXtmHubBrowserReachable(URL_A));

    expect(result.current).toBe("pending");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4900);
    });
    expect(result.current).toBe("pending");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    expect(result.current).toBe("unreachable");
  });

  it("reads a probe the page policy blocked as unknown, not unreachable", async () => {
    fetchMock.mockImplementation(async () => {
      document.dispatchEvent(violation(URL_A));
      throw new TypeError("Failed to fetch");
    });
    const { result } = renderHook(() => useXtmHubBrowserReachable(URL_A));
    await waitFor(() => expect(result.current).toBe("unknown"));
  });

  it("reads a violation raised after the rejection the same way, and another directive or address as a failure", async () => {
    // Policy event queued after the rejection.
    fetchMock.mockImplementationOnce(() => {
      setTimeout(() => document.dispatchEvent(violation(URL_A)), 0);
      return Promise.reject(new TypeError("Failed to fetch"));
    });
    const late = renderHook(() => useXtmHubBrowserReachable(URL_A));
    await waitFor(() => expect(late.result.current).toBe("unknown"));
    late.unmount();

    // A script-src violation, or one for another address, is not this probe's block.
    fetchMock.mockImplementationOnce(async () => {
      document.dispatchEvent(violation(URL_A, "script-src"));
      document.dispatchEvent(violation(URL_B));
      throw new TypeError("Failed to fetch");
    });
    const other = renderHook(() => useXtmHubBrowserReachable(URL_A));
    await waitFor(() => expect(other.result.current).toBe("unreachable"));
  });

  it("reads an enforced violation as unknown, and a report-only one as the network failure it hides", async () => {
    fetchMock.mockImplementationOnce(async () => {
      document.dispatchEvent(violation(URL_A, "connect-src", "enforce"));
      throw new TypeError("Failed to fetch");
    });
    const enforced = renderHook(() => useXtmHubBrowserReachable(URL_A));
    await waitFor(() => expect(enforced.result.current).toBe("unknown"));
    enforced.unmount();

    // Report-only mode blocks nothing: the failed fetch is a real failure.
    fetchMock.mockImplementationOnce(async () => {
      document.dispatchEvent(violation(URL_A, "connect-src", "report"));
      throw new TypeError("Failed to fetch");
    });
    const reportOnly = renderHook(() => useXtmHubBrowserReachable(URL_A));
    await waitFor(() => expect(reportOnly.result.current).toBe("unreachable"));
  });

  it("never reports the previous address's result for a new one", async () => {
    fetchMock.mockResolvedValueOnce({ type: "opaque" }).mockImplementationOnce(hangingFetch);
    const { result, rerender } = renderHook(({ url }) => useXtmHubBrowserReachable(url), { initialProps: { url: URL_A } });
    await waitFor(() => expect(result.current).toBe("reachable"));

    rerender({ url: URL_B });
    expect(result.current).toBe("pending");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toBe(URL_B);
  });

  it("is pending while the address is not known and unreachable when there is none to probe", () => {
    expect(renderHook(() => useXtmHubBrowserReachable(undefined)).result.current).toBe("pending");
    expect(renderHook(() => useXtmHubBrowserReachable(null)).result.current).toBe("unreachable");
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
