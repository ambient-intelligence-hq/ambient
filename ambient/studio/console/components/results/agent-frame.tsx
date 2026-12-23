"use client";

import { useEffect, useRef, useState } from "react";
import { thumbPath } from "@/components/ds/video-thumb";
import { contentPath } from "@/components/search/clip";
import type { ResultContent } from "@/lib/mcp/results";

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";

// The Studio's colours the page may use, as --ambient-<name> in the frame.
const THEME: Record<string, string> = {
  bad: "--ds-color-bad",
  bg: "--background",
  brand: "--ds-brand-accent",
  "brand-text": "--ds-color-accent-text",
  good: "--ds-color-good",
  line: "--ds-color-line",
  media: "--ds-color-media",
  panel: "--ds-color-panel",
  radius: "--radius",
  text: "--foreground",
  "text-secondary": "--ds-color-text-secondary",
};

function readTheme(): Record<string, string> {
  const style = getComputedStyle(document.documentElement);
  const out: Record<string, string> = {
    font: getComputedStyle(document.body).fontFamily,
    scheme: document.documentElement.classList.contains("dark")
      ? "dark"
      : "light",
  };
  for (const [name, token] of Object.entries(THEME)) {
    const value = style.getPropertyValue(token).trim();
    if (value) {
      out[name] = value;
    }
  }
  return out;
}

// A media URL with the video's key, when there is one (it may already have a
// query, e.g. ?t= on a still).
function keyed(url: string, key: string | undefined): string {
  if (!key) {
    return url;
  }
  return `${url}${url.includes("?") ? "&" : "?"}k=${encodeURIComponent(key)}`;
}

// What the page gets for each moment: what was saved with the page, plus where
// its still image and its video are. Nothing here is fetched for the page. The
// frame sends no sign-in cookie, so each URL carries its video's key.
function momentsFor(
  content: ResultContent,
  mediaKeys: Record<string, string> | undefined
) {
  const { origin } = window.location;
  return content.groups.flatMap((g) =>
    g.moments.map((m) => ({
      caption: m.caption,
      end: m.end,
      group: g.name,
      id: m.momentId,
      label: m.label,
      note: m.note,
      start: m.start,
      thumb: keyed(
        `${origin}${thumbPath(m.videoId, m.start, m.end)}`,
        mediaKeys?.[m.videoId]
      ),
      video: keyed(
        `${origin}${contentPath(m.videoId)}`,
        mediaKeys?.[m.videoId]
      ),
      videoId: m.videoId,
    }))
  );
}

// A page may call the Studio this often; past it, calls are refused.
const CALLS_PER_MINUTE = 120;

class BridgeError extends Error {}

