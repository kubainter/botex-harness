---
name: BoteX Control
description: Dark, dense Operate-mode cockpit for running and supervising autonomous coding agents.
colors:
  ground: "#020617"
  card: "#0b1120"
  panel: "#0f172a"
  panel-hover: "#1e293b"
  ink: "#f8fafc"
  ink-secondary: "#94a3b8"
  rule: "#1e293b"
  rule-strong: "#334155"
  focus: "#38bdf8"
  live: "#22d3ee"
  active: "#7dd3fc"
  action: "#2563eb"
  done: "#6ee7b7"
  warn: "#fcd34d"
  fail: "#fda4af"
typography:
  title:
    fontFamily: "Inter, system-ui, sans-serif"
    fontSize: "20px"
    fontWeight: 700
    lineHeight: 1.4
  headline:
    fontFamily: "Inter, system-ui, sans-serif"
    fontSize: "14px"
    fontWeight: 600
    lineHeight: 1.4286
  body:
    fontFamily: "Inter, system-ui, sans-serif"
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.3333
  label:
    fontFamily: "JetBrains Mono, Fira Code, Menlo, Consolas, monospace"
    fontSize: "12px"
    fontWeight: 600
    letterSpacing: "0.05em"
  data:
    fontFamily: "JetBrains Mono, Fira Code, Menlo, Consolas, monospace"
    fontSize: "12px"
    fontWeight: 400
    lineHeight: 1.5
rounded:
  sm: "4px"
  md: "8px"
  lg: "12px"
  full: "9999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "16px"
  lg: "24px"
components:
  button-primary:
    backgroundColor: "{colors.action}"
    textColor: "#ffffff"
    rounded: "{rounded.md}"
    padding: "8px 14px"
    height: "36px"
  button-secondary:
    backgroundColor: "{colors.panel-hover}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "6px 10px"
    height: "36px"
  badge-info:
    backgroundColor: "{colors.panel}"
    textColor: "{colors.active}"
    rounded: "{rounded.full}"
    padding: "2px 8px"
    typography: "{typography.label}"
  nav-item-active:
    backgroundColor: "{colors.panel-hover}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "8px 12px"
    height: "44px"
  input:
    backgroundColor: "{colors.ground}"
    textColor: "{colors.ink}"
    rounded: "{rounded.md}"
    padding: "8px 10px"
    typography: "{typography.body}"
---

# Design System: BoteX Control

## Overview

**Creative North Star: "The Night-Shift Cockpit"** *(confirmed by the operator on 2026-12-10).*

BoteX Control is read, not browsed. It is the panel an operator glances at to answer "what is running, what is stuck, what needs me", often for a few seconds at a time, sometimes on a phone. That use scene sets the whole character: dark, tonal surfaces that recede; one narrow band of cool accent reserved for whatever is live or selected; and type that separates words from facts — Inter for prose and controls, JetBrains Mono for every identifier, timestamp and amount.

The incumbent system is deliberately restrained. Depth comes from stacked slate tones and one-pixel rules, not from shadows. Density is high, but nothing is allowed to get small or cramped: 12px body type, an 11px floor, 44px touch targets on touch screens, and lists that are bounded rather than endless. Ambition shows as precision — the right thing in the right place, readable from arm's length — not as expression.

**Key Characteristics:**

- Dark-first tonal surfaces; five skins (Cyber Slate default, Monolith, Arctic Dusk, Amber Console, Studio Light) swap every color through CSS variables.
- Sans for words, mono for facts.
- Cyan/sky means live or selected; amber means waiting or warning; rose means failed or destructive.
- High density with a hard legibility floor and touch-target minimum.
- Color never carries state on its own.

## Colors

A near-black slate stack with a single cool accent band and a three-hue status vocabulary.

### Primary

- **Live Cyan** (`live`): the "something is executing" signal — spinners, running dots, live event rows. Used sparingly, only on things that are actually moving.
- **Active Sky** (`active`): selection and location — the current nav item, the selected tab, the selected list row's text and ring.
- **Action Blue** (`action`): the primary button. One per region; it names the single next action.

### Neutral

- **Ground** (`ground`): page background and inset wells; the darkest tone.
- **Card** (`card`): recessed surfaces such as logs and code blocks.
- **Panel** (`panel`): sidebar, cards, badges' base, inputs' container.
- **Panel Hover** (`panel-hover`): raised controls, secondary buttons, hovered or selected rows.
- **Ink** (`ink`): primary text.
- **Ink Secondary** (`ink-secondary`): secondary text, timestamps, captions. This is the lightest gray allowed for text on Panel (contrast stays at or above 4.5:1).
- **Rule** (`rule`) and **Rule Strong** (`rule-strong`): one-pixel borders; Rule separates regions, Rule Strong outlines controls.

### Status

- **Done Green** (`done`), **Warn Amber** (`warn`), **Fail Rose** (`fail`): the complete status vocabulary. Same meaning on every screen.
- **Focus Sky** (`focus`): the keyboard focus outline and the focused input border.

**The One Live Hue Rule.** Cyan and sky belong to what is running or selected. A static, idle element never wears them.

**The Status Trio Rule.** Amber waits, rose fails, green finishes. A state that is none of these is neutral — do not invent a fourth meaning.

**The Skin Rule.** Components use the `botex-*` scale and palette utilities that the skins remap, or the semantic aliases (`bg-panel`, `text-fg-secondary`). No hex literals in component code.

## Typography

**Display Font:** none. There is no display voice; the largest type in the app is the view title.

**Body Font:** Inter (with system-ui fallback)

**Label/Mono Font:** JetBrains Mono (with Fira Code, Menlo, Consolas fallback)

