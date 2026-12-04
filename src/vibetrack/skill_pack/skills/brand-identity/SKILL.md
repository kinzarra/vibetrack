---
name: brand-identity
description: 'Build a usable brand identity from positioning: audience and promise, personality and voice, logo directions drawn as SVG, colour palette with roles and contrast pairs, typography, imagery style, usage rules, a one-page brand sheet and a tokens file. Use for "create a brand identity", "design a logo", "pick brand colours and fonts", "brand guidelines", "name and tagline ideas".'
---

# Brand identity

The result is an identity someone can apply tomorrow: a few decisions with reasons, files that open, and rules short enough to be followed. Every visual choice traces back to a line of the positioning.

## 1. Positioning (before any visuals)

Read the repository (README, landing copy, product screens, existing assets) and the task. Then write, in `brand.md`:

- **Audience**: one primary group, described by situation and need, not by age bracket.
- **Promise**: "For <audience> who <need>, <name> is the <category> that <benefit>, unlike <the usual alternative>, because <reason to believe>."
- **3 proof points** that are true today.
- **Competitive field**: 3 to 5 alternatives the audience compares with, and the visual and verbal habits of the category (the common colours, the common tone). Decide where to fit the category and where to differ. Never copy or imitate another brand's mark, palette or wordmark.

If the audience or the product's core benefit cannot be found in the task or the repository, say exactly what is missing; proceed on a stated assumption only when the task allows it.

## 2. Personality and voice

- **3 to 4 traits**, each as a pair with its limit: "direct, not blunt", "warm, not cute", "expert, not academic".
- **Voice rules**: sentence length, person ("you" and "we"), contractions, humour, jargon, numbers, how to say no and how to report an error.
- **Do / don't table** with at least 6 rows of real lines in the product's context: headline, button, error message, empty state, onboarding email subject, social post. Each row: the "do" line, the "don't" line, why.
- **Name and tagline only when asked**: 10 to 15 names across types (descriptive, suggestive, invented, compound), each with meaning, how it is said aloud, and risks; a shortlist of 3. State that domain and trademark availability were not verified unless you checked them. 5 to 8 taglines under 8 words; pick one.

## 3. Logo

1. **3 directions**, each one idea in a sentence tied to the promise: for example a wordmark, a monogram or symbol plus wordmark, an abstract mark. Explain what each says about the brand.
2. **Draw each as simple SVG**: `viewBox` set, geometric shapes and paths, at most 2 colours, no raster images, no filters, no gradients in the base version, text converted to paths or set in a font named in the file with a fallback. Keep it under about 40 lines of SVG.
3. **Test each**: readable at 16 px (favicon) and 24 px; works in one colour, in black, in white on a dark ground; recognisable in a square and in a circle crop.
4. **Recommend one** and produce its set: primary lockup, symbol only, wordmark only, one-colour dark, one-colour light, favicon (32 x 32 viewBox).
5. **Rules**: clear space equal to the height of a named part of the mark on all sides; minimum size (symbol 16 px, full lockup about 80 px wide on screen); what not to do (stretch, recolour, add effects, place on a busy image, rotate).

## 4. Colour

- **Palette by role**: 1 primary, 1 to 2 secondary or accent, a neutral ramp of 9 to 11 steps (50 to 950), and success, warning, danger, info. Give each a name, HEX, and its role. Build tints and shades of the primary as a ramp too.
- **Proportion**: about 60% neutrals, 30% primary and supporting, 10% accent.
- **Contrast pairs table**: every text-on-background pair that is allowed, with its computed ratio. Body text needs 4.5:1, large text and UI parts 3:1. List the forbidden pairs as well. Check that primary, success, warning and danger can be told apart with red-green colour blindness.
- **Dark mode** values for the same roles when the product has one: not inverted, re-picked (less saturation, surfaces lighter than the background).

## 5. Typography

- A pairing of at most 2 families: one for headings, one for text (or one family in two weights), plus a monospace only if the product shows code or data.
- For each: **licence status** stated plainly (open licence such as SIL OFL and free for commercial use, or paid with the kind of licence needed) and where it is obtained; a fallback stack of system fonts with similar metrics; confirmation that it covers the languages and scripts the product uses.
- Scale and use: sizes for display, h1 to h3, body, small; weights; line height (1.1 to 1.3 headings, 1.5 body); line length 45 to 75 characters; letter spacing for uppercase labels (0.04 to 0.08 em).
- Prefer fonts with open licences unless the task names one. Never bundle font files whose licence does not allow it.

## 6. Imagery and graphic language

Choose and describe one style so that a stranger could pick a matching image: photography (subject, light, colour treatment, crop, what never appears) or illustration (line weight, corner style, fill, palette, level of detail), icon style (grid 24 px, stroke 1.5 or 2 px, corner radius, filled or outlined), shapes and patterns derived from the logo, corner radius and shadow character for UI. Give 3 "yes" and 3 "no" descriptions.

## Output

Under `design/brand/` in the task's repository, unless the task or the project's structure says otherwise:

- `brand.md`: positioning, personality, voice with the do / don't table, names and taglines if asked, the reasoning for the chosen logo, colour roles with the contrast table, typography with licences, imagery rules, usage rules.
- `logo/`: `direction-1.svg` to `direction-3.svg`, then for the recommended one `logo.svg`, `symbol.svg`, `wordmark.svg`, `logo-mono-dark.svg`, `logo-mono-light.svg`, `favicon.svg`.
- `brand-sheet.html`: one page that opens from the file system with no build step: logo set on light and dark, palette swatches with names, HEX and roles, type specimens at real sizes, 4 voice examples, the main do / don't rules. Markdown instead when the task asks for it.
- `tokens.json` (colour, font family, size, weight, line height, radius; names by role) and the same values as `tokens.css` custom properties, or the project's existing token format when it has one.

Do not replace the product's live logo, styles or copy, and do not commit, push or deploy, unless the task says so. The owner chooses the direction; present the options first when the task asks for options.
