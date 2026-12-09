import type { Meta, StoryObj } from "@storybook/react-vite";
import { SidebarProvider } from "@/components/ui/sidebar";
import { ResultsPage } from "./results-page";

const moment = (
  videoId: string,
  start: number,
  end: number,
  label: string,
  note?: string
) => ({
  caption:
    "The arm closes on the mug, lifts it a few centimetres and the mug slips out and falls onto the counter.",
  end,
  label,
  momentId: `${videoId}@${start}-${end}`,
  note,
  start,
  videoId,
});

const meta: Meta<typeof ResultsPage> = {
  args: {
    content: {
      groups: [
        {
          moments: [
            moment(
              "vid_a",
              42,
              58,
              "Mug slips",
              "Lets go before the lift ends."
            ),
            moment(
              "vid_b",
              130,
              151,
              "Bowl dropped",
              "Same fault, top camera."
            ),
            moment("vid_c", 303, 320, "Spoon falls"),
          ],
          name: "Dropped object",
          note: "The gripper opens early and the object falls.",
        },
        {
          moments: [
            moment(
              "vid_a",
              75,
              87,
              "Closes on air",
              "Off by a few centimetres."
            ),
            moment("vid_d", 228, 242, "Second try"),
          ],
          name: "Missed grasp",
        },
      ],
      sources: [
        {
          attribution: "Example Robotics Lab",
          id: "col_1",
          licence: "CC BY 4.0",
          name: "Kitchen robots",
        },
      ],
      summary:
        "Looked for gripper failures in the kitchen set. Two kinds stand out; drops are more common than misses.",
    },
    title: "Gripper failures in the kitchen set",
    updatedAt: "2026-12-09T10:00:00Z",
  },
  component: ResultsPage,
  decorators: [
    (StoryFn) => (
      <SidebarProvider>
        <div className="w-full bg-sidebar">{StoryFn()}</div>
      </SidebarProvider>
    ),
  ],
  title: "Pages/Results",
};
export default meta;

type Story = StoryObj<typeof ResultsPage>;

export const Grouped: Story = {};
export const OneGroupNoSummary: Story = {
  args: {
    content: {
      groups: [
        { moments: [moment("vid_a", 42, 58, "Mug slips")], name: "Found" },
      ],
      sources: [],
    },
    title: "One moment",
  },
};
