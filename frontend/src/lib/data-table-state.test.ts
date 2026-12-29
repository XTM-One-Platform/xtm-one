import { describe, it } from "node:test";
import assert from "node:assert/strict";
import {
  activeFilterCount,
  clearFilterParams,
  initialTableState,
  matchesFilters,
  readTableState,
  storedPageSize,
  writeTableState,
  type DataTableDefaults,
} from "./data-table-state.ts";

const defaults: DataTableDefaults = { sort: { key: "name", direction: "asc" }, pageSize: 25 };

describe("data table state in the URL", () => {
  it("clears the page's filter keys and the table's search, filters and page, keeps the rest", () => {
    const params = new URLSearchParams("view=waiting&fleet=f1&agent=a&status=blocked&wi_q=x&wi_f_kind=a&wi_page=2&q=old&page=3&wi_sort=due:asc&wi_size=50&vis=mine&item=i1");
    const next = clearFilterParams(params, ["view", "fleet", "agent", "status"], "wi_");
    assert.equal(next.toString(), "wi_sort=due%3Aasc&wi_size=50&vis=mine&item=i1");
    assert.equal(params.get("view"), "waiting", "the input is never changed");
  });

  it("clears a filter the table opens with through the page's own clear too (#7307)", () => {
    const next = clearFilterParams(new URLSearchParams("t_q=x&t_f_kind=a"), [], "t_", { state: ["open"] });
    assert.equal(next.toString(), "t_f_state=");
  });

  it("writes nothing for an untouched table and keeps the other keys", () => {
    const params = new URLSearchParams("tab=usage");
    const next = writeTableState(params, "", initialTableState(defaults), defaults);
    assert.equal(next.toString(), "tab=usage");
  });

  it("round-trips search, sort, page, size and filters", () => {
    const state = {
      search: "mailbox",
      sort: { key: "cost", direction: "desc" as const },
      page: 2,
      pageSize: 50,
      filters: { status: ["active", "paused"], owner: ["me"] },
    };
    const written = writeTableState(new URLSearchParams(), "", state, defaults);
    assert.equal(written.get("q"), "mailbox");
    assert.equal(written.get("sort"), "cost:desc");
    assert.equal(written.get("page"), "3");
    assert.equal(written.get("size"), "50");
    assert.deepEqual(written.getAll("f_status"), ["active", "paused"]);
    assert.deepEqual(readTableState(written, "", defaults), state);
  });

  it("keeps two tables of one page apart by their prefix", () => {
    const one = writeTableState(new URLSearchParams(), "a_", { ...initialTableState(defaults), search: "x" }, defaults);
    const both = writeTableState(one, "b_", { ...initialTableState(defaults), search: "y" }, defaults);
    assert.equal(readTableState(both, "a_", defaults).search, "x");
    assert.equal(readTableState(both, "b_", defaults).search, "y");
  });

  it("removes a cleared filter and a cleared sort from the URL", () => {
    const params = new URLSearchParams("f_status=active&sort=cost:desc");
    const cleared = writeTableState(params, "", { ...initialTableState(defaults), sort: null }, defaults);
    assert.equal(cleared.getAll("f_status").length, 0);
    assert.equal(cleared.get("sort"), "none");
    assert.equal(readTableState(cleared, "", defaults).sort, null);
  });

  it("falls back to the defaults on a malformed value", () => {
    const state = readTableState(new URLSearchParams("sort=cost:sideways&page=-4&size=abc"), "", defaults);
    assert.deepEqual(state.sort, defaults.sort);
    assert.equal(state.page, 0);
    assert.equal(state.pageSize, 25);
  });
});

describe("a table that opens on a filter (#7307)", () => {
  const opened: DataTableDefaults = { ...defaults, filters: { state: ["new", "doing"] } };
  const roundTrip = (filters: Record<string, string[]>) => {
    const url = writeTableState(new URLSearchParams("tab=x"), "c_", { ...initialTableState(opened), filters }, opened);
    return { url: url.toString(), filters: readTableState(new URLSearchParams(url.toString()), "c_", opened).filters };
  };

  it("opens on it, with nothing in the URL", () => {
    assert.deepEqual(initialTableState(opened).filters, { state: ["new", "doing"] });
    assert.deepEqual(readTableState(new URLSearchParams(), "c_", opened).filters, { state: ["new", "doing"] });
    assert.equal(roundTrip({ state: ["doing", "new"] }).url, "tab=x", "the same values in another order are the default");
  });

  it("stays cleared after a reload, whether its values or every filter were removed", () => {
    for (const filters of [{ state: [] }, {}] as Record<string, string[]>[]) {
      const cleared = roundTrip(filters);
      assert.equal(cleared.url, "tab=x&c_f_state=");
      assert.equal(activeFilterCount(cleared.filters), 0);
    }
  });

  it("keeps another choice, and the default beside another filter", () => {
    assert.deepEqual(roundTrip({ state: ["done"] }), { url: "tab=x&c_f_state=done", filters: { state: ["done"] } });
    assert.deepEqual(roundTrip({ state: ["new", "doing"], kind: ["a"] }), {
      url: "tab=x&c_f_kind=a",
      filters: { state: ["new", "doing"], kind: ["a"] },
    });
  });

  it("writes the default again when it is chosen after a clear", () => {
    const url = writeTableState(new URLSearchParams("c_f_state="), "c_", initialTableState(opened), opened);
    assert.equal(url.toString(), "");
  });

  it("reads the links of a table without a default as before", () => {
    assert.deepEqual(readTableState(new URLSearchParams("f_state=&f_kind=a"), "", defaults).filters, { kind: ["a"] });
    assert.equal(writeTableState(new URLSearchParams(), "", { ...initialTableState(defaults), filters: { state: [] } }, defaults).toString(), "");
  });
});

describe("stored page size", () => {
  it("falls back when the table keeps no preference", () => {
    assert.equal(storedPageSize(undefined, 25), 25);
    assert.equal(storedPageSize("no-such-table", 10), 10);
  });
});

describe("column filters", () => {
  const row: Record<string, string[]> = { status: ["active"], tags: ["cti", "soc"] };
  const values = (key: string) => row[key] ?? [];

  it("ORs the values of one filter and ANDs the filters", () => {
    assert.equal(matchesFilters({ status: ["active", "paused"] }, values), true);
    assert.equal(matchesFilters({ status: ["active"], tags: ["soc"] }, values), true);
    assert.equal(matchesFilters({ status: ["active"], tags: ["ot"] }, values), false);
  });

  it("ignores a filter with no value and counts only the active ones", () => {
    assert.equal(matchesFilters({ status: [] }, values), true);
    assert.equal(activeFilterCount({ status: [], tags: ["cti", "soc"], owner: ["me"] }), 2);
  });
});
