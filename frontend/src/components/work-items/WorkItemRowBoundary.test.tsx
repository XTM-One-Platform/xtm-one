import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ErrorBoundary } from "@/components/ui/error-boundary";
import { WorkItemRowBoundary } from "@/components/work-items/WorkItemRowBoundary";

describe("WorkItemRowBoundary (#5983)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("draws the fallback of the failing row alone and keeps the others", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    render(
      <ErrorBoundary>
        <WorkItemRowBoundary
          render={() => {
            const ref = {} as { repo: string };
            return <span>{ref.repo.split("/").pop()}</span>;
          }}
          fallback={<span>row fallback</span>}
        />
        <WorkItemRowBoundary render={() => <span>healthy row</span>} />
      </ErrorBoundary>,
    );
    expect(screen.getByText("row fallback")).toBeTruthy();
    expect(screen.getByText("healthy row")).toBeTruthy();
    expect(screen.queryByText("Cannot connect to the server")).toBeNull();
  });

  it("a render TypeError that reaches the page boundary reads as a page error, never as server unreachable", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    function Boom(): never {
      throw new TypeError("Cannot read properties of undefined (reading 'split')");
    }
    render(
      <ErrorBoundary>
        <Boom />
      </ErrorBoundary>,
    );
    expect(screen.getByText("Failed to load this section")).toBeTruthy();
    expect(screen.queryByText("Cannot connect to the server")).toBeNull();
  });

  it("a failed request still reads as server unreachable", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    function Offline(): never {
      throw new TypeError("Failed to fetch");
    }
    render(
      <ErrorBoundary>
        <Offline />
      </ErrorBoundary>,
    );
    expect(screen.getByText("Cannot connect to the server")).toBeTruthy();
  });
});
