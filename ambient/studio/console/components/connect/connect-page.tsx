"use client";

import { CheckIcon, CopyIcon } from "lucide-react";
import Link from "next/link";
import { type FormEvent, useCallback, useState } from "react";
import { toast } from "sonner";
import useSWR from "swr";
import { CornerBox, SpecList } from "@/components/ds";
import { PageHeader } from "@/components/library/page-header";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { McpLimit } from "@/lib/mcp/limits";
import { TOKEN_NAME_MAX, TOKENS_PER_USER } from "@/lib/mcp/token-rules";
import { parseVisibility, VISIBILITY_LABELS } from "@/lib/results/visibility";
import { snippets, TOKEN_PLACEHOLDER } from "./snippets";

type TokenRow = {
  createdAt: string;
  hint: string;
  id: string;
  lastUsedAt: string | null;
  name: string;
  owner?: string;
};

type PageRow = {
  id: string;
  owner?: string;
  title: string;
  updatedAt: string;
  visibility?: string;
};

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";
const pageFetcher = (url: string): Promise<{ data: PageRow[] }> =>
  fetch(url).then((r) => (r.ok ? r.json() : { data: [] }));
const fetcher = (url: string): Promise<{ data: TokenRow[] }> =>
  fetch(url).then((r) => (r.ok ? r.json() : { data: [] }));

const day = (iso: string | null) =>
  iso ? new Date(iso).toLocaleDateString() : "never";

function Section({
  title,
  description,
  children,
}: {
  title: string;
  description?: string;
  children: React.ReactNode;
}) {
  return (
    <section className="flex flex-col gap-4 border-line border-t pt-6">
      <div className="flex flex-col gap-1">
        <h2 className="font-medium text-lg tracking-[-0.015em]">{title}</h2>
        {description ? (
          <p className="max-w-2xl text-sm text-text-secondary leading-relaxed">
            {description}
          </p>
        ) : null}
      </div>
      {children}
    </section>
  );
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [done, setDone] = useState(false);
  const onClick = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(text);
      setDone(true);
      setTimeout(() => setDone(false), 1500);
    } catch {
      toast.error("Could not copy. Select the text and copy it by hand.");
    }
  }, [text]);
  return (
    <Button aria-label={label} onClick={onClick} size="sm" variant="outline">
      {done ? (
        <CheckIcon className="size-3.5" />
      ) : (
        <CopyIcon className="size-3.5" />
      )}
      {done ? "Copied" : "Copy"}
    </Button>
  );
}

function Code({ code, label }: { code: string; label: string }) {
  return (
    <CornerBox className="relative bg-panel">
      <pre className="overflow-x-auto p-4 pr-24 font-ds-mono text-[12px] text-foreground leading-relaxed">
        {code}
      </pre>
      <div className="absolute top-3 right-3">
        <CopyButton label={label} text={code} />
      </div>
    </CornerBox>
  );
}

function TokenItem({
  row,
  onRevoke,
  showOwner,
}: {
  row: TokenRow;
  onRevoke: (row: TokenRow) => void;
  showOwner: boolean;
}) {
  const revoke = useCallback(() => onRevoke(row), [onRevoke, row]);
  return (
    <li className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 border-line border-t py-3 first:border-t-0">
      <div className="flex min-w-0 flex-col gap-0.5">
        <span className="truncate font-medium text-sm">{row.name}</span>
        <span className="font-ds-mono text-[11px] text-muted-foreground">
          {showOwner && row.owner ? `${row.owner} · ` : ""}
          {row.hint} · made {day(row.createdAt)} · last used{" "}
          {day(row.lastUsedAt)}
        </span>
      </div>
      <Button onClick={revoke} size="sm" variant="outline">
        Revoke
      </Button>
    </li>
  );
}

function TokenList({
  rows,
  onRevoke,
  showOwner = false,
}: {
  rows: TokenRow[];
  onRevoke: (row: TokenRow) => void;
  showOwner?: boolean;
}) {
  return (
    <ul className="flex flex-col">
      {rows.map((t) => (
        <TokenItem
          key={t.id}
          onRevoke={onRevoke}
          row={t}
          showOwner={showOwner}
        />
      ))}
    </ul>
  );
}

