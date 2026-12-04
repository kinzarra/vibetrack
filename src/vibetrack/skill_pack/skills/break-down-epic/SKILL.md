---
name: break-down-epic
description: Split a large task into outcome-shaped subtasks that can each be built and reviewed alone, with order and dependencies, acceptance criteria, the role for each, risks and explicit out-of-scope items. Use for "break this down", "split the epic into tasks", "plan the work for", "create subtasks", "what are the steps to build".
---

# Break down an epic

The result is a set of subtasks that a team can start on today: each one delivers something checkable, fits one review, names who should do it and what must be finished first.

## 1. Understand the whole before cutting it

- Read the epic, its comments and linked documents. Write the outcome in one or two sentences: who can do what when it is all done, and how that will be seen.
- Write the epic's own acceptance criteria as a numbered list. Every subtask later traces to at least one of them, and every one of them is covered by at least one subtask.
- Read the code where the work will land: the modules involved, the existing patterns, the tests, the current state of anything half-built. A breakdown made without reading the code produces subtasks that do not fit it.
- List the unknowns. An unknown that changes the shape of the plan becomes the first subtask (a time-boxed investigation with a written answer) or a question to the owner. Do not plan past it as if it were settled.
- Check the roles available in the project (the agents and people, with their roles) so that every subtask can be given to someone who exists.
- When you save the subtasks in VibeTrack (`create_task`), name for each one who does it (`assignee`: the agent whose direction and role fit, from `list_projects`) and, in a project with several repositories, the one it changes (`repository`). A task saved without an assignee goes to the project's general agent, and a run changes its own copy of one repository only.

## 2. Cut into outcome-shaped slices

- Slice by outcome, not by layer. "User can upload an avatar (storage, endpoint, form)" is a slice. "All database work", "all backend", "all frontend" are not: nothing can be checked until the last one lands.
- When the roles are split by layer, cut a slice into layer subtasks only below an agreed contract: first a subtask that fixes the interface (shape, errors, examples), then the two sides in parallel against it, then one that joins and verifies them.
- Start with the thinnest end-to-end path that works, even if it is ugly: one case, the happy path, no options. Then add slices for more cases, errors, edges, polish.
- Each subtask:
  - leaves the product working and the main branch releasable, with unfinished parts behind a flag or unreachable;
  - can be reviewed alone, about one day of work or 400 changed lines at most. Anything bigger is cut again;
  - has one owner and one role;
  - can be checked by someone who did not build it.
- Separate what carries a different risk: schema changes, refactoring needed first, dependency upgrades, data backfills. Each is its own subtask, placed before the feature work that needs it.
- Include the work that is easy to forget: tests and a QA pass, documentation, the migration of existing data, configuration and secrets for each environment, monitoring, removal of the flag and of old code, release notes.
- Aim for 4 to 12 subtasks. Fewer than 3 means the task was not an epic. More than 15 means group them into phases and detail only the first phase.

## 3. Order and dependencies

- For each subtask list the subtasks that must be closed before it starts. Keep the dependencies real: "needs the interface from 2", not "feels like it comes later".
- Put first: whatever removes the most uncertainty, then what unblocks the most other subtasks.
- Mark what can run in parallel. Two subtasks that edit the same files are not parallel, since each agent works in its own worktree and the changes will conflict. Put them in sequence or redraw the cut.
- Check for cycles and for a subtask that everything waits on; split that one further.
- Mark the points where the owner should look before work continues: after the investigation, after the first end-to-end slice, before anything irreversible.

## 4. Write each subtask

```
Title: the outcome, starting with a verb ("Show upload progress in the avatar form")
Role: backend | frontend | QA | reviewer | junior developer | ... (one of the project's roles)
Depends on: the subtasks that must be closed first, or "none"
Context: 2 to 5 sentences. Why, where in the code (files, modules), the example to follow.
Scope: what to do, as a short list.
Out of scope: what not to touch here, and which subtask covers it.
Acceptance criteria: 3 to 6 checks that can be observed, each stated as a result.
Size: S (hours) | M (about a day)
Priority: as the project marks it
```

- A subtask must be understandable by itself. The person or agent doing it sees only this text and the repository, not the epic discussion. Put the decisions already made into Context.
- Acceptance criteria are results: "a 6 MB file is rejected with the message 'File is larger than 5 MB'", not "validation works".
- Match the role to the work: narrow, example-following changes to a junior developer; schema, security and cross-module work to a senior role; verification of each user-visible slice to QA; a design note before a contested structural change to the architect role.
- Give no subtask to a role that the project does not have. Say which role is missing.

## 5. Risks and out of scope

- **Risks**: for each one, which subtask it sits in, what would show it early and what the fallback is. Put risky subtasks early.
- **Out of scope for the epic**: write the list plainly: related ideas, nice-to-haves, cleanups, cases not handled. Each with one line on why, so that nobody quietly adds it back.
- **Assumptions**: what was taken as given, and what changes in the plan if it is wrong.
- **Open questions** for the owner, each with the subtasks it blocks.

## 6. Output

1. **Outcome** of the epic and its numbered acceptance criteria.
2. **Subtask list** in execution order, each in the format above.
3. **Dependency view**: the order as lines such as `1 -> 2 -> (3 | 4) -> 5`, with the parallel groups marked.
4. **Coverage check**: each epic criterion with the subtasks that deliver it.
5. **Risks, out of scope, assumptions, open questions**.
6. **First step**: which subtask starts now.

Create the subtasks in the tracker when the task asks for that and the tool is available: as children of the epic, with dependencies, role and priority set. Otherwise hand in the list for approval.

Rules: planning only. Do not write application code, do not start the subtasks, do not commit or push. Do not invent requirements the epic does not contain; propose them as open questions. When the epic is too vague to split, stop as blocked and state exactly which answers are needed.
