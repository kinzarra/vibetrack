---
name: ship-release
description: Prepare a release with a checklist covering what changed, version and changelog, migration order, configuration and secrets, smoke checks, monitoring and a rollback plan. Use for "prepare the release", "release checklist", "is this ready to deploy", "cut version", "write the release notes".
---

# Ship a release

The result is a release that is ready to go and a document that says what is in it, how to deploy it, how to tell that it works and how to undo it. Nothing is deployed, tagged or pushed unless the task says so in words.

## 1. Establish what is in the release

- Find the last released revision (the latest tag, the version file, the changelog) and list every change since then: the commits and the merged tasks.
- Group the changes: features, fixes, breaking changes, schema changes, dependency updates, configuration changes, internal only.
- For each task, check that it was reviewed and closed. List anything in the range that is unfinished, behind a flag or not reviewed.
- Read the full diff summary for surprises that no task mentions: changed dependencies and lock files, new environment variables, changed build or deploy files, new background jobs, new external calls.

## 2. Version and changelog

- Follow the project's versioning scheme. With semantic versioning: a breaking change raises the major number, a new backward-compatible feature the minor, fixes only the patch.
- Update the version in every place the project keeps it. Search for the old version string to find them all.
- Write the changelog entry in the project's existing format, for the reader who uses the product: what is new, what changed, what was fixed, what breaks and what to do about it. No internal task jargon, no commit subjects pasted in.
- Breaking changes and required actions go at the top of the entry.

## 3. Pre-release checks

- From a clean checkout of the release revision: install with the lock file, build, run the linter and the full test command. Record the results. A red check stops the release.
- Check that the build artifact is the intended one: version stamp, no debug settings, no test data, no secrets inside.
- Run the dependency audit of the ecosystem when one exists. List known vulnerabilities with their severity.

## 4. Migrations and order

- List every schema and data migration in the release in the order it runs. For each: how long it takes on real data sizes, what it locks, whether it is reversible.
- State the deploy order. The safe default is: backward-compatible schema changes first, then the application, then cleanup migrations in a later release. Flag any migration that needs the old application to stop first.
- Check that the previous application version works against the new schema, in case the application is rolled back.
- Long backfills and one-off scripts are listed as separate steps, with who runs them and when.

## 5. Configuration and secrets

- Compare the configuration the code reads against the sample configuration and the deploy configuration. List every new, renamed or removed setting, with its default and which environments need it.
- For each new secret: its name, where it must be set and who can set it. Confirm presence by name only. Never read, print or copy a secret's value.
- List new external requirements: services, queues, buckets, scheduled jobs, domains, firewall rules, permissions, feature flags and their starting state.
- Anything missing in the target environment is a blocker and is named in the report.

## 6. Smoke checks and monitoring

- Write 5 to 10 smoke checks to run right after deploy, each with the exact step and the expected result: the health endpoint, sign-in, the main user flow, each new feature once, one write and one read through every changed integration.
- Name what to watch for the first 30 to 60 minutes: error rate, response times, queue depth, job failures, resource use, the logs of the changed components. Give the level that means "roll back", for example an error rate twice the baseline for 5 minutes.
- Run the smoke checks locally or on a staging environment when one is reachable from the worktree, and record the results.

## 7. Rollback plan

- The exact steps to return to the previous version: the artifact or revision, the command or the pipeline, the expected duration.
- What rollback does to data: which migrations are reversed, which are not, what happens to records written by the new version.
- Flags that turn the new behaviour off without a rollback.
- The point of no return, if there is one, and what must be confirmed before crossing it.

## 8. Report

Save the release notes where the project keeps them and hand in:

1. **Verdict**: ready; ready after the listed actions; not ready (the blockers).
2. **Contents**: the grouped change list with the version number.
3. **Check results**: build, lint, tests, audit, with the commands.
4. **Deploy steps** in order, including migrations and manual steps.
5. **Configuration and secrets to set**, by name.
6. **Smoke checks and monitoring**, with the rollback trigger.
7. **Rollback plan**.
8. **Risks and open items**.

Rules: never deploy, publish, tag, push or merge unless the task says so; prepare and report instead. Never run anything against production from the worktree without that instruction. When blocked, state exactly what is needed: the access, the value to be set, the decision.
