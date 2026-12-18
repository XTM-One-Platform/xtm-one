import { describe, expect, it } from "vitest";
import { sanitizeRichText } from "./sanitize";

function parse(html: string): HTMLElement {
  const root = document.createElement("div");
  root.innerHTML = html;
  return root;
}

describe("sanitizeRichText", () => {
  it("returns an empty string for a missing fragment", () => {
    expect(sanitizeRichText(undefined)).toBe("");
    expect(sanitizeRichText(null)).toBe("");
    expect(sanitizeRichText("")).toBe("");
  });

  it("keeps allow-listed inline markup", () => {
    const out = sanitizeRichText("<p><strong>Risk</strong> is <em>high</em></p>");
    expect(out).toBe("<p><strong>Risk</strong> is <em>high</em></p>");
  });

  it("removes scripts, frames and event handlers", () => {
    const out = sanitizeRichText(
      '<p>ok</p><script>alert(1)</script><iframe src="https://x.test"></iframe><img src=x onerror="alert(2)">',
    );
    const root = parse(out);
    expect(root.querySelector("script")).toBeNull();
    expect(root.querySelector("iframe")).toBeNull();
    expect(root.querySelector("img")).toBeNull();
    expect(out).not.toContain("onerror");
    expect(out).toContain("<p>ok</p>");
  });

  it("drops javascript: and data: link targets", () => {
    const js = parse(sanitizeRichText('<a href="javascript:alert(3)">x</a>'));
    expect(js.querySelector("a")?.getAttribute("href")).toBeNull();
    const data = parse(sanitizeRichText('<a href="data:text/html,hi">x</a>'));
    expect(data.querySelector("a")?.getAttribute("href")).toBeNull();
  });

  it("drops inline style and layout elements", () => {
    const out = sanitizeRichText('<div style="position:fixed">a</div><span style="color:red">b</span>');
    expect(out).not.toContain("style=");
    expect(out).not.toContain("<div");
    expect(out).toContain("<span>b</span>");
  });

  it("forces safe target and rel on surviving links", () => {
    const link = parse(sanitizeRichText('<a href="https://example.com">site</a>')).querySelector("a");
    expect(link?.getAttribute("href")).toBe("https://example.com");
    expect(link?.getAttribute("target")).toBe("_blank");
    expect(link?.getAttribute("rel")).toBe("noopener noreferrer");
  });

  it("overrides an agent-supplied rel or target on a link", () => {
    const link = parse(
      sanitizeRichText('<a href="https://example.com" target="_self" rel="opener">site</a>'),
    ).querySelector("a");
    expect(link?.getAttribute("target")).toBe("_blank");
    expect(link?.getAttribute("rel")).toBe("noopener noreferrer");
  });
});
