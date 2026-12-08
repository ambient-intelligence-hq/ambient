"use client";

import { useState } from "react";
import useSWR from "swr";
import { STATUS_URL } from "@/components/chat/engine-status-note";
import { StatusPill } from "@/components/ds";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import type { EngineStatus, Refusal } from "@/lib/engine-status";
import { Field } from "./field";

type StatusView = { engine?: EngineStatus | null; refusal: Refusal | null };

const fetcher = (url: string): Promise<StatusView> =>
  fetch(url).then((r) => (r.ok ? r.json() : { engine: null, refusal: null }));

const usd = (n: number) =>
  n.toLocaleString("en-US", { currency: "USD", style: "currency" });

function Row({
  label,
  children,
}: {
  label: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex items-center justify-between gap-4 border-t pt-3">
      <span className="text-muted-foreground">{label}</span>
      <span className="text-right">{children}</span>
    </div>
  );
}

// Today's model spend on the engine, the daily cap, and the pause switch.
export function UsagePanel() {
  const { data, mutate, isLoading } = useSWR<StatusView>(STATUS_URL, fetcher, {
    refreshInterval: 30_000,
  });
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const engine = data?.engine;

  async function act(action: "pause" | "resume") {
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(STATUS_URL, {
        body: JSON.stringify({ action, reason: reason.trim() || undefined }),
        headers: { "content-type": "application/json" },
        method: "POST",
      });
      const body = await res.json().catch(() => null);
      if (!res.ok) {
        throw new Error(body?.error ?? `Request failed (${res.status})`);
      }
      await mutate(body, { revalidate: false });
      setReason("");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }

  if (!engine) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Spend</CardTitle>
          <CardDescription>
            {isLoading
              ? "Loading…"
              : "The engine did not report its status. It may be unreachable, or older than this Studio."}
          </CardDescription>
        </CardHeader>
      </Card>
    );
  }

  const cap = engine.daily_spend_cap_usd;
  return (
    <div className="grid gap-6">
      <Card>
        <CardHeader>
          <CardTitle>Today</CardTitle>
          <CardDescription>
            Model calls made by questions and search reranking since midnight
            UTC. Imports are not counted.
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-3 text-sm">
          <Row label="Spent today">
            <span className="font-ds-mono">{usd(engine.spend_today_usd)}</span>
          </Row>
          <Row label="Daily cap">
            {cap ? (
              <span className="font-ds-mono">{usd(cap)}</span>
            ) : (
              <span className="text-muted-foreground">
                None. Set DAILY_SPEND_CAP_USD on the engine.
              </span>
            )}
          </Row>
          <Row label="Questions">
            {engine.paused ? (
              <StatusPill tone="bad">Paused</StatusPill>
            ) : engine.cap_reached ? (
              <StatusPill tone="bad">Daily cap reached</StatusPill>
            ) : (
              <StatusPill tone="good">Running</StatusPill>
            )}
          </Row>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>{engine.paused ? "Paused" : "Pause"}</CardTitle>
          <CardDescription>
            {engine.paused
              ? `New questions and imports are refused for everyone${
                  engine.pause_reason ? `: ${engine.pause_reason}` : ""
                }. Browsing and search still work.`
              : "Refuse new questions and imports for everyone, admins included, until you resume. Answers already in progress finish. Browsing and search keep working."}
          </CardDescription>
        </CardHeader>
        <CardContent className="grid gap-4">
          {engine.paused ? null : (
            <Field
              description="Optional. Shown to people who try to ask a question."
              htmlFor="pause-reason"
              label="Reason"
            >
              <Input
                id="pause-reason"
                maxLength={300}
                onChange={(e) => setReason(e.target.value)}
                placeholder="e.g. maintenance until 3pm"
                value={reason}
              />
            </Field>
          )}
          {error ? <p className="text-bad text-sm">{error}</p> : null}
          <div>
            <Button
              disabled={busy}
              onClick={() => act(engine.paused ? "resume" : "pause")}
              variant={engine.paused ? "default" : "destructive"}
            >
              {engine.paused ? "Resume" : "Pause questions and imports"}
            </Button>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
