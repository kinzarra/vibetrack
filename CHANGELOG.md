# Changelog

All notable changes to VibeTrack. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). The dashboard's About page shows
this file: each release is a `## [x.y.z] - YYYY-MM-DD` heading, an optional
title in italics on the next line, then `### Added`, `### Changed` and
`### Fixed` lists.

## [Unreleased]

## [0.6.0] - 2026-12-02
_Your team, on a budget_

### Added
- **Epics**: tick "Epic" on a big task and a Product Owner agent reads your project, splits the work into subtasks for the right agents (design to the designer, server work to the backend engineer) with a model each, and shows you the plan. Approve it and the subtasks run in a safe order; the epic comes back to you when they are done.
- **Architect** and **Team Lead** roles in the agent gallery: Opus, high effort, Edits only; they read the code and git history and change only docs and plans.
- Backups of the database: a copy before every migration and one a day in `~/.vibetrack/backups`, the last seven kept.

### Changed
- On the agent form, the tick on a selected Model or Effort option sits next to its label instead of at the edge of the box.
- A dashboard tab in the background stops polling; open tabs poll every 5 seconds instead of 3 (a running run's log still every 3).
- A request that fails (a server error, no connection, no answer in 30 seconds) says so instead of a button that seems to do nothing.
- The scheduler's queries on every tick use indexes instead of reading whole tables.

### Fixed
- Test runs no longer leave daemons running for days: a daemon started by a test stops as soon as the test process is gone, and each test module stops the daemons it started. 18 such daemons were found on the developer's Mac.
- Spotlight no longer indexes run worktrees (each a full checkout, often with its own `.venv`): they now live in `~/.vibetrack/worktrees.noindex`.

### Changed
- Fewer merge conflicts, so fewer agent runs to settle them (a quarter of a week's usage went there): `CHANGELOG.md` merges by keeping both sides, and asset URLs carry a hash of the file instead of hand-bumped `?v=` numbers.
- The database is compacted once a week when a fifth of it is free and no run is working.
- Agents are told to work economically: read only what the task needs, run only the relevant tests while iterating and the full suite once at the end.

### Added
- **Usage** page: how much of your subscription the agents use now and this week, a forecast of when the 5-hour window runs out, the runs by agent and by model, the most expensive tasks, and how many runs were wasted (cut off, stopped, done again).
- Three profiles, **Economy**, **Balance** and **Maximum**, set how hard agents work in one click: how many at once, how much opus, how many tasks wake after the limit resets, and when the queue pauses for the rest of the week. Every value can be fine-tuned.
- **Auto** model for agents and tasks: VibeTrack picks per run, haiku for text-only work, sonnet for ordinary work, opus for risky work (migrations, schema, security, architecture) or after two failed runs, within an opus limit. The run page shows the model and why.
- **Epics**: tick "Epic" on a new task (or "Turn into an epic"), and a Product Owner agent reads the project without changing it and proposes subtasks, each with an agent, a model and acceptance criteria. Subtasks that change the same files run one after another. Approve the plan (drop subtasks, change agents or models) or send notes to plan again; approved subtasks go to the queue, and the epic comes back to Review when they are all closed.
- A **Product Owner** role in the agent gallery.
- **Auto** model: VibeTrack picks a model per task, a light one for text, the standard one for ordinary work, the strongest one only for risky work or after two failed tries. The run page says which and why.
- **Usage** page: how much of your subscription agents use, when the 5-hour window runs out at this pace, spend by agent and by model, the most expensive tasks and the wasted runs. Profiles **Economy**, **Balance** and **Maximum** set how hard agents work in one click.
- **Blocked** status: a task whose agent is stuck waits in a column of its own with the reason, and the person or agent you named (**When blocked, tell**) hears about it. Answer it and the agent continues.
- **Reviewers**: a task in Review has a reviewer, you or an agent, with an explicit **Approve** or **Request changes**.
- People can log in with their own session; the groundwork for inviting teammates.
- A daily copy of the database in `~/.vibetrack/backups` (the last seven kept), and one before every upgrade of it.
- A step-by-step guide for people new to the command line, in English and Russian.

### Changed
- The merge queue tries a branch's database changes on a copy of your database before it merges, and two tasks that change the same files no longer merge at once.
- Fewer merge conflicts and fewer runs to settle them, so less of your subscription goes to merging.
- A dashboard tab in the background stops refreshing itself; a request that fails now says so.
- Forms, About, Usage and the agents page share one layout; About plays the demo video.
- Agents are told to work economically: only the files and tests a task needs.
- Upgrading signs every browser out once: open the dashboard again with `vibetrack open`.

### Fixed
- The dashboard no longer shows a server error after an upgrade: it says "VibeTrack is updating" and the scheduler restarts on the new version by itself.
- A failing database upgrade no longer makes the scheduler restart in a loop: the reason is in `vibetrack status` and on Home.
- Code run from an agent's branch can no longer change your live database.
- Run folders are no longer indexed by Spotlight, and test runs no longer leave background processes behind: both kept the Mac busy.

### Security
- `vibetrack open` gives a login link that works once and only for 10 minutes. Run `vibetrack secret --rotate` once to retire older links.
- Updates check the release's signature once the release key is published.

## [0.5.0] - 2026-12-01
_A team of agents_

### Added
- To do is now a queue: agents take its tasks by themselves, oldest first, and each card shows its place or what it waits for.
- A Backlog column for drafts and ideas that agents leave alone until you move them to To do.
- Several agents can work at once, each in its own git worktree and branch, so your working copy is never touched (`vibetrack config workers` sets how many).
- A Review column: finished work waits for you with the diff of what the agent changed, and you reply, send it back or mark it done.
- A merge queue merges accepted work one branch at a time, runs your project's check, and asks the agent to fix conflicts or failing checks.
- Merge by itself: a project with a check command can merge finished work without Accept, and **Revert** undoes it.
- A **Stop** button (and `vibetrack stop`) ends a queued or running run.
- Subtasks, dependencies, priority (P0 to P3) and a due date; a task waits until the tasks it depends on are closed.
- Task numbers count inside each project, so a new project starts at `KEY-1`; old references still work.
- Assign a task to a person as well as to an agent; agents never run a person's task.
- Every comment shows its author: you, an agent, another person or VibeTrack itself.
- Icons for agents and logos for projects.
- A Home page with what needs your attention, who is working now, what runs next and how much disk VibeTrack uses.
- A banner when a new release is out on GitHub, with its notes and **Update now** (`vibetrack update` in the terminal).
- `vibetrack restart --wait` restarts the scheduler once the agents finish, instead of cutting their runs off.
- A run that hits the subscription's usage limit now waits and continues by itself when the limit resets.
- A role gallery and import of agents from Claude Code agent files or GitHub.

### Changed
- One page layout across the dashboard: the same heading, widths and spacing on every page.
- Attachments, run logs and old worktrees take far less disk: images are shrunk to WebP, duplicates are kept once, and old files are cleaned up by themselves.
- `vibetrack install` run again with nothing changed no longer restarts the daemon and interrupts the agents.
- Autopilot is replaced by the To do queue; moving a task to In progress starts its agent at once.
- A task created from a Claude Code session lands in Backlog: only you queue work for agents.
- After updating from 0.4.0, run `vibetrack install` once so the scheduler starts with the new settings.
- For contributors: tests run in parallel (about 20 s) and can never reach your real `~/.vibetrack` or LaunchAgent.

### Fixed
- A task moved to In progress no longer sits there with nobody working on it.
- Replying from Review continues the agent's own session when it worked in a worktree.
- A run that changed nothing is no longer shown as a success.
- Pages no longer scroll sideways on a phone.

### Security
- The dashboard needs a login: `vibetrack open` signs your browser in, so other programs on your computer cannot use it.
- Code that is not the installed one, including an agent's own copy of VibeTrack, can no longer change your live database.
- Background runs are kept away from VibeTrack's own data, and Locked runs can no longer be loosened by your Claude Code settings.

## [0.4.0] - 2026-12-01
_Agents on the board_

### Added
- Attach screenshots and files to a task: paste with Cmd+V, drop them, or browse. The agent gets them together with the prompt.
- Access modes for background runs: Auto (the default), Edits only and Locked, plus "Always allow" stickers for file edits, shell, web and your MCP connectors.
- Named agents with their own model, effort, access and working rules. A task that another agent is working on shows who it is in one line.
- Autopilot: a task in To do gets a new agent, a task in In progress is continued by the same agent.
- A run interrupted by a restart or an update resumes the same Claude session and continues where it stopped.

### Changed
- Redesigned task, run and project pages.

## [0.3.0] - 2026-12-01
_Claude in the loop_

### Added
- An MCP server for Claude Code: in any session say "take LAND-12" and Claude reads the task, does it and marks it done with a summary.
- A folder picker for new projects that finds the git repositories in your home folder.
- Repository roles such as `backend` and `frontend`, so Claude knows which folder is which.
- Your subscription's usage limits in the dashboard header.
- Markdown in run results and comments.

### Changed
- Runs use your Claude subscription only: API keys exported in your shell are ignored unless you opt in.
- A run ends with the agent's own verdict: when the agent could not do the work, the run is shown as blocked and the task goes back to To do instead of Done.

## [0.2.0] - 2026-11-30
_Dashboard_

### Added
- A local web dashboard at http://127.0.0.1:7878 with Recurring, Tasks and Projects tabs, task pages and readable run logs.
- Live updates: rows and cards change state by themselves while runs progress.
- Project tabs to switch between projects without reloading the page.
- Create and edit projects and tasks without the terminal.

### Changed
- The dashboard answers only on 127.0.0.1, refuses requests from other sites, and needs a per-process token for every change.

## [0.1.0] - 2026-11-30
_Run engine_

### Added
- Projects, tasks and run history in a local SQLite database in `~/.vibetrack`.
- A background scheduler: schedules like `daily 09:00`, `weekdays 09:00` or `every 2h`, one run after the Mac wakes up for any slots it missed, never two runs of one task at the same time, retries for failed runs, and recovery after a crash.
- Starts at login as a macOS LaunchAgent (`vibetrack install`).
- A command-line interface for projects, tasks, runs and status.
- A secret scan with gitleaks before every commit.
