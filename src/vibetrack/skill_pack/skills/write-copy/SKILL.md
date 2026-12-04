---
name: write-copy
description: 'Write product and marketing copy from the real product: landing pages, feature announcements, UI text and emails, with headline options, an edit pass, a fact check and variants for testing. Use for "write the landing page", "announce this feature", "rewrite this email", "fix the texts in the interface", "make this copy better".'
---

# Write copy

Copy one reader can act on: a draft ready to paste, the options worth testing, and a list of every claim with where it was checked.

## 1. Reader and action

Write down four lines before any sentence of copy. If one cannot be filled from the task or the repository, ask once and say exactly what is missing.

- **Reader**: one person, their situation, what they already know, where they will read this (search result, inbox, inside the product).
- **Action**: the one thing they should do after reading. One piece, one action.
- **Promise**: what changes for them, in one sentence without the product's name.
- **Proof**: what makes the promise believable: a feature that exists, a real number, a real customer, a demo, a screenshot.

## 2. Voice and facts

- Read the project's existing texts first: README, landing pages, interface strings, changelog, past emails. Take the voice from them: form of address, sentence length, words the product uses for its own things. Copy 3 sentences that sound most like the project and keep them beside the draft.
- Build a fact list: every feature, limit, price, platform and date the copy will mention, each with the file or page it comes from. Check features against the code or the running product, not against older marketing.
- Write in the language of the reader. Keep product terms exactly as the interface spells them.

## 3. Structure

| Piece | Order | Limits |
|---|---|---|
| Landing page | headline, subhead, primary button, proof, 3 to 5 benefit blocks, how it works, objections, repeat button | headline under 10 words, subhead under 25 |
| Feature announcement | what is new, who it is for, how to try it, what changed for existing users | lead under 40 words, one screenshot idea per block |
| UI text | label, hint, empty state, error, confirmation | button 1 to 3 words starting with a verb; error says what happened and what to do next |
| Email | subject, preheader, opening line, body, one button, signature | subject under 50 characters, preheader under 90, body under 150 words |

- **Headlines**: write 10, keep 3. Each of the 3 uses a different angle: the outcome, the problem removed, the proof.
- **Lead**: the first two sentences must work alone for a reader who stops there.
- **Body**: one idea per paragraph, the benefit first and the feature that delivers it second.
- **Call to action**: names what happens next ("Start a free project"), not "Submit" or "Learn more".

## 4. Concrete over abstract

Replace every general word with the specific thing: "fast" becomes the measured time, "easy" becomes the number of steps, "many teams" becomes the count or is cut. If no specific fact exists, cut the sentence. Use the reader's own words for the problem when the task gives reviews or support questions.

## 5. Edit pass

1. Cut a third of the words. Start with the first paragraph: it is usually warm-up.
2. Remove hedges (might, can help, some, quite, in order to) and cliches (unlock, seamless, game-changing, next level, in today's world).
3. Read it aloud. Rewrite every sentence that needs a second breath or a second read.
4. Check each sentence against the fact list. A claim without a source line is removed or marked `[needs confirmation: ...]`.
5. Check the action: one button, the same wording each time it appears.

## 6. Variants

Give 2 or 3 variants of the part that matters most (headline and subhead, subject line, button). Each variant changes one thing, and a note says what it tests. No variant may promise more than the product does.

## Output

Save under `marketing/copy/` in the project's reports folder (VibeTrack names it in the task; without one, in the task's repository), unless the task names a place or asks to edit the texts in the source files directly:

1. `YYYY-MM-DD-<slug>.md`: the four lines from step 1, the recommended version in full, then the variants, each labeled with what it tests.
2. In the same file, a **Fact check** table: claim, source (file path or URL), status (confirmed, needs confirmation).

The summary in the answer: the recommended headline and call to action, what was cut or left open and why, and what the owner must confirm before it goes live.

Rules: no invented numbers, quotes, customers, logos or awards. A missing proof is written as a gap, never filled in. Never send, publish or post the copy: the owner does that. Do not commit or push unless the task says so.
