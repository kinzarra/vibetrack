#!/usr/bin/env python3
"""Stands in for the `claude` CLI in tests. The prompt picks the behaviour."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# Tests that need to see the command line name a file to write it to.
if os.environ.get("FAKE_CLAUDE_ARGV"):
    with open(os.environ["FAKE_CLAUDE_ARGV"], "w") as out:
        json.dump(sys.argv[1:], out)

started = time.time()
prompt = sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)

if "WRITE" in prompt:
    # an agent that changes the files of the folder it was started in
    with open("agent.txt", "a") as out:
        out.write(os.getcwd() + "\n")
if "OTHERREPOS" in prompt:
    # an agent that changes the project's other repositories too (the folders given with --add-dir)
    for arg in sys.argv[1:]:
        folder = arg.split("=", 1)[1] if arg.startswith("--add-dir=") else None
        if folder and "/reports/" not in folder and os.path.isdir(os.path.join(folder, ".git")) is False \
                and os.path.exists(os.path.join(folder, ".git")):
            with open(os.path.join(folder, "side.txt"), "a") as out:
                out.write(folder + "\n")
if "it holds data the owner gave you" in prompt:
    # asked to take the owner's data out of the branch: the leaked file goes
    for name in ("fixture.py", "export.csv"):
        if os.path.exists(name):
            os.remove(name)
elif "LEAK" in prompt:
    # an agent that copies a value of the task's attachment into a test fixture
    found = re.search(r"LEAK (\S+)", prompt)
    with open("fixture.py", "w") as out:
        out.write(f"ARTICLE = {found.group(1)!r}\n" if found else "")
if "DATAFILE" in prompt:
    with open("export.csv", "w") as out:
        out.write("a,b\n1,2\n")
if "SPAWN" in prompt:
    # a child in the same process group that keeps the stdout pipe open, like a
    # tool or an MCP server the real agent starts; its pid goes to the named file
    child = subprocess.Popen(["sleep", "60"])
    if os.environ.get("FAKE_CLAUDE_CHILD"):
        with open(os.environ["FAKE_CLAUDE_CHILD"], "w") as out:
            out.write(str(child.pid))
if "[merge-queue]" in prompt and os.environ.get("FAKE_CLAUDE_MERGE_DIR"):
    # The merge queue asks the agent to settle a conflict or fix a failed check
    # in its worktree. The directory holds the script: `<n>.json` is what the
    # n-th such call does ({"files": {path: text}}); `seen-<n>` keeps the prompt.
    steps = Path(os.environ["FAKE_CLAUDE_MERGE_DIR"])
    n = len(list(steps.glob("seen-*"))) + 1
    (steps / f"seen-{n}").write_text(prompt)
    script = steps / f"{n}.json"
    if script.exists():
        for name, text in json.loads(script.read_text())["files"].items():
            Path(name).write_text(text)
        who = ["-c", "user.name=Agent", "-c", "user.email=agent@example.com"]
        subprocess.run(["git", "add", "-A"], check=True)
        merging = subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], capture_output=True).returncode == 0
        subprocess.run(["git", *who, "commit", "--quiet", "--no-edit"] if merging
                       else ["git", *who, "commit", "--quiet", "-m", "agent: settle"], check=True)
if "You are the reviewer of VibeTrack task" in prompt and os.environ.get("FAKE_CLAUDE_VERDICT"):
    # an agent reviewer: gives its verdict the way the real one does, through the MCP tool's function
    # (FAKE_CLAUDE_VERDICT is "approve" or "request_changes: text")
    import re

    from vibetrack import db, mcp_server

    db.allow_agent_writes()
    verdict, _, text = os.environ["FAKE_CLAUDE_VERDICT"].partition(":")
    session = sys.argv[sys.argv.index("--session-id") + 1]
    ref = re.search(r"VibeTrack task (\S+):", prompt).group(1)
    connection = db.connect()
    mcp_server.review_task(connection, ref, verdict.strip(), text.strip() or None, session)
    connection.close()
if "GATE" in prompt:
    # an agent that works until the test lets it go (creates the named file)
    deadline = time.monotonic() + 60
    while not os.path.exists(os.environ["FAKE_CLAUDE_GATE"]) and time.monotonic() < deadline:
        time.sleep(0.05)
if "SLEEP" in prompt:
    time.sleep(60)
if "PAUSE" in prompt:
    # a short job, long enough for two runs to overlap if they are allowed to
    time.sleep(float(os.environ.get("FAKE_CLAUDE_PAUSE", "1.5")))
if os.environ.get("FAKE_CLAUDE_TIMES"):
    # tests that check which runs ran at the same time read when each one did
    with open(os.environ["FAKE_CLAUDE_TIMES"], "a") as out:
        out.write(json.dumps({"prompt": prompt.strip(), "cwd": os.getcwd(),
                              "start": started, "end": time.time()}) + "\n")
if "BIGLINE" in prompt:
    # an event far over the run log's per-line limit (a screenshot, a whole file)
    print(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "x" * 400_000}]}}), flush=True)
if os.environ.get("FAKE_CLAUDE_LIMIT"):
    # the subscription's usage limit: the named text is the error `claude` prints
    # (what the agent had written to the folder above stays there)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": True,
                      "result": os.environ["FAKE_CLAUDE_LIMIT"]}), flush=True)
    sys.exit(1)
if "[deploy-check]" in prompt and os.environ.get("FAKE_CLAUDE_VERIFIED"):
    # the look at the live system after a deploy: an account and the verdict line (deploys.py)
    if os.environ.get("FAKE_CLAUDE_PROMPT"):
        Path(os.environ["FAKE_CLAUDE_PROMPT"]).write_text(prompt)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.01,
                      "result": "I opened the live page and looked at the new section.\n\n"
                                f"VERIFIED: {os.environ['FAKE_CLAUDE_VERIFIED']}\n\nRESULT: DONE"}), flush=True)
    sys.exit(0)
if "WAITS" in prompt and "VibeTrack, not from the user" not in prompt:
    # the agent ends its message to wait for its background render, with no RESULT line
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.01,
                      "result": "The render runs on the server, I wait for the notification."}), flush=True)
    time.sleep(60)
    sys.exit(0)
if "LINGER" in prompt:
    # the final message, then `claude` stays up for a background task of its
    # tools (a test suite started with run_in_background) that nobody waits for
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "total_cost_usd": 0.01,
                      "result": "Changes made; the full suite runs in the background.\n\nRESULT: DONE"}), flush=True)
    time.sleep(60)
    sys.exit(0)
if "FAIL" in prompt:
    print("boom: something went wrong", flush=True)
    sys.exit(1)

print(json.dumps({
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": (
        "No access to **Ahrefs**.\n\n- tools were denied\n\nRESULT: BLOCKED"
        if "BLOCKED" in prompt
        else f"done: {prompt.strip()}\n\nRESULT: DONE" if "VERDICT" in prompt
        else f"done: {prompt.strip()}"
    ),
    "total_cost_usd": 0.01,
    # what the run was refused, as the real `claude` reports it (a JSON list in FAKE_CLAUDE_DENIALS)
    "permission_denials": json.loads(os.environ.get("FAKE_CLAUDE_DENIALS") or "[]"),
}), flush=True)