// The part of a results page an agent designed itself. Its HTML runs in a
// sealed frame (lib/results/frame.ts): no cookies, no network, no access to
// this page. The frame asks for what it needs by message, and this component
// decides each answer, so it is the only way in or out.
export function AgentFrame({
  pageId,
  content,
  frameKey,
  mediaKeys,
}: {
  pageId: string;
  content: ResultContent;
  // Lets the frame load a page that is not open to everyone.
  frameKey?: string;
  // Lets the frame load each video and its stills (lib/results/media-key).
  mediaKeys?: Record<string, string>;
}) {
  const ref = useRef<HTMLIFrameElement>(null);
  const loads = useRef(0);
  const calls = useRef<number[]>([]);
  const [height, setHeight] = useState(480);
  const [notice, setNotice] = useState<string | null>(null);
  const [stopped, setStopped] = useState(false);

  useEffect(() => {
    const feedbackUrl = `${base}/api/results/${pageId}/feedback`;

    const answer = async (method: string, arg: unknown): Promise<unknown> => {
      switch (method) {
        case "theme":
          return readTheme();
        case "pageData":
          return content.page?.data ?? null;
        case "moments":
          return momentsFor(content, mediaKeys);
        case "feedbackCounts": {
          const res = await fetch(feedbackUrl);
          if (!res.ok) {
            throw new BridgeError("unavailable");
          }
          return res.json();
        }
        case "feedback": {
          const res = await fetch(feedbackUrl, {
            body: JSON.stringify(arg ?? {}),
            headers: { "Content-Type": "application/json" },
            method: "POST",
          });
          if (res.status === 401) {
            setNotice("Sign in to leave feedback on this page.");
            throw new BridgeError("sign_in_needed");
          }
          if (!res.ok) {
            const body = await res.json().catch(() => null);
            throw new BridgeError(body?.error ?? "not_saved");
          }
          setNotice(null);
          return { ok: true };
        }
        default:
          throw new BridgeError(`unknown call: ${method.slice(0, 40)}`);
      }
    };

    const onMessage = async (e: MessageEvent) => {
      const frame = ref.current?.contentWindow;
      // Only the frame we made is listened to. Its origin is "null" by design,
      // so the window is what identifies it.
      if (!frame || e.source !== frame) {
        return;
      }
      const m = e.data as {
        ambient?: unknown;
        args?: unknown;
        event?: unknown;
        id?: unknown;
        method?: unknown;
        value?: unknown;
      } | null;
      if (m?.ambient !== true) {
        return;
      }
      if (m.event === "hello") {
        frame.postMessage({ ambient: true, event: "ready" }, "*");
        return;
      }
      if (m.event === "height") {
        const h = Number(m.value);
        if (Number.isFinite(h)) {
          setHeight(Math.max(120, Math.min(20_000, Math.ceil(h))));
        }
        return;
      }
      if (typeof m.id !== "number" || typeof m.method !== "string") {
        return;
      }
      const reply = (body: { error: string } | { result: unknown }) =>
        frame.postMessage({ ambient: true, id: m.id, ...body }, "*");
      const now = Date.now();
      calls.current = calls.current.filter((t) => now - t < 60_000);
      if (calls.current.length >= CALLS_PER_MINUTE) {
        reply({ error: "too_many_calls" });
        return;
      }
      calls.current.push(now);
      try {
        const args = Array.isArray(m.args) ? m.args : [];
        reply({ result: await answer(m.method, args[0]) });
      } catch (error) {
        reply({
          error: error instanceof BridgeError ? error.message : "failed",
        });
      }
    };

    // The page follows light and dark with the Studio.
    const theme = new MutationObserver(() =>
      ref.current?.contentWindow?.postMessage(
        { ambient: true, event: "theme", value: readTheme() },
        "*"
      )
    );
    theme.observe(document.documentElement, {
      attributeFilter: ["class", "style", "data-theme"],
      attributes: true,
    });
    // A frame loads once. A second load means the page moved itself.
    const frameEl = ref.current;
    const onLoad = () => {
      loads.current += 1;
      if (loads.current > 1) {
        setStopped(true);
      }
    };
    frameEl?.addEventListener("load", onLoad);
    window.addEventListener("message", onMessage);
    return () => {
      theme.disconnect();
      frameEl?.removeEventListener("load", onLoad);
      window.removeEventListener("message", onMessage);
    };
  }, [pageId, content, mediaKeys]);

  if (stopped) {
    return (
      <p className="rounded-sm border border-line bg-panel px-4 py-3 text-sm text-text-secondary">
        This page tried to open another address and was stopped. Reload to see
        it again.
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-2">
      {notice ? (
        <p className="text-sm text-text-secondary" role="status">
          {notice}
        </p>
      ) : null}
      <iframe
        className="w-full rounded-sm border border-line border-dashed"
        ref={ref}
        referrerPolicy="no-referrer"
        sandbox="allow-scripts"
        src={`${base}/r/${pageId}/frame${frameKey ? `?k=${encodeURIComponent(frameKey)}` : ""}`}
        style={{ height }}
        title="Page designed by an AI agent"
      />
    </div>
  );
}
