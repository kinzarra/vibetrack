# Getting started with VibeTrack

A step-by-step guide for people who are not professional developers. You need
a Mac, about 15 minutes, and a Claude subscription. Every command below is
copied into the **Terminal** app and run with Return.

> Русская версия: [GETTING_STARTED.ru.md](GETTING_STARTED.ru.md)

## What you get

VibeTrack is a task board on your Mac. You write tasks in plain words, and
Claude Code agents do them in your project folders: one at a time or several
in parallel, now or on a schedule. Every result waits for you to review it,
and you can undo it. Nothing leaves your computer; agents use your own Claude
subscription.

## 1. Install the tools (once)

Open **Terminal** (press Cmd+Space, type `Terminal`, press Return).

**1.1. Command line tools from Apple** (gives you `git`):

```sh
xcode-select --install
```

A window asks to install: press **Install** and wait. If it says the tools are
already installed, go on.

**1.2. uv** (runs VibeTrack with the right Python, nothing else to set up):

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then close Terminal and open it again, so it finds `uv`. Check:

```sh
uv --version
```

**1.3. Claude Code** (the agent VibeTrack runs). Install it as described on
<https://code.claude.com>, then sign in once:

```sh
claude
```

Follow the steps in the browser to log in with your Claude account, then type
`/exit`. Check:

```sh
claude --version
```

## 2. Get VibeTrack

Choose a folder for it, for example your home folder:

```sh
cd ~
git clone https://github.com/kinzarra/vibetrack
cd vibetrack
uv sync --frozen
```

`uv sync --frozen` downloads what VibeTrack needs; it takes a minute the first time.

## 3. Start it

```sh
uv run vibetrack install
uv run vibetrack open
```

- `install` starts VibeTrack in the background and makes it start again
  every time you log in to your Mac. It also lets Claude Code sessions see
  your tasks.
- `open` opens the dashboard in your browser and signs you in. The address is
  <http://127.0.0.1:7878>. If the browser ever shows "Open VibeTrack from your
  terminal", run `uv run vibetrack open` again.

Check that everything runs:

```sh
uv run vibetrack status
```

You want to see `daemon: alive`.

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
- **"Merge failed"**: open the task and press **Retry**, or **Return to agent**
  to let the agent settle the conflict.
- **Anything else**: About → **Copy system info** and open an issue on
  GitHub with it.

## Where your data is

Everything is in `~/.vibetrack` on your Mac: the database, logs and
attachments. Your code stays in your project folders. Nothing is sent to any
server except Claude itself, through your own Claude Code.
