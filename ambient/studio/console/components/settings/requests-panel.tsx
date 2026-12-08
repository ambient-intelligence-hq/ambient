"use client";

import useSWR from "swr";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

type Row = {
  createdAt: string;
  id: string;
  name: string;
  reason: string;
  requestedBy: string;
  url: string;
};

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";
const fetcher = (url: string): Promise<{ data: Row[] }> =>
  fetch(url).then((r) => (r.ok ? r.json() : { data: [] }));

// Datasets people asked for through "Request a dataset" in the Library.
export function RequestsPanel() {
  const { data, isLoading } = useSWR(`${base}/api/dataset-requests`, fetcher);
  const rows = data?.data ?? [];
  return (
    <Card>
      <CardHeader>
        <CardTitle>Dataset requests</CardTitle>
        <CardDescription>
          What people asked to have added, newest first.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <p className="text-muted-foreground text-sm">Loading…</p>
        ) : null}
        {!isLoading && rows.length === 0 ? (
          <p className="text-muted-foreground text-sm">No requests yet.</p>
        ) : null}
        <ul className="flex flex-col">
          {rows.map((r) => (
            <li
              className="border-line border-t py-3 first:border-t-0"
              key={r.id}
            >
              <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
                <span className="font-medium text-sm">{r.name}</span>
                <span className="font-ds-mono text-[11px] text-muted-foreground">
                  {r.requestedBy} · {new Date(r.createdAt).toLocaleDateString()}
                </span>
              </div>
              {r.url ? (
                <a
                  className="break-all text-brand-text text-sm hover:underline"
                  href={r.url}
                  rel="noopener noreferrer nofollow"
                  target="_blank"
                >
                  {r.url}
                </a>
              ) : null}
              {r.reason ? (
                <p className="mt-1 whitespace-pre-line text-sm text-text-secondary">
                  {r.reason}
                </p>
              ) : null}
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}
