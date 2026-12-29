---
name: Nous dashboard and companion
description: The agent's mind made visible in plain language, on chart paper with white rounded cards and an Atlantic-blue rail.
colors:
  chart-paper: "#eef2f3"
  card-white: "#ffffff"
  wash: "#f4f7f8"
  rule: "#e3e9ec"
  ink: "#14202b"
  ink-muted: "#56687a"
  atlantic: "#12304f"
  atlantic-hover: "#1a3d62"
  link-blue: "#2346c8"
  link-wash: "#e6ecfb"
  field-rule: "#7a8896"
  control-rule: "#c9d4da"
  rail-ink: "#dbe6ef"
  rail-muted: "#9fb6c9"
  rail-waiting: "#c4b5fd"
  rail-unknown: "#f9a8d4"
  frame-conversation: "#55697a"
  frame-question: "#2346c8"
  frame-task: "#0b6e7a"
  frame-decision: "#7b3fa0"
  frame-debug: "#b4531c"
  frame-creative: "#a3266f"
  frame-initiation: "#8f5c0f"
  frame-other: "#14202b"
  status-ok-fill: "#2f8a4e"
  status-warn-fill: "#b7791f"
  status-error-fill: "#d2352b"
  ok-text: "#23703d"
  ok-tint: "#e3f2e8"
  warn-text: "#8a5a0e"
  warn-tint: "#f8efdc"
  error-text: "#b02a22"
  error-tint: "#fbe9e8"
  info-text: "#1b6a9c"
  info-tint: "#e3ecf3"
  waiting: "#7b3fa0"
  waiting-tint: "#efe3f6"
  unknown: "#a3266f"
  outcome-success: "#3f8772"
  ok-mark: "#21694b"
  warn-mark: "#b4771e"
  lane-memory: "#3a6ea5"
  lane-live: "#946213"
  lane-workspace: "#5f6b76"
  lane-acts: "#96406b"
  series-0: "#274455"
  series-1: "#1f5fa8"
  series-2: "#159a7a"
  series-3: "#a8408f"
  series-4: "#d0620d"
  series-5: "#7a8a1a"
  series-6: "#985c50"
  series-7: "#4f5f6f"
  series-8: "#1c2f55"
  series-9: "#0e7490"
  series-10: "#8b5cf6"
  series-11: "#6b7280"
  series-12: "#908870"
  series-13: "#7a3f3f"
  node-fact: "#159a7a"
  node-episode: "#1f5fa8"
  node-decision: "#802c66"
  node-procedure: "#d0620d"
  node-chunk: "#8b5cf6"
  node-other: "#4f5f6f"
typography:
  headline:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "30px"
    fontWeight: 650
    lineHeight: 1.15
    letterSpacing: "-0.022em"
  title-lg:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "1.0625rem"
    fontWeight: 650
    lineHeight: 1.2
  title:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 650
    lineHeight: 1.5
  figure:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "1.5rem"
    fontWeight: 700
    lineHeight: 1.2
    fontFeature: "'tnum'"
  figure-condensed:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 650
    lineHeight: 1.5
    fontFeature: "'tnum'"
    fontVariation: "'wdth' 82"
  body:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.875rem"
    fontWeight: 400
    lineHeight: 1.5
  body-reading:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.9375rem"
    fontWeight: 400
    lineHeight: 1.5
  data:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.8125rem"
    fontWeight: 400
    lineHeight: 1.35
    fontFeature: "'tnum'"
  label:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.75rem"
    fontWeight: 500
    lineHeight: 1.35
    letterSpacing: "0em"
  label-small:
    fontFamily: "Archivo, system-ui, sans-serif"
    fontSize: "0.6875rem"
    fontWeight: 600
    lineHeight: 1.5
    letterSpacing: "0em"
  mono:
    fontFamily: "Red Hat Mono, ui-monospace, monospace"
    fontSize: "0.8125rem"
    fontWeight: 500
    lineHeight: 1.5
  mono-block:
    fontFamily: "Red Hat Mono, ui-monospace, monospace"
    fontSize: "0.78125rem"
    fontWeight: 400
    lineHeight: 1.5
rounded:
  sm: "8px"
  nav: "10px"
  card-sm: "12px"
  card: "18px"
  pill: "999px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "20px"
  2xl: "24px"
components:
  button-primary:
    backgroundColor: "{colors.atlantic}"
    textColor: "{colors.card-white}"
    typography: "{typography.body}"
    rounded: "{rounded.pill}"
    padding: "0 16px"
    height: "36px"
  button-primary-hover:
    backgroundColor: "{colors.atlantic-hover}"
    textColor: "{colors.card-white}"
  button-outline:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink}"
    typography: "{typography.body}"
    rounded: "{rounded.pill}"
    padding: "0 16px"
    height: "36px"
  button-ghost:
    backgroundColor: "transparent"
    textColor: "{colors.ink}"
    rounded: "{rounded.pill}"
  button-ghost-hover:
    backgroundColor: "{colors.wash}"
    textColor: "{colors.ink}"
  card:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.card}"
    padding: "18px 20px 12px"
  stat-tile:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink}"
    typography: "{typography.figure}"
    rounded: "{rounded.card-sm}"
    padding: "16px"
  stat-tile-flat:
    backgroundColor: "{colors.wash}"
    textColor: "{colors.ink}"
    typography: "{typography.figure}"
    rounded: "{rounded.card-sm}"
    padding: "16px"
  status-pill-neutral:
    backgroundColor: "{colors.wash}"
    textColor: "{colors.ink-muted}"
    typography: "{typography.label}"
    rounded: "{rounded.pill}"
    padding: "0 8px"
    height: "20px"
  status-pill-ok:
    backgroundColor: "{colors.ok-tint}"
    textColor: "{colors.ok-text}"
    typography: "{typography.label}"
    rounded: "{rounded.pill}"
    padding: "0 8px"
    height: "20px"
  status-pill-warn:
    backgroundColor: "{colors.warn-tint}"
    textColor: "{colors.warn-text}"
    typography: "{typography.label}"
    rounded: "{rounded.pill}"
    padding: "0 8px"
    height: "20px"
  status-pill-error:
    backgroundColor: "{colors.error-tint}"
    textColor: "{colors.error-text}"
    typography: "{typography.label}"
    rounded: "{rounded.pill}"
    padding: "0 8px"
    height: "20px"
  status-pill-info:
    backgroundColor: "{colors.info-tint}"
    textColor: "{colors.info-text}"
    typography: "{typography.label}"
    rounded: "{rounded.pill}"
    padding: "0 8px"
    height: "20px"
  nav-link:
    backgroundColor: "{colors.atlantic}"
    textColor: "{colors.rail-ink}"
    typography: "{typography.body}"
    rounded: "{rounded.nav}"
    padding: "8px 12px"
  nav-link-hover:
    backgroundColor: "{colors.atlantic-hover}"
    textColor: "{colors.rail-ink}"
  nav-link-active:
    backgroundColor: "{colors.chart-paper}"
    textColor: "{colors.ink}"
    rounded: "{rounded.nav}"
  tab:
    backgroundColor: "transparent"
    textColor: "{colors.ink-muted}"
    typography: "{typography.body}"
    rounded: "{rounded.pill}"
    padding: "8px 14px"
  tab-selected:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.pill}"
    padding: "8px 14px"
  table-cell:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink}"
    typography: "{typography.data}"
    padding: "7px 12px"
  table-header:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink-muted}"
    typography: "{typography.label}"
    padding: "7px 12px"
  code-block:
    backgroundColor: "{colors.wash}"
    textColor: "{colors.ink}"
    typography: "{typography.mono-block}"
    rounded: "{rounded.sm}"
    padding: "5px 10px"
  field:
    backgroundColor: "{colors.card-white}"
    textColor: "{colors.ink}"
    rounded: "{rounded.sm}"
    padding: "7px 10px"
    height: "44px"
