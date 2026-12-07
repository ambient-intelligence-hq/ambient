# Ambient design system

The visual language for the Studio (`ambient/studio/console`), taken from
goambient.ai and agreed 2026-12-07. Follow it for every new or changed screen.

## Where things live

| Piece | Where | What it is |
|---|---|---|
| Tokens (source of truth) | `ambient/studio/console/design-tokens/*.tokens.json` | W3C Design Tokens: `base` (fonts, radii, accent), `light`, `dark` |
| Generated CSS | `ambient/studio/console/app/tokens.css` | `--ds-*` variables, built by Style Dictionary. Do not edit: change the JSON and run `pnpm tokens` |
| Theme mapping | `ambient/studio/console/app/globals.css` | Maps the shadcn variables (`--background`, `--card`, …) and the design-system utilities (`bg-panel`, `border-line`, `text-brand-text`, …) onto `--ds-*` |
| Shared components | `ambient/studio/console/components/ds/` | `Eyebrow`, `Chip`, `StatusPill`, `CellGrid`/`Cell`, `CornerBox`, `SpecList` |
| Component reference | Storybook: `pnpm storybook` (port 6006) in `ambient/studio/console` | Tokens and components in both themes; reads live values, so it cannot drift |
| Whole-screen reference | Design canvas: [light](https://claude.ai/artifact/Jfq2n3eUePoiLzXYVe21DN#page-ds-light), [dark backgrounds, option E](https://claude.ai/artifact/Jfq2n3eUePoiLzXYVe21DN#page-ds-shades) | Library, New collection, Collection, Search, Agent session |

The canvas's "Ambient DS · Dark" page shows the right structure but the old
near-black background; the dark colours are option E (GitHub Dark Dimmed).
The canvas's first "Mockups" page is superseded.

## Themes

- **Light:** the Studio's neutral palette. Page `#fafafa`, panels white,
  hairlines `#e5e5e5`, text `#0a0a0a`, primary buttons black.
- **Dark:** GitHub Dark Dimmed surfaces (cool slate). Page `#22272e`, panels
  `#2d333b`, hairlines `#373e47`, text `#cdd9e5`, primary buttons light.
- Both share the one accent, `#ff5a14`. Theme switches with the `dark` class
  (next-themes); a subtree can force a theme with `.dark` or `.light`.

## Rules

**Colour**
- Use token utilities (`bg-panel`, `border-line`, `text-muted-foreground`,
  `text-good`, …), never hex values or Tailwind palette colours like
  `emerald-600`. A new colour is a new token in the JSON first.
- The orange accent marks state, not decoration: the live dot on something
  running, the selected source/preset/result, the `>` prompt marker. Use
  `text-brand-text` when it is text (darker in light mode so it stays readable).
- Status: `good` done, `live` (accent) running, `bad` failed, `neutral` idle.
  Always say the state in words too (`StatusPill` does).
- Text contrast at least 4.5:1. `text-faint` is for placeholders and decoration only.

**Structure**
- Hairlines, not shadows and rounded cards. Group items in a `CellGrid` (cells
  share one border); put the one key panel of a screen in a `CornerBox`.
- Corners: 6 px for buttons, inputs and panels; 4 px for chips, pills, thumbnails.
- Sidebar and chat panel use `bg-bg-subtle`; boxes, tables and inputs `bg-panel`;
  secondary buttons, user messages and code blocks `bg-panel-raised`.

**Type**
- Geist for text; headings weight 500 with tight tracking (-0.035em for page
  titles, -0.015em for card titles).
- Geist Mono, 11 px, uppercase, 0.08em tracking (`Eyebrow`) for section labels,
  table headers and spec keys. Key/value facts go in a `SpecList`.

**Controls**
- One primary (filled) button per area; the rest are secondary (panel with a
  hairline) or text links with a trailing arrow.
- Chips (`Chip`) for metadata and recipe facts; `dashed` for something weaker,
  e.g. a citation resting on an index caption rather than watched footage.

## Changing the system

1. Edit `design-tokens/*.tokens.json`, run `pnpm tokens`, commit both.
2. Check Storybook in light and dark.
3. Add or update a component in `components/ds/` with a story.
4. Update this file when a rule changes.
