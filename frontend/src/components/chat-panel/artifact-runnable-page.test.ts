// The runnable HTML preview runs its own scripts and nothing else (#5248).
import { describe, expect, it } from "vitest";

import {
  RUNNABLE_FRAME_SANDBOX,
  RUNNABLE_FRAME_URL,
  RUNNABLE_PAGE_CSP,
  isFrameReady,
  runnablePage,
  runnablePageMessage,
} from "./artifact-runnable-page";

describe("runnable artifact page", () => {
  it("never shares the app's origin", () => {
    expect(RUNNABLE_FRAME_SANDBOX.split(/\s+/)).toEqual(["allow-scripts"]);
    expect(RUNNABLE_FRAME_SANDBOX).not.toContain("allow-same-origin");
  });

  it("forbids the network: no connect, no remote source, no form post", () => {
    const directives = Object.fromEntries(
      RUNNABLE_PAGE_CSP.split(";").map((d) => {
        const [name, ...sources] = d.trim().split(/\s+/);
        return [name, sources];
      }),
    );
    expect(directives["default-src"]).toEqual(["'none'"]);
    expect(directives["connect-src"]).toBeUndefined();
    expect(directives["form-action"]).toEqual(["'none'"]);
    for (const sources of Object.values(directives)) {
      for (const source of sources as string[]) expect(source).not.toMatch(/^(https?:|\*|'self')/);
    }
  });

  it("writes the policy first, after the page's own doctype", () => {
    const page = runnablePage("<!DOCTYPE html><html><script>go()</script></html>");
    expect(page.startsWith('<!DOCTYPE html><meta http-equiv="Content-Security-Policy"')).toBe(true);
    expect(page).toContain("<script>go()</script>");
    expect(runnablePage("<p>x</p>").startsWith("<!doctype html><meta http-equiv")).toBe(true);
  });

  it("loads the served shell, never a blob: or srcdoc page that would inherit the app's policy", () => {
    expect(RUNNABLE_FRAME_URL.endsWith("/api/v1/chat/artifacts/frame")).toBe(true);
  });

  it("answers only the shell's ready message, with the page", () => {
    expect(isFrameReady({ type: "xtm-artifact-frame-ready" })).toBe(true);
    expect(isFrameReady({ type: "other" })).toBe(false);
    expect(isFrameReady("xtm-artifact-frame-ready")).toBe(false);
    expect(isFrameReady(null)).toBe(false);
    const message = runnablePageMessage("<p>x</p>");
    expect(message.type).toBe("xtm-artifact-page");
    expect(message.html).toBe(runnablePage("<p>x</p>"));
  });
});