---

# Design System: Nous dashboard and companion

## Overview

**Creative North Star: "The Agent's Mind, Visible"**

Three surfaces share one world. The dashboard is a nineteen-screen reading room for one expert reader; the companion is a phone-first column of cards the agent composes; the Android app shows the same cards on a phone. All sit on a cool chart-paper ground with white rounded cards, deep Atlantic-blue navigation, and dark ink. The dashboard uses these colours throughout. The web companion and Android app also have a dark appearance. The last section, [Android app](#android-app), says what else differs there.

Meaning is carried by plain words and colour. A turn is tinted with the colour of the frame the agent was in, the frame is named in a word, and a frame change is said in one sentence with its reason. A status is a word in a tinted pill. Nothing is encoded in an invented symbol. The app icon is the one picture: a capital N whose right leg is an amber bookmark ribbon, chosen by the owner on 2026-12-22.

The finish is smooth and rounded: pill controls, soft single shadows, round handles and dots. Dense data stays dense inside that finish: tables keep 13px text in rows of about 32px, numbers align in tabular figures, and the Overview keeps its timeline compact, below the cards that say what needs the reader.

**Key Characteristics:**
- Chart-paper ground, white cards at an 18px radius with one soft shadow, Atlantic-blue rail.
- One colour per cognitive frame, shown as a 7% tint and as the frame's word.
- Status as a word in a tinted pill; a status colour never stands alone.
- Two typefaces: Archivo for everything read, Red Hat Mono for code and tool input and output.
- Dense tables and compact charts inside rounded cards.
- Every colour is a token, and guard tests in the source tree pin the rules.

## Colors

A cool, low-chroma paper and ink, one deep navy for structure and action, and small amounts of saturated colour that each mean one thing.

### Primary
- **Atlantic Blue** (`atlantic`, #12304f): the rail (the dashboard sidebar, its mobile header and drawer, the companion's top bar) and every filled action. White text sits on it. Its hover is **Atlantic Lift** (`atlantic-hover`), which is also the rail's hovered item.
- **Rail Ink** (`rail-ink`) and **Rail Mute** (`rail-muted`): item text and group headings on the rail. The current item is a chart-paper pill with ink text.

### Secondary
- **Link Blue** (`link-blue`, #2346c8): links, the focus ring on paper, and the question frame. It fills nothing but the skip link. **Link Wash** (`link-wash`) is its pale tint.

### Tertiary
- **Frame colours** (`frame-conversation`, `frame-question`, `frame-task`, `frame-decision`, `frame-debug`, `frame-creative`, `frame-initiation`): one per cognitive frame. `frame-other` is the neutral ink for a frame id outside the seven, so it never passes for conversation.
- **Status fills** (`status-ok-fill`, `status-warn-fill`, `status-error-fill`): marks only, such as a dot, a bar, or the underline below a timeline bar.
- **Status text and tints** (`ok-text` on `ok-tint`, `warn-text` on `warn-tint`, `error-text` on `error-tint`, `info-text` on `info-tint`): the pill pairs. `waiting` and `unknown` mark the two things that need the owner (a question waiting, a send in doubt); on the rail they lighten to `rail-waiting` and `rail-unknown`.
- **Categorical families**: chart series (`series-0` to `series-13`; `series-0` is the mark of a one-series chart), graph node types (`node-*`), tool lanes (`lane-*`), and, in the stylesheet only, relation types, retrieval dispositions and the context sections of a model call. Task statuses and outcomes have their own text tones and marks there too. The stylesheet `dashboard-app/src/app.css` is the authority for the families not listed in the frontmatter.
- **Companion marks** (`ok-mark`, `warn-mark`): a status tone drawn as a chart line, swatch or meter band in the companion, tuned to stay apart under red-green colour blindness.

### Neutral
- **Chart Paper** (`chart-paper`, #eef2f3): the page ground on all three surfaces.
- **Card White** (`card-white`): cards, fields, the selected pill.
- **Wash** (`wash`): hovered rows, flat tiles inside a card, code and result blocks, the track behind a pill group.
- **Rule** (`rule`): 1px row dividers, chart grids, tracks.
- **Ink** (`ink`, #14202b) and **Muted Ink** (`ink-muted`, #56687a): text and secondary text.
- **Field Rule** (`field-rule`): the boundary of a text field, 3:1 on the card and the page. **Control Rule** (`control-rule`): the border of a companion default button.

### Named Rules
**The Frame Colour Rule.** The frame tokens are read by the Work trace and the Overview timeline only: as the 7% tint of a turn's frame column, as the colour of the frame's word, as the key dots, as the timeline bars, and as the short bar between two turns that runs from the old frame's colour to the new one. Screens whose data records no frame stay untinted.

**The Word With Colour Rule.** A status is never colour alone. A word says the state, and the colour agrees with it.

**The Marks And Text Rule.** A status fill is a mark; status text uses the text tone on its tint. `hexGuard.test.ts` fails a component that sets a status fill as a text colour.

**The Atlantic Action Rule.** By day, every filled action is Atlantic Blue. In the dark, use the filled button and text pair in the dark table below. The saturated blue is left to links, focus and the question frame.

**The Separate Families Rule.** No chart series, graph node, relation or retrieval disposition colour is a frame colour or an ok, warn or error fill or text tone, and each stays a measured distance from those status tones. `tokens.test.ts` pins this, with the contrast of each colour on the surfaces it is drawn on and the distance between colours one chart draws together under normal vision, protanopia and deuteranopia.

**The Tokens Only Rule.** No colour literal, named colour or palette utility class appears in a component. `hexGuard.test.ts` enforces it, `tokenUse.test.ts` checks that every token read is declared and every token declared is read, and `oldPalette.test.ts` and `flipResidue.test.ts` keep the retired dark palette and its switch out.

## Typography

**Display Font:** Archivo (with system-ui, sans-serif)
**Body Font:** Archivo (with system-ui, sans-serif)
**Label/Mono Font:** Red Hat Mono (with ui-monospace, monospace)

**Character:** One grotesque with a width axis does all the reading, set a little tight at title size and condensed for figures; a quiet mono marks what the machine wrote. Both faces load from Google Fonts.

### Hierarchy
- **Headline** (650, 30px, 1.15, -0.022em): the page title, one per screen.
- **Title large** (650, 1.0625rem, 1.2): a group heading between card rows, and the frame's name in a trace column.
- **Title** (650, 0.9375rem): a card's heading.
- **Figure** (700, 1.5rem, 1.2, tabular): the value of a stat tile.
- **Figure condensed** (650, 0.9375rem, Archivo at 82% width, tabular): readouts, durations, table totals, hour labels.
- **Body** (400, 0.875rem, 1.5): prose in cards. **Body reading** (0.9375rem, at most 72ch) is the size of a message, a tool-call reason and a reply in the trace; the companion's body is 15px.
- **Data** (400, 0.8125rem, 1.35, tabular): table cells, chips, meta pills.
- **Label** (500 to 600, 0.75rem, no tracking, sentence case): table headers, tile labels, pills, chart text. **Label small** (600, 0.6875rem): rail group headings and count badges.
- **Mono** (500, 0.8125rem) for a tool's name; **Mono block** (400, 0.78125rem, 1.5) for tool input and output.

### Named Rules
**The Two Faces Rule.** Archivo and Red Hat Mono are the only faces of this world. Mono is for code, ids, and tool input and output, never for figures or labels.

**The Tabular Figures Rule.** The body sets tabular figures, so numbers align wherever they stack. A number column is right-aligned.

**The Sentence Case Rule.** Labels, headers and headings are sentence case. Labels carry no letter-spacing, and there are no tracked capitals.

**The One Timestamp Rule.** A timestamp reads "Nov 10 09:31 UTC": absolute, UTC, no seconds. Its day form is "Nov 10", a chart's hour is "Nov 10 15:00", and a heading's day is "10 November". Browser-locale dates and hand-cut date strings are refused by `timeFormat.test.ts`, which holds the `handMadeDates` check. A relative age ("2h ago") may follow the absolute time, and a turn in the trace shows its clock time alone ("09:31:07", UTC). A row under a heading that names its day shows its clock time ("09:31 UTC", `fmtClockUtc`). The exception: a sentence on a companion card shows the reader's own local time, with no zone name and the month in the language of the device ("You can answer until Nov 10 04:31."). The card sends the time as a value (`local_time` in `nous/a2ui/dsl.py`), and the web page or the phone app writes it.

## Layout

**Dashboard.** A fixed 220px rail on the left and one scrolling column of cards on the paper, padded 24px. Cards sit 16px to 20px apart; inside a card, rows are separated by 1px rules, not by boxes. The spacing rhythm is 4, 8, 12, 16, 20 and 24px.

**The page header** has one order on every screen: the sub-navigation (when the screen has sub views) above the title; the title block on the left; "updated" and then Refresh at the right. The header wraps, so on a phone the pair drops under the title. `headerOrder.test.ts` pins it.

**Overview** opens with three cards (Needs you, Today so far, Health) and puts the day's timeline below them, compact: the timeline never leads the page.

**Tiles** fill equal columns: all in one row up to five, then rows as even as they go, so no tile is left alone on a row. Tiles inside a card are flat.

**The Work trace** gives each turn a 168px frame column beside its rows; a 300px card beside the trace drops below it at 1180px.

**Phone width.** At 768px and below the rail becomes a 52px Atlantic top bar with a drawer (at most 280px or 85% of the width), and sub-navigation links and filter pills grow to 44px tall. At 640px and below: list tables stack into bordered rows of label and value; wide numeric tables scroll in their own box with the first column fixed and a fade on the right edge; tiles go two up and an odd last tile spans the row; the frame column lies flat above its rows. `phoneTables.test.ts` pins the table and tile behaviour.

**Companion.** The feed and chat use one column up to 720px wide, with 16px between cards. An open card can use up to 1120px for tables and groups. Keep paragraphs and lists within 640px. The Atlantic top bar stays in place while the page scrolls. With more than one live surface there is a list of them: under 900px a drawer (at most 280px or 85% of the width) opened by the word Menu in the bar (the page behind it is inert until it closes), and from 900px a permanent 240px Atlantic sidebar under the bar (900px, not the dashboard's 768px, so the reading column beside it is never under 660px). The first screen shows what Nous raised in full and the composed apps as one card of rows; a lone surface is shown in full. Every control is at least 44px tall.

### Named Rules
**The Dense Stays Dense Rule.** The shared table is 13px text in rows of about 32px. Rounding the cards does not loosen the data inside them.

**The Compact Timeline Rule.** The Overview timeline is compact and sits below the Needs you, Today so far and Health cards. It never leads the page.

## Elevation & Depth

Depth is one soft, cool-tinted shadow under white cards on the paper, and tonal layering inside them. There are two elevation shadows in the system, and nothing blurs or stacks.

### Shadow Vocabulary
- **Card** (`box-shadow: 0 1px 2px rgba(18, 48, 79, 0.06), 0 6px 20px rgba(18, 48, 79, 0.07)`): every card on the paper, stat tiles on the paper, the meta pills under a title, and an outline button on hover.
- **Raised pill** (`box-shadow: 0 1px 3px rgba(18, 48, 79, 0.12)`): the selected option of a pill group.

### Named Rules
**The No Shadow On Shadow Rule.** A tile or card inside a card is a flat wash at the 12px radius, never a second shadow.

**The Plain Scrim Rule.** A sheet's backdrop is a flat scrim with no blur (`browserSurfaces.test.ts`).

## Shapes

Everything is rounded, on a short scale. Cards are 18px. Nested cards, tiles, a turn's frame column and stacked table rows are 12px. Fields, code and result blocks and notices are 8px; a rail item is 10px. Controls, tabs, chips and status pills are full pills. Dots, the replay handle and legend marks are circles. Chart bars have a 4px radius and no outline; chart lines in the companion are 2px with round ends.

Cards have no visible border; the shadow separates them from the paper. Borders are 1px rules in the rule colour, and a text field's boundary is the darker field rule. A callout or alert is a tinted block at the world's radius; no block carries a coloured side stripe (`stripes.test.ts`). The only side borders wider than 1px are neutral 2px axes that a timeline's dots or a tree's branches sit on.

## Components

### Buttons
Calm pills; one filled colour.
- **Shape:** full pill (999px). Dashboard heights are 24, 28, 32 and 36px; the page-header button is 36px with 16px side padding and grows to 44px at phone width. Companion buttons are at least 44px tall.
- **Primary:** Atlantic Blue with white text, 14px medium. Used for the action that changes something (an answer, an acknowledgement, a confirmed choice). On hover the companion button takes Atlantic Lift and the dashboard button drops to 90% strength.
- **Outline:** white with a 1px rule border and ink text; hover darkens the border and adds the card shadow. Refresh in the page header is this variant.
- **Ghost:** no fill; a wash on hover. **Destructive:** the error tint with error text, not a red fill.
- **Focus:** a 2px ring, offset 2px: Link Blue on the dashboard's paper, Atlantic in the companion, white on the rail. Disabled is 50% opacity.

### Status pills and badges
- **Style:** 20px high, 8px side padding, 12px medium text, full pill, a tint and its text, no outline. Variants: ok, warn, error, info, neutral, and wait (the waiting tint) for what waits for the owner's answer on the Teams screen.
- **Rule:** the pill always holds the word for the state. The Badge component and the `status-pill` class draw the same pill.

### Cards and tiles
- **Card:** white, 18px radius, the card shadow, no border, padding about 18px by 20px. A heading at Title size, then rows divided by 1px rules.
- **Stat tile:** 12px radius, 16px padding; the figure, then a 12px label, then an optional 12px note. On the paper it is white with the card shadow; inside a card it is a flat wash.
- **Meta pills:** the facts under a page title (counts, the time) are small white pills with the card shadow; an error or gated count takes its status tint.

### Inputs and fields
- **Text field:** white, 1px field-rule border, 8px radius; focus is a 2px ring. In the companion it is at least 44px tall and its placeholder is muted ink. A search box or select that sits in a filter row is a full pill, like the controls beside it.
- **Select:** the native arrow is replaced by one drawn from tokens. **Checkbox, radio and range slider:** the Atlantic accent colour.
- **Choice picker (companion):** each option is a bordered 12px card; the chosen one takes an Atlantic outline and a pale wash. As chips, the chosen chip is Atlantic with a white word.

### Navigation
- **Rail:** Atlantic ground, the product name at 21px bold, groups under 11px headings that are text, not links. An item is 14px medium on a 10px radius; hover lifts the ground; the current item is a chart-paper pill with ink text at weight 600. A count that needs the owner is a small round badge, and the count is part of the link's accessible name.
- **Dashboard sub-navigation and pill groups:** plain muted words; hover is a wash; the selected one is the white raised pill with ink text at weight 600. A pill group that sits on a white card gets a wash track so the white pill shows. `selectedPill.test.ts` pins the treatment on the sub-navigation, the Work filters, the shared filter bar, Retrieval's filters and the companion's use of its own selection tokens.
- **Icons:** the menu, close and disclosure controls are small inline line drawings with accessible names. They are affordances, not carriers of meaning.

### Data table
- **Style:** 13px cells with 7px by 12px padding and a 1px rule under each row; 12px semibold muted headers in sentence case; a wash on the hovered row. Number columns are right-aligned in tabular figures and time columns never wrap.
- **Detail:** an expandable row has a real button with a chevron that turns when open.
- **Phone:** see Layout.

### Frame column and frame-change sentence (signature)
Each turn in the Work trace is a row of two parts. The left column (168px, 12px radius) is tinted with 7% of the turn's frame colour and holds the time, the frame's name in the frame colour, how it was chosen, the turn's numbers, and the critic's verdict as a small pill. The right part lists the message, each tool call (lane, the reason first, the tool's name in mono, its status, its duration, and the result in a soft mono block), and the reply. Between two turns whose frames differ, one sentence says the change and why, beside a short bar that runs from the old frame's colour to the new one. A missing frame reads "No frame recorded"; a missing reason reads "reason not recorded". Nothing is hidden or faked: it is marked.

### Replay control
One range control per screen steps through the loaded turns or the day. The track is a 4px rule; the handle is an 18px Atlantic circle with a white ring; the readout beside it is a condensed figure. On the trace the control is sticky, and the turn it points at takes a wash on its rows only, never under the frame tint.

### Day timeline
A compact plot of the day's turns in labelled lanes, each turn a small rounded bar in its frame colour, with a red or amber underline for an error or a gated call and a legend that names every colour in words. Hours run along the bottom in condensed figures; the part of the day that has not happened is a wash labelled "not yet".

### Sleep journal
The Consolidation screen. A compact chart draws the newest sleeps as one bar each, oldest first: what a sleep gained above a baseline and what it removed below it (facts, graph links), or its duration, chosen by a pill group on a wash track. Each side is drawn to its own largest value, printed at its end of the scale, and a readout above the plot says the pointed bar in words. Below it, sleeps sit under their day ("13 November"), each a row of its clock time, its duration (or its state as a word in a pill) and one sentence of what it changed. A row opens in place into its report: sections divided by rules (learned, updated, merged, contradictions resolved, retired as stale), each with its count and the phase and operation names in mono, then the graph and housekeeping counters in plain words beside their real names, then the raw record behind a disclosure. A change is laid out as the trace lays out a turn: what it is about on the left, what was written on the right, with the texts it replaced under a 1px rule. Nothing recorded is hidden, and what the record does not keep is said in words.

### Server list and pane
The Integrations screen. A 272px card on the left lists the MCP servers, each a link: the server's name, how many of its tools are allowed ("10 of 237 allowed") and its state as a word in a pill. The one shown takes a chart-paper fill at the 8px radius, the page's echo of the rail's current item; hover is a wash. "Add server" is an outline pill at the top of the list. The list stays in view while the pane scrolls. The pane beside it shows one server (a card of its settings, then a card of its tools) or the form that adds one, and each has its own address, so a server can be linked to. A tool is one line of about 40px while its name fits: a chevron and its name in mono, its state as a pill, and its one control at the right; a longer name wraps inside its own space (after an underscore, a hyphen or a dot first), and a tool that is skipped or blocked says why on a second line, whole. The line opens in place to what the server wrote about the tool (the name the agent is offered, the description whole, the schema behind a disclosure). From nine tools up, a pill search field and an All, Allowed, Not allowed pill group on a wash track sit beside the heading, and a line says how many are shown. At 1040px and below there is one column: the list is the screen until something is picked, then the pane alone under an "All servers" link.

### Charts
Chart text is 12px Archivo in muted ink on a rule-coloured grid. Legends are 8px dots beside words. Bars are rounded and unoutlined. Day and hour labels stay level and skip rather than tilt. Canvas charts resolve their colours from the same tokens as the page.

Companion plots share the card renderers. Put the unit on the axis and describe the readings in one sentence for a screen reader. A chat plot uses up to 560px of the reply, with a 120px plot on a narrow screen and 160px otherwise. Give each line its own colour and stroke pattern, matched by a named legend for multiple series. Show up to three local dates. Touch, drag or arrow keys place a rule on a reading and show the values below it. Vertical swipes still scroll the page. Chat bars show signed values. Columns extend from zero in either direction. When a column would have less than 56px, switch to horizontal rows that show magnitude and mark negative values with diagonal hatching.

The Graph screen draws memory as one mass in three dimensions (`lib/viz/BrainGraph.svelte`, on 3d-force-graph, loaded only on that screen): memories are bodies in their `--gv-*` type colour, sized by their links and paler with age; links are thin curved fibres in `--gv-other` that fade with distance into the card's surface. A tapped memory sends activation along its links, one step and then a second: small ink (`--text`) marks travel them, and those links take their `--rel-*` relation colour. Memory text appears as a hover label and in the detail sheet, never drawn on the canvas.

### Companion
- **Top bar:** Atlantic, with the product name and the connection state as a word on a light pill. At 900px and above, keep the name and Appearance at the same insets on every page, including when the card list is visible. In the Appearance menu, arrows apply a choice and keep the menu open. Enter, Space, a click or Escape closes the menu and returns focus to Appearance. A click outside closes it too. At 390px keep the bar on one line at normal text size. Allow wrapping with large text. On a phone with a list, Menu sits first, with the number of surfaces Nous raised as a round badge, and an open surface's name takes the product name's place.
- **Surface list:** the rail's treatment: Home, then "From Nous" and "Apps" under 11px headings, 14px medium items on a 10px radius, hover lifts the ground, and the current one has a quiet blue ground. "Close all apps" sits at the foot; armed, it turns to the light pill and its words change.
- **Surface:** In the feed or chat, keep the card frame with its 18px radius, shadow and padding. Open a card on its own without that frame. Keep the ground of a named theme. Nested cards and evidence tiles use a wash at 12px with no shadow. In light mode, give StatTiles and ScoreCards a thin border in the rule colour. Give four tiles equal heights and fit them in two equal columns or four across.
- **Work on a card** stays in a sticky bar inside its lower edge. Leave room to scroll the footer above it. In chat, clear the composer and keep dialogs in front. The header keeps the last update time. In lists, show just the small sign and “Nous is working” when the card is known to be busy.
- **Working bar** uses `--rail`, the 44px chat sign, a semibold action in `--rail-focus`, a step in `--rail-ink` and tabular elapsed time in `--rail-focus`. Sweep a 3px `--sign-amber` line without implying a percentage. With reduced motion hold the sign and line still. Announce the start and outcome once each. Keep the seconds silent.
- **Card outcome** returns to `--surface` and `--text` with a still sign. Show “Updated” with the action and duration for four seconds. Keep a failure reason or “No update came” until the next action or a press on **Close** (44px high). Sections use `--dim-opacity` while work runs. It stays at 1 on the default paper for contrast and falls to 0.72 in the older themes.
- **Tabs:** Use a quiet blue ground for the selected tab, place, Earlier filter and conversation. In dark mode outline the selected place, filter and update with a thin accent line. Keep a named card's own tab style.
- **Chat:** With chat on, Cards, Chat and Updates stay in the bar. On phones they take the place of the product name. The owner's messages are white cards at the right, at most 85% of the column; what Nous says is set on the page itself at a reading measure, so a card it shows is never a card inside a card. New chat clears the reading area. Earlier opens a dated list beside a read-only conversation on a wide screen. On a phone, Back returns through the list to chat. The message field stays at the foot of the page with one filled button, Send or Stop, in one width; while there is a draft and a reply runs, a quiet Stop stands beside Send; a state is a word in the line under the field or under the message. One 44px line below the reply holds the 40px working sign, the running step in bold, total time in tabular figures and Details. On a narrow line stack the time under the words beside the sign, with Details on the right. Keep the same height as steps change and truncate the words with an ellipsis. Before the first step, show the activity word and omit Details. Between steps, show “Nous is working”. After a minute in a step, add “This step is taking long.” on that line or just below. Its picture follows the running step: a magnifying glass over lines for a search or memory, a marker going down a page for a page, the browser or a file, a cursor for a command, growing bars for a chart, lines filling in for a card and while the reply is written, and the N with its moving ribbon for everything else. The words beside it say the same, so it is hidden from a screen reader. A finished reply shows a summary with the still N, 24px, before it. The newest reply always ends with that N, also without steps (then beside its time) and when it failed or was stopped, until the owner's next message. The sign shrinks from 40px to it in 0.2s, from the same left edge on the same centre line. Details opens one independently scrolling panel for the reply. Use the reserved 420px space beside the chat, a 420px sheet from the right when space is limited, and a full-width sheet at 720px or less. In Earlier use the sheet at every width to preserve the conversation list and reader. Keep the heading and Close in view. Under “What Nous is doing”, show the live picture and all steps in order, with the running reason, duration bars, times and saved pictures. Name failures in critical ink. On completion, keep the panel open, change the heading to “What Nous did” and add thinking and writing time. Chat tables use the 13px table style and scroll sideways in their own named, keyboard-accessible box. A chart sits directly in the reply under its title. Show numbers opens the data as a table. If the chart has no drawable readings, show the table immediately.
- **Updates** starts with All, Checks, Tasks and Goals. The selected filter and report row use the quiet blue of the owner's words. Each group of rows shares one surface with fine rules. Put “Needs a look” before the days when there are unread or current-day items marked for attention. Keep each visible row in its group while reading and put new arrivals in their own groups. Show Mark all as read only under All. Announce success and move focus to the Updates heading. From 900px the list and reader scroll separately, with a quiet prompt until a report opens. Below that width Back to updates returns to the list.
- **Copy reply** shares the quiet line under finished replies with Details or the time. It keeps a 44px touch target, announces success once and selects the plain words below the line when clipboard access fails.
- **Read aloud** stands beside Copy reply in the same look and size, and wraps under it on a narrow line. While it reads the word is Stop in the same width, so Details stays in place. When it cannot read, one plain sentence stands below the line until the next press.
- **Text blocks, code and quotes in the chat:** both stand on the wash (`surface-hover`) at the reply width, with a 12px radius, 16px inside and no border, as in the app. Words to use elsewhere, such as a drafted message, keep the reply's own font; code is mono. Long lines wrap, except where the content is aligned (a table, a drawing): that scrolls sideways. Both have the word Copy in a row of their own above the content, at the right, at least 44px tall; code names its language at the left of that row. Copy is dimmed while its block is still being written. After a press the word is Copied for 2 seconds in the same width. Where the browser gives no clipboard, the text is selected and the row says so. A quote is indented behind a 2px line in the control border colour, in muted ink, without a card or an accent. On a card `>` stays as written, since it can be a limit there.
- **Attaching a file**. Put Attach beside Send. Show each selection above the field with the name, type, size and progress. Keep Remove available while uploading and Try again beside a failed file. Once sent, align the owner's pictures and files with their words on the right.
- **Quick questions** use the page ground, a 1px border matching the button outlines, the usual card radius and no shadow. A muted “Quick question” sits above the title. The form is up to 28rem wide with full-width labelled fields and a row of equally weighted outline buttons that wraps. Every control has a 44px target. Keep the form visible during a retry. After an answer or expiry, retain the question and put the status directly below it.
- **Web pictures and videos** keep the title on the page above a single control that names the host. Show a local preview when available and a compact host button when missing. Ask separately for each item on each visit before contacting an outside site. Open pictures in the large viewer and keep videos in the reply. Offer a link to the original.
- **Chat attachments** sit on the page at the reply width, up to 320px high. Reserve space before loading and keep the whole picture visible at or below its own size. A tap opens the picture on a dark ground with its name, Save and Close; there a press on a picture that had to be made smaller shows it in its own size, to be scrolled, and the next press fits it again. Videos and audio use the browser controls and wait for Play. Put the caption below the picture, video or audio. A file row keeps the end of the name visible, type and size below, and Save at the right. Give each action at least 44px.
- **Nous's browser** and **Nous's computer** show the page or the screen it uses, for watching only; a screen is shown whole, and stays between its steps while Nous thinks. Below the progress line, use 16:10, for a computer the shape of its screen (16:9 until the first picture tells), up to 280px wide, its place kept from the start of the step, "What Nous sees now" below. Where 420px fit beside the chat it stands there instead, with its name, the step’s reason, Hide and Details. When Updates takes that room, use the small picture below the line. Opening Details moves that picture into the panel. An open panel for another reply takes priority. The chat keeps that room free at the right all the time, so nothing moves when it opens. It never takes the focus and goes 3 seconds after the last browser step. The old picture stays until the new one has loaded, then a fade of 0.2 seconds, none with reduced motion. A press opens the large view of the attachments with Previous and Next. Afterwards "Show 8 pictures" stands at the step.
- **Legacy themes:** the companion also carries six legacy themes kept unchanged (`nous-dark`, `alpine-dusk`, `harbor`, `paper`, `signal`, `report`). They are not part of this world, and nothing in this document describes them.
- **Parity:** the companion keeps its own stylesheet; `companionParity.test.ts` fails when a value it shares with the dashboard drifts.

### Motion
State changes take 0.2s on a decelerating curve (`cubic-bezier(0.16, 1, 0.3, 1)`): a hover fill, a chevron's turn, a replayed bar's fade. Nothing moves to decorate. The one standing exception is the Graph screen: its three-dimensional memory graph turns slowly, because the turn is what makes its depth readable; the turn has its own switch, holds still under a mouse pointer, and is off under reduced motion. The only loops are small waiting signs, such as the pulse of the "loading" word and the chat's working sign. The working sign moves because a reply can take minutes, and its picture shows at a glance that work goes on and of what kind; it is the only thing that moves beside a reply, so the dot of the running step is still. One picture fades into the next in 0.2s at the same size and stands at least 0.6s, so a short step does not flicker; the sign rests while it is out of view or the page is hidden. Reduced motion turns every transition off and stops every loop.

## Do's and Don'ts

### Do:
- **Do** say a state in a word and let the colour agree: "Waiting", "Clear", "4 errors".
- **Do** read every colour from a token, and add a new one to the stylesheet with its contrast and distance pinned in `tokens.test.ts`.
- **Do** use the white raised pill for the selected option of any switch, segmented control or filter group.
- **Do** keep the page header in its one order: sub-navigation, title, then "updated" and Refresh at the right.
- **Do** print a timestamp as "Nov 10 09:31 UTC", through the shared formatters.
- **Do** keep tables at 13px in rows of about 32px, with numbers right-aligned in tabular figures.
- **Do** set figures in condensed Archivo and tool input and output in Red Hat Mono.
- **Do** put a tile or card that sits inside a card on a flat wash at the 12px radius.
- **Do** make every companion control at least 44px tall, and stack list tables at phone width while wide numeric tables scroll with a fixed first column and an edge fade.
- **Do** mark what is missing in words ("No frame recorded", "not yet") rather than leaving it out.

### Don't:
- **Don't** invent a symbol or use a glyph to carry meaning: no arrows, geometric shapes, dingbats or emoji in what a screen shows. `glyphs.test.ts` fails them; punctuation such as the middle dot, dashes and the ellipsis stays.
- **Don't** show a status by colour alone.
- **Don't** read a frame token outside the Work trace and the Overview timeline, or tint a screen whose data records no frame.
- **Don't** reuse a frame colour or an ok, warn or error tone for a chart series, a graph node type, a relation or a retrieval disposition.
- **Don't** fill a control with the saturated blue; filled actions are Atlantic.
- **Don't** set a status fill as a text colour; use the text tone on its tint.
- **Don't** write a colour literal, a named colour or a palette utility class in a component.
- **Don't** bring back the dashboard look switch or a value from its retired dark palette.
- **Don't** put a coloured side stripe on a callout, alert or list row.
- **Don't** set labels in tracked capitals or Title Case.
- **Don't** let the Overview timeline lead or dominate its page.
- **Don't** format a date with the browser's locale or local-time getters, or print a cut ISO date.
- **Don't** describe or restyle the companion's legacy themes as part of this world.

## Android app

The Android app (F097) shows the companion's cards and the owner's chat with Nous on a phone. It belongs to the same world: what stands above about colours, words, figures and timestamps holds for it too, except for what follows. `Theme.kt` holds every colour and text style of the app, and the sizes that all screens share. `Parts.kt` and `Buttons.kt` hold the parts that its screens share.

### Colours by day and in the dark
Appearance (in the Android app under Settings) offers Same as device, Light and Dark. The default follows the device, including changes while reading. A choice takes effect immediately and stays on that device. The web companion shares the table below for its shell, chat and default cards. In the dark the owner's messages use #1f3a58. A named theme stays with its card on the web and has no effect in the Android app. Keep pictures and players as they are.

| Where | By day | In the dark |
|---|---|---|
| Page | `chart-paper` | #0b1521 |
| Card, field | `card-white` | #132235 |
| Tile, pressed button | `wash` | #1a2d44 |
| Text | `ink` | #e6eef5 |
| Second text, chart axis | `ink-muted` | #9fb6c9 |
| Thin line, chart grid | `rule` | #263c55 |
| Edge of a button | `control-rule` | #3f5b78 |
| Edge of a field, second chart series | `field-rule` | #6b86a1 |
| Filled button | `atlantic` | #86a9d4 |
| Words on a filled button | `card-white` | #0b1f36 |
| Pressed filled button, first chart series | `series-0` | #b2c7dc |
| Link | `link-blue` | #9db8ff |
| Bar at the top | `atlantic` | #12304f |
| Title in that bar | `card-white` | #ffffff |
| Second line and state pill in that bar | `rail-ink` | #b2c7dc |
| Good | `ok-text` on `ok-tint` | #86d3a0 on #153526 |
| Warning | `warn-text` on `warn-tint` | #e9bd72 on #362a12 |
| Error | `error-text` on `error-tint` | #ffa49c on #3d1d20 |
| Waiting | `waiting` on `waiting-tint` | #c4b5fd on #2b2549 |
| Information | `info-text` on `info-tint` | #8fc4ec on #16324a |
| Third chart series | `series-3` | #d479c0 |
| Fourth chart series | `series-4` | #d0620d |

A card that needs nothing any more is `wash` by day and has the colour of the page in the dark. Text has a contrast of at least 4.5 to 1 on every ground it stands on. The edge of a field and the lines and bars of a chart have at least 3 to 1. `LookBaseTest` measures both looks.

### Letters
Archivo is part of the app, so it is there without a network. Code is set in the device's own monospace font, because Red Hat Mono is not part of the app. Sizes are in sp, so they grow with the phone's text size: body text is 16, a card's title 18, the title in the bar 20, the value of a tile 22, a button 15, a hint or a time 14. Nothing is smaller than 13. `NousType` in `Theme.kt` has every style. At 200% nothing is cut: what no longer fits beside something goes below it. The bar at the top takes at most about two fifths of the height; a title too long for that scrolls inside the bar.

### Distances and shapes
`Dimens` in `Theme.kt` names the six sizes that all screens share, in dp. A page keeps 16 from the edge, and its text never runs wider than 640. Settings, and an open card with a table or with groups, get up to 960 where two groups of 360 have room beside each other, more in large text; the groups then stand in pairs, 24 apart. Two messages are 16 apart, and 24 in a window from 600 wide. A card has the 18 radius. A tile and a field have 12 (a field on the web has 8). Everything one can press is at least 48 high (in the web companion 44); only a link inside a text and a point of the memory graph can be smaller.

### Columns
The width of the app's window decides, not the kind of device.

| Window | What stands there |
|---|---|
| Under 600 dp wide | One column, the bar at the bottom |
| 600 to 959 wide, or under 480 high | An Atlantic rail at the left, 112 wide, and one column |
| From 960 wide and 480 high | The rail, the chat, and a column beside the chat |

The chat gets 40% of the room beside the rail, at least 360 and at most 520. The column beside it has pages of at most 688 and is never empty: it shows the open card, else Settings, else the cards. A line of 1 dp stands between them, with Material's drag handle in `field` in its middle (48 by 72 to touch, a frame in `accent` while it has the keyboard's focus). The owner can drag it as far as both columns keep 360, or have one column at every width. The rail always has the same four places, and every one that is on the screen is marked: beside the chat that is two. With a rail, a screen's title stands on the page itself, and the state of the connection at the lower end of the rail. An open card has "Hide" at the right in place of "Back", and its place in the chat is a quiet card that says "Shown beside this chat". Without a chat there is one column at every width.

### Parts
- **Bar at the top:** on every screen of a phone, in Atlantic, also behind the phone's status bar. It has the title and, after Connect and Pair, the state of the connection as a word on a light pill: Live, Connecting, Resyncing, Offline, Not paired. A screen opened from another one also has "Back", and an open app a second line with the time of its last update.
- **Bar at the bottom:** "Chat", "Cards" and "Settings" in equal parts; the current one is a pill drawn like a card. The number of cards that need the owner is a round badge beside "Cards" and is read out with it ("Cards, 2 need you"). The bar is not there on an open card, during Connect and Pair, and while the keyboard is open.
- **Pictures and files in the chat** sit on the page like on the web, with 48 dp for each action. A video has a row like a document's, with the round Play button before its name, and plays on the whole screen. A press on the name opens a file in the app. "Open with" and "Save" stand in the row of every file, in very large text below its name, and under a picture. An audio file has the same row and plays in it: the button turns to Pause, the small line tells the time played and the length, and once it is open a line of time stands below at the width of the row. The whole screen is dark by day too: the name and Close above, for a video its line of time and one filled button, and at the lower edge "Open with", "Save to device" and "Share" in equal distances. From about 620 wide these three stand beside the name.
- **A file that is read** has the same frame in the colours of the app, in the pane beside the chat with "Hide", else over the whole screen with "Close". Between two thin lines its words stand on the ground of the page, prose at most 640 wide and code at most 960. The names of a table's columns stay in view. Pages of a PDF lie white on `wash`, 8 apart. A web page fills the room; when it has scripts or wants something from the internet, a line on `wash` above it says so and names the addresses, with "Allow" or "Load them".
- **A page made by Nous** is a card in the list and in a reply: the muted line "Page made by Nous", its title, its summary, what it reads and that it can ask Nous as muted lines, "Open" with an outline and "Close for good" as a ghost at the right. Open, it has the whole screen in the colours of the app: title and age ("Live data, updated 14:05", "Fixed content from 29 Dec", and in the warning colour "Could not update. Data from 14:05" or "Offline") at the left, "Refresh" and "Close" as ghosts at the right, in large text below. A thin line divides them from the page, which draws everything below it. What the app has to say itself ("Opening page…", "This page stopped responding") stands in the middle of that room, with the filled button that helps. A message that the page wants to send stands in a dialog: "Send this to Nous?", who wrote it as a muted line, the whole text in the ground of the owner's own messages, "Cancel" as a ghost and "Send" filled, which is pale for the first moment. While Nous answers and when it did not, the line under the title says so. In the chat the message has the muted line "From the page “Garden this week”" above it.
- **What became of a file:** a row keeps its height while its file is saved. A message in Atlantic at the lower edge, above the message field, the bar or a video's controls tells it, with at most one action. It lies over the screen and moves nothing.
- **Working bar of a card:** as on the web (12 dp radius, sign 44 dp, line 3 dp), on the app's navy by day and in the dark, there with an edge in the control border colour. It is the last part of the card. On an open card it floats 12 dp above the lower edge until its own place comes into view, but not over the keyboard and not where it would take a third of the height. Where 288 dp do not fit, in the size of the text, the time and "Close" stand below the words. In a row and at the title of an app inside a reply: the sign with 22 dp and "Nous is working" in place of the time.
- **Card:** by day it has Android's own shadow, tinted Atlantic from Android 9 on. In the dark, and when it needs nothing any more, it has a line of 1 dp instead.
- **Open card:** it has the page to itself, without a frame around it. Its groups are divided by a line, a pair by one line above both. The first group of an app, a row of three and a table of more than four columns have the whole width.
- **People:** a person is a round sign of 36 with up to two initials, always beside the name or spoken with it. It is `mine` with ink; in the bar at the top `rail-ink` with Atlantic. It stands there before "Chat" only while the device has two people or more, 48 to press, and opens a list with the names; the one who is there has "On the screen now" below the name. "Add a person" is the list's last row. The same list is a card under "People" in Settings.
- **Screen lock and link:** a screen of its own with the bar "Nous" and one filled button ("Unlock", "Connect"). The address of a link stands alone in a card, in the size of a card's title and never shortened.
- **Rows that lead somewhere,** as under "Help" in Settings: the whole row is pressed; an angle at the right leads to a screen of the app, words name another place ("Opens the browser").
- **Tile:** flat `wash`, on an open card the white of a card, with 12 at its sides and 10 above and below. Up to three figures stand in a row, in equal columns, and four stand four across or two by two; one that does not fit there gets a row of its own. Three goals stand side by side from 160 each, more in large text, else one below another, and those of a row have one height.
- **Usual-range strip** in a card's table: a line of 2 in `border`, the band 8 high in `field`, and a dot of 10 in the reading's tone with a gap of 2 around it. It is 72 to 160 wide and starts at one place in all rows.
- **Button:** the four kinds above, called `Primary`, `Default` (outline), `Borderless` (ghost) and `Danger` (destructive); a full pill. A destructive one that starts a question, at the end of a page, is `Borderless` with error text; the question's own button is `Danger`. A tab, filter or chip that is chosen is `Chosen`: ink on the ground of the owner's words, with an outline in the accent colour. The accent fill is for the one main action. A press makes it 4% smaller. A paused button is drawn at 45%; a screen reader calls it disabled, and it keeps the keyboard's focus.
- **Field:** its name stands above it, a hint below. A mistake takes the place of the hint and is read out.
- **Value row:** a name at the left and its value at the right, or below it when both do not fit.
- **Status pill:** the tints above, about 24 high. In the bar at the top, "Offline" and "Not paired" have the warning colours instead of the light pill.
- **Time:** the app writes "Dec 22 14:02", in the device's own time and without a zone, because it is read on a phone and not next to server logs. Only the record of the last crash says UTC, because it is read beside them. A time inside a text from Nous stays as Nous wrote it.
- **Question first:** what cannot be taken back asks in a dialog. One button says what happens ("Close for good"), the other what does not ("Keep it"). The web asks with a second tap.
- **Notice:** a screen that only says something has what happened, what to do, and at most one filled button.

### Chat
- **Who speaks:** the owner's words stand at the right, exactly as typed, in a bubble of #dbe6ef (in the dark #1f3a58; `mine` in `Theme.kt`) with the 18 radius, at most 84% wide. Nous's reply stands on the page itself, without a bubble, and a card in it looks like any other card.
- **What Nous is doing** takes one line with the current step, elapsed time and Details. Ellipsize the label, use the activity before the first step and “Nous is working” between steps. Only the warning after a minute in one step may take a second line. Details opens the full list in a side panel or a sheet on a phone. Keep the running reason, duration bars, times and pictures there. Back closes the sheet first. The sign to the left of the words, 40 dp, is the only thing that moves: the N of the app's icon with its ribbon swaying, or a picture for the kind of the running step (search and memory, reading, a command, a chart, and lines that fill in for a card and while the reply is written). Its shapes and times are the web companion's (`WorkSign.svelte`), and its plate is `sign` in the theme. A picture stays at least 600 ms and changes in a 200 ms fade. It rests while it is out of view or the app is not in front; when the device shows no animations, each picture stands complete and still. A screen reader does not meet it. An ended reply has a summary after the still N at 24 dp and Details when there were steps. The panel stays open as “What Nous did”. The newest reply always ends with that N, until the owner writes again: without steps it stands alone in a line of the same height, or before "Stopped" and the like. The moving sign turns into it in 200 ms, from the same left edge; without animations at once.
- **A table in a reply** looks like the table of a card: names of the columns small and muted, a hairline between rows, figures at the right. A table wider than the text moves sideways inside itself.
- **A chart in a reply** stands on the page like the reply's words, at most 560 wide, with its title above and "Show numbers" below. Its lines, bars and figures are those of a card. Every bar has its number, and a negative one hangs hollow below the line at zero. Lines differ by dashes as well as by colour.
- **A quick question** does not look like an approval, because a press on it approves nothing: it stands on the page's own ground, without a surface or shadow, inside one thin line in the border colour of the buttons, with the card's radius. The muted line "Quick question" stands above the title, then text, fields and up to four outlined buttons that wrap, none of them filled. Every word on it is plain text. Once answered or over it is a quiet card without that line.
- **A picture or video from the web** has its title and one outlined button that names the host it asks ("Show picture from images.example.org"), or YouTube or Vimeo by name ("Play video from YouTube"). A YouTube or Vimeo video whose picture Nous has is a 16:9 button instead: the picture, the sign to play, the site's name in the corner. A web picture that Nous has stands there at its own shape, with a link to the site below it. Where Nous has none, nothing stands in its place, not even an empty frame. YouTube and Vimeo play on the dark whole screen: title and Close above, their player in the middle in 16:9, "Open on YouTube" or "Open on Vimeo" below it. Nothing of the app ever lies over the player.
- **A card with nothing left to do** (answered, closed, or shown again further down) is a quiet card: its title and what became of it, without buttons.
- **Field and button:** the field is a pill with 24 radius. "Message" stands in it while it is empty, and it grows to 160 before it scrolls. The one button beside it is filled as "Send" and an outline as "Stop".
- **"Read replies aloud"** is a switch like the one in Settings. It stands on the line of "Attach" above the field, at the right edge, so that one sees before sending whether the reply will be spoken. In large text its words take two lines, and where that does not fit it goes below "Attach". It is left out where nothing can read, and sideways over the keyboard; there "Attach" stands beside the field. With a screen reader it is off and says why.
- **Lines in the middle:** a new day ("22 December").
- **Updates** stand in white cards, first "Needs a look", then by days. The groups to choose from are pills, one of them chosen. In a wide window the row that is being read has the ground of the owner's words, and the update stands at its right.
- **Earlier** has the rows of Updates: white cards by days, each row with its title, the time, the number of messages and "Telegram". The days to choose from are pills, one of them chosen. In the calendar a day with a conversation is strong and underlined and has a place of 48 dp to press; the others are quiet. A chosen day looks like any chosen thing. In a wide window the row that is being read has the ground of the owner's words, and the conversation stands at its right. Above the days stands the field "Search messages" with one button: "Search", filled, and an outlined "Clear" while it holds the words that were searched for. What was found has the same white cards by days: the time and "You" or "Nous" above the words around the hit, which is bold and underlined. The message it leads to has a 2 dp line in the accent colour around it until the reader scrolls.
- **When something is wrong:** what was not sent says so in the error colour below the bubble. A lost connection is a card on `warn-tint` at the end of the list. Without a chat, a notice takes the place of the field.
