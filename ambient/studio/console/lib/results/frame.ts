// The sealed frame an agent-written page runs in.
//
// An agent may send its own HTML for a results page. That HTML is never part of
// the Studio's page: it is served as its own document with a policy that takes
// away its origin (so it has no cookies and cannot read the Studio), its
// network (nothing loads but video and still images from this site), its forms
// and its pop-ups. What the page needs, it asks the Studio for by message
// (components/results/agent-frame.tsx answers), so every read and write goes
// through code we wrote.
//
// Free of server-only imports so it can be tested.

// Where a video's bytes live when the Studio sends the browser to object
// storage for them: that host, held to the first part of the path (the bucket,
// on storage that puts it there). Null for anything that is not an https URL.
export function storageSource(url: string | null): string | null {
  try {
    const u = new URL(url ?? "");
    if (u.protocol !== "https:") {
      return null;
    }
    const parts = u.pathname.split("/");
    const [, first] = parts;
    return first && parts.length > 2 ? `${u.origin}/${first}/` : u.origin;
  } catch {
    return null;
  }
}

// The policy sent with the frame's document. `origin` is this site; `storage`
// is where this page's videos are stored (storageSource), if anywhere else.
export function framePolicy(origin: string, storage: string[] = []): string {
  const site = new URL(origin).origin;
  const files = [`${origin}/api/ambient/files/`, ...storage].join(" ");
  return [
    // No origin of its own: no cookies, no storage, no reading this site.
    // Scripts run; forms, pop-ups, downloads and moving the outer page don't.
    "sandbox allow-scripts",
    "default-src 'none'",
    // The page's own inline code and styles, nothing fetched.
    "script-src 'unsafe-inline'",
    "style-src 'unsafe-inline'",
    `img-src ${files} data:`,
    `media-src ${files}`,
    "base-uri 'none'",
    "form-action 'none'",
    // Named in full: a sealed document has no origin, so 'self' matches nothing.
    `frame-ancestors ${site}`,
  ].join("; ");
}

// The policy for the Studio page that holds the frame: the frame may only ever
// show this site, so a page cannot send what it read by moving itself to
// another address.
export const HOLDER_POLICY = "frame-src 'self'";

export function frameHeaders(
  origin: string,
  storage: string[] = []
): Record<string, string> {
  return {
    "Cache-Control": "no-store",
    "Content-Security-Policy": framePolicy(origin, storage),
    "Content-Type": "text/html; charset=utf-8",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
  };
}

