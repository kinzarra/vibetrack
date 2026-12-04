---
name: motion-design
description: 'Design motion for an interface or for a video or animation scene: the purpose of each movement, durations and easing, choreography, continuity, storyboards with timing, performance, a reduced-motion alternative and a hand-off spec. Use for "animate this", "add transitions", "design the micro-interactions", "storyboard the intro animation", "motion spec for the modal".'
---

# Motion design

The result is motion that can be built exactly as designed: every movement has a reason and a row in a spec (property, from, to, duration, delay, easing), plus a working demo or a storyboard. Motion with no reason is removed.

## 1. Inventory and purpose

Read the screens or the script, and the project's existing transitions (search the styles for `transition`, `animation`, `@keyframes`, and any motion tokens). Reuse existing durations and curves before adding new ones.

List every moment that could move and give each exactly one purpose:

| Purpose | What it answers | Examples |
|---|---|---|
| Feedback | "Did it register?" | press, toggle, hover, validation, save |
| Orientation | "Where did this come from, where did it go?" | open and close, navigate, expand, reorder, add and remove |
| Attention | "What needs me now?" | new message, error, the next step |
| Delight | "This feels made with care" | success moment, first run, empty state |

No purpose: no motion. Attention: at most one moving thing at a time, never a loop that runs forever. Delight: only at rare moments, never on an action repeated many times a day.

## 2. Duration and easing

Use the project's motion tokens if they exist. Otherwise:

| Movement | Duration | Easing |
|---|---|---|
| Press, hover, colour or opacity change | 80 to 150 ms | ease-out or linear |
| Small element: toggle, checkbox, tooltip, fade | 150 to 200 ms | ease-out |
| Medium: dropdown, card expand, toast, tab change | 200 to 300 ms | ease-out to enter, ease-in to exit |
| Large: modal, drawer, panel, page transition | 300 to 400 ms | ease-in-out, or a decelerating curve |
| Full-screen or long travel on desktop | 400 to 500 ms | ease-in-out |
| Loop (spinner, skeleton shimmer) | 1000 to 1500 ms per cycle | linear |

- **Entering** decelerates: `cubic-bezier(0, 0, 0.2, 1)`. **Leaving** accelerates: `cubic-bezier(0.4, 0, 1, 1)`. **Moving on screen** from one place to another: `cubic-bezier(0.4, 0, 0.2, 1)`. Linear only for colour, opacity and loops.
- Exits are about 20 to 30% shorter than entrances. Longer distance or larger area means longer duration; mobile runs a little shorter than desktop.
- The response to an input starts within 100 ms. Nothing in a UI blocks the user for more than 500 ms. A wait over 1 s gets a progress indicator, not a slower animation.
- Springs, when the stack supports them: describe by stiffness and damping, and keep overshoot under about 10% for UI. No bounce on errors or destructive actions.
- Distances: enter by 8 to 24 px of travel plus fade, not from off-screen, unless the element really lives off-screen (drawer, sheet). Scale from 0.95 to 1, never from 0.

## 3. Choreography and continuity

- **Order**: the thing the user acted on moves first, then what it reveals, then the surroundings. One focal movement at a time.
- **Stagger**: 20 to 50 ms between items, at most about 6 to 8 items staggered (the rest appear together), total sequence under 500 ms in UI.
- **Continuity**: an element that exists in both states travels between them (shared element); it does not vanish and reappear. A thing leaves the way it came. Direction carries meaning: forward goes left or up, back goes the reverse, and stays the same across the product.
- **Interruptible**: a new input reverses or redirects the motion from its current position; it never waits for the animation to finish.
- **Video and scenes**: keep the eye. The focal point at the end of one shot is where the next shot's subject starts. Match direction and speed of movement across cuts. Hold each frame with text long enough to read it twice (about 3 words per second, 1 s minimum). Settle after every move: 6 to 12 frames of hold. Time accents to the beat or the voice-over when there is audio; state the frame rate (24, 30 or 60 fps) and the format.

## 4. Storyboard

For any sequence of more than 2 steps, a numbered storyboard. Each frame:

`# | time in - out (ms, or s and frames) | what is on screen | what moves and how | easing | text, sound or voice-over | note`

Draw key frames as simple SVG or as HTML sections, one per frame, when the layout matters. For video add the total length, the aspect ratio and the safe area for text (keep text inside the central 90%).

## 5. Performance and reduced motion

- Animate `transform` and `opacity` only. Do not animate `width`, `height`, `top`, `left`, `margin`, `padding`, or heavy `box-shadow` and `filter: blur` on large areas; get the same look by scaling or by cross-fading a prepared layer.
- Budget: 60 fps, so each frame's work fits in 16.7 ms. Add `will-change` only to elements about to animate and remove it after. Test with a 4x CPU slowdown when the browser allows it and note dropped frames.
- Pause loops that are off-screen or in a hidden tab. No animation changes layout around the user's reading position.
- **Reduced motion** (`prefers-reduced-motion: reduce`): a designed alternative for every row, not just "off". Replace movement, scale and parallax with a fade of 150 to 200 ms or an instant change; keep feedback such as colour and opacity; stop autoplay and loops; keep progress indicators. Nothing flashes more than 3 times per second. Anything that moves on its own for more than 5 s has a pause control.

## Output

Under `design/motion/<slug>/` in the task's repository, unless the task or the project's structure says otherwise:

- `motion-spec.md`: the inventory with purposes, then the hand-off table, one row per animated property: `element | trigger | property | from | to | duration (ms) | delay (ms) | easing | reduced-motion alternative`. Then the choreography notes, the storyboard, and motion tokens (`duration-fast: 150ms`, `ease-enter: cubic-bezier(0, 0, 0.2, 1)`) in the project's token format.
- `demo.html`: a working demo with plain CSS (and minimal script only for triggers), opening from the file system with no build step, with a replay control and a toggle that simulates reduced motion. Or the motion built into the project's own components when the task asks for code.
- `storyboard/`: `frame-01.svg` and so on, for video and scene work or long sequences.

Do not commit, push or deploy unless the task says so. If a scene needs footage, audio, a script or a length that the task does not give, say exactly what is missing and storyboard with marked placeholders for those parts only.
