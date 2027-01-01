import type { Meta, StoryObj } from "@storybook/react-vite";
import { useState } from "react";
import { TaskFieldsPicker } from "./task-fields-picker";

// The first episodes of wake-inc/wake-egocentric-10h-sample, as the import
// preview returns them.
const WAKE = [
  {
    country: "NG",
    episode_index: 1,
    task: "Replace a laptop RAM module",
    task_category: "Commercial",
    task_instructions:
      "Unscrew the bottom cover, unclip the old module, insert the new one and close the cover. Record with your phone turned sideways (landscape).",
    task_title: "Replace a laptop RAM module",
  },
  {
    country: "PL",
    episode_index: 4,
    task: "Prepare cappuccinos",
    task_category: "Commercial",
    task_instructions:
      "Grind the beans, pull the espresso shots, steam and pour the milk, and serve the cups. Record with your phone turned sideways (landscape).",
    task_title: "Prepare cappuccinos",
  },
  {
    country: "DE",
    episode_index: 9,
    task: "Make and shape dough",
    task_category: "Residential",
    task_instructions:
      "Mix, knead, roll and shape one batch of dough by hand and put it on a baking tray. Stop before the oven. No mixers or ready-made dough. Record with your phone turned sideways (landscape), both hands in view.",
    task_title: "Make and shape dough",
  },
];

function Picker({
  examples,
  initial,
}: {
  examples: Record<string, unknown>[];
  initial: string[] | null;
}) {
  const [value, setValue] = useState<string[] | null>(initial);
  return (
    <div className="max-w-[560px]">
      <TaskFieldsPicker examples={examples} onChange={setValue} value={value} />
    </div>
  );
}

const meta: Meta<typeof Picker> = {
  component: Picker,
  title: "Import/Task line fields",
};
export default meta;
type Story = StoryObj<typeof Picker>;

// The default: the task alone.
export const TaskOnly: Story = { args: { examples: WAKE, initial: null } };

// Title and instructions: the recipe used for the wake import.
export const WithInstructions: Story = {
  args: { examples: WAKE, initial: ["task", "task_instructions"] },
};

// A dataset whose episodes carry only a task: nothing to pick, so nothing shows.
export const NothingToPick: Story = {
  args: {
    examples: [{ episode_index: 0, task: "Put the blue block in the bowl" }],
    initial: null,
  },
};
