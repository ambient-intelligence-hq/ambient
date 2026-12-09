import { ImageResponse } from "next/og";
import { fmtHours } from "@/components/library/labels";
import light from "@/design-tokens/light.tokens.json";
import { getPublicCollection } from "@/lib/ambient/engine";

export const alt = "A video collection on Ambient Studio";
export const size = { height: 630, width: 1200 };
export const contentType = "image/png";
export const dynamic = "force-dynamic";

const color = (name: keyof typeof light.color) => light.color[name].$value;

// The picture shown when a public collection's link is shared: its name, what
// it is, and how much video it holds. A private or missing collection gets the
// plain Ambient card, with nothing about it.
export default async function Image({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  let name = "Ambient Studio";
  let description = "Search and ask questions about video.";
  let facts: string[] = [];
  try {
    const c = await getPublicCollection(decodeURIComponent(id));
    ({ name } = c);
    description = c.description || description;
    facts = [
      `${c.counts.files.toLocaleString("en-US")} videos`,
      fmtHours(c.counts.duration_s),
      ...(c.licence ? [c.licence] : []),
    ];
  } catch {
    // keep the plain card
  }
  const shown =
    description.length > 150 ? `${description.slice(0, 149)}…` : description;
  return new ImageResponse(
    <div
      style={{
        background: color("bg"),
        color: color("text"),
        display: "flex",
        flexDirection: "column",
        height: "100%",
        justifyContent: "space-between",
        padding: 72,
        width: "100%",
      }}
    >
      <div
        style={{
          color: color("accent-text"),
          display: "flex",
          fontSize: 26,
          letterSpacing: 3,
        }}
      >
        AMBIENT · VIDEO COLLECTION
      </div>
      <div style={{ display: "flex", flexDirection: "column", gap: 24 }}>
        <div style={{ display: "flex", fontSize: 76, letterSpacing: -2 }}>
          {name.slice(0, 60)}
        </div>
        <div
          style={{
            color: color("text-secondary"),
            display: "flex",
            fontSize: 32,
            lineHeight: 1.35,
          }}
        >
          {shown}
        </div>
      </div>
      <div
        style={{
          borderTop: `2px solid ${color("line-strong")}`,
          color: color("text-muted"),
          display: "flex",
          fontSize: 28,
          gap: 40,
          paddingTop: 28,
        }}
      >
        {facts.map((f) => (
          <div key={f} style={{ display: "flex" }}>
            {f.slice(0, 40)}
          </div>
        ))}
      </div>
    </div>,
    size
  );
}
