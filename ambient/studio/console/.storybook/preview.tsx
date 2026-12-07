import type { Preview } from "@storybook/react-vite";
import "../app/globals.css";

// A toolbar switch between the light and dark themes, applied the way the app
// does it: the `dark` class on <html>.
const preview: Preview = {
  decorators: [
    (Story, context) => {
      document.documentElement.classList.toggle("dark", context.globals.theme === "dark");
      return (
        <div className="min-h-dvh bg-background p-8 font-sans text-foreground">
          <Story />
        </div>
      );
    },
  ],
  globalTypes: {
    theme: {
      description: "Theme",
      toolbar: { dynamicTitle: true, icon: "contrast", items: ["light", "dark"] },
    },
  },
  initialGlobals: { theme: "light" },
  parameters: { layout: "fullscreen" },
};

export default preview;