// What every page gets before its own code runs: `ambient`, the calls it can
// make to the Studio; <ambient-clip moment="...">, a still that plays the
// moment as a loop when clicked; and the Studio's colours as CSS variables
// (--ambient-bg, --ambient-text, ...), which follow light and dark.
const KIT = `
(() => {
  const waiting = new Map();
  let n = 0;
  // The Studio may start listening after this page starts: say hello until it
  // answers, and hold every call until then.
  let hostReady;
  const ready = new Promise((resolve) => (hostReady = resolve));
  const hello = setInterval(
    () => parent.postMessage({ ambient: true, event: "hello" }, "*"),
    200
  );
  parent.postMessage({ ambient: true, event: "hello" }, "*");
  const call = (method, ...args) =>
    new Promise((resolve, reject) => {
      const id = ++n;
      waiting.set(id, [resolve, reject]);
      ready.then(() =>
        parent.postMessage({ ambient: true, id, method, args }, "*")
      );
    });
  addEventListener("message", (e) => {
    const m = e.data;
    if (e.source !== parent || !m || m.ambient !== true) return;
    if (m.event === "ready") {
      clearInterval(hello);
      return hostReady();
    }
    if (m.event === "theme") return paint(m.value);
    const w = waiting.get(m.id);
    if (!w) return;
    waiting.delete(m.id);
    if (m.error) w[1](new Error(m.error));
    else w[0](m.result);
  });
  const root = document.documentElement;
  const paint = (t) => {
    for (const k in t) root.style.setProperty("--ambient-" + k, t[k]);
    root.style.colorScheme = t.scheme === "dark" ? "dark" : "light";
  };
  let moments;
  window.ambient = {
    pageData: () => call("pageData"),
    moments: () => (moments ??= call("moments")),
    feedback: (itemId, verdict, comment) =>
      call("feedback", { itemId, verdict, comment }),
    // { [itemId]: { [verdict]: how many people } }
    feedbackCounts: () => call("feedbackCounts").then((r) => r.counts),
    // { [itemId]: verdict } for the signed-in viewer; {} when signed out.
    myFeedback: () => call("feedbackCounts").then((r) => r.mine),
  };
  call("theme").then(paint);
  // The frame is as tall as what the page drew, so it never scrolls inside.
  addEventListener("DOMContentLoaded", () =>
    new ResizeObserver(() =>
      parent.postMessage(
        {
          ambient: true,
          event: "height",
          value: document.body.getBoundingClientRect().height,
        },
        "*"
      )
    ).observe(document.body)
  );

  customElements.define(
    "ambient-clip",
    class extends HTMLElement {
      async connectedCallback() {
        const id = this.getAttribute("moment");
        const m = (await ambient.moments()).find((x) => x.id === id);
        if (!m) {
          this.textContent = "Moment not on this page";
          return;
        }
        const loop = (v) => {
          v.addEventListener("loadedmetadata", () => (v.currentTime = m.start), { once: true });
          v.addEventListener("timeupdate", () => {
            if (v.currentTime >= m.end || v.currentTime < m.start - 0.25) v.currentTime = m.start;
          });
        };
        const name = m.label || "Moment";
        const img = document.createElement("img");
        img.alt = name;
        // No still image for this video: show its own frame instead.
        img.onerror = () => {
          const still = document.createElement("video");
          still.muted = still.playsInline = true;
          still.preload = "metadata";
          still.src = m.video + "#t=" + (m.start + Math.min(0.5, (m.end - m.start) / 2)).toFixed(1);
          img.replaceWith(still);
        };
        img.src = m.thumb;
        this.append(img);
        this.tabIndex = 0;
        this.setAttribute("role", "button");
        this.setAttribute("aria-label", "Play " + name);
        const play = () => {
          if (this.dataset.playing) return;
          this.dataset.playing = "1";
          const v = document.createElement("video");
          v.src = m.video;
          v.muted = v.autoplay = v.controls = v.playsInline = true;
          loop(v);
          this.replaceChildren(v);
        };
        this.addEventListener("click", play);
        this.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") play();
        });
      }
    }
  );
})();
`;

const KIT_STYLE = `
body { margin: 0; padding: 16px; background: var(--ambient-bg); color: var(--ambient-text); font: 14px/1.5 var(--ambient-font, system-ui, sans-serif); }
ambient-clip { display: block; aspect-ratio: 16 / 9; overflow: hidden; cursor: pointer; background: var(--ambient-media); border: 1px solid var(--ambient-line); border-radius: var(--ambient-radius, 6px); }
ambient-clip img, ambient-clip video { display: block; width: 100%; height: 100%; object-fit: contain; }
`;

// Whether a request for the frame's document comes from a frame. A browser
// says what it is loading for; asked for as a tab of its own, the document is
// refused, since a page that is its own tab may send itself anywhere. A
// browser too old to say is let through: the policy still applies.
export function askedFromFrame(headers: Headers): boolean {
  const dest = headers.get("sec-fetch-dest");
  return dest === null || dest === "iframe";
}

// The whole document for the frame: our kit first, then the agent's HTML as it
// sent it.
export function frameDocument(html: string): string {
  return `<!doctype html><html><head><meta charset="utf-8"><style>${KIT_STYLE}</style><script>${KIT}</script></head><body>${html}</body></html>`;
}
