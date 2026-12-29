/**
 * Recovery when the main script or stylesheet does not load - `yarn test`.
 *
 * No application code runs then, so the second inline script of `index.html`
 * is what recovers. It runs here as the browser runs it, over a document that
 * holds the elements a build writes.
 */
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

// vitest runs from frontend/ (CI and `yarn test`), as index-html-prepaint.test.ts.
const INDEX_HTML = readFileSync(join(process.cwd(), "index.html"), "utf8");
const [PRE_PAINT, SCRIPT] = [...INDEX_HTML.matchAll(/<script>([\s\S]*?)<\/script>/g)].map((match) => match[1]);
const LANG_DIR = join(process.cwd(), "src/i18n/lang");
const LANGUAGES = readdirSync(LANG_DIR)
  .filter((name) => name.endsWith(".json"))
  .map((name) => name.replace(".json", ""));

const ATTEMPTS = "page-load-attempts";
const WAITS_S = [2, 4, 8, 15, 30, 45];

const reload = vi.fn();
let listeners: Array<[string, EventListener, boolean | undefined]> = [];

/** A page load: a fresh document, then the inline script. */
function openPage(languages: string[] = ["en-US"]) {
  for (const [type, listener, capture] of listeners) window.removeEventListener(type, listener, capture);
  listeners = [];
  document.body.innerHTML = '<div id="root"></div>';
  const listen = (type: string, listener: EventListener, capture?: boolean) => {
    listeners.push([type, listener, capture]);
    window.addEventListener(type, listener, capture);
  };
  new Function("location", "navigator", "addEventListener", SCRIPT)({ reload }, { languages }, listen);
}

/** The browser reports a file of the page that did not load. */
function fail(tag: "script" | "link" | "img", attributes: Record<string, string>) {
  const element = document.createElement(tag);
  // Not `src` / `href`: jsdom would try to load the file.
  for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
  document.body.appendChild(element);
  element.dispatchEvent(new Event("error"));
}

const failMainScript = () => fail("script", { type: "module" });
const message = () => document.getElementById("page-load-recovery");
const button = () => message()?.querySelector("button") ?? null;

beforeEach(() => {
  vi.useFakeTimers();
  sessionStorage.clear();
  reload.mockClear();
});

afterEach(() => {
  vi.useRealTimers();
  document.documentElement.removeAttribute("class");
  localStorage.clear();
  document.body.innerHTML = "";
});

test("the recovery script runs before the main script", () => {
  expect(INDEX_HTML.indexOf(ATTEMPTS)).toBeLessThan(INDEX_HTML.indexOf('<script type="module"'));
});

test("a main script missing twice, then served: the page reloads by itself and forgets the tries", () => {
  for (const wait of [2, 4]) {
    openPage();
    failMainScript();
    expect(message()?.getAttribute("role")).toBe("status");
    expect(message()?.textContent).toContain("The page will reload by itself.");
    expect(button()).toBeNull();
    vi.advanceTimersByTime(wait * 1000 - 1);
    expect(reload).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1);
    expect(reload).toHaveBeenCalledOnce();
    reload.mockClear();
  }
  openPage();
  window.dispatchEvent(new Event("load"));
  expect(message()).toBeNull();
  expect(sessionStorage.getItem(ATTEMPTS)).toBeNull();
});

test("a main script always missing: the reloads stop and the button stays", () => {
  for (const wait of WAITS_S) {
    openPage();
    failMainScript();
    window.dispatchEvent(new Event("load"));
    vi.advanceTimersByTime(wait * 1000);
  }
  expect(reload).toHaveBeenCalledTimes(WAITS_S.length);

  openPage();
  failMainScript();
  vi.advanceTimersByTime(3_600_000);
  expect(reload).toHaveBeenCalledTimes(WAITS_S.length);
  expect(message()?.getAttribute("role")).toBe("alert");
  expect(message()?.textContent).toContain("The page could not load");
  button()?.click();
  expect(reload).toHaveBeenCalledTimes(WAITS_S.length + 1);
});

test("a missing stylesheet recovers too, once for both files, over an app that is not shown", () => {
  openPage();
  fail("link", { rel: "stylesheet" });
  failMainScript();
  expect(document.querySelectorAll("#page-load-recovery")).toHaveLength(1);
  expect(document.getElementById("root")?.hidden).toBe(true);
  vi.advanceTimersByTime(60_000);
  expect(reload).toHaveBeenCalledOnce();
});

test("other files, and any file once the app is on screen, are left alone", () => {
  openPage();
  fail("img", {});
  fail("link", { rel: "icon" });
  document.getElementById("root")?.appendChild(document.createElement("main"));
  fail("link", { rel: "stylesheet" });
  vi.advanceTimersByTime(60_000);
  expect(message()).toBeNull();
  expect(reload).not.toHaveBeenCalled();
});

test("without session storage nothing counts the tries: no reload, the button at once", () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
    throw new Error("SecurityError");
  });
  openPage();
  failMainScript();
  vi.restoreAllMocks();
  vi.advanceTimersByTime(60_000);
  expect(reload).not.toHaveBeenCalled();
  expect(button()).not.toBeNull();
});

test.each(LANGUAGES)("the message is written in %s, its button as the app words it", (lang) => {
  const catalog = JSON.parse(readFileSync(join(LANG_DIR, `${lang}.json`), "utf8")) as Record<string, string>;
  sessionStorage.setItem(ATTEMPTS, String(WAITS_S.length));
  openPage(["de-DE", `${lang}-XX`, "en"]);
  failMainScript();
  expect(message()?.lang).toBe(lang);
  expect(button()?.textContent).toBe(catalog.Reload);
});

test("an unsupported language reads English", () => {
  openPage(["de-DE"]);
  failMainScript();
  expect(message()?.lang).toBe("en");
});

test("the message follows the theme painted before it", () => {
  openPage();
  failMainScript();
  const dark = message()?.style.backgroundColor;
  localStorage.setItem("copilot-theme", "light");
  new Function(PRE_PAINT)();
  openPage();
  failMainScript();
  expect(dark).toBeTruthy();
  expect(message()?.style.backgroundColor).not.toBe(dark);
});
