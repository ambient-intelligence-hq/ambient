import type { Meta, StoryObj } from "@storybook/react-vite";
import { Button } from "@/components/ui/button";
import { Cell, CellGrid } from "./cell-grid";
import { Chip } from "./chip";
import { CornerBox } from "./corner-box";
import { Eyebrow } from "./eyebrow";
import { SpecList } from "./spec-list";
import { StatusPill } from "./status-pill";

const meta: Meta = { title: "Design system/Components" };
export default meta;

export const Labels: StoryObj = {
  render: () => (
    <div className="flex flex-col gap-3">
      <Eyebrow>Recent imports</Eyebrow>
      <Eyebrow live>Indexing</Eyebrow>
    </div>
  ),
};

export const Chips: StoryObj = {
  render: () => (
    <div className="flex flex-wrap gap-2">
      <Chip>tempora</Chip>
      <Chip>frames + caption</Chip>
      <Chip>2 cameras</Chip>
      <Chip dashed>caption only</Chip>
    </div>
  ),
};

export const StatusPills: StoryObj = {
  render: () => (
    <div className="flex flex-wrap gap-2">
      <StatusPill tone="good">Indexed</StatusPill>
      <StatusPill tone="live">Indexing 9/12</StatusPill>
      <StatusPill tone="bad">6 failed</StatusPill>
      <StatusPill tone="neutral">Queued</StatusPill>
    </div>
  ),
};

export const Buttons: StoryObj = {
  render: () => (
    <div className="flex flex-wrap gap-2">
      <Button>Create and start indexing</Button>
      <Button variant="secondary">Add videos</Button>
      <Button variant="outline">Search</Button>
      <Button variant="ghost">Clear</Button>
      <Button disabled>Disabled</Button>
    </div>
  ),
};

const collection = (name: string, tone: "good" | "live" | "bad", status: string) => (
  <Cell className="flex flex-col gap-3" key={name}>
    <div className="grid grid-cols-4 gap-1">
      {[0, 1, 2, 3].map((i) => (
        <div className="aspect-[4/3] rounded-sm bg-media" key={i} />
      ))}
    </div>
    <div className="flex items-center gap-2">
      <h3 className="flex-1 font-medium text-base tracking-[-0.015em]">{name}</h3>
      <StatusPill tone={tone}>{status}</StatusPill>
    </div>
    <SpecList
      items={[
        { k: "Videos", v: "240" },
        { k: "Segments", v: "2,991" },
      ]}
    />
    <div className="flex gap-1.5">
      <Chip>tempora</Chip>
      <Chip>frames + caption</Chip>
    </div>
  </Cell>
);

export const CornerBoxWithCellGrid: StoryObj = {
  render: () => (
    <CornerBox className="max-w-5xl">
      <CellGrid className="border-0 [&>*:last-child]:border-r-0" minCell={260}>
        {collection("fineart-eval-full-1", "good", "Indexed")}
        {collection("Default", "live", "Indexing 9/12")}
        {collection("fineart-eval-base", "bad", "6 failed")}
      </CellGrid>
    </CornerBox>
  ),
};

// The same panel in both themes at once: a `dark` class switches any subtree.
export const BothThemes: StoryObj = {
  render: () => (
    <div className="grid gap-6 md:grid-cols-2">
      {["light", "dark"].map((theme) => (
        <div className={theme === "dark" ? "dark" : "light"} key={theme}>
          <div className="flex flex-col gap-4 border border-line bg-background p-6 text-foreground">
            <Eyebrow live>{theme}</Eyebrow>
            <h2 className="font-medium text-xl tracking-[-0.025em]">Review</h2>
            <SpecList
              items={[
                { k: "Videos", v: "394" },
                { k: "Estimated cost", v: "≈ $5.40" },
              ]}
            />
            <div className="flex flex-wrap gap-2">
              <StatusPill tone="good">Indexed</StatusPill>
              <StatusPill tone="live">Running</StatusPill>
              <Chip dashed>caption only</Chip>
            </div>
            <div className="flex gap-2">
              <Button>Create</Button>
              <Button variant="outline">Later</Button>
            </div>
          </div>
        </div>
      ))}
    </div>
  ),
};
