# Getting started with VibeTrack

A step-by-step guide for people who have never used the command line. You need
a Mac, about 15 minutes, and a paid Claude subscription (Pro or Max).

## What you get

VibeTrack is a task board on your Mac. You write tasks in plain words, and
Claude Code agents do them in your project folders: one at a time or several
in parallel, now or on a schedule. Every result waits for you to review it,
and you can undo it. Nothing leaves your computer; agents use your own Claude
subscription.

## The short way: one command

Open **Terminal** (press Cmd+Space, type `Terminal`, press Return), paste this
line and press Return:

```sh
curl -fsSL https://raw.githubusercontent.com/kinzarra/vibetrack/main/install.sh | bash
```

It installs what is missing (Apple's command line tools, uv, Claude Code),
downloads VibeTrack into the folder `vibetrack` in your home folder, signs you
in to Claude in your browser and opens the dashboard. It takes 5 to 20
minutes, mostly waiting. Two moments need you:

- a window from macOS asks to install the command line tools: press
  **Install**;
- your browser opens the Claude sign-in page: log in and press **Authorize**.

It never asks for your password and can be run again if something was
interrupted. When it says "VibeTrack is running", go on to
[4. Your first project](#4-your-first-project).

If you would rather see and run every step yourself, or the command stopped
with a message, follow the long way below.

## Before you start: how to run a command

Everything below is done in **Terminal**, an app that is already on your Mac.

1. Press Cmd+Space, type `Terminal`, press Return. A window with a blinking
   cursor opens.
2. Copy a command from a grey box in this guide, click the Terminal window,
   paste it with Cmd+V and press Return.
3. Wait until the command has finished: the cursor comes back on a new line
   that ends with `%` or `$`. Then run the next one.

Good to know:

- Run the commands one at a time, in the order given.
- When Terminal asks for your **password**, it is the password of your Mac.
  Nothing appears while you type it: that is normal. Type it and press Return.
- A lot of text scrolling by is normal. Only a line with `error` or
  `command not found` means something went wrong: see
  [If a step fails](#if-a-step-fails).

You install three things once. All are free and none changes your system
settings:

| Tool | What it is |
|---|---|
| Command line tools from Apple | Gives your Mac `git`, the program that downloads VibeTrack and keeps a history of every change agents make. |
| uv | A small program that starts VibeTrack. VibeTrack is written in Python; uv downloads the right Python and everything else VibeTrack needs into VibeTrack's own folder, so you install nothing else by hand. |
| Claude Code | The agent itself, made by Anthropic. VibeTrack hands your tasks to it. |

## 1. Install the tools (once)

### 1.1. Command line tools from Apple

```sh
xcode-select --install
```

A window asks to install: press **Install**, agree, and wait until it says the
software was installed (5 to 15 minutes). If Terminal answers
`command line tools are already installed`, you have them: go on.

Check:

```sh
git --version
```

You should see something like `git version 2.39.5`.

### 1.2. uv

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

This downloads uv from its maker (Astral) and puts it in your home folder. It
takes a few seconds and ends with a line like `everything's installed!`.

**Now quit Terminal (Cmd+Q) and open it again.** Terminal only notices a newly
installed program when it starts. Then check:

```sh
uv --version
```

You should see something like `uv 0.11.10`. If you see `command not found: uv`,
see [If a step fails](#if-a-step-fails).

### 1.3. Claude Code

```sh
curl -fsSL https://claude.ai/install.sh | bash
```

This is Anthropic's own installer (other ways to install are listed on
<https://code.claude.com>). When it has finished, quit Terminal and open it
again, then start Claude Code once to sign in:

```sh
claude
```

It asks a couple of questions (pick the defaults with Return) and opens your
browser: log in there with the Claude account that has your subscription and
press **Authorize**. Back in Terminal you see Claude's prompt: type `/exit`
and press Return to leave it.

Check that you are signed in:

```sh
claude auth status
```

You should see `"loggedIn": true`. VibeTrack cannot do anything until this
works: if Claude Code is missing or signed out, the dashboard says so at the
top of every page.

## 2. Get VibeTrack

These four commands download VibeTrack into a folder called `vibetrack` in
your home folder and prepare it:

```sh
cd ~
git clone https://github.com/kinzarra/vibetrack
cd vibetrack
uv sync --frozen
```

- `cd ~` goes to your home folder.
- `git clone ...` downloads VibeTrack.
- `cd vibetrack` goes into the downloaded folder.
- `uv sync --frozen` downloads Python and what VibeTrack needs. It takes a
  minute the first time and ends with a list of installed packages.

## 3. Start it

```sh
uv run vibetrack install
uv run vibetrack open
```

- `install` starts VibeTrack in the background and makes it start again
  every time you log in to your Mac. It also lets Claude Code sessions see
  your tasks. macOS may show a notification that a background item was added:
  that is VibeTrack.
- `open` opens the dashboard in your browser and signs you in. The address is
  <http://127.0.0.1:7878>: it is a page on your own Mac, not on the internet.
  If the browser ever shows "Open VibeTrack from your terminal", run
  `uv run vibetrack open` again.

Check that everything runs:

```sh
uv run vibetrack status
```

You want to see `daemon: alive`.

From now on VibeTrack runs by itself: you can close Terminal, and after a
restart of your Mac the dashboard is at the same address.

**Every `uv run vibetrack ...` command must be run inside the VibeTrack
folder.** When you open a new Terminal window later, go there first:

```sh
cd ~/vibetrack
```

### If a step fails

- **`command not found: uv`** right after installing it: quit Terminal with
  Cmd+Q (closing the window is not enough) and open it again. Still not found?
  Run `source $HOME/.local/bin/env` and try `uv --version` again.
- **`command not found: claude`**: the same: quit Terminal, open it again. If
  it is still missing, run the install command from step 1.3 once more and
  read its last lines: it says where it put `claude`.
- **`command not found: git`** or a window asking to install developer tools:
  step 1.1 has not finished. Press **Install** in that window and wait.
- **`xcode-select: error: command line tools are already installed`**: not an
  error. Go on to the next step.
- **`fatal: destination path 'vibetrack' already exists`**: you have
  downloaded it already. Run `cd ~/vibetrack` and go on with `uv sync --frozen`.
- **`error: No pyproject.toml found`** or **`Failed to spawn: vibetrack`**:
  you are not in the VibeTrack folder. Run `cd ~/vibetrack` and repeat the
  command.
- **`claude auth status` shows `"loggedIn": false`**: run `claude`, type
  `/login`, finish in the browser, type `/exit`.
- **The browser says the site can't be reached** at `127.0.0.1:7878`: run
  `uv run vibetrack status`. If it does not say `daemon: alive`, run
  `uv run vibetrack install`.
- **Something else**: copy the last lines Terminal printed and open an issue
  at <https://github.com/kinzarra/vibetrack/issues>.

## 4. Your first project

A **project** is a folder with your code. It should be a git repository: then
every agent works on its own copy (a branch), and you can undo anything.

1. In the dashboard, open **Projects** → **New project**.
2. Pick your folder from the list (it shows the git repositories in your home
   folder) or type its path.
3. Save. The project gets a short **key**, like `SITE`; tasks are numbered
   `SITE-1`, `SITE-2`…

Your folder is not a git repository yet? In Terminal:

```sh
cd ~/path/to/your/folder
git init
git add -A
git commit -m "Start"
```

## 5. Agents

An **agent** is Claude Code with a role: Backend, Frontend, Designer, QA…
Open **Agents** → **New agent** and pick a role from the gallery; the form is
filled in for you.

Good defaults for a start:

- **Model: Auto.** VibeTrack picks the model per task: a cheap one for text, a
  standard one for ordinary work, the strongest one only for risky work.
- **Access: Auto** for coding agents (they edit files and run tests), **Edits
  only** for designers and writers.
- Name agents by their **role**, not by the model.

Add a **Product Owner** from the gallery too: it plans big tasks (epics) for
the team.

## 6. Your first task

1. Open **Tasks** → **New task**.
2. **Title**: what you want, in a few words.
3. **Prompt**: explain it as you would to a new colleague: what, where, why,
   and how you will know it is done. Screenshots help: paste them into the
   task.
4. Pick the **Assignee** (an agent) and create the task.

Where it goes:

- **Backlog**: an idea, nothing happens.
- **To do**: the queue. Agents take tasks from it by themselves, in order.
- **In progress**: an agent works on it. You can watch the log live and press
  **Stop**.
- **Review**: the agent finished. Read its summary and the changes (the diff).
- **Done**: you closed it.

Want it to start right now? Press **Run in background** on the task.

## 7. Check the result

When a task comes to **Review**:

- Read the agent's summary and **Show the full diff** to see what changed.
- Happy? With a check command set for the project (for example `uv run pytest
  -q`, in **Edit project → Merging**), finished work merges into your main
  branch by itself after the checks pass, and the task shows **Revert** in
  case you change your mind. Without it, press **Accept (merge)**.
- Not happy? Write what to change and press **Request changes**: the same
  agent continues with your notes.

## 8. Big work: epics

For something big ("a sign-up page with email confirmation"), tick **Epic**
when you create the task. The Product Owner reads your project, splits the
work into subtasks with an agent and a model each, and shows you the plan.
Change what you want and press **Approve**: the subtasks go to the queue, in a
safe order. When they are all done, the epic comes back to you.

## 9. Do not burn your subscription

Open **Usage**:

- **Economy**, **Balance** or **Maximum** set how many agents work at once and
  how often the strongest model is used. Start with **Balance**.
- **Wasted** shows runs that were cut off and done again. Restarts while
  agents work waste the most: to restart VibeTrack, always use
  `uv run vibetrack restart --wait`.
- When the subscription limit is reached, agents pause and continue by
  themselves after it resets.

## 10. Recurring tasks

**Recurring** runs a prompt on a schedule: `daily 09:00`, `weekdays 09:00`,
`mon,thu 18:30`, `every 2h`. Good for "check dependencies every Monday" or
"summarize yesterday's errors every morning".

## Everyday commands

| What | Command |
|---|---|
| Open the dashboard | `uv run vibetrack open` |
| Is it running? | `uv run vibetrack status` |
| Restart without cutting off agents | `uv run vibetrack restart --wait` |
| Update to the latest release | `uv run vibetrack update` |
| Stop it (your data stays) | `uv run vibetrack uninstall` |

Run them from the `vibetrack` folder (`cd ~/vibetrack` first).

## When something goes wrong

- **"Open VibeTrack from your terminal"** in the browser: run
  `uv run vibetrack open`.
- **"VibeTrack is updating"**: wait a few seconds; the page reloads by itself.
  Still there after a minute? `uv run vibetrack restart --now`.
- **"Scheduler stopped"** at the top of the dashboard: run
  `uv run vibetrack install`.
- **A task is Blocked**: open it; the agent says what it was missing (often
  an access sticker such as Shell or Browser). Give it, write a note and press
  **Send to agent**.
  When Claude Code's safety check refused an action (a command on your
  server, your production database), the task lists it: press **Allow in this
  project and continue**, or describe what agents may do there once, under
  **Trusted actions** in the project's settings.
- **"Merge failed"**: open the task and press **Retry**, or **Return to agent**
  to let the agent settle the conflict.
- **Anything else**: About → **Copy system info** and open an issue on
  GitHub with it.

## Where your data is

Everything is in `~/.vibetrack` on your Mac: the database, logs and
attachments. Your code stays in your project folders. Nothing is sent to any
server except Claude itself, through your own Claude Code.
