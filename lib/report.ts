import type { CustomRange, Range } from "@/lib/api";

// The report's filter as query parameters (backend/haushalt_api/report_api.py).
// Jochen, 2026-10-29: AND between fields, OR within a field, NOT per field.

export type ReportSource = "receipt" | "bank" | "fixed";
export const REPORT_SOURCES: ReportSource[] = ["receipt", "bank", "fixed"];
export type ReportGroup = "none" | "month" | "category" | "tag" | "store" | "source" | "account";
export const REPORT_GROUPS: ReportGroup[] = ["none", "month", "category", "tag", "store", "source", "account"];

// several values: any of them (OR); not: none of them (NOT)
export type Choice = { ids: number[]; not: boolean };
export const NO_CHOICE: Choice = { ids: [], not: false };

export type ReportFilter = {
  range: Range;
  custom: CustomRange;
  flow: "all" | "spending" | "income";
  one_off: "exclude" | "include" | "only";
  sources: ReportSource[];
  categories: Choice;
  tags: Choice;
  stores: Choice;
  accounts: Choice;
  q: string;
  q_not: boolean;
  // euros as typed ("12,50")
  min: string;
  max: string;
};

export const EMPTY_FILTER: ReportFilter = {
  range: "30d",
  custom: { start: "", end: "" },
  flow: "all",
  one_off: "exclude",
  sources: [],
  categories: NO_CHOICE,
  tags: NO_CHOICE,
  stores: NO_CHOICE,
  accounts: NO_CHOICE,
  q: "",
  q_not: false,
  min: "",
  max: "",
};

/** "12,50", "12.5", "1.234,56" -> cents; empty or not a number -> null. */
export function euroCents(text: string): number | null {
  let value = text.trim().replace(/\s|€/g, "");
  if (!value) return null;
  // a comma is the decimal mark; dots before it group thousands
  if (value.includes(",")) value = value.replace(/\./g, "").replace(",", ".");
  if (!/^\d+(\.\d{1,2})?$/.test(value)) return null;
  return Math.round(Number(value) * 100);
}

export function reportQuery(filter: ReportFilter, group?: ReportGroup): URLSearchParams {
  const params = new URLSearchParams({ range: filter.range });
  if (filter.range === "custom") {
    params.set("start", filter.custom.start);
    if (filter.custom.end) params.set("end", filter.custom.end);
  }
  if (filter.flow !== "all") params.set("flow", filter.flow);
  if (filter.one_off !== "exclude") params.set("one_off", filter.one_off);
  for (const source of filter.sources) params.append("source", source);
  const choices: [string, Choice][] = [
    ["category", filter.categories],
    ["tag", filter.tags],
    ["store", filter.stores],
    ["account", filter.accounts],
  ];
  for (const [name, choice] of choices) {
    if (!choice.ids.length) continue;
    for (const id of choice.ids) params.append(`${name}_id`, String(id));
    if (choice.not) params.set(`${name}_not`, "true");
  }
  const q = filter.q.trim();
  if (q) {
    params.set("q", q);
    if (filter.q_not) params.set("q_not", "true");
  }
  const min = euroCents(filter.min);
  const max = euroCents(filter.max);
  if (min !== null) params.set("min_cents", String(min));
  if (max !== null) params.set("max_cents", String(max));
  if (group && group !== "none") params.set("group", group);
  return params;
}

/** How many conditions are set (for the "reset" button). */
export function activeConditions(filter: ReportFilter): number {
  return (
    (filter.flow !== "all" ? 1 : 0) +
    (filter.one_off !== "exclude" ? 1 : 0) +
    (filter.sources.length ? 1 : 0) +
    [filter.categories, filter.tags, filter.stores, filter.accounts].filter((c) => c.ids.length).length +
    (filter.q.trim() ? 1 : 0) +
    (euroCents(filter.min) !== null ? 1 : 0) +
    (euroCents(filter.max) !== null ? 1 : 0)
  );
}

const RANGES: Range[] = ["7d", "30d", "90d", "365d", "ytd", "all", "custom"];
const ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})$/;

/** "2026-02-28" yes; "2026-02-30" or "2026-99-99" no (the API would refuse them). */
function realDate(text: string): boolean {
  const match = ISO_DATE.exec(text);
  if (!match) return false;
  const [year, month, day] = match.slice(1).map(Number);
  const date = new Date(Date.UTC(year, month - 1, day));
  return date.getUTCFullYear() === year && date.getUTCMonth() === month - 1 && date.getUTCDate() === day;
}

type Params = Record<string, string | string[] | undefined>;

/** The report's starting filter from its link (Jochen, 2026-12-09: a click on
 * a dashboard category opens its entries): range, start/end and category_id;
 * anything else in the link is ignored. */
export function filterFromParams(params: Params): ReportFilter {
  const one = (name: string) => {
    const value = params[name];
    return Array.isArray(value) ? value[0] : value;
  };
  const all = (name: string) => {
    const value = params[name];
    return value === undefined ? [] : Array.isArray(value) ? value : [value];
  };
  const filter: ReportFilter = { ...EMPTY_FILTER };
  const range = one("range") as Range | undefined;
  if (range && RANGES.includes(range)) filter.range = range;
  if (filter.range === "custom") {
    const start = one("start") ?? "";
    const end = one("end") ?? "";
    if (!realDate(start)) filter.range = EMPTY_FILTER.range;
    else filter.custom = { start, end: realDate(end) ? end : "" };
  }
  const ids = all("category_id")
    .map((id) => (/^\d+$/.test(id) ? Number(id) : NaN))
    .filter((id) => Number.isSafeInteger(id) && id > 0);
  if (ids.length) filter.categories = { ids: [...new Set(ids)], not: false };
  return filter;
}

/** The link from a dashboard category to its entries in the report. */
export function categoryReportHref(categoryId: number, range: Range, custom: CustomRange): string {
  const params = new URLSearchParams({ range });
  if (range === "custom") {
    params.set("start", custom.start);
    if (custom.end) params.set("end", custom.end);
  }
  params.set("category_id", String(categoryId));
  return `/report?${params}`;
}
