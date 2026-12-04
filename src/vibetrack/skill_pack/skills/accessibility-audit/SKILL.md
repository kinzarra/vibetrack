---
name: accessibility-audit
description: 'Check an interface against WCAG 2.2 level AA: semantics, keyboard and focus, contrast, target sizes, forms, alternatives for images and media, motion, zoom and reflow, with screen-reader spot checks. Returns findings with the success criterion, element, impact and fix. Use for "accessibility audit", "check WCAG", "is this accessible", "a11y review", "can a screen reader use this".'
---

# Accessibility audit (WCAG 2.2 AA)

The result is a list of failures an engineer can fix one by one: each names the success criterion, the element, who is blocked and the change to make. Automated tools find roughly a third of the problems; most of this audit is done by hand.

## 1. Scope and method

- Name the pages or flows audited (default: the main path, one page per template, every form, every dialog) and the viewports (1280 px and 375 px).
- **With a browser**: read the accessibility tree and computed styles, and drive the page with the keyboard. Run an automated checker if the project already has one; do not add dependencies to the project for it.
- **Without a browser**: audit the templates, components and styles. Mark what could not be verified in a rendered page.
- Read only unless the task asks for fixes.

## 2. Checks, in this order

1. **Page basics**: `lang` on `html` (3.1.1) and on passages in another language (3.1.2); a unique, descriptive `title` (2.4.2); the page works in portrait and landscape (1.3.4).
2. **Landmarks and headings**: one `main`, plus `header`, `nav`, `footer` where they exist; several `nav` regions are named. One `h1`; levels are not skipped; headings describe their section (1.3.1, 2.4.6). A skip link or landmarks pass repeated blocks (2.4.1). Lists and tables are real `ul`/`ol`/`table` with `th` and `scope`; reading order in the DOM matches the visual order (1.3.2).
3. **Name, role, value** (4.1.2): every interactive element is a native `button`, `a href`, `input`, `select`, or has the right role, an accessible name and its state (`aria-expanded`, `aria-selected`, `aria-checked`, `aria-current`, `aria-pressed`). Icon-only buttons have a name. The visible label text is part of the accessible name (2.5.3). No `div` with a click handler. ARIA is used only where no native element fits, and no ARIA is better than wrong ARIA.
4. **Keyboard** (2.1.1, 2.1.2): unplug the mouse. Every action is reachable and works with Tab, Shift+Tab, Enter, Space, Escape and arrows inside composite widgets. No trap. Record the full Tab path for each page.
5. **Focus**: order follows meaning (2.4.3); the indicator is always visible (2.4.7), aim for at least 2 px thick and 3:1 against adjacent colours; the focused element is not fully hidden by a sticky header, footer or banner (2.4.11). A dialog moves focus in, keeps it in, closes on Escape and returns focus to the trigger. Focus or input alone never changes context (3.2.1, 3.2.2). Content that appears on hover or focus can be dismissed, hovered and stays until dismissed (1.4.13).
6. **Contrast**: compute and write the numbers. Text 4.5:1; large text (24 px, or 18.66 px bold, and up) 3:1 (1.4.3); input borders, icons that carry meaning, focus rings and state indicators 3:1 (1.4.11). Check placeholder text, disabled-looking but active controls, text on images and gradients, hover and focus states, and both themes when dark mode exists. Meaning never rests on colour alone: links in text are underlined or 3:1 apart from the text with a second cue; errors have an icon or text (1.4.1).
7. **Targets and pointer** (2.5.8): at least 24 x 24 CSS px, or 24 px of spacing around a smaller one; recommend 44 x 44 px for touch. Dragging has a single-pointer alternative such as buttons (2.5.7); gestures with several fingers or a path have a simple alternative (2.5.1); actions fire on release and can be aborted (2.5.2).
8. **Forms and errors**: a visible `label` tied to every input, not a placeholder alone (3.3.2, 1.3.1); groups in `fieldset` with `legend`; required fields marked in text; `autocomplete` on personal fields (1.3.5). Errors are named in text next to the field and linked with `aria-describedby`, the field has `aria-invalid` (3.3.1), and the message says how to fix it (3.3.3). On submit, focus goes to the first error or a summary. Legal, financial and data-deleting submissions can be reviewed, confirmed or undone (3.3.4). Data already entered is not asked for again in the same process (3.3.7). Sign-in needs no puzzle or memorised transcription: paste and password managers work (3.3.8). Help sits in the same place on every page (3.2.6). Time limits can be extended (2.2.1).
9. **Status messages** (4.1.3): results of saving, loading, search counts and errors that appear without a focus change are announced through `role="status"`, `role="alert"` or an `aria-live` region.
10. **Images and media** (1.1.1): informative images have `alt` that gives the same information; decorative ones have `alt=""`; complex charts have a text summary or data table; SVG icons are named or hidden. No text baked into images (1.4.5). Video has captions (1.2.2) and audio description or a described version (1.2.5); audio-only has a transcript (1.2.1). Nothing plays sound for more than 3 s without a control (1.4.2).
11. **Motion**: anything that moves, blinks or scrolls on its own for more than 5 s can be paused, stopped or hidden (2.2.2); nothing flashes more than 3 times a second (2.3.1). With `prefers-reduced-motion: reduce`, parallax, large movement and autoplay are off or replaced with a fade.
12. **Zoom and reflow**: at 200% browser zoom nothing is lost or overlapping (1.4.4). At 320 CSS px wide (1280 px at 400%) content reflows with no two-way scrolling, except data tables, maps and code (1.4.10). With line height 1.5, paragraph spacing 2 times the font size, letter spacing 0.12 em and word spacing 0.16 em, no text is clipped (1.4.12).
13. **Screen-reader spot checks**: for the main page, one form and one dialog, read the accessibility tree in order as a screen reader would. For each element: is the name right, the role right, the state announced, the order sensible? List headings and landmarks alone: do they describe the page? When a real screen reader cannot be run, say so and recommend a manual pass with two of them (desktop and mobile).

## 3. Rate each finding

- **Critical**: a group of users cannot finish the main task (keyboard trap, unnamed submit button, form errors not exposed).
- **Serious**: the task is possible but hard or error-prone (contrast 3.2:1 on body text, focus invisible, wrong focus order).
- **Moderate**: annoyance or extra effort (heading levels skipped, redundant announcements).
- **Minor**: best practice beyond AA; mark it "advisory", not a failure.

Report one finding per pattern with a count of instances and a list of places, not one per instance. A component bug is fixed once in the component: name the file.

## Output

`design/accessibility/YYYY-MM-DD-<scope-slug>-audit.md` in the task's repository, unless the task or the project's structure says otherwise, and the summary in the answer.

1. **Summary**: counts by severity, the 5 fixes that unblock the most users, a plain statement of whether the scope meets AA (it does not if any AA criterion fails).
2. **Scope and method**: pages, viewports, tools, what was not tested.
3. **Findings table**, ranked: `id | severity | success criterion (number, name, level) | page and element (selector, file and line when known) | what happens | who is affected | fix (the exact markup, attribute or value) | how to verify`.
4. **Contrast table**: `foreground | background | ratio | required | pass/fail | where used`, with a suggested passing colour for each failure, chosen from the project's tokens when one fits.
5. **Keyboard path** per page, as a numbered list of stops, with the breaks marked.
6. **Passed and not applicable** criteria, briefly.

Do not edit product files unless the task asks for fixes; do not commit, push or deploy. Never recommend an overlay widget as a fix. If the product will not run or needs a login, say exactly what is missing and audit the code that can be read.
