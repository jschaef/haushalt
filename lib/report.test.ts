import { describe, expect, it } from "vitest";
import { EMPTY_FILTER, activeConditions, categoryReportHref, euroCents, filterFromParams, reportQuery } from "./report";

describe("euroCents", () => {
  it("reads German and English amounts", () => {
    expect(euroCents("12,50")).toBe(1250);
    expect(euroCents("12.5")).toBe(1250);
    expect(euroCents("1.234,56 €")).toBe(123456);
    expect(euroCents("7")).toBe(700);
  });
  it("leaves out what is no amount", () => {
    expect(euroCents("")).toBeNull();
    expect(euroCents("abc")).toBeNull();
    expect(euroCents("-5")).toBeNull();
    expect(euroCents("1,234")).toBeNull();
  });
});

describe("reportQuery", () => {
  it("sends only what is set", () => {
    expect(reportQuery(EMPTY_FILTER).toString()).toBe("range=30d");
    expect(activeConditions(EMPTY_FILTER)).toBe(0);
  });
  it("sends OR values, NOT flags, text, amounts and the group", () => {
    const filter = {
      ...EMPTY_FILTER,
      range: "custom" as const,
      custom: { start: "2026-01-01", end: "" },
      flow: "spending" as const,
      sources: ["bank" as const, "fixed" as const],
      categories: { ids: [3, 5], not: false },
      tags: { ids: [7], not: true },
      // NOT without values is no condition
      stores: { ids: [], not: true },
      q: " Urlaub ",
      q_not: true,
      min: "10",
      max: "x",
    };
    const params = reportQuery(filter, "month");
    expect(params.get("start")).toBe("2026-01-01");
    expect(params.has("end")).toBe(false);
    expect(params.getAll("source")).toEqual(["bank", "fixed"]);
    expect(params.getAll("category_id")).toEqual(["3", "5"]);
    expect(params.has("category_not")).toBe(false);
    expect(params.getAll("tag_id")).toEqual(["7"]);
    expect(params.get("tag_not")).toBe("true");
    expect(params.has("store_not")).toBe(false);
    expect(params.get("q")).toBe("Urlaub");
    expect(params.get("q_not")).toBe("true");
    expect(params.get("min_cents")).toBe("1000");
    expect(params.has("max_cents")).toBe(false);
    expect(params.get("group")).toBe("month");
    expect(activeConditions(filter)).toBe(6);
  });
});

describe("report links", () => {
  it("a dashboard category opens its entries for the same period", () => {
    expect(categoryReportHref(31, "90d", { start: "", end: "" })).toBe("/report?range=90d&category_id=31");
    expect(categoryReportHref(5, "custom", { start: "2026-01-01", end: "" })).toBe("/report?range=custom&start=2026-01-01&category_id=5");
  });

  it("reads range, period and categories from the link, nothing else", () => {
    const filter = filterFromParams({ range: "90d", category_id: "31", q: "x", flow: "income" });
    expect(filter).toEqual({ ...EMPTY_FILTER, range: "90d", categories: { ids: [31], not: false } });
    expect(filterFromParams({ category_id: ["3", "3", "4"] }).categories.ids).toEqual([3, 4]);
    expect(filterFromParams({ range: "custom", start: "2026-01-01", end: "2026-02-01" }).custom).toEqual({ start: "2026-01-01", end: "2026-02-01" });
    // broken values fall back to the defaults
    expect(filterFromParams({ range: "custom", start: "gestern" }).range).toBe("30d");
    expect(filterFromParams({ range: "custom", start: "2026-99-99" }).range).toBe("30d");
    expect(filterFromParams({ range: "custom", start: "2026-02-30" }).range).toBe("30d");
    expect(filterFromParams({ range: "custom", start: "2024-02-29", end: "2026-13-01" }).custom).toEqual({ start: "2024-02-29", end: "" });
    expect(filterFromParams({ range: "forever", category_id: ["-1", "abc", "1e3"] })).toEqual(EMPTY_FILTER);
    // the round trip
    expect(reportQuery(filterFromParams({ range: "all", category_id: "7" })).toString()).toBe("range=all&category_id=7");
  });
});
