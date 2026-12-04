---
name: review-design
description: 'Audit an existing interface for usability and visual quality: heuristics, consistency of spacing, type and colour, missing states, mobile and basic accessibility, checked in a browser with screenshots when one is available. Returns findings ranked by severity with the exact fix. Use for "review this design", "what is wrong with this page", "UX audit", "critique the UI", "check the interface before release".'
---

# Review a design

The result is a ranked list of findings, each with a place, a proof and a fix that can be applied without asking what you meant. Read only: this skill changes no product code.

## 1. Scope and set-up

- Name what is reviewed: the screens or the flow, the user and their main task on each. If the task gives none, take the 3 to 5 screens on the product's main path.
- **With a browser**: open the running product. Take full-page screenshots of every screen at 1440 px and 375 px wide before judging anything. Then use it as a user would: finish the main task once with a mouse, once with the keyboard only.
- **Without a browser**: review from the code (templates, styles, components). Say so at the top of the report and mark as "not verified" every finding that needs a rendered page.
- Read the project's tokens and components first. A finding is "inconsistent" against the project's own system, not against your taste.

## 2. Heuristics

Walk each screen and each step of the task against these ten. Note only real problems, with where they happen.

1. **Visibility of status**: does the user know where they are, what is selected, that a click was received (within 100 ms), that something is loading (any wait over 1 s), that it finished?
2. **Match to the real world**: the user's words, not internal names, codes or database terms; dates, numbers and currency in a familiar format; order that follows the task.
3. **Control and freedom**: Back works, dialogs close with Escape, actions can be cancelled or undone, no dead ends.
4. **Consistency**: the same thing looks and behaves the same everywhere; the same word for the same thing; platform conventions are kept (links look like links, the primary button is in the same place).
5. **Error prevention**: destructive actions are apart from common ones and confirmed or undoable; inputs constrain what can be typed; nothing is lost on a mistake.
6. **Recognition over recall**: options are visible, not remembered; previous values and recent items are offered; labels stay visible when the field is filled.
7. **Efficiency**: frequent tasks take few steps; sensible defaults; shortcuts and bulk actions where the work repeats.
8. **Minimal design**: every element earns its place; one primary action per screen; no competing accents.
9. **Error recovery**: messages say what happened and what to do, in plain words, next to the problem; the input is kept.
10. **Help**: hints where the question arises; empty states that explain and offer the first action.

## 3. Visual consistency

Measure, do not eyeball. In the browser read computed styles; in code search the stylesheets.

- **Spacing**: collect the distinct margin, padding and gap values. More than about 8 values, or values off the scale (13 px, 22 px), is a finding. Check that related items are closer than unrelated ones.
- **Type**: distinct font sizes (more than 6 or 7 is a finding), weights, line heights, families. Body under 14 px, line length over 80 characters, line height under 1.4 for body text.
- **Colour**: distinct colours in use; near-duplicates (two greys 2% apart); colours used outside their role (danger red as decoration); hard-coded values next to tokens.
- **Alignment**: shared left edges, baselines in rows, equal gutters, icons optically centred and of one size and stroke.
- **Components**: several versions of the same button, input or card; radii and shadows that differ without reason.

## 4. States, mobile, accessibility basics

- **States**: for each screen find or trigger empty, loading, error, long content (a 60-character name, 100 rows), disabled, success. A missing or broken state is a finding. Check hover, focus and active on controls.
- **Mobile** at 375 px, and at 320 px for overflow: horizontal scroll, text under 14 px, targets under 44 x 44 px or closer than 8 px, content hidden with no way to reach it, fixed bars that cover content, hover-only actions.
- **Accessibility basics**: text contrast under 4.5:1 (3:1 for text of 24 px and up, and for icons and input borders), no visible focus, a control unreachable by keyboard, images and icon buttons without a text name, inputs without labels, meaning carried by colour alone, more than one `h1` or skipped heading levels, layout broken at 200% zoom. For a full check hand over to the `accessibility-audit` skill.

## 5. Rank

| Severity | Meaning |
|---|---|
| P0 Blocker | the main task cannot be finished, data is lost, or a group of users is locked out |
| P1 Major | many users are slowed, misled or make errors; a workaround exists |
| P2 Minor | friction or visible inconsistency; the task still succeeds |
| P3 Polish | small visual flaw noticed by few |

Rank inside a level by how many users meet the problem and how often. Merge repeats: one finding for "14 spacing values across 6 screens", not 14 findings. Aim for 10 to 25 findings; list 3 to 5 things that work and must be kept.

## Output

`design/reviews/YYYY-MM-DD-<scope-slug>-review.md` in the task's repository, with screenshots in a folder of the same name beside it, unless the task or the project's structure says otherwise. Give the summary in the answer.

1. **Verdict** in 3 to 5 sentences: can a user do the main task, and the biggest thing in the way.
2. **Scope and method**: screens, viewports, browser or code only, what was not checked and why.
3. **Findings**, ranked. Each one: `id`, severity, the heuristic or check it fails, **where** (screen, URL, element or selector, file and line when known), **evidence** (screenshot name, measured value, steps to reproduce), **fix** (the exact change: the new label text, the token to use, the value from and to, the state to add), effort (S, M, L).
4. **Quick wins**: fixes of effort S with severity P0 to P2.
5. **What works**.

Do not edit product files, commit, push or deploy. If the product will not start or a login is needed, say exactly what is missing (the command that failed, the credentials or the URL) and review what can be reached.
