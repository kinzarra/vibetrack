#!/bin/bash
# Installs VibeTrack on a Mac, with everything it needs. Safe to run again:
# every step is skipped when it is already done.
#
#   curl -fsSL https://raw.githubusercontent.com/kinzarra/vibetrack/main/install.sh | bash
#
# What it does, in order:
#   1. Apple's command line tools (git), if missing: macOS shows its own window.
#   2. uv, if missing: the program that runs VibeTrack with the right Python.
#   3. Claude Code, if missing: the agent VibeTrack runs.
#   4. Downloads VibeTrack into ~/vibetrack (or updates the copy that is there).
#   5. Signs you in to Claude Code in your browser, if you are not signed in.
#   6. Starts VibeTrack in the background and opens the dashboard.
#
# It never asks for your password and never uses sudo.
#
#   VIBETRACK_DIR=/some/folder   install somewhere else than ~/vibetrack
#   bash install.sh --dry-run    only say what would be done

set -euo pipefail

REPO_URL="https://github.com/kinzarra/vibetrack"
DIR="${VIBETRACK_DIR:-$HOME/vibetrack}"
DRY=0
[ "${1:-}" = "--dry-run" ] && DRY=1

# Programs installed below land here; a running shell does not know it yet.
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

step=0
say()  { step=$((step + 1)); printf '\n\033[1m[%s/6] %s\033[0m\n' "$step" "$1"; }
ok()   { printf '      \033[32mok\033[0m  %s\n' "$1"; }
note() { printf '      %s\n' "$1"; }
fail() { printf '\n\033[31mStopped:\033[0m %s\n' "$1" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
run()  { if [ "$DRY" = 1 ]; then note "would run: $*"; else "$@"; fi; }

[ "$(uname -s)" = "Darwin" ] || fail "VibeTrack runs on macOS only."
have curl || fail "curl is missing, which is unusual for a Mac. Install it and run this again."

# ---------------------------------------------------------------- 1. git
say "Apple's command line tools (git)"
if xcode-select -p >/dev/null 2>&1 && have git; then
  ok "already installed"
elif [ "$DRY" = 1 ]; then
  note "would open Apple's installer and wait for it"
else
  note "A window from macOS opens: press Install and agree."
  note "It takes 5 to 15 minutes. This script waits and goes on by itself."
  xcode-select --install >/dev/null 2>&1 || true
  waited=0
  until xcode-select -p >/dev/null 2>&1; do
    sleep 5
    waited=$((waited + 5))
    [ "$waited" -lt 3600 ] || fail "Apple's tools were not installed within an hour. Run 'xcode-select --install', finish it, then run this script again."
  done
  ok "installed"
fi

# ----------------------------------------------------------------- 2. uv
say "uv (runs VibeTrack with the right Python)"
if have uv; then
  ok "already installed ($(uv --version 2>/dev/null | head -1))"
elif [ "$DRY" = 1 ]; then
  note "would install uv from https://astral.sh/uv/install.sh"
else
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 \
    || fail "uv could not be installed. Check your internet connection and run this script again."
  have uv || fail "uv was installed but is not found. Open a new Terminal window and run this script again."
  ok "installed ($(uv --version | head -1))"
fi

# -------------------------------------------------------- 3. Claude Code
say "Claude Code (the agent)"
if have claude; then
  ok "already installed"
elif [ "$DRY" = 1 ]; then
  note "would install Claude Code from https://claude.ai/install.sh"
else
  curl -fsSL https://claude.ai/install.sh | bash >/dev/null 2>&1 \
    || fail "Claude Code could not be installed. See https://code.claude.com for other ways, then run this script again."
  have claude || fail "Claude Code was installed but is not found. Open a new Terminal window and run this script again."
  ok "installed"
fi

# ----------------------------------------------------------- 4. VibeTrack
say "VibeTrack in $DIR"
if [ -d "$DIR/.git" ]; then
  if [ "$DRY" = 1 ]; then
    note "would update the copy that is there"
  else
    # Only a plain fast-forward: a copy with your own changes is left as it is.
    git -C "$DIR" pull --ff-only --quiet 2>/dev/null \
      && ok "already downloaded, updated" \
      || ok "already downloaded (not updated: it has changes of its own)"
  fi
elif [ -e "$DIR" ]; then
  fail "$DIR exists and is not VibeTrack. Move it away, or choose another folder: VIBETRACK_DIR=~/somewhere bash install.sh"
else
  run git clone --quiet "$REPO_URL" "$DIR"
  [ "$DRY" = 1 ] || ok "downloaded"
fi
if [ "$DRY" = 1 ]; then
  note "would run: uv sync --frozen (in $DIR)"
else
  note "Getting Python and what VibeTrack needs: about a minute the first time."
  (cd "$DIR" && uv sync --frozen --quiet) || fail "'uv sync --frozen' failed in $DIR. Run it there by hand to see why."
  ok "ready"
fi

# ---------------------------------------------------- 5. sign in to Claude
say "Sign in to Claude"
signed_in() { claude auth status 2>/dev/null | grep -q '"loggedIn": *true'; }
if [ "$DRY" = 1 ]; then
  note "would check 'claude auth status' and open the sign-in page if needed"
elif signed_in; then
  ok "already signed in"
elif [ -r /dev/tty ]; then
  note "Your browser opens: log in with the Claude account that has your"
  note "subscription (Pro or Max) and press Authorize. Then come back here."
  claude auth login </dev/tty || true
  if signed_in; then
    ok "signed in"
  else
    note "Not signed in yet. VibeTrack is installed anyway; agents start working"
    note "once you run:  claude auth login"
  fi
else
  note "Not signed in. Run this in Terminal, then agents can work:  claude auth login"
fi

# --------------------------------------------------------------- 6. start
say "Start VibeTrack"
if [ "$DRY" = 1 ]; then
  note "would run: uv run vibetrack install --wait, then uv run vibetrack open"
  printf '\nNothing was changed (--dry-run).\n'
  exit 0
fi
# --wait: run again while agents work, new code starts once they are done
(cd "$DIR" && uv run vibetrack install --wait) || fail "'uv run vibetrack install' failed. Run it in $DIR to see why."
(cd "$DIR" && uv run vibetrack open) || note "Open the dashboard with:  cd $DIR && uv run vibetrack open"

cat <<EOF

VibeTrack is running. The dashboard is open in your browser:
  http://127.0.0.1:7878

It starts by itself every time you log in to your Mac.
To open the dashboard later:

  cd $DIR && uv run vibetrack open

Next: create your first project. The guide walks you through it:
  $REPO_URL/blob/main/docs/GETTING_STARTED.md
EOF