function PageItem({
  row,
  onDelete,
}: {
  row: PageRow;
  onDelete: (row: PageRow) => void;
}) {
  const remove = useCallback(() => onDelete(row), [onDelete, row]);
  return (
    <li className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 border-line border-t py-3 first:border-t-0">
      <div className="flex min-w-0 flex-col gap-0.5">
        <Link
          className="truncate font-medium text-sm hover:underline"
          href={`/r/${row.id}`}
        >
          {row.title}
        </Link>
        <span className="font-ds-mono text-[11px] text-muted-foreground">
          {row.owner ? `${row.owner} · ` : ""}
          updated {day(row.updatedAt)} ·{" "}
          {VISIBILITY_LABELS[
            parseVisibility(row.visibility) ?? "private"
          ].toLowerCase()}
        </span>
      </div>
      <Button onClick={remove} size="sm" variant="outline">
        Delete
      </Button>
    </li>
  );
}

function PageList({
  rows,
  onDelete,
}: {
  rows: PageRow[];
  onDelete: (row: PageRow) => void;
}) {
  return (
    <ul className="flex flex-col">
      {rows.map((p) => (
        <PageItem key={p.id} onDelete={onDelete} row={p} />
      ))}
    </ul>
  );
}

const LIMIT_LABELS: Record<McpLimit, string> = {
  callsPerDay: "Tool calls a day",
  callsPerMinute: "Tool calls a minute",
  framesPerCall: "Frames per get_frames call",
  framesPerDay: "Frames a day",
};

