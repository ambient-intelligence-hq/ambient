import type { Meta, StoryObj } from "@storybook/react-vite";
import { type ComponentProps, useState } from "react";
import { SWRConfig } from "swr";
import { CornerBox } from "@/components/ds";
import { SidebarProvider } from "@/components/ui/sidebar";
import { CallRecord } from "./call-record";
import { ENGINE, fixtureFetcher, NOW, RUNS } from "./fixtures";
import { JobsView } from "./jobs-view";
import { RunDetail } from "./run-detail";

// The jobs page on made-up runs (fixtures.ts), answered by a fixture fetcher
// in place of the engine. The actions only wait a moment.
const ignore = () => undefined;
const wait = () => new Promise<void>((resolve) => setTimeout(resolve, 600));

function Fixtures({ children }: { children: React.ReactNode }) {
  return (
    <SWRConfig value={{ fetcher: fixtureFetcher, provider: () => new Map() }}>
      <SidebarProvider>
        <div className="w-full bg-sidebar">{children}</div>
      </SidebarProvider>
    </SWRConfig>
  );
}

// Keeps the selection, so clicking a run in the list shows it.
function Page(args: ComponentProps<typeof JobsView>) {
  const [selected, setSelected] = useState(args.selected);
  return <JobsView {...args} onSelect={setSelected} selected={selected} />;
}

const meta: Meta<typeof JobsView> = {
  args: {
    engine: ENGINE,
    maxBudgetUsd: 5,
    now: NOW,
    onAction: wait,
    runs: RUNS,
    selected: RUNS[0].id,
  },
  component: JobsView,
  decorators: [(Story) => <Fixtures>{Story()}</Fixtures>],
  render: (args) => <Page {...args} />,
  title: "Pages/Jobs",
};
export default meta;

type Story = StoryObj<typeof JobsView>;

export const Running: Story = {};
export const RunningDark: Story = { globals: { theme: "dark" } };

export const BudgetReached: Story = { args: { selected: RUNS[1].id } };
export const BudgetReachedDark: Story = {
  args: { selected: RUNS[1].id },
  globals: { theme: "dark" },
};

export const FailedVideos: Story = { args: { selected: RUNS[2].id } };
export const FailedVideosDark: Story = {
  args: { selected: RUNS[2].id },
  globals: { theme: "dark" },
};

export const EngineCapReached: Story = {
  args: {
    engine: {
      ...ENGINE,
      cap_reached: true,
      runs_allowed: false,
      spend_today_usd: 25,
    },
  },
};

export const NoJobs: Story = { args: { runs: [], selected: null } };
export const NoJobsDark: Story = {
  args: { runs: [], selected: null },
  globals: { theme: "dark" },
};

export const Loading: Story = { args: { runs: undefined } };

export const EngineUnreachable: Story = {
  args: {
    error: "engine unreachable: connect ECONNREFUSED 127.0.0.1:8080",
    runs: undefined,
  },
};

// The detail on its own, opened on the Rows tab: two failed rows with the
// facts of their calls.
const detail = (theme: "light" | "dark"): Story => ({
  globals: { theme },
  render: () => (
    <div className="mx-auto max-w-3xl p-8">
      <RunDetail
        initialTab="rows"
        maxBudgetUsd={5}
        now={NOW}
        onAction={wait}
        onSelectRun={ignore}
        run={RUNS[2]}
      />
    </div>
  ),
});
export const FailedRows = detail("light");
export const FailedRowsDark = detail("dark");

// A call record as the panel shows it.
const call = (theme: "light" | "dark"): Story => ({
  globals: { theme },
  render: () => (
    <div className="mx-auto max-w-2xl p-8">
      <CornerBox>
        <CallRecord callId="call_f17979a5be234630" />
      </CornerBox>
    </div>
  ),
});
export const CallRecordPanel = call("light");
export const CallRecordPanelDark = call("dark");
