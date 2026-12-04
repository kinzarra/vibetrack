---
name: test-plan
description: Turn a task's acceptance criteria into prioritized test cases, run them by hand in a real browser or app and as automated end-to-end checks where it pays, and file bugs with steps, expected, actual and evidence. Use for "test this feature", "write a test plan", "QA this change", "check it before release".
---

# Test plan and execution

The result is a verdict on whether the change can ship, backed by a list of executed cases with their results and a set of bug reports that a developer can act on without asking questions.

## 1. Understand what is being tested

- Read the task, its acceptance criteria, the linked design and the developer's report. Read the diff to see what really changed; it often touches more than the task describes.
- Number the acceptance criteria. Rewrite a vague one ("works correctly") as an observable check and mark it "interpreted".
- List what the change touches nearby: shared components, the same data used on other screens, permissions, notifications, exports, integrations. These are the regression candidates.
- Note the environments that matter: browsers and devices, screen sizes, user roles, languages, data states (empty, typical, very large).

## 2. Derive the cases

For each criterion write cases in four groups:

- **Happy path**: the main flow from start to finish, as each affected role.
- **Edges**: empty, one and many items; minimum, maximum and one beyond; very long text and non-Latin text; zero and negative numbers; dates around midnight, month end and time zone changes; first use with no data; the last page of a list.
- **Negative**: invalid and missing input, no permission, expired session, double submit, back and refresh in the middle of a flow, the same record edited in two tabs, lost connection, a dependency that fails or is slow.
- **Regression**: the neighbouring features listed in step 1 and the bugs fixed earlier in this area.

Case format, one line each where possible. Every criterion has at least one happy-path and one negative case, and a case states one expected result that can be seen.

```
ID | priority | precondition | steps | expected result | criterion it covers
```

## 3. Prioritize by risk

- Rate each case by impact if it fails (money, data loss, security, blocked main flow, cosmetic) and by likelihood (new code, complex logic, changed in this diff, past bugs).
- **P0**: must pass to ship; the main flow and anything touching money, data or access. **P1**: important paths and likely edges. **P2**: rare edges and cosmetics.
- Run P0 first, then P1. Run P2 as time allows and list what was not run.

## 4. Execute

- Start the app from the worktree with the project's own run command. Use test accounts and test data only.
- **Manual, in a real browser or app when one is available**: run the cases, then explore for a fixed time (15 to 30 minutes) with a stated goal: "try to lose data in the form", "use it with the keyboard only". Watch the console and the network panel for errors and failed requests, even when the screen looks right.
- Check across the dimensions that matter: at least one narrow and one wide screen, the main browser plus one other, each affected role, the empty state and the large state.
- Basic accessibility on changed screens: keyboard reach and visible focus, labels on inputs, readable contrast, no information by colour alone.
- When no browser or device is available, say so, test through the interfaces that are reachable (requests, commands, existing automated suites) and mark the unreached cases as "not run".
- Record the result of every case: pass, fail, blocked, not run, with the build or revision tested.

## 5. Automate where it pays

- Automate a case end to end when it is P0, stable, repeated on every release and awkward to check by hand. Leave one-off and visual checks manual.
- Follow the project's existing end-to-end setup and style. A new test tool needs the task to ask for it.
- Automated cases select elements by role, label or dedicated test identifiers, wait for conditions and not for fixed times, create their own data and pass 10 runs in a row before being handed in.

## 6. Bug report format

One bug per report:

```
Title: what is wrong, where (not "does not work")
Severity: blocker | major | minor | cosmetic
Environment: revision, browser or device, role, data state
Steps: numbered, from a known starting point, with the exact input
Expected: what should happen and the criterion or source that says so
Actual: what happened, with the exact error text
Evidence: screenshot or recording, console and network errors, log lines, request and response
Frequency: always | N of M attempts
```

Reduce the steps to the minimum that still fails. Note whether it also fails without the change (an old bug) when that can be checked. Mask tokens, passwords and personal data in all evidence.

## 7. Report

1. **Verdict**: ship; ship with known issues (listed); do not ship (the blocking bugs).
2. **Coverage**: each acceptance criterion with pass / fail / not verified.
3. **Cases**: the table with results; counts by priority and status.
4. **Bugs**, most severe first, in the format above.
5. **Automated tests added**: files and how to run them.
6. **Not tested and why**: missing environment, access or data, and the risk that leaves.

Rules: do not fix product code unless the task says so; report instead. Never test against production data or real users' accounts. Do not commit, push or merge unless the task says so. When blocked, state exactly what is needed: the account, the environment, the data.
