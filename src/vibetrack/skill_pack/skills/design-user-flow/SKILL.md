---
name: design-user-flow
description: 'Design the UX of a feature end to end: who uses it and why, entry points, the happy path, decisions, edge cases and errors, a flow diagram, low-fidelity wireframes and the copy for each step, tested against concrete scenarios. Use for "design the flow for", "how should onboarding work", "map the checkout steps", "UX for this feature", "wireframe this".'
---

# Design a user flow

The result is a flow that has been walked through with real scenarios: a diagram, wireframes for every step, the words on each of them, and a list of what is still undecided. Structure first; visual polish belongs to the `design-screen` skill.

## 1. Frame

- **Who and what job**: "When <situation>, a <who> wants to <do what> so that <outcome>." Name at most 2 kinds of user (for example first-time and returning). Note what each one already knows and what device they are likely on.
- **Success**: the moment the job is done from the user's side, and one measure of it (completion rate, time to finish, steps).
- **What exists**: read the code and, when a browser is available, walk the current product. List the screens, data and rules the flow must fit into. Do not invent a navigation pattern the product does not use.
- **Constraints**: what the system needs from the user (fields, permissions, payment, confirmation), and which of those it can already know or defer.

## 2. Entry points

List every way a user arrives: navigation, a button on another screen, an empty state, a notification or email link, a deep link, search, returning after leaving halfway. For each: what the user knows at that moment and where they land. A link from an email must work when the user is signed out.

## 3. The happy path

Write it as numbered steps, one user action per step:

`N. User sees <what> -> does <action> -> system <responds> -> lands on <where>`

Then cut. For every step and every field ask: can it be removed, defaulted, inferred, or asked later? Targets: the first useful result within 3 steps of entry; at most 5 to 7 fields per screen; one decision per step; one primary action per step. Ask for an account, a card or a permission only at the moment it is needed, and say why.

## 4. Decisions, edges, errors

- **Decision points**: every branch as a question with named outcomes (has an account? yes / no). Each branch rejoins the main path or ends in a named state.
- **Edge cases** to walk through, each with an answer: first use with no data; returning user with existing data; leaves halfway and comes back (after 5 minutes, after 5 days); goes Back; refreshes the page; double click or double submit; two tabs or two devices; slow network (over 3 s) and no network; session expired; no permission; limit reached (plan, quota, size); invalid, duplicate or very long input; the item was changed or deleted by someone else; cancel and undo.
- **Errors**: for each, what triggers it, the message (what happened, what to do), what the user's input becomes (always kept), and where they go next. Prevent before reporting: constrain the input, validate on leaving the field, confirm only destructive actions that cannot be undone, and offer undo where they can.
- **What the system remembers**: a table of `data | when saved | where (server, local, URL) | how long | how the user changes or clears it`. Drafts are saved without asking. The URL holds what should survive a refresh or a shared link (step, filters, selected item).

## 5. Diagram

A Mermaid `flowchart TD` in the spec. Rounded nodes for screens, diamonds for decisions, plain boxes for system actions, labelled arrows for user actions. Every node has an id that matches a wireframe (`S1`, `S2`). Every path ends in a named end state; no dead ends. Keep it under about 25 nodes; split a larger flow into sub-flows.

## 6. Wireframes and copy

- One low-fidelity wireframe per screen and per important state (empty, error, success): grey boxes, real labels, no colours, no brand styling. HTML with minimal CSS, linked so the flow can be clicked through, or Markdown with ASCII layout when the task asks for text only. Show mobile width (375 px) first, desktop where the layout differs.
- **Copy for every step**, real words, no lorem ipsum: page title, one line of help if needed, field labels and hints, button labels, error messages, empty states, confirmation, any email or notification. Buttons name the action and its object ("Create project", not "OK" or "Submit"). Use one word for one thing across the whole flow. Use the product's existing terms.

## 7. Test against scenarios

Write 5 to 7 concrete scenarios with a named person, device, starting point and goal. Cover at least: the first-time user on mobile, the returning expert in a hurry, a user who makes a mistake in the main input, a user who leaves halfway and returns later, a user who arrives from an outside link signed out, a user with a slow or lost connection, a keyboard-only or screen-reader user.

Walk each one through the diagram step by step and record: steps taken, where they hesitate or get stuck, what information they lacked. Fix the flow, then walk it again. Keep the table of scenarios with the result in the spec.

## Output

Under `design/<feature-slug>/` in the task's repository, unless the task or the project's structure says otherwise:

- `flow.md`: frame, entry points, happy path, decisions and edge cases with answers, the memory table, the Mermaid diagram, the scenario table with results, open questions (each with the options and your recommendation).
- `wireframes/`: `index.html` plus one file per screen (`s1-<name>.html`), or `wireframes.md` when the task asks for text only.
- `copy.md`: all the words, by screen id and element, ready to paste into code.

Do not commit, push or deploy unless the task says so. If a business rule decides a branch and the code and the task do not state it, do not guess silently: put it in open questions and design the path for your recommended option.
