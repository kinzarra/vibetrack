---
name: product-brief
description: 'Write a product brief (PRD) a team can build from: problem and evidence, users, goal and success metric, scope and non-goals, user stories with testable acceptance criteria, edge cases, risks, open questions and rollout. Use for "write a PRD", "write a brief for this feature", "spec this out", "turn this idea into requirements".'
---

# Product brief

One page that lets a team decide, then the detail that lets them build without coming back with questions.

## 1. Ground it

- Read the task, then the product itself: README, docs, the code of the area the feature touches, existing briefs under `product/`, open tasks on the same topic. Use the product's own names for screens, objects and roles.
- Collect the evidence for the problem: support requests, reviews, interview notes, analytics, a competitor's behavior. When a connector to analytics is there, read the numbers (read only) and record period and source. No evidence found: say so in the brief. Do not manufacture it.
- If the problem or the user is unclear after reading, ask once and say exactly what is needed.

## 2. One page first

Write this page before any detail, and keep it to one screen:

| Field | Content |
|---|---|
| Problem | what goes wrong today, for whom, how often, what it costs them. No solution in this line. |
| Evidence | the facts with their sources; mark each as data, quote, or assumption |
| Who | the primary user and their situation; secondary users; who is explicitly not served |
| Goal | the change in user behavior the work should cause |
| Success metric | one metric with baseline, target and date ("activation 31% to 40% within 60 days of release"), plus 1 or 2 guardrail metrics that must not get worse |
| Scope | 3 to 7 bullets of what is built |
| Non-goals | what is deliberately left out and why; each one a thing someone would reasonably expect |
| Biggest risk | the one assumption that, if wrong, makes this not worth building |

A baseline that is not known is written as "unknown, to be measured by ...". Never write a made-up baseline or target.

## 3. Detail

**User stories.** 3 to 10, ordered by priority and marked must, should or could. Format: "As a [role], I want [action], so that [outcome]". Each is small enough to build and review on its own.

**Acceptance criteria.** 2 to 6 per story, each one checkable by a person or a test with a yes or no answer:

- Format: "Given [state], when [action], then [observable result]".
- Use numbers and exact words: "the list loads in under 2 seconds with 1,000 items", "the button reads Save draft", not "fast" or "clear".
- Cover the unhappy path in at least one criterion per story.

**Edge cases.** Go through this list and write what happens in each that applies: empty state, first use, very large input, slow or no network, wrong or missing permissions, two people editing at once, repeated click or retry, invalid input, interrupted flow, existing data created before this feature, other languages and long strings, mobile width, keyboard and screen reader use.

**Dependencies and risks.** A table: item, type (technical, design, legal, data, another team, third party), likelihood, impact, what reduces it, owner role. Include data migration, privacy and what must be reversible.

**Open questions.** Numbered, each with who can answer it and what is blocked until it is answered. A question that changes scope goes on page one as well.

**Rollout.** Stages (internal, a share of users, everyone) with the condition to move to the next, the flag or switch to turn it off, what is measured from day one and where, what users are told (changelog, docs, in-product hint), and the date the success metric is reviewed.

## 4. Check before handing in

1. Could a developer who has never heard of this start from the brief alone? Could a tester write the test cases from the acceptance criteria alone?
2. Does every scope bullet trace to the problem? Cut the ones that do not, or move them to non-goals.
3. Is every number sourced or marked as an assumption?
4. Does the brief say what and why, and leave how to the builders, except where a constraint is real?

## Output

Save under `product/briefs/` in the task's repository, unless the task says otherwise: `YYYY-MM-DD-<slug>-brief.md` with the one page at the top, then stories with acceptance criteria, edge cases, dependencies and risks, open questions, rollout. Write it in the language the team works in.

The summary in the answer: the problem and goal in two sentences, the success metric, the scope and the main non-goals, the number of stories, and the open questions that need the owner's decision.

Do not create tasks, change the backlog or edit code unless the task says so. The brief recommends; the owner decides. Do not commit or push unless the task says so.
