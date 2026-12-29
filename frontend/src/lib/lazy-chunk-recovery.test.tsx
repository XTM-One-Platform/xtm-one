/**
 * `lazyWithRetry` when a chunk does not download - `yarn test`.
 */
import { Suspense } from "react";
import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ErrorBoundary } from "@/components/ui/error-boundary";
import { lazyWithRetry } from "@/lib/lazyWithRetry";

const MISSING = new TypeError("Failed to fetch dynamically imported module: https://xtm-one.example.com/assets/Work-AQxG0y25.js");
const WAITS_MS = [0, 2_000, 5_000, 10_000, 20_000, 30_000];

const realLocation = window.location;
const reload = vi.fn();
let href = "https://xtm-one.example.com/work";

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(console, "error").mockImplementation(() => {});
  sessionStorage.clear();
  reload.mockClear();
  href = "https://xtm-one.example.com/work";
  Object.defineProperty(window, "location", {
    configurable: true,
    value: {
      get href() {
        return href;
      },
      reload,
    },
  });
});

afterEach(() => {
  vi.useRealTimers();
  Object.defineProperty(window, "location", { configurable: true, value: realLocation });
});

/** The page as a load of it renders: a fresh `lazy`, whose chunk is missing. */
async function openPage(options?: { reload?: boolean }) {
  const Page = lazyWithRetry(() => Promise.reject(MISSING), options);
  const view = render(
    <>
      <textarea aria-label="Draft" defaultValue="typed" />
      <ErrorBoundary>
        <Suspense fallback="Loading">
          <Page />
        </Suspense>
      </ErrorBoundary>
    </>,
  );
  await act(() => vi.advanceTimersByTimeAsync(0));
  return view;
}

it("a route reloads after a growing wait, then stops and offers Reload", async () => {
  for (const [index, wait] of WAITS_MS.entries()) {
    const view = await openPage();
    expect(reload).toHaveBeenCalledTimes(wait === 0 ? index + 1 : index);
    await act(() => vi.advanceTimersByTimeAsync(wait));
    expect(reload).toHaveBeenCalledTimes(index + 1);
    view.unmount();
  }
  await openPage();
  await act(() => vi.advanceTimersByTimeAsync(3_600_000));
  expect(reload).toHaveBeenCalledTimes(WAITS_MS.length);
  screen.getByRole("button", { name: "Reload" }).click();
  expect(reload).toHaveBeenCalledTimes(WAITS_MS.length + 1);
});

it("a person who went to another page during the wait is not reloaded there", async () => {
  sessionStorage.setItem("chunk-reload-attempts", "2");
  await openPage();
  href = "https://xtm-one.example.com/agents";
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(reload).not.toHaveBeenCalled();
});

it("a part of a page never reloads it: what is typed beside it stays, with Reload on offer", async () => {
  await openPage({ reload: false });
  await act(() => vi.advanceTimersByTimeAsync(3_600_000));
  expect(reload).not.toHaveBeenCalled();
  expect((screen.getByRole("textbox", { name: "Draft" }) as HTMLTextAreaElement).value).toBe("typed");
  expect(screen.getByText("Save your work, then reload the page.")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Reload" })).toBeTruthy();
});
