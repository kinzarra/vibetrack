---
name: implement-feature
description: Take a task from its text to a finished, tested change that follows the project's own conventions and is ready for review. Use for "implement this feature", "add support for", "build the endpoint", "make it possible to".
---

# Implement a feature

The result is the smallest change that meets every acceptance criterion, passes the project's checks and can be reviewed in one sitting, plus a report that says what was built and how it was verified.

## 1. Understand the task

- Read the task, its comments and every linked task or document. Write the acceptance criteria as a numbered list. If the task has none, derive them from the text and mark them "derived" in the report.
- For each criterion name how it will be checked: a test, a command, a request, a screen.
- Stop as blocked when a criterion can be read two ways and the two readings lead to different code. Ask one precise question and name both readings. Do not block on details the code already answers.

## 2. Read the code before writing any

- Find the entry point the feature hangs on (route, command, screen, job) and follow one existing feature of the same kind from entry point to storage and back.
- Note the conventions that feature uses: file layout, naming, error handling, validation, logging, configuration, how tests are arranged and named.
- Read the project's contributor notes (README, CONTRIBUTING, agent instruction files, lint and formatter configuration) and the last 10 to 20 commit subjects.
- Find the project's commands for build, lint, type check and tests in its scripts, task runner or CI configuration. Run the tests once before changing anything and record failures that already exist.

## 3. Plan the smallest change

- List the files to change and the reason for each. More than about 10 files or 400 changed lines means the task is probably several tasks: say so in the report, or propose a split and stop as blocked when the task gives no order.
- Reuse what exists (helpers, components, validators). A new dependency, a new pattern or a new configuration key needs a reason written in the report.
- Decide what stays out. Refactoring unrelated code, renaming, reformatting and fixing unrelated bugs stay out; list them as follow-ups.
- Schema changes, public interface changes and anything that deletes data need the task to ask for them.

## 4. Build

1. Where the project has tests, write the tests for the acceptance criteria first and see them fail for the right reason.
2. Implement in thin steps that keep the code runnable: data and types, then logic, then the interface, then wiring.
3. Handle the unhappy paths of every input that crosses a boundary: missing, empty, too long, wrong type, duplicate, no permission, dependency down.
4. Keep the existing behaviour for existing callers unless a criterion says otherwise. New behaviour that can break callers goes behind the project's flag mechanism when it has one.
5. Update the documentation, examples, changelog entry and configuration samples that the change makes wrong.

## 5. Verify

- Run the project's formatter, linter, type check and the full test command. Zero new failures and zero new warnings.
- Exercise the feature the way a user would: start the app, call the endpoint, run the command. A passing unit test is not proof that the feature works when wired.
- Walk the numbered criteria again and write the evidence next to each.

## 6. Self-review the diff

Read the whole diff top to bottom as a reviewer would:

- No leftovers: debug output, commented-out code, unresolved markers, unused imports, stray files, generated artifacts.
- No secrets, tokens, personal data or machine-specific paths.
- Every changed line belongs to the task. Revert the ones that do not.
- Names say what things are; new errors carry a message a user or an operator can act on.
- Each new branch has a test, or the report says why it does not.

## 7. Report

1. **What was done** in 2 to 4 sentences, in terms of behaviour.
2. **Acceptance criteria**: each one with met / not met and its evidence.
3. **Files changed**, grouped by purpose.
4. **Checks run**: the exact commands and their results (tests passed and failed, lint, type check), and failures that existed before the change.
5. **Decisions and assumptions**, each with its reason.
6. **Not done and follow-ups**, including anything found and left alone.
7. **How to try it**: the steps or the command.

Rules: work only in the task's worktree. Do not commit, push, merge or deploy unless the task says so. Never print secret values; refer to them by name. When blocked, state exactly what is needed: the decision, the access or the missing information.
