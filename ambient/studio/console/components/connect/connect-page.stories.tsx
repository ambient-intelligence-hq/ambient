import type { Meta, StoryObj } from "@storybook/react-vite";
import { SWRConfig } from "swr";
import { SidebarProvider } from "@/components/ui/sidebar";
import { ConnectPage } from "./connect-page";

const TOOLS = [
  {
    description:
      "List the video collections you can search: id, name, size, licence and what each is about. Start here.",
    name: "list_collections",
  },
  {
    description:
      "Search a collection for moments matching a description of what is seen or said. Returns moment ids with captions, best first.",
    name: "search_moments",
  },
  {
    description:
      "Frames from the window of a moment, evenly spaced and each labelled with its time.",
    name: "get_frames",
  },
];

const TOKENS = [
  {
    createdAt: "2026-12-01T10:00:00Z",
    hint: "amb_3fK9…",
    id: "1",
    lastUsedAt: "2026-12-08T09:00:00Z",
    name: "Claude Code on my laptop",
  },
  {
    createdAt: "2026-11-20T10:00:00Z",
    hint: "amb_Zq1x…",
    id: "2",
    lastUsedAt: null,
    name: "Cursor",
  },
];

const meta: Meta<typeof ConnectPage> = {
  args: {
    endpoint: "https://studio.example.com/api/mcp",
    isAdmin: false,
    limits: {
      callsPerDay: 2000,
      callsPerMinute: 60,
      framesPerCall: 8,
      framesPerDay: 400,
    },
    tools: TOOLS,
  },
  component: ConnectPage,
  title: "Pages/Connect your agent",
};
export default meta;

type Story = StoryObj<typeof ConnectPage>;

const PAGES = [
  {
    id: "Ab3_-Ab3_-Ab3_-Ab3_-xy",
    title: "Gripper failures in the kitchen set",
    updatedAt: "2026-12-08T09:00:00Z",
  },
];

const withTokens = (mine: unknown[], all: unknown[] = []) =>
  function Decorator(StoryFn: () => React.ReactNode) {
    return (
      <SWRConfig
        value={{
          fallback: {
            "/api/results": { data: mine.length ? PAGES : [] },
            "/api/results?all=1": { data: [] },
            "/api/tokens": { data: mine },
            "/api/tokens?all=1": { data: all },
          },
          revalidateOnMount: false,
        }}
      >
        <SidebarProvider>
          <div className="w-full bg-sidebar">{StoryFn()}</div>
        </SidebarProvider>
      </SWRConfig>
    );
  };

export const NoTokens: Story = { decorators: [withTokens([])] };
export const WithTokens: Story = { decorators: [withTokens(TOKENS)] };
export const Admin: Story = {
  args: { isAdmin: true },
  decorators: [
    withTokens(TOKENS.slice(0, 1), [
      ...TOKENS.slice(0, 1),
      { ...TOKENS[1], id: "3", name: "eval harness", owner: "octocat" },
    ]),
  ],
};
