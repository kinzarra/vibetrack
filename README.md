# VibeTrack

A local task tracker for people who work with Claude Code. It runs entirely
on your Mac: recurring tasks are executed by a small background scheduler,
one-off tasks are handed to a Claude session, and every run leaves a status
and a short summary you can read later.

<p align="center">
  <a href="https://youtube.com/shorts/adng8U3lMTw">
    <img src="docs/demo.png" alt="Watch the VibeTrack demo on YouTube" width="360">
  </a>
  <br>
  <a href="https://youtube.com/shorts/adng8U3lMTw">Watch the one-minute demo</a>
</p>

> Early prototype: the run engine, a CLI, a local web dashboard and an MCP
> server for Claude Code sessions.

**New to the command line?** Follow the step-by-step guide:
[Getting started](docs/GETTING_STARTED.md).

## Requirements

- macOS
- [Claude Code](https://code.claude.com) installed and signed in (check:
  `claude auth status`)
- [uv](https://docs.astral.sh/uv/), a small program that runs VibeTrack with
  the right Python. Install it with
  `curl -LsSf https://astral.sh/uv/install.sh | sh`, then open a new Terminal
  window
- `git` (on a Mac: `xcode-select --install`)

Never used a terminal, or `uv` says "command not found"? The
[step-by-step guide](docs/GETTING_STARTED.md) explains every command and what
to do when one fails.

## Quick start

One command installs everything (git, uv and Claude Code if they are missing,
then VibeTrack itself), signs you in to Claude and opens the dashboard. Paste
it into Terminal:

```sh
curl -fsSL https://raw.githubusercontent.com/kinzarra/vibetrack/main/install.sh | bash
```

It never asks for your password, does not use `sudo`, and is safe to run
again. [Read the script](install.sh) first if you like, or do the same by
hand:

```sh
git clone https://github.com/kinzarra/vibetrack && cd vibetrack
uv sync --frozen

# start the scheduler and the dashboard at login,
# and register the MCP server in Claude Code
uv run vibetrack install

# open the dashboard in your browser, signed in
uv run vibetrack open
```

`vibetrack install` is safe to run again: when the LaunchAgent is already
installed, its plist is what `install` would write and the daemon is alive and
runs the current code, it prints "already installed, nothing changed" and does
not touch the file, the daemon or the MCP registration. It only restarts the
daemon when something changed (the plist, the code after an update, a daemon
that died), and a restart cuts off the agents that are working. So when agents
are working, `install` (and `vibetrack restart`, which restarts the daemon
without touching the plist) changes nothing and exits with an error that names
them:

```
2 agents are working: SITE-3, SITE-7. Restart with --wait (after they finish) or --now (interrupts them)
```

- `--wait`: a soft restart. The daemon stops taking new runs (the queue and the
  schedule), waits for the runs that work to end, and exits; launchd starts it
  again with the new code. Queued runs wait for the new daemon. A changed plist
  is not applied by this (launchd reads it only when the job is loaded): run
  `vibetrack install` again when no agent is working.
- `--now`: restart at once. The running agents are interrupted and continue in
  a new run of the same Claude session, but what they did in this run is lost.

`vibetrack open` opens <http://127.0.0.1:7878> through a one-time login link
(`/login?t=...`), and your browser stays signed in. Opening the address
without signing in shows only "Open VibeTrack from your terminal". Lost the
cookie or use another browser? Run `vibetrack open` again; `vibetrack status
--link` prints the link without opening it. The first screen is **Home**: what needs you,
which agents are working now, what got done, and what runs next. Then,
without the terminal:

1. **Projects → New project**: pick one or more repository folders. The
   picker lists the git repositories it finds in your home folder (type to
   filter) and can browse folders; you can also type any path (`~` works).
   The first pick fills in the project name and key. Give each folder an
   optional label such as `backend` or `frontend`, so Claude knows which
   folder is which. The remote URL is read from the repository's
   `.git/config` (credentials are stripped) and shown on the project card.
2. **Recurring → New recurring task**: a title, the prompt Claude runs in the
   repository, and a schedule such as `daily 09:00`.
3. Wait for the slot, or press **Run now**. The row changes state by itself;
   open the task to read the result, how long it took and the full log, and copy the
   command that resumes the session in your terminal.

One-off tasks live on the **Tasks** tab, in columns Backlog, To do, In
progress, Review, Done and Canceled:

- **Backlog** holds drafts and ideas. Agents leave them alone.
- **To do** is the queue. The scheduler hands its tasks to agents by itself,
  on its next tick (about 20 seconds), higher priority first (P0 to P3,
  P2 by default), then oldest first. A task starts when all of these hold,
  and its card says which one it waits for:
  - a worker is free: at most `workers` runs go at once, all agents and
    projects together (4 by default; "Waits: all 4 slots are busy");
  - its agent has a free place: an agent works on as many tasks at once as
    its **Tasks at once** setting says (1 to 5, default 1; "Waits: agent
    Backend is busy (2 of 2)"). Each is a separate Claude run, so several at
    once use your subscription limit faster;
  - no run works in a folder of its project **without isolation**. A run in a
    git repository gets its own worktree, so runs of one repository go side by
    side (their overlaps are settled when you accept them), and so does every
    other git repository of the project (each run gets a worktree of it too).
    Folders that are not isolated stay locked, one run at a time: a project
    that allows runs without git, and a folder of a project that is not in git
    ("Waits: repository without isolation is busy (SITE-8)");
  - the tasks it depends on are closed, Done or Canceled ("Waits: SITE-3").
    **Run** and moving the card to In progress are refused for such a task too.

  Above 80% of a subscription usage window the queue starts one new run per
  tick instead of all it could. Home warns when agents work in parallel ("2
  agents are working in parallel — the limit is used up faster"). A task whose
  branch changes the same files as another unmerged branch shows "Overlaps
  with SITE-5" on its card and in Review; nothing is blocked by it. The cards
  show their place ("#2 in queue") or what they wait for. Move a task to To do
  to queue it; move it back to Backlog to take it out of the queue (a run that
  already started goes on).
- **In progress** means an agent works on the task now. Moving a card there
  (from Backlog, To do or Review, or picking In progress on the task page)
  starts the task's agent at once, like **Run**, outside the queue: from
  Backlog or To do a new agent, from Review the agent that worked on it
  continues its session with the notes you wrote since its run. A task
  created with **New active task** (the In progress column's "+") starts the
  same way. A task with no agent (none of its own, none for its project, no
  default) does not move: "Choose an agent to take this task." A task whose
  run is still active does not move either.
- **Run** on a task starts it at once, outside the queue, from any column.

### The subscription's usage limit

A run that stops on the Claude subscription's usage limit ("You've hit your
5-hour limit · resets 8:50pm") is not a failure: its status is **usage limit**
(`limited`), not `failed`, and its task does not go to Review.

- A one-off task stays **In progress**, and its card and page say "Waits for
  the usage limit to reset until 20:50". What the agent did stays in its
  worktree.
- The reset time is what the error says (an epoch, or a time with its zone,
  like `8:50pm (Asia/Nicosia)`), else the reset of the used-up usage window
  `claude` reported, else an hour after the run. Until then the To do queue
  pauses too.
- After the reset the scheduler continues every such task by itself, oldest
  stop first: the same session in the same worktree, with the message "The
  subscription usage limit has been reset. Continue from where you stopped."
  If the session cannot be resumed, a new agent starts in that worktree with
  the task's prompt and a note that partial work is already there (`git
  status`, `git diff --stat`). Workers, each agent's **Tasks at once** and
  folders without isolation are respected as for any run.
- Not all at once: two tasks continue per tick (one while a usage window is
  over 80%), and tasks in To do wait their turn behind them, so a limit that
  is still short does not turn into a pile of new failures.
- Home shows one block under **Needs your attention**: "Subscription limit: 3
  tasks will continue at 20:50", the list of the tasks and **Continue now**,
  for a limit that reset earlier or an account you switched; the task page
  has the same button.
- A recurring task is tried again at the reset and the limit costs it no
  retry attempt (a run you started with **Run** is not retried).

When you upgrade from a version without the queue, one-off tasks that were
in To do and never ran are held: Home shows "N tasks in the To do queue"
with **Move all to Backlog** and **Let agents take them**, and nothing old
starts until you choose.

You can also hand a task to a Claude Code session (see below).

### Review

When an agent finishes a one-off task, the task goes to **Review**, not
Done: done, blocked, failed or timed out, it waits for you. A blocked run
shows orange and a failed one red, on the card and on the task page. Only a
person moves a task to Done. Open the task: a **Review** panel at the top
shows the agent, its result and what to do next:

- **Approve** closes the task (**Approve and merge** when the run changed files).
- **Request changes** sends your comment to the agent, which continues
  the same Claude session when it can be resumed (else a fresh agent gets the
  prompt, the previous result and your reply). The task goes back to In
  progress and comes back to Review when the agent finishes. Cmd+Enter does
  this.
- **Just comment** leaves a note: nothing runs and the task stays in Review.

When the run worked in a git worktree, the panel also has a **Changes**
block: the run's branch, the files with their +/- counts and a collapsible
full diff (past 1 MB or 300 files only the summary, and you open the branch).
Below it:

- **Accept (merge)** puts the branch in the **merge queue** (below) and
  answers at once, for example "Queued for merge (2nd)". Nothing runs in the
  web request; the daemon merges it in turn. You never merge by hand:
  conflicts and failing checks go to the agent. (A project set to deliver
  pull requests works differently: see "Pull requests" below.)
- **Discard** deletes the worktree and branch; your working copy is not
  touched and the task stays in Review (reply to try again, or mark it done).
- After the merge the panel says "Merged into main (abc1234)" with
  **Revert**, which adds a revert commit through the same queue. A merge that
  failed shows the reason in plain words with **Retry** and **Return to
  agent** (the agent continues in its worktree with the reason and the output).

Accept and Discard ask to confirm and are unavailable while the agent runs the
task. `vibetrack show <run>` prints the same file summary.

**When the agent changed nothing.** A run whose branch does not differ from
its base commit (no commits, nothing uncommitted) has nothing to accept: the
panel says "The agent changed nothing" instead of Accept and Discard, and
offers **Close** (removes the branch, task to Done) and **Return to agent**
(the agent continues its session with a note). Its worktree folder is
deleted when the run ends. If such an agent also gave no `RESULT:` line, the
run counts as **blocked** (orange); one that wrote `RESULT: DONE` stays done,
because some tasks are answers, not changes.

When your branch has moved on since the run started, the Changes block says
"The branch was made from an older version of main (N commits behind)"; the merge queue
brings the branch up to date by itself.

### Merge queue

Merging used to break in five ways: uncommitted changes in your working copy,
two merges at once, text conflicts with branches made from an older main, branches
that merge cleanly and still contradict each other, and runs that changed
nothing. The merge queue (like GitHub's) takes all of that away from you.
**Accept**, `vibetrack merge SITE-12 [--wait]` (no task: shows the queue) and
auto-merge only add a row to the queue. One worker in the daemon takes the
items strictly one at a time and, for each one:

1. saves uncommitted changes of your working copy (tracked files) as a local commit
   "WIP before merging SITE-12", running your pre-commit hook; when the hook
   refuses, the item fails with that reason and your working copy is untouched;
2. builds the merge in a worktree of its own, `~/.vibetrack/worktrees.noindex/merge-SITE-12`
   on the branch `merge/SITE-12` made from the current main: the run's branch is
   merged there with `git merge --no-ff` (never a rebase: the agent's history is
   not rewritten);
3. on a **conflict** resumes the agent of the task in that merge worktree (its
   Claude session is carried over). It is an ordinary run, shown as "resolving
   merge conflict", and the message lists the conflicting files, the commits
   that came into main and the **tasks** merged there with their titles, so the
   agent keeps the goal of both sides, not only the text. Afterwards the item
   goes back in line (three tries at most);
4. runs the project's **check command** in the merge worktree (15 minutes at most).
   When it fails, the agent is resumed there with the output ("fixing failed
   checks"), twice at most, then the item fails and main is untouched. The
   check is what catches changes that merge cleanly and still contradict each
   other;
5. moves your working copy forward to the finished commit with
   `git merge --ff-only`. Your folder never holds conflict markers or a
   half-done merge. When main moved on in the meantime, the merge is built
   again on top of it, keeping what the agent did, and checked again;
6. removes the merge worktree and the run's worktree. The run's branch stays
   for `worktree_days` (14) days.

When a merge changes VibeTrack's own code (`src/vibetrack/**`) in the
repository the daemon itself runs from, the daemon asks for a soft restart
(`restart --wait`): it takes no new work and restarts once the agents finish.
Until then the dashboard keeps serving the version it started with (its
templates and static files are read into memory at the start), so pages do
not break between the merge and the restart.

A merge cut off by a stop or restart is taken back (`git merge --abort` in the
merge worktree, main untouched) and repeated after the start. A restart that
waits for agents also waits for a merge in flight.

**When a merge fails**, the Review panel shows why in the merge problem panel
(it scrolls into view when it arrives):

- *Your uncommitted changes could not be saved* (the pre-commit hook refused
  the WIP commit): the files (the first 20 lines of `git status --short`) and
  the hook's output, with **Commit my changes and merge**
  (try the WIP commit again) and **Stash my changes, merge, and bring them
  back** (stash, move main forward, `stash apply`; if your changes cannot
  be put back on top of the merge they stay in the stash and the feed says how
  to get them).
- *A conflict the agent could not settle:* the files, with **Return to agent:
  update the branch from main and settle the conflicts** (the agent continues in its own
  worktree with a note naming the files) and **Retry**.
- *Anything else* (a failing check, a detached HEAD, a file in the way): the
  reason in plain words, the output, **Retry** and **Return to agent**.

**Home** has a **Merge queue** block: what is merging, what waits (and its
place), what failed and why, and the last merges. In **Edit project**, **Merging**,
set the **check command** (for VibeTrack itself `uv run pytest -q`; empty means
no check) and **Merge by itself**. Auto-merge is on by default for a project with a
check command: when an agent ends with `RESULT: DONE`, the work is queued without
Accept, and the task reaches Review already merged. You review the result, and
**Revert** takes it back (one commit that undoes what the merge brought, built in
the merge worktree too). The queue does not touch the files you have not
saved to git (new, untracked files stay as they are).

Outside Review the comment box has the same two modes: **Send to agent**
(To do and In progress; off while the agent is working) and **Just
comment**. A Done or Canceled task has **Reopen**, which moves it back to In
progress and sends your text, if any. Comments that went to the agent are
marked "sent to Backend" in the activity feed.

Moving a card to To do queues it for a fresh agent; moving it to In
progress starts its agent at once (from Review, its own session continues
with your notes, see above). Review, Done and Canceled never start anything.
To continue the agent's session with a reply, use **Request changes** or
**Send to agent**. (The Autopilot switch of earlier versions is gone: the To
do queue and the In progress column replaced it.)

### Pull requests

By default a project merges locally, as described above. A project can deliver
its work as pull requests (GitHub) or merge requests (GitLab, also a company's
own host) instead: open the project, find **Delivery** and choose it there.
Every project has its own setting, and a single task can be switched back to a
local merge.

- When a run finishes with changes, VibeTrack pushes the task's branch (only
  branches named `vibetrack/...`, never the base branch, and never forced:
  the one exception is its own branch that was already merged on the host and
  is started again from the new base) and
  opens the pull request. The task's card and Home show its stage with a link:
  "Checks are running", "Checks failed", "Changes requested", "Waiting for
  your merge".
- You review and merge on the host. VibeTrack sees the merge within about a
  minute, brings your working copy up to date when it is clean, and closes
  the task. A pull request closed without merging leaves the task in Review.
- Failing checks go back to the agent (twice at most), and so does feedback
  you write on the pull request.
- One pull request per task. An epic gets one for all of its subtasks: they
  land in the epic's branch, and the pull request opens when all are in.
- An epic whose work is left on branches that are not merged, in any
  repository of the project (agents keep their backend and frontend work on
  branches of their own), gets a merge request task per branch once its
  subtasks are closed: VibeTrack opens the merge request, the task's status
  follows it, and the epic's final report links them all.
- Recurring tasks and runs that change nothing open no pull request.

After the merge VibeTrack keeps watching what the host runs for the merged
commit on the base branch: GitHub Actions workflow runs of the push, or GitLab
pipelines of the push. The task stays Done. When the runs finish its feed says
"Deployed" with a link; when one fails, the task comes back to Review with the
failed workflow and job and the end of its log, and Home lists it, so you
decide whether to reply to the agent for a fix (a new pull request) or close
it. VibeTrack cannot tell a deploy job from a test or lint job, so any failed
one counts. A run the host cancelled (usually because a newer merge replaced
it) is no alarm, and a GitLab pipeline that waits for a manual job is not
taken for a deploy. A repository that runs nothing on its base branch stays
quiet, and watching ends after an hour at most. In Delivery, **Check the
result after it is deployed** (off by default) asks the task's agent to look
at the live system once after the deploy, with your own **How to check**
notes (the address, what to look at): it reads and looks (the code, web pages,
the browser if the agent has it) and cannot run commands or change files, and
answers yes, no or unsure; anything but yes brings the task back to Review
with what it saw.

VibeTrack talks to the host itself; nothing else has to be installed. It needs
an access token: the **Connections** tab says for each host whether it is
connected, and its button opens the host's token page with the name and the
rights already chosen. The token is kept in `connections.json` in VibeTrack's
folder, readable only by you, is sent only to its own host, and agents may not
read it. Delivery on the project page shows, per folder, whether everything
is ready, with **Check connection**.

### Project guide

On a project's page, write what the system is and what each folder is for.
**Project guide** then has Claude read your notes and the folders (it can only
read) and draft one document for every agent: a map of the folders, how the
parts connect, where a change usually goes. Nothing is used until you approve
the draft; you can edit it or write it yourself.

### Your servers, clusters and databases

A task often needs the real system: a log on the production server, a number
from the production database. On the **Connections** tab you describe what
agents may reach, once, and give it to projects; every agent of a chosen
project then knows how to reach it and what it may do there, and Claude Code's
safety check lets those actions through (in the Auto mode).

- **A server** is a host of your `~/.ssh/config`, or an address with a port
  and one of the keys in `~/.ssh`. You can paste the `ssh` command you use.
- **A Kubernetes cluster** is one of the kubeconfig files in `~/.kube`, and,
  if you like, the project's namespaces.
- **A database** is its kind, where it runs and where its settings are: a
  variable of the project's `.env`, or a host, a name and a user.

You tick what is allowed: read files and logs, read a database with SELECT
only, run the project's own commands. Writing to a database, restarting,
deploying and deleting cannot be allowed from here. **Check connection** tries
it before you save.

No key is kept: a key and a kubeconfig are named by their file. A database
password you type or paste goes to the Keychain of this Mac, never to a file
of VibeTrack; runs of the chosen projects get it in their environment
(`VIBETRACK_DB_<NAME>_PASSWORD` and the whole connection string in
`VIBETRACK_DB_<NAME>_URL`), and the check then connects to the host you saved,
not to whatever the project's `.env` names. Without one, the password is
named by the place it is in, and the agent is told to read it there. Either
way it is told never to print it, and runs may not ask the Keychain itself
(`security find-generic-password` would hand out every password VibeTrack
kept, those of other projects too). These are instructions and permission rules, not a
sandbox: "SELECT only" is certain only with a database user that can only
read.

### Reports

What an agent writes for you and not for the product (an audit, a plan, a
research note, a draft of texts) is saved in the project's own folder,
`~/.vibetrack/reports/<PROJECT>/`, not in a repository, so it never travels
with the code into a branch or a pull request. Every run of the project can
read the earlier reports there, and a file named in a report opens in the
dashboard like any other.

### One task after another

- **Continue in a new task**, on a task in Review or Done: choose the agent
  and write the next step. The new task is made in the same project,
  repository and epic, waits for this one, and its agent is given what this
  task asked for and the report it ended with.
- Any task that waits for others gets their texts and final reports the same
  way.
- An agent that finds a problem it may not fix itself (a reviewer, a tester)
  creates a task for the agent whose work it is, with the findings in it. A
  task a run creates like this for its own task starts by itself once that
  task is closed; a run may queue three of them, and anything else a session
  creates waits in Backlog for you.

## Home

Home (`/`) answers, top to bottom: is anything wrong or waiting for me, what
are the agents doing, what got done, what happens next, and how healthy are
my projects and agents. **Needs your attention** lists first the tasks
**waiting for your review** (with the agent, the first line of its result and
a **Review** link, one row per task), the subscription's usage limit
(one block: the To do queue is paused, with the tasks that continue after the
reset and **Continue now**), then other runs that ended
failed, timed out or blocked (until the task succeeds again), one-off tasks
left In progress with nobody on them for more than 30 minutes (with a
**Run** button that starts their agent), recurring
tasks that failed three times in a row or are turned off, repository folders
that no longer exist, and a stopped scheduler; failed runs have a **Run
again** button. **Working now** updates by itself and shows your
subscription usage. Below are runs per day for the last 14 days by result,
the latest finished work with the agent's summary, **Up next** (the first
tasks of the To do queue with their place or what they wait for, then the
next scheduled runs and retries), and compact rows for each project and agent.

## Taking tasks from a Claude Code session

`vibetrack install` registers an MCP server in Claude Code (user scope), so
every session on this Mac can see your tasks. In any session, say:

- "what's on my list?" (inside a project's repository you see that
  project's tasks; ask for all projects to see everything)
- "take LAND-12": Claude reads the task, marks it in progress, does it, and
  hands it in for review with a short summary (the task goes to Review; you
  close it).
- "save this for later as a LAND task": a new one-off task in Backlog. It
  does not run: agents take it only after you move it to To do.

The task page shows these steps with a **Claude** badge, and a
`claude --resume <id>` command to reopen the session that did the work. The
**Copy for Claude** button on a one-off task copies a ready
`cd <repo> && claude 'Take VibeTrack task LAND-12 and complete it.'`.

Sessions can read tasks, take one-off tasks and hand them in for review, comment, and create
one-off tasks (in Backlog). They cannot run tasks or queue them for agents, create or edit recurring tasks, change
schedules, models, allowed tools or prompts, or delete anything: a session
that reads a malicious web page must not be able to plant a scheduled agent.

Register or remove the server on its own with `vibetrack mcp-install` and
`vibetrack mcp-uninstall`.

Schedules: `daily 09:00`, `weekdays 09:00`, `mon,thu 18:30`, `every 30m`,
`every 2h`.

The same things from the terminal:

```sh
uv run vibetrack project add "My site" --key SITE --repo ~/code/my-site
uv run vibetrack project add "Shop" --repo backend=$HOME/code/shop-api --repo frontend=$HOME/code/shop-web
uv run vibetrack task add --project SITE --title "Dependency check" \
  --schedule "daily 09:00" \
  --prompt "Check for outdated dependencies and summarize what changed."
uv run vibetrack status      # is the scheduler alive? where is the dashboard? a pending restart?
uv run vibetrack restart --wait  # restart the scheduler for new code once the agents have finished
uv run vibetrack task list   # tasks, next run, last result
uv run vibetrack run SITE-1  # run a task right now
uv run vibetrack runs        # run history
uv run vibetrack show 1      # one run: summary, how to resume the session
uv run vibetrack stop 1      # stop a queued or running run (or: stop SITE-1)
uv run vibetrack uninstall   # stop the scheduler (your data stays)
```

The dashboard listens on `127.0.0.1` only; set `VIBETRACK_PORT` for another
port. `vibetrack daemon --no-web` runs the scheduler without it, and
`vibetrack web` runs only the dashboard (handy while developing).

Run logs are deleted after 30 days (the runs stay in the history), and the
original attachments of a task 60 days after it is Done or Canceled (see
[Your data](#your-data-and-your-subscription)). Change either with
`vibetrack config`:

```bash
uv run vibetrack config                  # current values and where they come from
uv run vibetrack config log_days 14      # 0 keeps every run log
uv run vibetrack config attach_days 30   # 0 keeps every attachment
uv run vibetrack config attach_days default
uv run vibetrack config workers 6        # runs at once, 1 to 8 (default 4); 1 is one task at a time
```

The values live in `~/.vibetrack/settings.json`, which the daemon reads
itself, so they apply to the scheduler that launchd starts too.
`VIBETRACK_LOG_DAYS`, `VIBETRACK_ATTACH_DAYS` and `VIBETRACK_WORKERS` still
work and win over the file (`vibetrack install` copies them into the
LaunchAgent). The retention values are read at the daemon's next cleanup;
`workers` only when the daemon starts, so run `vibetrack install` after
changing it. Home says so while the daemon still runs with the old value.

### Stopping a run

A queued or running run can be stopped from the **Stop** button on the run
page and in the task's run box (both ask first), or from the terminal:

```sh
uv run vibetrack stop 12        # a run id
uv run vibetrack stop SITE-3    # the active run of a task
```

A queued run is removed from the queue and never starts. For a running one,
VibeTrack kills the agent's whole process group (`claude` and everything it
started: SIGTERM, then SIGKILL after 10 seconds) within a few seconds, from
any process: the dashboard of the daemon, `vibetrack web` and the terminal all
work, because the request is written to the database and the daemon records
the end. The pid is checked before the kill, so a program that took over the
pid of a finished run is left alone. The run ends as **stopped**
(`cancelled`), the feed gets "Run stopped by the user", and nothing is
retried or resumed, unlike an interrupted run. A one-off task stays in **In
progress** (To do would queue it again at once): move it, run it again, or
send the agent a comment. A recurring task keeps its schedule. Files the
agent already changed stay as they are; look at them with `git status`. A
run that already ended cannot be stopped, and the dashboard and the terminal
say so.

### Processes

Asked to start a server and leave it up, an agent does, and the program then
outlives the run. The **Processes** page lists what is running on this Mac:

- **Programs of agents**, one block per task with its project: a short name,
  how long each has been up and how much memory it takes. **Open app** opens a
  local server it serves; **Details** holds the command (passwords, tokens and
  keys in it are hidden), the folder, the process id and the processor share.
- **Other programs**: the Python, Node and other development programs you
  started yourself from a terminal or an editor, by folder. Applications,
  Claude Code and VibeTrack itself are not listed.

**Stop** ends one program, **Stop group** ends what one task left or what runs
in one folder, and **Stop all** ends everything on the page that no running
task needs. A program is asked to quit first and killed three seconds later if
it is still there; files are not touched. What belongs to a task that is still
running is marked and kept by Stop all, and the agent's own process is stopped
by stopping its run. The task's page shows the same programs under **Still
running from this task**.

## What "reliable" means here

- If the Mac was asleep or off at the scheduled time, the task runs once
  after wake, no matter how many slots were missed.
- A task never runs twice at the same time.
- Two runs never change the same files in place at the same time, however
  they were started (the queue, a schedule, **Run**, a reply to the agent).
  Runs in git worktrees of one repository go side by side (each on its own
  branch; overlaps are settled when you accept). A folder the agent changes
  in place takes one run at a time: a folder without git (a project that
  allows it, or a folder of the project outside git); it also
  waits for runs whose worktree is made from it, and they for it. A folder
  inside another counts as the same one, and so does a symlink to it. A run
  whose folders are busy stays queued (it is not failed or lost) and starts
  once they are free, in the order runs were queued, so none waits forever;
  it does not keep a worker busy while it waits. The dashboard says what it
  waits for: "Waits: repository busy with SITE-8". At most `workers` runs go
  at once (4 by default). After a restart, a run that continues an
  interrupted one keeps its place and goes first.
  Interactive Claude Code sessions that took a task with `start_task` run
  outside VibeTrack and are not held back.
- A failed run is retried twice with a growing pause; a run that hits its
  time limit is killed and not retried; a run you stopped is not retried
  either.
- If the scheduler stops during a run (an update, `vibetrack install`, a
  crash, a reboot), the run is not lost: a new run resumes the same Claude
  session and the agent continues where it stopped, at most 3 times in a row.
  `vibetrack install` and `vibetrack restart` refuse to restart while agents
  work unless you pass `--wait` (restart after they finish) or `--now`.
  `daemon.log` says why the daemon started and stopped: the command
  (`install`, `restart`, or a signal) and the pid and command line of the
  process that ran it and of its parent.

Status and Home show a restart that waits (`restart: pending, waiting for 3
runs`; on Home "restart pending: waiting for 3 runs"). When the files of
VibeTrack are newer than the code the running daemon started with (after
`git pull` or `uv sync`), `vibetrack status` says "runs old code" and Home
shows **Daemon runs old code** with a **Restart when agents finish** button,
the same as `vibetrack restart --wait`.

## Updates

The daemon asks GitHub for the latest release of
[kinzarra/vibetrack](https://github.com/kinzarra/vibetrack/releases) about
every 6 hours (in the background, 10 s at most, an hour later after a
failure). When it is newer than what runs here, every page shows a banner:
**VibeTrack 0.5.0 is out · You have 0.4.0**, with **What's new** (the
release notes), **Update now** and **Later** (hidden until the next release).
About has **Check now**.

**Update now** installs the release in the folder VibeTrack runs from, in the
background, and the banner shows each step:

1. it checks the folder: a git checkout on a branch, no uncommitted changes
   to tracked files, no unfinished merge, `uv` installed;
2. fetches the release tag over https from GitHub (no key or password) and
   checks it carries that version;
3. moves your branch to it, fast-forward only: local commits that are not in
   the release stop the update and nothing changes;
4. runs `uv sync --frozen`; if that fails, the branch goes back where it was;
5. restarts the scheduler like `vibetrack restart --wait`: it takes no new
   runs, waits for the agents that are working, and restarts with the new
   code. No agent is cut off. The page reloads by itself on the new version.
   One exception: a release that changes the database is applied to it by the
   first new process, so a `vibetrack` command or a new Claude Code session
   opened while the restart waits makes the scheduler restart at once (the
   working agents are interrupted and continue in a new run).

When the button cannot do it (uncommitted changes, local commits, not a git
checkout), the banner says why and **Copy update command** gives the manual
steps. From the terminal: `vibetrack update` (check and install) and
`vibetrack update --check`. The update's output is in
`~/.vibetrack/update.log`. A changed LaunchAgent (rare; the release notes say
so) still needs `vibetrack install` once no agent is working.

## Your data and your subscription

Everything lives in `~/.vibetrack` (a SQLite file, run logs, attachments,
`settings.json` and the dashboard's login secret). The folder and its files
are readable by you only. Nothing about you or your tasks is sent anywhere
by VibeTrack itself. Its requests go to GitHub or GitLab only: the update
check, which asks for the latest release and sends only `vibetrack/<version>`
as its User-Agent (`vibetrack config update_check 0` turns it off); in
projects that deliver by pull request, the branches, pull requests and
their checks on your own host; and the files of an agent you import by a link.

What grows, and what keeps it in check (the daemon cleans up at start and
about once an hour):

| What | Where | Kept |
| --- | --- | --- |
| Run logs | `logs/run-<id>.jsonl` | 30 days (`log_days`); at most 32 MB each |
| Scheduler log | `daemon.log` | rotated at 5 MB, one old copy |
| Attachments | `attachments/<sha256>.<ext>` | one copy per content, shared by every task that has it; deleted when no task uses it |
| Archived attachments | `attachments/thumbs/` | a ~320 px preview (about 20 KB) of each image |

Attachments of a task that has been Done or Canceled for longer than
`attach_days` (60 by default, `0` keeps everything) are archived: the
original is deleted and an image keeps a small preview. The task page shows
the preview with "original deleted N days after the task was closed", and
the agent is told the file is gone instead of getting a path to it.
Reopening the task does not bring the originals back; attach them again if
the agent needs them. A file another, still open task also uses stays.

Home has a **Storage** card ("Attachments: 1.2 GB, 300 MB of it in closed
tasks", run logs) with **Clean up now**, which archives the attachments of
every closed task at once, after you confirm. `vibetrack status` prints the
same sizes.

Upgrading from 0.4 moves existing attachments from `attachments/<task id>/`
to the shared layout on the daemon's first cleanup, byte for byte (nothing is
recompressed). The old file is deleted only after the copy is checked and the
database points to it; a file that cannot be moved stays where it was and
keeps working.

Runs use your Claude Code subscription login, never API credits. If
`ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` is exported in your shell,
VibeTrack removes it from unattended runs, so a stray key cannot switch them
to paid API billing; set `VIBETRACK_USE_API_KEY=1` if you really want API
billing. Every run counts against your subscription's usage limits, so a
heavy schedule (many tasks, `every 30m`) can use up a large share of them.
The dashboard header shows the latest usage the runs saw, such as
`5h limit 33% · week 41%`.

## Security model, in plain words

- **The dashboard is for you only.** It listens on `127.0.0.1` and answers
  only a browser that signed in through `vibetrack open` (a session cookie
  started by the secret in `~/.vibetrack/secret`; the browser keeps a random token and the database only its hash). Other programs on your
  computer, and other websites in your browser, cannot read it or change
  anything: a change must come from a dashboard page (its Origin is checked)
  and carry the page's token. `vibetrack secret --rotate` signs every
  browser out.
- **Agents run as you.** A background run is `claude -p` started with your
  user account, in your repository. Whatever that account can do, an agent
  with the Shell sticker (or Auto mode, where Claude Code's safety check
  decides) can try. Choose Locked or Edits only for agents you do not want
  running commands.
- **Locked means locked.** A Locked run passes `--permission-mode dontAsk`:
  anything not on its allow-list (or the repository's own allow rules) is
  refused, whatever `defaultMode` your Claude Code settings set. Every run
  names its mode, so nothing is inherited.
- **Only register repositories you trust.** A headless run skips Claude
  Code's workspace-trust prompt and applies the repository's own
  `.claude/settings.json` (its allow rules, hooks and MCP servers). VibeTrack
  refuses `/`, your home folder and its own data folder as repositories.
- **A run never works in your own copy.** Each run gets a git worktree of the
  project's first repository, from its current HEAD, in
  `~/.vibetrack/worktrees.noindex/<run id>` on the branch
  `vibetrack/<TASK-KEY>-run-<run id>`; your files, index and HEAD stay as
  they are, and the run records the worktree, the branch and the commit it
  started from. The agent gets a clean checkout: not your uncommitted changes,
  nor files git ignores (`.env`, `node_modules`). If the worktree cannot be
  made, the run fails with the reason. A folder that is not a git repository
  is refused ("repository is not a git repository") unless the project allows
  it under **Edit project - Runs without git**; then the agent edits it
  directly, with no history to undo that. A project's other git repositories
  are isolated the same way: a run that changes files gets a worktree of each,
  `<run dir>-<label>` on `vibetrack/<TASK-KEY>-run-<run id>-<label>`, and may
  not edit your own folders. When the run ends, what it left there is
  committed; an untouched one goes with its branch. In a project that
  delivers by pull request each changed repository gets a merge request task
  under the task (pushed, opened and followed like an epic's), and the task
  waits in Review instead of closing; in a local project the branches stay,
  and an epic's final report opens their merge requests. A run that only
  reads, a run of the merge queue and a merge request task's run read your
  folders and change nothing in them. A run that continues a session goes
  back to the same worktrees. **Accept** is
  refused while another run works in your folder directly (as its
  `--add-dir` repository, or a folder without git), since the merge would
  change files under that agent; a run in a worktree does not stop it. Worktrees nobody uses
  for `worktree_days` days (14) are removed by housekeeping; unsaved changes
  are committed to the branch first, and the branch stays.
- **Your data folder is private, and runs are told to keep out.** Every run
  gets Claude Code deny rules for VibeTrack's database, secret, logs and
  other tasks' attachments (by file name, since files are shared by
  content), and for shell commands that name the
  dashboard's address. These rules are a speed bump, not a sandbox: an agent
  with Shell can reach the same files another way (a script, a differently
  written path), and the Browser sticker drives your real Chrome, which is
  signed in to the dashboard.
- **The MCP server is small on purpose.** A Claude Code session can read
  tasks, take and hand in one-off tasks, comment and create one-off tasks;
  it cannot run anything, change agents or schedules, or widen permissions.
  This limits what the MCP tools do, not what a session can do with its
  other tools: a session or agent with Shell or Browser access is not
  limited by it.

## What a background run may do

Every agent has an access mode (see Agents below), and a task can make it
stricter (Edit task, right column):

- **Auto** (default): Claude works without asking, and Claude Code's own
  safety check stops risky actions. This is not the "skip all permission
  checks" switch, which VibeTrack never uses.
- **Edits only**: may edit files in the repository; anything else needs a
  sticker.
- **Locked**: only the tools you allow and the repository's own allow
  rules; anything else is refused (`--permission-mode dontAsk`).

"Always allow" stickers add tools on top: file edits, shell, web, and one
sticker per MCP connector set up in your Claude Code. Tools set on a task add
to its agent's tools; a task's access mode can only make the agent's stricter.

**Trusted actions.** In Auto a background run has nobody to ask, so the
safety check stops what it cannot tell is your own wish: a command on a
server, a read of a production database. Tell it once, in the project's
settings under **Trusted actions**, in your own words: which hosts and
services are yours and what agents may do there ("the host shop-prod is my
server; reading files, logs and SELECT queries is fine; never write or
deploy without me"). Every run of the project gets the text as a rule of the
safety check (`autoMode.allow` in the run's settings, Claude Code's own rules
kept) and as a note to the agent. When a run was refused something anyway,
the Blocked task lists the refused actions (values that look like passwords
or tokens hidden). For a run in Auto it shows the exact text that **Allow in
this project and continue** adds: each command quoted as written, allowed
exactly and nothing similar; one click adds it to the text and sends the task
back to its agent. Anything broader you write yourself. A run in Edits only
or Locked, an epic's planning run and the check after a deploy were refused
by their access settings, which trusted actions do not change: the panel
says so instead of offering the button. The check is a model reading your
text, so it widens what gets through without guaranteeing it, and a rule
that denies a tool still wins.

A run ends with the agent's own verdict. If it reports that it could not do
the work (no access, missing information), the run is shown as **blocked**
and the one-off task waits in Review marked "needs you".

## Agents

An agent is a named preset of how Claude runs a task, like a team member with
a role: "Backend, backend engineer" or "Writer, docs and release notes". Open
the **Agents** tab to create and edit them. An agent has:

- a name, a role and a color for its avatar on the board;
- a model (an alias such as `sonnet`, `opus`, `haiku`, or a full model ID;
  empty means your Claude Code default) and an effort level (`low` to `max`);
- an access mode and "Always allow" stickers, as described above;
- working rules: free text added to every run of the agent, after
  VibeTrack's own note, as a clearly marked block;
- **Close tasks without review** (off by default): a run of this agent that
  ends done closes its one-off task at once instead of putting it in Review.
  Blocked and failed runs still wait for you.

A task runs with its own agent, else its project's agent (Edit project,
"Default agent"), else the default agent. The default agent is called
"Claude" at first; it has no model, effort or rules, so tasks run exactly as
they did before agents existed. It can be renamed and edited, and "Make
default" moves the flag to another agent, but the default cannot be deleted.
Deleting another agent sends its tasks and projects back to the project's
agent or the default.

How the settings of a run combine:

| Setting | What the run gets |
|---|---|
| Model | the task's model if it has one, else the agent's |
| Effort | the agent's |
| Access | the stricter of the agent's and the task's (Locked > Edits only > Auto); a task's "Same as agent" keeps the agent's, a task can restrict but never widen |
| Allowed tools | the agent's stickers plus the task's |
| Browser | on if the agent or the task turns it on |
| Working rules | the agent's |

Stronger models and higher effort use your subscription's limits faster:
keep the expensive settings for the agents that need them.

Each run records the agent that ran it, so history stays right after a task
moves to another agent. A session that takes a task through the MCP server
gets the task's agent (name, role and working rules) with the task, so it can
follow the same rules. Agents cannot be created, changed or assigned through
MCP. On the command line: `vibetrack agent list` and
`vibetrack task add ... --agent NAME`.

### Creating agents quickly

New agent opens a gallery of ready-made roles (backend, frontend, UI/UX designer, code reviewer, QA, DevOps, SEO, researcher, copywriter, brief writer, data analyst) or an empty form. The form offers role stickers, one-click rule snippets, and the Claude Code skills installed for you (checked skills become one line of the rules; VibeTrack never installs skills). Import takes a Claude Code agent file from `~/.claude/agents`, from `.claude/agents` in your projects' folders, or from a public GitHub file or folder link (fetched once, on your request, from GitHub only). Imported agents start with Edits only, and the card shows where they came from.

### Browser (Chrome)

The "Browser (Chrome)" sticker, on an agent or a task, starts the run with
`claude --chrome`: the run gets the Claude in Chrome tools and works in
**your real Chrome with your logins** (this is how a run can read a site you
are signed in to, such as an analytics dashboard). Turn it on only for tasks
that need a website you are signed in to. The run is told to open its own
tab, close the tabs it opened, never enter passwords or payment details,
never submit forms or post anything unless the task says so, and to stop as
blocked when a site needs a login or Chrome asks for a permission. In the
Edits only and Locked modes the browser tools are added to the allow-list
automatically. Without the sticker nothing changes in the command.

## Usage, models and epics

**Usage** (in the top bar) shows how fast agents use your subscription and
where it goes. Pick a profile: **Economy** (2 agents, little opus),
**Balance** (3 agents, the default) or **Maximum** (6 agents, no opus limit),
or fine-tune each value. A change to the number of agents applies once the
agents working now finish.

Set an agent's model to **Auto** and VibeTrack picks one per run: haiku for
text-only work, sonnet for ordinary work, opus for risky work or after two
failed runs, never more opus than the profile allows. The run page says
which model ran and why.

For big work, make the task an **epic**. A Product Owner (an agent named or
titled "Product Owner", there is one in the gallery; else the task's own
agent) reads the project without changing anything and proposes subtasks for
your agents, with a model each, in waves that can run in parallel. Subtasks
that change the same files wait for each other. Nothing is built until you
approve the plan on the epic's page; you can drop subtasks, change agents or
models, or send notes to plan again.

## Screenshots and files

Paste a screenshot (Cmd+V), drop files or browse when you create a task, in
the editor, or on the task page. Files are stored in
`~/.vibetrack/attachments` (up to 20 per task, 10 MB each as sent) and handed
to the agent as paths together with the prompt.

Images are made smaller when attached: PNG, JPEG and WebP pictures are
scaled to at most 1600 px on the long side and saved as WebP at quality 85
(JPEG where WebP is not available). Claude scales images to about 1568 px
anyway, so the agent sees the same picture; a 2560x1600 Retina screenshot of
2-3 MB is stored in about 300 KB. GIFs and animations are kept as they are,
and so is any image the conversion would make larger. Other files (text,
logs, PDFs) are stored byte for byte. The task page shows the stored size
next to the size that was sent. The conversion uses
[Pillow](https://python-pillow.org) (MIT-CMU license).

## Development

```sh
uv run pytest
uv run ruff check src tests           # lint: unused imports and variables, undefined names
uv run vulture                        # code nothing uses (80% sure)
git config core.hooksPath .githooks   # secret scan and ruff before every commit (needs gitleaks)
```

The code is split like this:
`db`, `store` and `queries` hold the data (the web layer asks `queries` for rows and never writes
SQL); `scheduler`, `taskqueue`, `repolock`, `runner`, `worktree`, `runchanges` and `mergequeue`
are the engine (queue, folder locks, a run in a git worktree, what a person does with its result,
and the merge queue); `restart` restarts the daemon without cutting off working agents, and
`settings` reads `~/.vibetrack/settings.json`.

### Working on VibeTrack itself (agents too)

The database `~/.vibetrack/vibetrack.db` is shared by the daemon, the CLI, the
MCP server and any copy of the code you run, so a copy that is not the
installed one is kept away from it:

- **Run your copy against a temporary home**: `VIBETRACK_HOME=$(mktemp -d) uv run vibetrack ...`.
  `uv run pytest` does it for you, and `tests/conftest.py` fails any test that
  opens `~/.vibetrack`.
- **Only the installed code migrates the live database.** `vibetrack install` and the
  daemon record the folder they run from (`code_path` in the `meta` table). Code from
  another folder (a worktree, a copy) that has more migrations than the database stops
  with "This code is newer than the VibeTrack database ... set VIBETRACK_HOME to a
  temporary folder" and changes nothing; a new, empty database is migrated by anyone.
  Run `vibetrack install` from the checkout you want to use to move the installation
  there. A database made before the folder was recorded is open to the first code that
  upgrades it, then recorded by `install` and the daemon.
- **Older code never writes.** Code with fewer migrations than the database reads it
  and refuses to write ("This code is older than the VibeTrack database").
- **Migration fingerprint.** The SHA-256 of the SQL of every applied migration is kept in
  `meta` (`migration_hashes`). If migration N in the database differs from migration N in
  the code, the daemon says so in `daemon.log` at start, and `vibetrack status` and Home
  show "the database schema differs from the code: migration N". Databases from before
  the fingerprint get it written by `install` and the daemon (they trust the schema they
  find), so only changes after that are caught.
- **Agent runs.** The runner starts every agent with `VIBETRACK_AGENT_RUN=1` and
  `VIBETRACK_LIVE_HOME` (the daemon's data folder). Any VibeTrack code started with them
  whose `VIBETRACK_HOME` is the live home reads but does not write, and
  `daemon`, `install`, `restart` and `uninstall` refuse. Give it a temporary
  `VIBETRACK_HOME` and it works as usual. The MCP server (`vibetrack mcp`) is exempt: it
  is how the agent comments, starts and hands in its task. Its own protection is the rule above.

How to contribute: [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT
