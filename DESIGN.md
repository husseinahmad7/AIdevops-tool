---
name: AIdevops
description: Civic wayfinding for local preparation and host-owned deployment control.
colors:
  ink: "#112827"
  paper: "#f3f6f1"
  mint: "#c9f5a1"
  muted: "#b8cdc6"
  line: "#ced9d0"
  blue: "#b7d8f3"
  operations: "#e0eadb"
  muted-ink: "#496257"
  primary-hover: "#e0ffc3"
  focus: "#3f7c56"
typography:
  display:
    fontFamily: 'Archivo, "Helvetica Neue", sans-serif'
    fontSize: "clamp(3.25rem, 5.35vw, 5.25rem)"
    fontWeight: 650
    lineHeight: 1.06
    letterSpacing: "-0.04em"
  headline:
    fontFamily: 'Archivo, "Helvetica Neue", sans-serif'
    fontSize: "clamp(2.15rem, 3.3vw, 3.2rem)"
    fontWeight: 600
    lineHeight: 1.12
    letterSpacing: "-0.035em"
  title:
    fontFamily: 'Archivo, "Helvetica Neue", sans-serif'
    fontSize: "1.25rem"
    fontWeight: 600
    lineHeight: 1.4
    letterSpacing: "-0.02em"
  body:
    fontFamily: 'Archivo, "Helvetica Neue", sans-serif'
    fontSize: "1rem"
    fontWeight: 400
    lineHeight: 1.65
  action-label:
    fontFamily: 'Archivo, "Helvetica Neue", sans-serif'
    fontSize: "0.9375rem"
    fontWeight: 650
    lineHeight: 1.65
  code:
    fontFamily: '"SFMono-Regular", Consolas, "Liberation Mono", monospace'
    fontSize: "0.8125rem"
    fontWeight: 400
    lineHeight: 1.7
rounded:
  tag: "3px"
  control: "4px"
  action: "6px"
  code: "8px"
  walkthrough: "14px"
spacing:
  inline: "12px"
  compact: "18px"
  related: "24px"
  group: "30px"
  column: "100px"
  section: "95px"
  section-tablet: "65px"
  section-mobile: "52px"
components:
  button-primary:
    backgroundColor: "{colors.mint}"
    textColor: "{colors.ink}"
    typography: "{typography.action-label}"
    rounded: "{rounded.action}"
    padding: "12px 23px"
  button-primary-hover:
    backgroundColor: "{colors.primary-hover}"
  walkthrough:
    backgroundColor: "#19332f"
    textColor: "{colors.paper}"
    rounded: "{rounded.walkthrough}"
    padding: "23px 25px 18px"
  walkthrough-tab:
    backgroundColor: "transparent"
    textColor: "#bed0c6"
    rounded: "{rounded.control}"
    padding: "6px"
  walkthrough-tab-selected:
    backgroundColor: "{colors.mint}"
    textColor: "{colors.ink}"
    rounded: "{rounded.control}"
  code-block:
    backgroundColor: "#17332c"
    textColor: "#e0f3d4"
    rounded: "{rounded.code}"
    padding: "25px"
---

# Design System: AIdevops

## Overview

**Creative North Star: "Civic wayfinding"**

Clear routes, visible boundaries, and calm operational detail define this system.
Evergreen establishes the entry and host authority; pale green marks the next
useful action. Open editorial sections make the mechanism readable without
presenting the introduction as a hosted deployment dashboard.

Local sealed artifacts, host-owned authorization, and durable rollout evidence
remain visually distinct. Diagrams explain those relationships through labels,
connecting lines, and paired generations. They illustrate the product; they do
not represent live host state.

**Key Characteristics:**

- Evergreen foundations and pale green actions.
- Broad reading areas with fine structural dividers.
- Compact, labelled mechanism diagrams.
- One locally hosted sans serif, with monospace reserved for commands and tools.

Source of truth: `site/styles.css`, `site/index.html`, and `site/main.js`.
This refresh preserves the selected direction (`seed:50631feb5669f8e5`).

## Colors

### Primary

- **Evergreen ink** (`ink`): opening, agent section, and text on light surfaces.
- **Pale green** (`mint`): primary actions, emphasized ownership, selected tabs,
  and the candidate generation. The source's `green` alias has the same value.
- **Lightened pale green** (`primary-hover`): primary action hover feedback.

### Secondary

- **Generation blue** (`blue`): previous HTTP generation labels and traffic marker.

### Neutral

- **Paper** (`paper`): main reading surface and primary text on evergreen.
- **Operations wash** (`operations`): the operational capability band.
- **Muted evergreen text** (`muted-ink`): explanations on light surfaces.
- **Muted pale text** (`muted`): supporting labels on dark surfaces.
- **Divider** (`line`): light-surface workflow rows, evidence, and footer.
- **Focus green** (`focus`): keyboard outlines on light surfaces; evergreen
  sections use pale green instead.

