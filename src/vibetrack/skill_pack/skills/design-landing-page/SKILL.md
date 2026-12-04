---
name: design-landing-page
description: 'Design and build a marketing page that converts: one audience and one action, a message hierarchy from promise to proof to call to action, real copy, visual direction, a mobile above-the-fold check and a speed budget, plus what to A/B test. Use for "design a landing page", "make a page for the launch", "the homepage does not convert", "write and build a sales page", "page for this campaign".'
---

# Design a landing page

The result is a page that can go live: real words, real proof, built in HTML/CSS or the project's stack, and a short list of tests to run. One page, one audience, one action.

## 1. Brief

Read the repository (the product, existing pages, brand files, tokens, any analytics notes) and the task. Write down before designing:

- **Audience**: one group, the situation that brings them here, and the traffic source (ad, search query, email, referral). The headline must continue the sentence that the source started.
- **The one action**: sign up, book a demo, buy, join a waitlist, download. Everything else on the page is secondary or removed. No top navigation that leads away on a campaign page; a homepage keeps a short one.
- **Awareness**: do they know the problem, the category, the product? Less awareness needs a longer page that starts with the problem; a ready buyer needs the offer and the proof fast.
- **Offer**: what they get, what it costs (money, time, data), what happens right after the click.
- **Raw material**: real numbers, customer quotes, names, screenshots, prices, guarantees. Never invent testimonials, customer logos, statistics, awards or ratings. Where proof is missing, mark it `[NEEDED: ...]` in the copy file, list it in the hand-in, and design the section so it can be dropped.

## 2. Message hierarchy

Write the copy first, in a plain file, in this order. Layout comes after the words work on their own.

1. **Headline**: the outcome for the reader, in their words, 6 to 12 words. Specific beats clever: a number, a time, a named result. Test: does it still make sense without the logo next to it?
2. **Subheadline**: how it delivers and for whom, 15 to 25 words.
3. **Primary call to action**: a verb plus what they get ("Start a free trial", "Get the report"), and one line under it that removes a risk ("No card needed", "Cancel any time") when true.
4. **Proof near the top**: a number of users, a rating with its source, recognisable customer names, one short quote. Only what is true and allowed.
5. **Problem**: the reader's situation in 2 to 3 sentences they would nod at.
6. **How it works**: 3 steps, or 3 to 5 benefits. Each benefit: outcome first, the feature as the reason, a visual of the real product.
7. **Deeper proof**: quotes with full name, role and company, a case with a before and after number, a demo or screenshots.
8. **Objections**: the 4 to 6 real reasons not to act (price, effort to switch, trust, security, "will it work for me"), answered plainly as an FAQ or short sections.
9. **Pricing or offer details**, when the action is a purchase.
10. **Final call to action**: the promise restated in one line and the same button.

Copy rules: second person, present tense, sentences under 20 words, paragraphs of 1 to 3 lines, no lorem ipsum and no placeholder headlines. Cut "best", "leading", "innovative", "seamless" and any claim with no number or name behind it. One idea per section, a heading that carries the message for someone who only scans headings.

## 3. Visual direction

- Use the project's brand, tokens and components. If none exist, choose and state: 1 accent colour plus neutrals, at most 2 font families, one image style. The accent is kept for the call to action.
- **Layout**: one column of sections, content width 1100 to 1200 px, text width 45 to 75 characters, section padding 64 to 120 px on desktop and 40 to 64 px on mobile. Alternate rhythm (text and image sides, background tone) so sections read as separate.
- **Type**: headline 40 to 64 px on desktop and 30 to 40 px on mobile, line height 1.1 to 1.2; body 16 to 20 px, line height 1.5. Text contrast 4.5:1 or more; the button text against the button too.
- **Call to action button**: the highest-contrast element on screen, at least 44 px high, repeated after the hero, after the proof, and at the end. The same label every time.
- **Images**: the real product or real people over stock and abstract art. Every image has a job; decorative ones are cut first.
- **Forms**: the fewest fields that the action needs (each extra field costs conversions); labels above fields; errors inline; the submit button repeats the action label.

## 4. Build

- Semantic HTML: one `h1`, sections with `h2`, `header`, `main`, `footer`, real `button` and `a`. Responsive from 320 px to 1920 px with no horizontal scroll.
- Meta: `title` under about 60 characters, description under about 155, Open Graph title, description and image, favicon, `lang`.
- **Speed budget**: Largest Contentful Paint under 2.5 s on mobile, layout shift under 0.1, interaction response under 200 ms. Total page weight under about 1 MB, hero image under 200 KB, script under about 100 KB compressed, at most 2 font files with `font-display: swap`. Give every image `width` and `height`, modern formats (AVIF or WebP), lazy loading below the fold, and no lazy loading on the hero. No carousel, no autoplay video with sound, no pop-up in the first 30 seconds.
- Keep the call to action working without script where the stack allows it. Wire the form or button to the endpoint the task names; if none is named, leave a clearly marked hook and say so.

## 5. Checks

1. **Above the fold on mobile** (375 x 667 px): without scrolling, a stranger sees what it is, who it is for, and the button. Take a screenshot when a browser is available.
2. **Five-second test**: read only the hero. Can you say what is offered and what to do next?
3. **Scan test**: read only headings and buttons from top to bottom. Is the whole argument there?
4. Every claim has its proof within one scroll. Every link works. Keyboard and focus work. Text zoom 200% holds.
5. Measure the budget with the browser's tools when available, and report the numbers.

## Output

Under `design/landing/<slug>/` in the task's repository, or in the project's own pages folder and stack when the task asks for a live page or the structure makes the place obvious:

- `index.html` with its CSS and optimised assets (opens with no build step), or the page as components in the project's stack.
- `copy.md`: the brief, then all the copy by section, with `[NEEDED: ...]` markers for missing proof.
- `notes.md`: the visual decisions, the measured speed numbers, screenshots at 375 and 1440 px when a browser was available, what the owner must supply, and **what to A/B test**: 3 to 5 tests in priority order, each as `hypothesis | variant A | variant B | metric | why it may win`. Start with the headline, then the call to action label and offer, the hero visual, the proof placement, the form length. One variable per test.

Do not publish, deploy, commit or push unless the task says so, and do not add tracking scripts that the task did not ask for.