export function ConnectPage({
  endpoint,
  isAdmin,
  limits,
  tools,
}: {
  endpoint: string;
  isAdmin: boolean;
  limits: Record<McpLimit, number>;
  tools: { description: string; name: string }[];
}) {
  const mine = useSWR(`${base}/api/tokens`, fetcher);
  const everyone = useSWR(isAdmin ? `${base}/api/tokens?all=1` : null, fetcher);
  const pages = useSWR(`${base}/api/results`, pageFetcher);
  const allPages = useSWR(
    isAdmin ? `${base}/api/results?all=1` : null,
    pageFetcher
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The token just made: shown once, and filled into the snippets below.
  const [fresh, setFresh] = useState<string | null>(null);

  const rows = mine.data?.data ?? [];
  const others = (everyone.data?.data ?? []).filter(
    (t) => !rows.some((r) => r.id === t.id)
  );

  const onCreate = useCallback(
    async (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      const form = e.currentTarget;
      const name = String(new FormData(form).get("name") ?? "").trim();
      if (!name) {
        setError("Give the token a name.");
        return;
      }
      setBusy(true);
      setError(null);
      try {
        const res = await fetch(`${base}/api/tokens`, {
          body: JSON.stringify({ name }),
          headers: { "content-type": "application/json" },
          method: "POST",
        });
        const body = await res.json().catch(() => null);
        if (!res.ok) {
          setError(body?.error ?? "Could not make the token. Try again.");
          return;
        }
        setFresh(body.token);
        form.reset();
        await mine.mutate();
      } catch {
        setError("Could not make the token. Try again.");
      } finally {
        setBusy(false);
      }
    },
    [mine]
  );

  const onRevoke = useCallback(
    async (row: TokenRow) => {
      const res = await fetch(`${base}/api/tokens/${row.id}`, {
        method: "DELETE",
      });
      if (res.ok) {
        toast.success(`Revoked "${row.name}".`);
      } else {
        toast.error("Could not revoke the token. Try again.");
      }
      await Promise.all([mine.mutate(), everyone.mutate()]);
    },
    [mine, everyone]
  );

  const myPages = pages.data?.data ?? [];
  const otherPages = (allPages.data?.data ?? []).filter(
    (p) => !myPages.some((m) => m.id === p.id)
  );
  const onDeletePage = useCallback(
    async (row: PageRow) => {
      const res = await fetch(`${base}/api/results/${row.id}`, {
        method: "DELETE",
      });
      if (res.ok) {
        toast.success(`Deleted "${row.title}". Its link no longer works.`);
      } else {
        toast.error("Could not delete the page. Try again.");
      }
      await Promise.all([pages.mutate(), allPages.mutate()]);
    },
    [pages, allPages]
  );

  const shown = snippets(endpoint, fresh ?? TOKEN_PLACEHOLDER);

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-8 px-4 pt-8 pb-16 md:px-10">
      <PageHeader
        breadcrumb="Connect"
        description="Let an AI agent such as Claude Code or Cursor search these videos and look at what it finds, through the Model Context Protocol (MCP). Agents can read, and save pages of results for you; they cannot add or change videos."
        title="Connect your agent"
      />

      <Section
        description={`A token is what your agent signs in with. It acts as you, within your quota. You can have ${TOKENS_PER_USER}.`}
        title="1. Make an access token"
      >
        <form className="flex flex-wrap items-start gap-3" onSubmit={onCreate}>
          <Input
            aria-label="Token name"
            className="w-full sm:w-72"
            maxLength={TOKEN_NAME_MAX}
            name="name"
            placeholder="Name it, e.g. Claude Code on my laptop"
            required
          />
          <Button disabled={busy} type="submit">
            {busy ? "Making…" : "Make token"}
          </Button>
        </form>
        {error ? (
          <p className="text-bad text-sm" role="alert">
            {error}
          </p>
        ) : null}
        {fresh ? (
          <div className="flex flex-col gap-2">
            <p className="text-sm text-text-secondary">
              Copy it now. It is not shown again; if you lose it, revoke it and
              make another.
            </p>
            <Code code={fresh} label="Copy token" />
          </div>
        ) : null}
        {rows.length ? (
          <TokenList onRevoke={onRevoke} rows={rows} />
        ) : (
          <p className="text-muted-foreground text-sm">
            {mine.isLoading ? "Loading…" : "You have no tokens yet."}
          </p>
        )}
      </Section>

      <Section
        description={
          fresh
            ? "Your new token is filled in below."
            : `Replace ${TOKEN_PLACEHOLDER} with your token.`
        }
        title="2. Add it to your agent"
      >
        <SpecList items={[{ k: "Endpoint", v: endpoint }]} />
        <Tabs defaultValue={shown[0].id}>
          <TabsList>
            {shown.map((s) => (
              <TabsTrigger key={s.id} value={s.id}>
                {s.label}
              </TabsTrigger>
            ))}
          </TabsList>
          {shown.map((s) => (
            <TabsContent
              className="flex flex-col gap-2"
              key={s.id}
              value={s.id}
            >
              <Code code={s.code} label={`Copy ${s.label} setup`} />
              <p className="text-muted-foreground text-xs">{s.note}</p>
            </TabsContent>
          ))}
        </Tabs>
      </Section>

      <Section
        description="Search is cheap; inspect_moment and analyze_video run a model for each call and count against your question quota. To count or join over a whole collection, your agent runs SQL itself with DuckDB (version 2 or later) on its own machine, so install it there first: pip install duckdb."
        title="What your agent can do"
      >
        <ul className="flex flex-col">
          {tools.map((t) => (
            <li
              className="grid gap-x-6 gap-y-1 border-line border-t py-3 first:border-t-0 sm:grid-cols-[170px_minmax(0,1fr)]"
              key={t.name}
            >
              <code className="font-ds-mono text-[12px] text-foreground">
                {t.name}
              </code>
              <span className="text-sm text-text-secondary leading-relaxed">
                {t.description}
              </span>
            </li>
          ))}
        </ul>
      </Section>

      <Section
        description="Pages of moments your agents saved with share_results. A new page is open to you only; open a page to choose who else can see it. Deleting a page ends its link."
        title="Results pages"
      >
        {myPages.length ? (
          <PageList onDelete={onDeletePage} rows={myPages} />
        ) : (
          <p className="text-muted-foreground text-sm">
            {pages.isLoading
              ? "Loading…"
              : "None yet. Ask your agent to share what it found as a page."}
          </p>
        )}
      </Section>

      <Section
        description="Per token. An agent that goes over is told when it may try again."
        title="Limits"
      >
        <SpecList
          items={(Object.keys(LIMIT_LABELS) as McpLimit[]).map((k) => ({
            k: LIMIT_LABELS[k],
            v: limits[k] > 0 ? limits[k].toLocaleString() : "No limit",
          }))}
        />
      </Section>

      <Section title="What is recorded">
        <p className="max-w-2xl text-sm text-text-secondary leading-relaxed">
          Each tool call your agent makes is stored: which tool, what it asked
          for, a summary of what came back, and which token made it. This is
          used to run and improve the service. Do not have your agent send
          personal or confidential information. See the{" "}
          <Link className="text-brand-text hover:underline" href="/privacy">
            privacy notice
          </Link>
          .
        </p>
      </Section>

      {isAdmin && others.length ? (
        <Section
          description="Tokens other people have made. Revoking one stops it at once."
          title="Everyone's tokens"
        >
          <TokenList onRevoke={onRevoke} rows={others} showOwner />
        </Section>
      ) : null}

      {isAdmin && otherPages.length ? (
        <Section
          description="Results pages other people's agents saved."
          title="Everyone's results pages"
        >
          <PageList onDelete={onDeletePage} rows={otherPages} />
        </Section>
      ) : null}
    </div>
  );
}
