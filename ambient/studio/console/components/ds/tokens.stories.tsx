import type { Meta, StoryObj } from "@storybook/react-vite";
import { useEffect, useState } from "react";
import { Eyebrow } from "./eyebrow";

const COLORS: { name: string; use: string }[] = [
  { name: "bg", use: "Page" },
  { name: "bg-subtle", use: "Sidebar, chat panel" },
  { name: "panel", use: "Boxes, tables, inputs" },
  { name: "panel-raised", use: "Secondary buttons, user messages, code blocks" },
  { name: "panel-top", use: "Selected segment, code block header, tracks" },
  { name: "line", use: "Hairlines" },
  { name: "line-strong", use: "Control borders, chips" },
  { name: "wash", use: "Hover and active rows" },
  { name: "text", use: "Body text" },
  { name: "text-secondary", use: "Secondary text" },
  { name: "text-muted", use: "Labels, captions" },
  { name: "text-faint", use: "Placeholders, decoration only" },
  { name: "accent-text", use: "Accent as text" },
  { name: "accent-soft", use: "Halo around the live dot" },
  { name: "good", use: "Done" },
  { name: "bad", use: "Failed" },
  { name: "button-bg", use: "Primary button" },
  { name: "button-fg", use: "Primary button text" },
  { name: "media", use: "Behind video" },
];

// Reads the live value, so the page always shows what tokens.css holds.
function useVar(name: string, theme: unknown) {
  const [value, setValue] = useState("");
  useEffect(() => {
    setValue(getComputedStyle(document.documentElement).getPropertyValue(name).trim());
  }, [name, theme]);
  return value;
}

function Swatch({ name, use, theme }: { name: string; use: string; theme: unknown }) {
  const value = useVar(`--ds-color-${name}`, theme);
  return (
    <div className="flex items-center gap-3 border-line border-t py-2.5">
      <span
        className="size-9 shrink-0 rounded-sm border border-line-strong"
        style={{ background: `var(--ds-color-${name})` }}
      />
      <div className="min-w-0 flex-1">
        <div className="font-ds-mono text-[12px]">--ds-color-{name}</div>
        <div className="text-muted-foreground text-xs">{use}</div>
      </div>
      <code className="font-ds-mono text-[11.5px] text-text-secondary">{value}</code>
    </div>
  );
}

const meta: Meta = { title: "Design system/Tokens" };
export default meta;

export const Colors: StoryObj = {
  render: (_args, { globals }) => (
    <div className="max-w-2xl">
      <Eyebrow>Colour tokens · {String(globals.theme)}</Eyebrow>
      <p className="mt-2 mb-4 text-muted-foreground text-sm">
        From design-tokens/*.tokens.json. The accent #ff5a14 is shared by both themes.
      </p>
      {COLORS.map((c) => (
        <Swatch key={c.name} theme={globals.theme} {...c} />
      ))}
    </div>
  ),
};

export const Typography: StoryObj = {
  render: () => (
    <div className="flex max-w-2xl flex-col gap-6">
      <div>
        <Eyebrow>Display · Geist 500, −0.035em</Eyebrow>
        <h1 className="mt-2 font-medium text-[34px] leading-[1.08] tracking-[-0.035em]">Library</h1>
      </div>
      <div>
        <Eyebrow>Heading · Geist 500, −0.015em</Eyebrow>
        <h2 className="mt-2 font-medium text-base tracking-[-0.015em]">fineart-eval-full-1</h2>
      </div>
      <div>
        <Eyebrow>Body · Geist 400, 14 px</Eyebrow>
        <p className="mt-2 text-sm">Collections of indexed video. Each keeps one index recipe.</p>
        <p className="mt-1 text-muted-foreground text-sm">Muted text for descriptions and captions.</p>
      </div>
      <div>
        <Eyebrow>Label · Geist Mono 11 px, uppercase, 0.08em</Eyebrow>
        <div className="mt-2">
          <Eyebrow>Recent imports</Eyebrow>
        </div>
      </div>
    </div>
  ),
};