**Character:** A quiet humanist sans carries every sentence a human reads; a crisp monospace carries everything a machine produced. The pairing makes the boundary between instruction and evidence visible at a glance.

### Hierarchy

- **Title** (700, 20px, 1.4): one per view, beside its icon.
- **Headline** (600, 14px, 1.43): panel and card titles, emphasized values, list-row primary text.
- **Body** (400, 12px, 1.33): default for prose, controls, table cells, badges' neighbors.
- **Label** (600 mono, 12px, +0.05em, uppercase): section labels, field labels, table headers, badges.
- **Data** (400 mono, 12px, 1.5): identifiers, timestamps, costs, log lines, JSON payloads.

**The Mono Means Measured Rule.** Monospace is for identifiers, code, money and time. It is never a costume that makes ordinary prose look technical.

**The Floor Rule.** Functional text is never smaller than 11px. Decorative text does not exist.

## Layout

- **App shell:** a sidebar (224px, 256px from `lg`, collapsible to 64px) beside one main column. Below `md` the sidebar is replaced by a top bar and a five-slot bottom navigation with a "More" sheet.
- **View padding:** 16px, growing to 24px from `sm`. Regions are separated by 16–24px; items inside a group by 8–12px.
- **Operate split:** list/detail surfaces use a 12-column grid from `lg` (1024px): a rail of 4 columns and a workspace of 8 columns, so the workspace always holds at least 60% of the width. Below `lg` the list and the detail are two full-width states joined by a sticky Back button.
- **Scrolling:** each region scrolls on its own with a sticky header; the page itself does not grow without bound.
- **Overflow:** long tokens wrap at word or character boundaries (`break-words`); nothing scrolls horizontally.

**The Workspace Wins Rule.** When space is scarce, the list yields and the workspace keeps its width.

## Elevation & Depth

Flat and tonal. Hierarchy between adjacent surfaces is carried by lightness — Ground under Card under Panel under Panel Hover — plus a one-pixel Rule. Shadows exist only on layers that float above the page (modals, popovers, toasts) and on solid call-to-action buttons.

**The Tonal Depth Rule.** Never add a shadow to separate one panel from another. Lighten the surface or strengthen the rule instead.

## Shapes

- Controls are gently curved (8px radius); panels and cards are curved (12px); badges are pills.
- Borders are one pixel in Rule; a focused control swaps its border to Focus Sky without a glow.
- Rounded boxes carry a full border. A colored bar down one edge is not part of this system.

## Components

### Buttons

Confident and quiet: solid, compact, and never louder than the work beside them.

- **Shape:** 8px radius; minimum height 44px on touch screens and 36px from `lg`; medium weight; 150ms transitions; a slight press (scale 0.98).
- **Primary:** Action Blue with white text. One per region.
- **Secondary:** Panel Hover with Ink text and a Rule Strong border — routine actions.
- **Danger:** rose with white text, for irreversible actions; always behind a confirmation step.
- **Ghost:** transparent, for low-priority inline actions.
- **Focus:** a 2px ring in the variant's hue. **Disabled:** half opacity, no pointer.

### Chips

Badges are the status alphabet: pills in Label type, uppercase, with a 1px border at 40% of the status hue over a dark tint of the same hue. Variants map to meaning — success for DONE, info for RUNNING, warning for QUEUED/PAUSED/BLOCKED, danger for FAILED/CANCELLED, neutral for FENCED and unknown. Filter pills are a segmented control: the selected segment takes Panel Hover and Active Sky text.

### Cards / Containers

- **Corner Style:** 12px.
- **Background:** Panel over the Ground page.
- **Shadow Strategy:** none at rest (see Elevation & Depth).
- **Border:** Rule at rest; Rule Strong on hover.
- **Internal Padding:** 16px, or 20px for a primary detail panel.
- Cards are never nested; grouping is done with rules and spacing.

### Inputs / Fields

- **Style:** Ground background, Rule Strong border, 8px radius, Body type.
- **Focus:** the border turns Focus Sky. On touch screens the font size is 16px so focusing never zooms the page.
- **Error / Disabled:** errors render as rose text in a rose-tinted banner that names the problem; disabled fields sit at half opacity.

### Navigation

Sidebar items are 8px-rounded, 44px tall rows in Body weight 500. The current view takes a Panel Hover background and a sky-colored icon and carries `aria-current="page"`. On mobile, the bottom bar uses 48px slots with an icon over a 12px label; pending counts are amber dots, never color alone.

### Live Log

The signature surface: a recessed Card with one-pixel row rules in Data type. Each row reads time (Ink Secondary) · kind (a status-hued mono label) · message (Ink Secondary, wrapping). It holds a minimum height of 280px and at most 60% of the viewport, follows new rows only while the follow toggle is on, and reports dropped events by count.

## Do's and Don'ts

### Do:

- **Do** put the active run first and give the workspace at least 60% of the width.
- **Do** pair every status color with a word, badge or icon.
- **Do** keep functional text at 11px or above and touch targets at 44px on touch screens.
- **Do** set identifiers, money and time in monospace with tabular numerals.
- **Do** bound long lists and offer "show more".
- **Do** respect `prefers-reduced-motion`.

### Don't:

- **Don't** use `break-all` on prose or payloads; wrap at word boundaries.
- **Don't** put internal backend names, paths or configuration keys in interface copy.
- **Don't** open a modal for work that is navigation; on mobile a detail view is a page with a Back button.
- **Don't** add gradients, glass or glow to indicate state. A tint, a rule and a label are enough.
- **Don't** ship a user-facing string in only one language.
