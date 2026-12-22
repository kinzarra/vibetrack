# Changelog

All notable changes to VibeTrack. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). The dashboard's About page shows
this file: each release is a `## [x.y.z] - YYYY-MM-DD` heading, an optional
title in italics on the next line, then `### Added`, `### Changed` and
`### Fixed` lists.

## [Unreleased]

## [0.11.0] - 2026-12-22
_Reliability: agents, merges, pull requests and databases, and faster pages_

### Changed
- **A new project opens pull requests by default** when its repository has a GitHub or GitLab origin. Local delivery merged the work only into your own checkout: nothing reached the host until you pushed it yourself, and your local main drifted from the host's as soon as a merge request went in there. A repository nobody may push to (its push URL names no host, such as `no-push`) and one without a remote still merge locally. Change it under Projects.

### Fixed
- **A git host that did not answer could hold up the whole scheduler**: when the last subtask of an epic closed, the scheduler itself asked the host of every repository, and for minutes no run started and no schedule fired. Finished epics have a worker of their own now, an epic that fails holds up no other, and one you cancel or add a subtask to in the meantime is left as you put it.
- **An agent could work on with nobody watching it**: an unexpected error while its output was read ended the run but not the agent, which had no time limit and no Stop any more. The agent is now always stopped with its run, and a full disk costs lines of the log, not the run.
- **A run could stay "running" for ever**: when the database was locked or the disk full at the moment a run ended, it held a worker and blocked `vibetrack restart --wait`. Its end is now written again a few times, then by every later tick.
- **Finished work was reported as timed out**: when a helper process kept the agent's output open, the run waited until its time limit and lost its summary. The agent's final message now counts, whatever ends the process.
- **A slow disk could lock the database**: the scheduler asked git about repositories while it held the write lock. It asks before it takes the lock.
- **Stopping the daemon could wait for a new agent**: an agent whose worktree was being made still started after the stop. It no longer does, and its task continues after the restart.
- **A very long interval broke Home**: a schedule like `every 9999999d` was accepted, and its date could not be shown. Intervals over 366 days are refused with a message.
- **The usage-limit pause ended too early**: stopping or cancelling any run started the queue again before the reset. Only a run that started after the limit and worked ends the pause now.
- **A failed run could be taken for a usage limit**: words like "rate limiting" or "context limit" in its message paused the whole queue. They no longer do, and a task the limit stops 24 times in a row comes to Review.
- **A review stopped by the usage limit was dropped**: the task waited for a person. The reviewer looks again by itself after the reset.
- **Cleanup could remove a worktree just being taken up**: a run that continued old work could lose its folder at that moment. It is left alone now.
- **`restart --wait` still started waiting runs**: runs that waited for a free worker started before the restart. They stay queued for the new daemon.
- **The weekly pause could last for ever**: a usage figure seen without a reset time was trusted without end. It counts for an hour now.
- **Thousands of attachments stopped every run from starting**: the agent's settings became too long for a command line. Long settings go in a private file.
- **After a crash or reboot a terminal session of your own could be stopped**: the daemon went by the process number and the program's name. It also checks that the process belongs to the run now.
- **An agent's work could be deleted without a word**: when git could not add it (a repository inside the folder, a leftover lock file), the run looked empty and its folder was removed. The folder is now kept, and the task says what is in the way. A repository cloned into the folder has to lose its `.git`, or go, before Accept.
- **Your data could reach a merge request**: a merge request opened for an epic or for another repository was not checked against the files attached to the epic or its subtasks. Now it is.
- **An epic whose subtasks worked in the project's second repository could not open its pull request**: it looked for the branch in the first repository. It now delivers from the one the work is in.
- **Later work in another repository was not delivered once its first merge request was merged or closed**: it now gets a new merge request.
- **A merge was missed after a refused push**: the pull request is still watched, and the message gives the reason for the refusal.
- **The agent's fix of a failed pull request could land on the wrong branch**: for an epic or a merge request task it now works on the branch that is delivered.
- **Stashed changes could stay hidden after a merge**: if a git hook ran too long, the merge was called failed although main had moved. The changes are put back and the result is right.
- **Revert could change a file's encoding or line ends**: Windows line ends and files in other encodings come back byte for byte.
- **Text after a lone carriage return escaped the data check**: every added line is checked.
- **A merge request GitLab was just merging was taken for closed**: it is followed to the end, and a closed one puts its task in Review instead of leaving it In progress.
- **An unexpected error could leave a merge "Merging" until a restart**: it fails with Retry now, and a damaged attachment no longer stops it.
- **A short network or host fault gave up on a pull request**: it is tried again by itself for about four hours.
- **A rate limit ended the watch of a deploy, and a deploy re-run on the host could go unnoticed**: both are followed now.
- **Only the first 100 checks and comments were read, and some review comments were skipped**: all pages are read, and a comment counts from when its review was submitted.
- **Conflicting files with spaces or Cyrillic names were shown garbled to the agent**: they are named as they are.
- **Pages were slow when many tasks and projects were there**: Connections asked git about every folder one after another and read the agent's configuration again for each project, the board counted the same overlaps for every group, and the queue asked the database about each task apart. Connections, Agents and the board now do each of these once per page.
- **An update that hung could not be undone**: when `uv sync` ran out of time, the new code stayed with the old dependencies. The update now goes back to the version you had, as it does for any other failure, and says so if going back did not work either. The banner of an old update no longer says "restarting" after you updated by hand.
- **Databases lost what their connection string said**: `mongodb+srv`, `rediss` and options like `sslmode` and `authSource` were dropped, and a MongoDB database got an address that opens nowhere. They are kept now, also when you save the form again. A database of another kind gives agents its password and no made-up address.
- **Agents were told database and user names in lower case**: `ShopProd` became `shopprod`, which PostgreSQL does not find. Names are given as you wrote them.
- **Two databases could mix up their passwords**: `shop-prod` and `shop.prod` reach an agent in the same variable, so one got the other's password. The second name is refused now.
- **An SSH tunnel to an IPv6 address stopped every run of the project**, and options written after the host (`ssh root@host -p 2222`) were ignored. Both are read now.
- **A locked Keychain gave a server error or lost a database's password link**: you now get a message to unlock it, and the link stays.
- **A trial copy of VibeTrack could overwrite the live passwords**: every copy used the same name in the Keychain. A copy with its own `VIBETRACK_HOME` has its own passwords now. If you use a folder other than `~/.vibetrack` all the time, save the database passwords once more.
- **Removing a server or a database asked nothing**: the question was written in a way the page's own security policy blocks. It asks again.
- **A Stop button on Processes could stop everything**: a process number that could not be read was taken for "Stop all". It now stops nothing and says so.
- **The delivery picked for a new task was ignored**: the form had the field twice and the second one won.
- **Saving a task with a bad file changed the task anyway**: the form showed an error, but the new title and text were saved. Files are checked first now. Saving the form also no longer moves a due time to the end of its day.
- **A busy database froze the whole dashboard** for up to 15 seconds. Only the request that waits for it waits now.
- **A wrong address showed a page to someone who is not logged in**, with the token that forms carry. It is a plain "not found" for them now.
- **A picture that was a link to a secret file opened that file** in a run's files. A link is opened only if the file it points at may be shown too.
- **Pages failed on unusual input**: very large task numbers, very long file names, a project deleted in another tab, code inside a link's text, and rare line separators in a run's log.
- **Work could be left behind by editing a task**: with a run in progress or changes not merged yet, a new repository or project made Accept look in the wrong place. The change is refused until the work is merged or discarded. A repository that open or recurring tasks use cannot be removed either.
- **A status picked on the task page during a run was overwritten when the run ended**: it is refused now, as on the board. Canceled still works at any time.
- **A subtask could wait for the task above it**, which itself waits for its subtasks, so neither started. That is refused now.
- **Long notes were cut on the way to the agent**: notes over 8000 characters together lost their end, and were still marked as sent. They are sent whole.
- **Search and names ignored case only in English**: a search in Cyrillic found a word only when its capital letters matched, and two people could have the same name in different case.
- **Settings saved at the same moment from the dashboard and the terminal undid each other**, and saving over a damaged `settings.json` erased it. Both are safe now, and the Usage form saves all of its values or none.
- **Terminal commands failed with a traceback** on an empty list or an unknown task, and `vibetrack merge --wait` reported success for a merge that was cancelled.
- **A task could be deleted in the middle of its merge**, which left a merge nobody recorded. It waits for the merge now.
- **A failed backup left a broken copy** that could push a good one out. Only complete copies are kept. A backup that failed is tried again after an hour, not the next day.
- **An epic's own pull request failed after its work was merged**: when the epic's subtasks worked in a repository other than the project's first one, that work got a merge request task too; once it was merged, the branch of the epic's own pull request was gone and the epic stopped in Review with "nothing to push". The repository of the epic's own pull request now gets no merge request task.
- **A fix on a subtask's own merge request was not pushed**: a subtask whose merge request was opened before its project switched to pull requests got its conflicts resolved by the agent, but the commit stayed on the computer, because a subtask normally lands in its epic's branch. A subtask with a merge request of its own now gets its runs pushed to it.
- **An agent waiting for the deploy of its own fix went round in circles**: its change reaches production only after its pull request is merged, but a blocked run delivers nothing, so the agent blocked again after every "Yes, go ahead". Agents now finish with DONE and say what is left to do once the change is deployed.
- **A merged pull request did not close its task while a restart waited**: `vibetrack restart --wait` (and an update) stopped the look at open pull requests until the last run ended, which can take hours, so a pull request merged on the host left its task in Review. Pull requests are now watched while the restart waits.
- **A task with subtasks started before them**: a task that is not an epic but has subtasks (a check of the whole once its parts are done) was started by the queue at once, found nothing to check and stopped blocked. The queue now waits for its open subtasks ("Waits: STOR-2").
- **Tasks were Done while their pull request was still open**: a task closed by hand before the merge, or one whose work got a new pull request later (a subtask added to it), stayed Done, so the board did not show that it waits for your merge. When its pull request opens, or new commits go to it, the task is back in Review, and it closes when the pull request is merged.
- **A subtask's page did not say where its code went**: the merge requests of an epic were listed on the epic only. Every task of the epic now shows them, with their state, and a subtask merged locally says that its code is not pushed yet and that the epic opens the merge requests once its subtasks are closed.
- **A task went to Review while its agent was still waiting for a render**: the agent started a long job in the background, wrote "the render is going, I wait for the notification" and ended its message. A run ends with the agent's final message since 0.10.0, so the unfinished work landed in Review. A run that ends that way, with no RESULT line, now continues in the same session with a note to wait in the foreground, and the task stays In progress. Agents can no longer use Monitor, the tool that waits for a background job.