**The Labelled State Rule.** Pair generation color with names, status badges,
and explanatory text so color never carries the operational meaning alone.

## Typography

Archivo is locally hosted as a variable WOFF2 with its OFL license. Its fallback
is Helvetica Neue, then sans serif. Commands and tool names use the system
monospace stack. Use the hierarchy in the frontmatter; smaller labels range
from (.75rem) to (.9375rem). Headings use balanced wrapping. The opening copy
has a reading measure (43ch), workflow copy (53ch), and capability copy (58ch).

Display type becomes (3.6rem) at 1100px and below;
`clamp(3.35rem, 8.2vw, 4.6rem)` at 820px and below; and
`clamp(2.65rem, 10vw, 3.35rem)` with line height (1.08) at 520px and below.
Mobile section headings use (2.2rem). Display tracking is no tighter than
(-0.04em).

## Layout

The shared container caps at (1280px), with (56px) minimum side gutters on
large screens. Gutters become (36px) at 1100px and below, then (20px) at 520px
and below. Standard section spacing follows the frontmatter's desktop,
tablet, and mobile values. The compact principle band uses block padding
(24px/31px) on desktop and (26px/26px) on mobile.

The desktop opening pairs the promise and guide path with the mechanism
walkthrough (1.05fr / 1fr, 72px gap). Its gap becomes (100px) at 1500px and
above, then (36px) at 1100px and below. At 820px and below, page grids become
one column and the walkthrough caps at (580px). Its generation columns remain
paired to preserve the release comparison.

Workflow rows align a numbered marker, explanation, and command on desktop.
At 820px and below the command sits under its explanation. Setup code scrolls
within its block; workflow commands wrap. Long commands must not widen the page.

## Elevation & Depth

The system has no box shadows, gradients, or blur. Tonal surfaces, fine borders,
whitespace, and connector lines establish grouping. The walkthrough is enclosed;
document sections remain open rather than becoming a repeated card grid.

## Shapes

Use compact corners for tags and controls, modestly rounded actions and code
blocks, and the larger walkthrough enclosure. Workflow numbers and the traffic
marker are circular. Dividers and diagram connectors are thin (1px). Generation
panels use corners (7px) locally; this is not an additional shared radius token.

## Components

### Actions and navigation

Primary links have a minimum height (50px). Hover lightens the fill and lifts
the link (2px) over (.2s). Text links use underlines that thicken on hover.
The header pairs the mark and name with compact navigation; at 520px and below
only the source link remains. Keyboard focus uses an outline (3px, 5px offset),
pale green on evergreen and focus green on light surfaces.

The opening's **Try the example** action moves to the setup section, which links
to **Follow the deployment guide**. Documentation and source links are ordinary
navigation without simulated operational feedback.

### Release-path walkthrough

The signature diagram places the local project above the host-policy boundary,
then shows previous and candidate HTTP generations. Tabs are **Authorize →
Stage → Switch & verify**. Authorization precedes candidate startup. Staging
checks readiness and declared contracts; route changes and verification precede
retirement. The failure control shows a failed rollout with a verified return
to blue. The amber candidate badge reads **Failed** and the live panel explains
what happened. The control can switch back to the successful example.

Tabs use roving focus and Left/Right, Home, and End keys. The panel's accessible
label follows the selected tab. The traffic marker moves toward the candidate
only in the final stage, over (.7s) with `cubic-bezier(.16,1,.3,1)`. Keep the
visible illustrative disclaimer: the interaction changes local explanatory state
and performs no remote operations.

### Commands and copy control

Workflow commands use pale tonal strips; setup commands use an evergreen code
block. The copy control appears only with clipboard support in a secure context.
Its polite live status reports success or a visible manual-copy fallback.
Reduced-motion preference removes transitions and animations and restores
immediate scrolling. Keep stage changes user initiated.

## Do's and Don'ts

### Do:

- **Do** use pale green for the useful next action and explicit selected state.
- **Do** preserve clear labels for local preparation, host authority, and observed outcomes.
- **Do** preserve visible focus and keyboard access when extending the walkthrough.
- **Do** let reading columns stack and contain command overflow on narrow screens.
- **Do** keep illustrative states visibly separate from real operational evidence.

### Don't:

- **Don't** communicate rollout state through generation color alone.
- **Don't** turn illustrative controls into remote execution controls.
- **Don't** add automatic motion or bypass reduced-motion preferences.
- **Don't** replace documented validation limits with unverified success claims.
