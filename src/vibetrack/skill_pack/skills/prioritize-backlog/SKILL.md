---
name: prioritize-backlog
description: 'Put a backlog in order for a period: clarify the goal, group and deduplicate tasks, score value, urgency, effort and risk with the reasoning shown, map dependencies, say what is cut and why, and make the top items ready to start. Use for "prioritize the backlog", "what should we do next", "plan the sprint", "sort these tasks", "what can we drop".'
---

# Prioritize backlog

An ordered list for the period with the reasoning visible, a clear line between what is in and what is cut, and the top items ready to start. A recommendation: nothing in the tracker is changed unless the task asks.

## 1. Goal of the period

- State the period (a week, a sprint, a quarter) and its one goal as an outcome: "new users reach their first finished task", not "work on onboarding". Take it from the task, the roadmap or the project docs. If there is none or there are several competing ones, ask once; if no answer is possible, propose one, mark it as an assumption and rank against it.
- Record the capacity: who works (people and agent roles), how much time they have, fixed dates and promises already made.

## 2. Collect and clean

- Read every open task: title, description, comments, age, labels, links. Also read TODO lists and issue files in the repository when the task points at them. Read only.
- **Deduplicate**: merge tasks that describe the same outcome; keep the clearest as the main one and list the others as duplicates of it.
- **Group** into 4 to 8 themes by outcome (activation, reliability, a specific feature, debt), not by component.
- **Flag** tasks that cannot be scored as written: no outcome, a solution with no problem, too large to finish in the period (split it into 2 to 4 parts and score the parts), stale for more than 90 days with no activity.

## 3. Score

Score every remaining task on four scales and write one line of reasoning for each score. A score without a reason is not allowed.

| Scale | 1 | 3 | 5 |
|---|---|---|---|
| Value | no link to the period's goal | helps the goal indirectly or for few users | moves the goal directly for most users |
| Urgency | can wait a quarter with no cost | cost of delay grows each week | a date, a blocker for others, or a live problem |
| Effort | under a day | about a week | more than two weeks or unknown |
| Risk | known work, easy to undo | some unknowns | touches data, money, security or cannot be undone |

Priority = (Value x 2 + Urgency) / Effort. Risk does not change the number; it sets the handling: risk 4 or 5 means a spike or a smaller first step goes before the task. Use real evidence for value where it exists (number of requests, affected users, revenue at stake, with source); mark the rest as judgment. Effort is an estimate by role, not a promise: say who should confirm it.

The formula sorts; it does not decide. After sorting, adjust by hand where the number is plainly wrong, and say where and why.

## 4. Dependencies and order

- For each task in the upper half: what it needs first (another task, a decision, access, a design) and what it unblocks. A task that unblocks 3 or more others moves up.
- Order the work so no task starts before what it depends on. Mark the chain that decides the period's finish date.
- Fill the capacity to about 70 to 80%. The rest is for bugs and what nobody saw coming.

## 5. The cut line

Draw one line. Above it: what fits the capacity. Below it, three lists, each item with a one-line reason:

- **Later**: valuable, does not fit this period; the condition for it to come back.
- **Needs information**: cannot be ranked until a named question is answered, and by whom.
- **Drop**: duplicates, stale items, work with no link to any goal. Recommend closing, with the reason the author would accept.

## 6. Make the top ready

For the top 3 to 7 items, rewrite each so it can be started without a meeting:

- **Outcome**: what is true for the user when it is done, in one sentence.
- **Acceptance criteria**: 2 to 5 checks with a yes or no answer.
- **Owner role**: which role does it (developer, designer, copywriter, analyst) and which role reviews it.
- **Size** and what is out of scope. Dependencies and the first step.

## Output

Save under `product/backlog/` in the task's repository, unless the task says otherwise:

1. `YYYY-MM-DD-priorities.md`: the goal and capacity (assumptions marked), the ordered list above the line with scores and reasons, the dependency notes, the three lists below the line, the top items in ready form, the hand adjustments, and the questions for the owner.
2. `YYYY-MM-DD-backlog-scores.csv`: task id, title, theme, value, urgency, effort, risk, priority, depends on, decision (do, later, needs information, drop), reason.

Write in the language the team works in. The summary in the answer: the goal, the top 5 in order with one reason each, what is cut and why, and the decisions the owner must make.

Do not reorder, edit, close, create or assign tasks unless the task says so; then change only what was asked and list every change made. Do not commit or push unless the task says so. When blocked, say exactly what is needed to continue.