## [0.10.0] - 2026-12-15
_Every repository isolated for a run, a merge request per repository, database passwords in the Keychain_

### Changed
- **Every repository of a project is isolated for a run, and each one it changes gets its merge request**: a run had a worktree of its first repository only, and the agent changed the others in your own folders. A frontend fix in a task set to the backend stayed uncommitted in your working copy, the task closed as Done with nothing shipped, and another run switched that copy to its own branch under it. Now a run that changes files gets a worktree of every other git repository of the project too, and may not edit your folders. What it leaves there is committed to its own branch; in a project that delivers by pull request each changed repository gets a merge request task under the task, and the task waits in Review until they are merged. Runs of different repositories of one project no longer wait for each other.
- **An epic of a project that delivers locally gets its merge requests too**: its subtasks are merged into the local main, which the host has not seen, so the epic's final report found nothing unmerged and opened no merge request: a second round of work, and a service change of the first, stayed on this Mac. A branch now counts as merged only when the host's base has it. Several branches at the same commit (later runs that only started there) are carried by the first run's.
- **A PDF of a run opens, and any file of a run downloads**: a file page showed a PDF (a guide in the project's reports, say) as "not a text file", with no way to get it. A PDF now shows in the page in the browser's own viewer (and opens in a tab of its own), with nothing in it allowed to run; every file page has a Download button, so other binaries can be saved and opened too.
- **An epic's work in each repository goes through a merge request task**: when every subtask of an epic is closed, each branch of its work that is not merged yet (in any repository of the project: the agents leave their backend and frontend work on branches of their own) gets a task under the epic, `MR <repository>: <epic>`. VibeTrack pushes the branch and opens the merge request (or takes up the open one), and the task's status follows it: In progress while checks run or the agent fixes them, Blocked when they fail and no agent is at them, Review while it waits for your merge, Done once merged (an agent reviewer does not review it, and a run on it never closes it). A branch already in the base branch on the host (merged there, or its change picked over) gets none. Failing checks go to the agent in that branch's worktree, and its fix is pushed to the same merge request. The epic waits for these tasks, then comes back to Review with its final report, which links every merge request.
- **A database password is kept, in the Keychain**: the Connections page used a pasted password for one check and dropped it, so agents were sent to the project's env files, where a production password usually is not, and stopped. A password typed in the new Password field, or pasted in the connection string, now goes to the Keychain of this Mac (never to a file of VibeTrack). Runs of the projects the database is given to get it as `VIBETRACK_DB_<NAME>_PASSWORD` and `VIBETRACK_DB_<NAME>_URL`, and are told to use them; a run may not ask the Keychain for the others (`security find-generic-password` is denied to agents). Saved again without a password, a database keeps the one it has; removing it removes the password too.

### Fixed
- **A finished epic opened no merge request when you were on another branch**: its branches were compared with the branch checked out in your folder, and the merge queue had merged the last subtasks into that very branch (a feature branch the host had already deleted). The work looked merged, so the epic got no merge request task and its report named no branch. Branches are now compared with the host's default branch.
- **Two merge request tasks for one branch**: a folder registered apart inside a repository of the project (`frontend` of a monorepo) got a merge request task of its own for the same branch. A repository's branches are now counted once.
- **A merge request was refused: "target_branch does not exist"**: the branch it went to was the one the repository's own `origin/HEAD` named, and that can be a branch the host has since deleted. A merge request now goes to the host's default branch (unless the project sets one), and a run starts from it too.
- **The Connections page failed with Internal Server Error**: a check saved before checks recorded where they went had no target, and the page did not allow for that.
- **The epic's final report was buried under its subtasks**: the Review panel at the top of a finished epic still showed the plan its last run made, and the report sat in Activity below the prompt and every subtask. The panel now shows the final report, links to the merge requests included.
- **A finished epic said only "check the result"**: when its last subtask closed, an epic came back to Review with a count and a cost, and nothing about where its code was. In a project with several repositories the agents work in the other ones on branches of their own, which VibeTrack does not merge, so 13 commits of backend and 2 of frontend sat on branches nobody was told about. The epic's comment is now its final report: every branch of its subtasks not yet in the branch checked out in its repository (one line per line of work, with the subtasks it holds, commits ahead and the diff size) and the report of the subtask closed last.
- **A database check said OK for another database**: a database whose settings are in `.env` was checked with any variable that held some connection string, and the `.env` won over the saved host. A production database was "checked" on a local one, and agents were then sent to a variable that did not exist. Only the variable the database names is read now, one that names another host or database is refused, and the page says where each check went (`user@host:port/database`).
- **Files listed without backticks were not links**: a report named its folder in backticks and then listed the files in it as plain words (`- report-ru.md`), and only names in backticks became links. A list item that starts with the name of a file of the run now links it too; a name inside a sentence is still left as it is.
- **A task handed over from a reviewer still did nothing**: the agent it was handed to continued the reviewer's session, read the reviewer's "I may not change files" as its own words, and opened a new task for someone else instead of making the changes. A reply or a card moved back to In progress now continues a session only when the same agent ran it; another agent starts fresh with the task, the last report and the message. The hand-over message also says that the new agent may change files and should not pass the work on.
- **Agents asked you to open the pull request yourself**: an agent that may not push ended its run blocked and asked the owner to push or to open the pull request, and VibeTrack delivers nothing from a blocked run, so the work went round in circles. Agents are now told that they only commit and end with DONE: VibeTrack then pushes the branch and opens the pull request, or the change waits in Review to be merged.
- **Files an agent wrote into an ignored folder were not links**: the report named `studio/briefs/prod-down/publish.md`, but the folder is in `.gitignore`, and the dashboard opened ignored files only when they were media. An ignored file the run itself wrote (changed while it worked) now opens too; hidden files and names that look like secrets (`.env`, keys, tokens, passwords) stay closed.
- **An epic planned by the Product Owner was merged locally instead of by pull request**: in a project that delivers by pull request, a task of an agent who writes reports and plans (product, marketing) opens no pull request, and that rule was applied to a whole epic by the agent the epic itself is assigned to. An epic the Product Owner planned, whose subtasks are code for engineers, was therefore merged into whatever branch the owner had checked out, and the work drifted away from the main branch on the host. An epic now goes by pull request unless all of its tasks belong to such agents.
- **A merge failed on every Retry because of a copy of the agent's file**: an untracked file in your working copy with the name of a file the merge adds (a leftover of an earlier merge) made git refuse to move your branch forward, even when it was the very same file. Such a copy, byte for byte the same, is now taken away and the merge goes through; a file that differs still stops the merge and stays as it was.
- **An agent stopped because its commit was refused**: the safety check of the Auto mode can refuse `git commit` in a run's worktree. The agent then ended blocked and asked for the command to be trusted, though VibeTrack commits what is left in the folder itself when it delivers the work. Agents are now told to leave the changes and finish.
- **A run that had finished was killed as a timeout**: an agent started the full test suite as a background task, scheduled itself a wakeup and ended its message. Nothing wakes an unattended run up, so `claude` waited for that background task until the time limit killed it, and the finished work was reported as a timeout. A run now ends with the agent's final message: if `claude` is still up 30 seconds later, VibeTrack stops it and takes that message as the result. Agents are told to wait for long commands in the foreground, and they can no longer schedule wakeups or cron jobs.
- **Agents put the owner's data into git**: given a spreadsheet, an agent could copy its real article numbers, card codes and document numbers into a test or a document and push them with the pull request. Before it pushes a branch to a pull request, and before the merge queue merges one into main or an epic's branch, VibeTrack now looks at what the branch adds: an attached file, a new data file (xlsx, csv, a dump, an archive) or a value taken from the task's attachments stops it (in a file of any name, Cyrillic included; a branch git cannot read in time is not pushed until Retry), the task says where they are, and the agent is asked to replace them with made-up values. Agents are told the rule in every run, and may no longer run `git push` themselves: only VibeTrack pushes, after the check.
- **An agent asked for a local server answered with steps to start it yourself**: told "bring it up on localhost so I can look", an agent could decide that an unattended run must leave nothing running, and reply with commands for the terminal. Agents are now told to start it, leave it up after the run and give the address; it is listed on the **Processes** page, with **Stop**.
- **A program started by hand in a task's working folder looked like a stranger**: on **Processes** it stood under Other programs with the folder's name. It is now shown with its task and a link to it.
- **Open app did not open a server that listens on `localhost` only**: the link went to `127.0.0.1`, and a Vite dev server answers on the IPv6 `localhost`. The links now go to `localhost`.

## [0.9.1] - 2026-12-06
_Processes: what runs on your Mac, and a button to stop it_

### Added
- **Processes**: a new page of the programs agents have running on this Mac, one block per task with its project. Each program shows a short name, how long it has been up and how much memory it takes; **Open app** opens a local server it serves, and **Details** holds the command (passwords, tokens and keys in it are hidden), the folder, the process id and the processor share. The page refreshes every five seconds. **Stop** ends one program, **Stop group** ends what one task left, and **Stop all** ends everything on the page that no running task needs. The agent's own process is stopped by stopping its run.
- **Other programs**: the same page lists the Python, Node and other development programs you started yourself from a terminal or an editor, by folder and with the project when the folder belongs to one. Each has its own Stop, and Stop all stops them too. Applications, Claude Code and VibeTrack itself are not listed.

### Changed
- **Hand over to another agent**: in a blocked task, the agent that takes the work over is chosen in the same picker as on the task form, with the button next to it.

## [0.9.0] - 2026-12-04
_Servers and databases for agents, skills and directions, tasks that hand work on_

### Added
- **Agents hand their findings on**: a run that finds a problem it may not or should not fix itself (a reviewer, a tester, another agent's part of the product) is now told to create a follow-up task for the agent whose work it is, with every finding, its file and the proposed fix. A task a run creates this way for its own task goes to To do in the same epic and repository and starts by itself once that task is closed; its agent gets the earlier report. A run may queue three of them; a task created any other way from a session still waits in Backlog.
- **Continue in a new task**: a task in Review or Done has **Continue in a new task**: choose the agent, write the next step, and a new task is made in the same project and repository that waits for this one. Its agent is told what the earlier task asked for and the report it ended with, so a script approved in one task goes on to a motion designer in the next without retelling it. The same goes for any task that waits for others: its run now gets their texts and final reports.
- **Your servers, clusters and databases** (Connections): let agents reach the real system without writing rules by hand. A **server** is a host of your SSH config, or an address with a port and one of the keys in `~/.ssh`; paste the `ssh` command you use and the fields are filled in. A **Kubernetes cluster** is one of the kubeconfig files in `~/.kube`, held to the project's namespaces if you like. A **database** is its type, where it runs and where its settings are (a variable of the project's `.env`, or a host, a name and a user); paste a connection string and the fields are filled in. You say in a few words what it is, tick what agents may do (read files and logs, read a database with SELECT only, run the project's own commands) and pick the projects: every agent of those projects is told how to reach it and what is allowed, and Claude Code's safety check lets it through. Writing to a database, restarts, deploys and anything that changes a cluster cannot be allowed from here. No key and no password is kept: a key and a kubeconfig are named by their file, a password by the place it is in (one pasted in a connection string is used for the check at most), and agents are told never to print them. **Check connection** tries it as typed before you save.
- **Connections in one list**: code hosts, servers, clusters and databases are one list with a badge for the kind, the projects, the state of the last check and a filter (All, Repositories, Servers, Databases). **Add connection** opens a page of its own, with a card per kind and a check card that shows loading, success or failure; saving returns to the list.
- **One press in Blocked**: a blocked task now has ready answers above the reply box. **Yes, go ahead** tells the agent you approve what it proposed, and it continues; **Close as it is** closes the task with what is done; and when the task's agent may not change the files the work needs, **Give it to (an agent) to do** hands the task to one that may. Your own reply still works as before.
- **Hand over from an agent limited to some folders**: an agent that may write only under certain paths (an SEO agent with `Edit(marketing/**)`) is now offered the same hand-over as a read-only one, to the agents without such a limit.
- **Stop what an agent left running**: a server or another process an agent started and left running after its run (a local stand, a preview) is listed on the task's page as **Still running from this task**, with its command, the ports it listens on and a **Stop** button. It is found by the run it was started in, wherever it runs from, and stays listed after the task is closed.
- **Directions**: every agent now belongs to a direction (Engineering, Design, Marketing and content, Product and research, or General), picked on its form. The Agents page and the role gallery are grouped by it, and the skills of the form come in the same groups, the agent's own direction first. Agents you already have were sorted by their role's title.
- **Skills that come with VibeTrack**: 36 working methods for agents ship with the app and load into every run by themselves, with nothing to install: for engineering (implement a feature, fix a bug, write tests, review code, refactor, design an API, change a database schema, audit security, profile performance, plan tests, ship a release, write docs, and more), for design (a screen, a user flow, a design review, accessibility, brand identity, motion, a landing page, design tokens) and for marketing, content and product (YouTube and SEO audits, copy, a social plan, a video script, research, data analysis, a product brief, backlog priorities, competitors). They are offered on the agent's form as `vibetrack:<name>`, next to your own skills.
- **14 new roles in the gallery**, 28 in all, each with its skills picked: Junior Developer, Full-stack, Mobile, Database, Bug Hunter, Security, Tech Writer, UX Designer, Web Designer, Brand Designer, Motion Designer, Marketer, SMM and Scriptwriter. The roles that were there before got their skills too.
- **Close without merging**: a task in Review whose run changed files now has **Close without merging** next to **Approve and merge**, for work whose result is not the code (a rendered video, a report, an answer). The task moves to Done, nothing is merged, and the changes stay on the run's branch; **Accept** and **Discard** remain on the task's page for a change of mind.
- **A project's own time limit for a run**: Projects, the project, **Time limit of a run**. New tasks of the project take it (30 minutes when it is blank, up to 240), and a task can still set its own. For work that waits for a render, a long build or a slow test suite. A run stopped by the limit now says so and where to raise it.

### Changed
- **Reports stay out of the repositories**: an audit, a plan, a research note or a draft an agent writes for you (not for the product) is now saved in the project's own reports folder, `~/.vibetrack/reports/<PROJECT>/`, and no longer under `marketing/` in the task's repository, where it travelled with the code into a branch, a pull request and the main branch. Every run gets the folder and can read the earlier reports in it; the dashboard opens and links these files like any other file of a run. The skills and the Marketer role say the same.
- **Reports open no pull requests**: in a project that delivers by pull request, a task done by an agent of the Marketing and content or Product and research direction (an SEO audit, a research note, a brief) no longer pushes its files and opens a pull request by itself; it waits in Review, where you approve it or close it without merging. A task that should open one says so in its own **Delivery** setting.
- **Browser on by default for new agents**: an agent made from the gallery or from scratch has **Browser** checked on its form; untick it for an agent that should not open your Chrome. Imported agents still start without it.

### Fixed
- **A plan in English for a task written in another language**: the Product Owner's plan for an epic (its summary and every subtask) is now written in the language of the epic, and every run is told to write its report and comments in the language of its task.
- **A deploy that passed on a second try stayed "Deploy failed"**: when the workflow of a merged commit failed and was run again on GitHub or GitLab (a flaky build), VibeTrack had stopped watching and kept the task in Review with the failure. A failed run is now looked at again every five minutes for a day: once it passes, the task shows Deployed and is Done again.
- **A task filed by an agent ran in the wrong repository**: `create_task` now takes `repository` (a label, a folder name or a path), and a project with several repositories requires it; a subtask works where its parent does. Before, such a task always ran on a copy of the project's first repository, and work meant for another one was left uncommitted in your own checkout of it.
- **A task filed by an agent went to the general agent**: `list_projects` now gives the agents with their directions and the agent that takes a project's unassigned tasks, the instructions tell a session to name the assignee, and a task saved without one says who takes it.
- **An agent could not block its own task**: inside a run, `block_task` answered that the agent is running the task. It now keeps the reason in the feed and tells the agent how to end the run so that the task moves to Blocked; `start_task` and `complete_task` answer the same way.
- **A Locked agent could not file tasks**: an agent in Locked or Edits only (a Product Owner, a reviewer) was refused VibeTrack's own tools, so it could not list the project's tasks or save new ones in Backlog. Reading the tracker, a note on a task and a new task in Backlog are now allowed in every access mode.
- **Buttons of an open page stopped working after a restart**: a task page left open while VibeTrack restarted (an update, `vibetrack restart`) answered every button with error 403 until it was reloaded, so **Request changes** or **Approve** seemed dead. The page's form token now survives a restart.
- **A new repository without commits could not be worked on**: a run in a folder fresh from `git init` failed with "the repository has no commits yet". VibeTrack now makes the first commit itself (everything git does not ignore, except files that usually hold secrets, like `.env`), says so in the task and pushes nothing.
- **A local server the agent left running stopped answering**: asked to start a server and leave it up, an agent runs it from its run's working folder, and VibeTrack removed that folder as soon as the run ended without changes (or was merged), so the server answered 404. The folder now stays while anything still runs from it, and is cleaned up once that has stopped.

## [0.8.1] - 2026-12-03
_Open files in the dashboard, set up Claude Code with one button_

### Added
- **Install Claude Code and sign in from the dashboard**: when Claude Code is missing or signed out, the banner now has one button. **Install Claude Code and sign in** runs Anthropic's installer and then opens the sign-in page in your browser; **Sign in to Claude** opens it straight away. No terminal is needed, and the banner goes away by itself once it worked. The steps for Terminal are still there, folded under the buttons.
- **Hand over to an agent that can edit**: when a task waits in Blocked or Review and its agent may not change files (a read-only reviewer, say), the reply box says so and offers the agents that may, picking the one that last worked on the epic, else the project's agent. **Hand over and continue** assigns the task to it and sends your reply (or, if you wrote none, a request to apply the fixes from the report), continuing the same session when it can; the feed notes who handed the task to whom.
- **Open a run's files in the dashboard**: a file the agent names in its report or in a comment (`docs/brief.md`, `brief.md:12`) and every file in the Changes list is now a link. It opens on a page of the dashboard: Markdown as a document (with **Show the source**), code and JSON as text, pictures, video and sound in place. A folder (`studio/briefs/show/`) opens as a list of what lies in it, and the path above a file leads to its folders. Files the agent left in your own working copy are found too (a render that git ignores), and a name is read the way the report is written: `full.png` after `characters/grok/art/` is the file in that folder. The file is read from the run's working folder while it is there, then from its branch, then from your repository; ignored files stay closed unless they are media.
- **Tables in Markdown**: reports, comments and opened files show Markdown tables as tables.

### Changed
- **Approve and merge**: a task in Review whose changes are still on its run's branch now shows **Approve and merge** in place of **Approve**, which could only answer that the changes are not merged yet. One press puts the changes in the merge queue, and the task closes once they are merged.
- **Longer agent reports**: the report an agent ends a run with, and the reason a task is blocked, are kept up to 20,000 characters (they were cut at 4,000 and 2,000), so a long one is no longer cut off in the middle of a sentence. The reason in the Blocked panel is shown formatted, like a report.
- **Copy text**: the agent's report in Review, the reason in Blocked, the task's prompt and an opened file each have a **Copy text** button.
- **Longer task descriptions**: a task's description may now hold 100,000 characters instead of 20,000, so a long specification pasted into the form is no longer cut off.

### Fixed
- **Approve looked like it did nothing on an epic's subtask**: the first press put the changes in the merge queue, but the page still showed **Approve**, so it was pressed again (and the approval written twice). The panel now says **Approved: merging** in place of the button until the changes land, and a second approval is ignored.

## [0.8.0] - 2026-12-03
_One-command install, deploy tracking and trusted actions_

### Added
- **One-command install**: `curl -fsSL https://raw.githubusercontent.com/kinzarra/vibetrack/main/install.sh | bash` installs what is missing (git, uv, Claude Code), downloads VibeTrack, signs you in to Claude and opens the dashboard. The step-by-step guide now explains every command and what to do when one fails.
- **Claude Code not installed or not signed in**: the dashboard says so at the top of every page, with the steps to fix it and a Check again button, instead of letting tasks fail. The scheduler asks Claude Code itself now and then; no tokens are spent.
- **New project**: a click on "Add repository folders" opens the Mac's own folder dialog. Dragging from the folder browser works as before.
- **Deploy tracking**: after a pull or merge request is merged, VibeTrack watches what the host runs for the merged commit on the base branch (GitHub Actions workflow runs of the push, GitLab pipelines), about once a minute and for an hour at most. The task stays Done; its feed says "Deployed" with the run's link, and the pull request block, the board card and Home show "Merged, deploying", "Deployed" or "Deploy failed". Only runs of the push count; when one fails (the deploy, or a test or lint job: VibeTrack cannot tell), the task goes back to Review with the failed workflow and job and the end of its log, and is listed on Home, so you decide: reply to the agent for a fix in a new pull request, or close. A run the host cancelled for a newer one is no alarm, and a GitLab pipeline waiting for a manual job is not taken for a deploy. A repository that runs nothing for the merge stays quiet. Optional, per project in Delivery: **Check the result after it is deployed** with your own **How to check** text; the task's agent then looks at the live system once (it reads and looks: the code, web pages, the browser if it has it; it cannot run commands or change files) and answers yes, no or unsure. Yes adds a note; anything else brings the task back to Review with what it saw. Agents reading a task through MCP see the deploy as well.
- **Trusted actions**: tell a project once, in your own words, which servers and services are yours and what agents may do there without asking (its settings, "Trusted actions"). Every run of the project hands the text to Claude Code's safety check, keeping its own rules, and to the agent, so a background run no longer stops at your own server with nobody to ask. When a run in Auto was refused something, the Blocked task lists the refused actions (passwords and tokens hidden) and the exact text **Allow in this project and continue** adds: one click allows exactly those commands, as written, in the project's text and sends the task back to its agent. A run refused by its access settings (Edits only, Locked, an epic's plan, the check after a deploy) lists them with where to change that instead. An agent that was refused now names the action instead of guessing at the cause.

### Changed
- **Home**: the cards under the main column sit in two columns on a wide screen.
- **Agents page**: each card shows what the agent is working on or did last, its workload, and its model and permissions in plain words.
- **Usage page**: clearer limit bars, the working profiles as cards with the active one marked, and the most expensive tasks as a table.
- **Epic plan**: the agent and model of each planned subtask are labelled, and "Refine the plan" is a field of its own.
- **Folder browser**: VibeTrack's own folder is listed last and named as such, so it is not the first suggestion for a new project.

### Fixed
- **`vibetrack open`** checks that the dashboard answers before it opens the browser. When it does not, it says why and what to run: VibeTrack is not started, another program uses its port, or the daemon needs a restart. It used to print the link and open an empty page.
- **Done by hand no longer strands an agent's work**: moving a task to Done with the status buttons, the board or Approve, without Accept, left its changes on the run's branch, unmerged and with no way back. Now a subtask of an epic that becomes one pull request goes through the merge queue instead (as if you pressed Accept) and is Done once its work is in the epic's branch; any other task with unmerged changes stays where it was and asks you to Accept or Discard them first. A task closed this way earlier shows "Closed, but its changes were never merged" with Accept and Discard on its page; Accept merges them and the task stays Done. The epic page and its pull request block name the subtasks that are closed but not merged, count only the work that is in, and the pull request and the subtasks that depend on them wait until it is. A subtask's Accept button no longer reads "Merge locally instead": it lands in the epic's branch.
- **Usage**: runs of an agent you deleted keep its name in "By agent" ("Frontend (deleted)"); they used to be listed as "No agent". Runs of an agent deleted before this version show as "Deleted agent".

## [0.7.0] - 2026-12-02
_Pull requests, and a guide for every project_

### Added
- **About the project**: describe a project in your own words when you create it or on its page (what the system is, how its folders fit together, what you are working towards, the rules), and say what lives in each folder. Agents get these notes with every task.
- **Project guide**: Claude reads your notes and the project's folders, read-only, and drafts one document for every agent: what the system is, a map of the folders, how the parts connect, where a change goes and the rules. Nothing is used until you approve it; then every run of the project, the Product Owner's planning and a Claude Code session that takes a task get it. Edit it by hand, ask Claude to update it with a note, or download it as Markdown.
- **Pull requests**: a project can deliver its work as pull requests (GitHub) or merge requests (GitLab, also self-hosted) instead of merging locally. When a task's run finishes with changes, VibeTrack pushes its branch with your own git login and opens the pull request against the base branch, with no Accept click; later runs push to the same one. It watches it about once a minute: merged on the host closes the task as Done, moves your local main forward when it is clean and removes the worktree and branch; failing checks go back to the agent with the failed log (twice at most); review comments of collaborators go to the agent as a reply, quoted as text from the pull request. New runs start from the freshly fetched base. A task can override its project (merge locally, or open a pull request). An epic is one pull request: its subtasks start from the epic's branch, land in it when accepted (never in your main), and the pull request opens once all of them are in. Tokens are kept per host in a private file agents cannot read (or borrowed from `gh` / `glab` when they are logged in); a problem shows as a readable reason with Retry, and Accept still merges locally. In the dashboard: a Delivery panel on the project's page (merge locally or open a pull or merge request, an optional base branch, and a ready or not ready line per folder with a Check connection button), a Connections tab in the top navigation to connect a host with a token and see how to make one, a pull request block on the task page that follows the request (opened, checks, your merge, merged; failed and closed shown apart) with the link as the main button when it waits for you, a small chip on board cards ("PR #12 · waiting for you"), a "Waiting for your merge" block on Home, and a Result choice on the task form.
- **Copy buttons in the task feed and the run log**: every run answer, review and note in a task's Activity has a Copy button that copies the text as written (Markdown); on a run page the Result and each step of the log (a message, a tool call, an output) can be copied the same way.
- **Only this folder**: a task of a project with several folders can be limited to its own one. Tick "Only this folder" under Repository: Claude changes files only there, reads the other folders, and reports a change needed elsewhere instead of making it. Such tasks of one project run side by side.
- **Connections**: the button on the page opens GitHub's or GitLab's token page with the name and the rights VibeTrack needs already chosen, so only the expiry date is left to pick. One token covers every repository you can push to. Choosing the service fills in its address.

### Changed
- **Epics**: an approved epic's page counts its closed subtasks and names the one that waits for your review or is blocked, with a button to it, so it is clear why the rest have not started.
- **Epic plan**: the Product Owner's plan is a list of rows, one per subtask, with the same check boxes and pickers as the rest of the app, instead of a plain table.
- **Connections** is a tab at the top; the footer keeps only the version.
- **Guide**: the getting-started guide and the README are in English only.
- **Projects page**: Agent and Guide sit side by side on one line, so a project card no longer splits into two columns with its content squeezed to the left.
- **Project settings**: Default agent now looks like Reviewer and Escalation (the title on the left, the picker and Save on the right, the small print behind a disclosure).
- **Task form**: the Repository picker shows what you wrote about the chosen folder.

### Fixed
- **SVG logos**: a file nested thousands of levels deep is refused with a message instead of an error page.
- **`vibetrack run`, `merge` and `runs` with an id like `LAND-12`** now mean task 12 of project LAND. Before, the project key was ignored and the task with the global id 12 was taken, which could be a task of another project.
- **Epics in Review**: an epic whose plan is ready no longer shows a Changes block with "The changes cannot be read: branch ... no longer exists" and an Accept button that ends in "Merge failed". Planning only reads the repository, so there is nothing to merge: approve the plan instead.
- **Task feed and run log while a run works**: an answer opened with "Show all", or a log output opened or closed, no longer folds back every few seconds when the page refreshes, so the page stops jumping while you scroll; and while you select text in the feed or the log it is not redrawn, so the selection stays until you copy it.
- **New task form**: the Priority list opens as the same styled list as Project and Assignee instead of the browser's grey menu, and check boxes (Epic, Only this folder and the rest) are drawn in the app's style.
- **Parent task** and **Depends on** now suggest tasks of the chosen project as you type a number, an id like LAND-12 or part of a title.
- **Monorepos**: when several folders of one git repository are registered in a project (`backend`, `web/admin`), a run now gets all of them from its own worktree. Before, only the task's folder was isolated and the others were your real folders, which the agent could change directly.
- **SVG logos** can be uploaded for a project. The file is rebuilt first (scripts, links and anything but plain drawing are dropped), so it is safe to show.

## [0.6.0] - 2026-12-02
_Your team, on a budget_

### Added
- **Epics**: tick "Epic" on a big task and a Product Owner agent reads your project, splits the work into subtasks for the right agents (design to the designer, server work to the backend engineer) with a model each, and shows you the plan. Approve it and the subtasks run in a safe order; the epic comes back to you when they are done.
- **Product Owner**, **Architect** and **Team Lead** roles in the agent gallery.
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
