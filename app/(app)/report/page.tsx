import { Report } from "@/components/report";
import { filterFromParams } from "@/lib/report";

export default async function ReportPage({ searchParams }: { searchParams: Promise<Record<string, string | string[] | undefined>> }) {
  const params = await searchParams;
  const initial = filterFromParams(params);
  // another link to this page starts over with its own filter
  return <Report key={JSON.stringify(initial)} initial={initial} />;
}
