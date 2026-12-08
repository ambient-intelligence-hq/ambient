import { fileURLToPath } from "node:url";
import type { StorybookConfig } from "@storybook/react-vite";
import tailwindcss from "@tailwindcss/vite";

// Storybook for the Ambient design system: tokens and shared components in
// both themes. Run `pnpm storybook`. Rules: docs/design-system.md.
const config: StorybookConfig = {
  framework: { name: "@storybook/react-vite", options: {} },
  stories: ["../components/**/*.stories.tsx"],
  async viteFinal(base) {
    const { mergeConfig } = await import("vite");
    return mergeConfig(base, {
      // Tailwind runs as a Vite plugin here; skip the app's PostCSS config.
      css: { postcss: { plugins: [] } },
      // Next's own modules (next/link) read process.env, which a browser lacks.
      define: { "process.env": {} },
      plugins: [tailwindcss()],
      resolve: { alias: { "@": fileURLToPath(new URL("..", import.meta.url)) } },
    });
  },
};

export default config;
