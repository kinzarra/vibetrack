"""Registers the MCP server in Claude Code (user scope) through the `claude`
CLI, so every session on this Mac sees the VibeTrack tools."""

import json
import os
import subprocess
import sys
from pathlib import Path

from vibetrack import paths, runner
from vibetrack.mcp_server import NAME

TIMEOUT_SEC = 60


class RegisterError(RuntimeError):
    pass


def server_command() -> list[str]:
    """An absolute interpreter path, like the LaunchAgent uses, so the server
    starts in this environment whatever directory the session is in."""
    return [sys.executable, "-m", "vibetrack", "mcp"]


def add_args() -> list[str]:
    args = ["mcp", "add", "--scope", "user", NAME]
    if os.environ.get("VIBETRACK_HOME"):
        args += ["-e", f"VIBETRACK_HOME={paths.home()}"]
    return [*args, "--", *server_command()]


def claude(*args: str) -> subprocess.CompletedProcess:
    binary = runner.find_claude()
    if binary is None:
        raise RegisterError("claude CLI not found; install Claude Code first")
    try:
        return subprocess.run(
            [binary, *args], capture_output=True, text=True, timeout=TIMEOUT_SEC,
            env=runner.child_env(), stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RegisterError(f"cannot run claude: {exc}") from None


def install() -> None:
    # `mcp add` refuses a name that exists; replacing keeps the command
    # current when the interpreter path or VIBETRACK_HOME changed.
    claude("mcp", "remove", "--scope", "user", NAME)
    result = claude(*add_args())
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip().splitlines()
        raise RegisterError("claude mcp add failed" + (f": {message[-1]}" if message else ""))


def uninstall() -> bool:
    """True when a registration was removed."""
    return claude("mcp", "remove", "--scope", "user", NAME).returncode == 0


def is_current() -> bool | None:
    """True when the registration already runs exactly what `install` would
    register (interpreter, arguments, VIBETRACK_HOME), so `install` can leave
    it alone. False when it is missing or differs; None when the config file
    cannot be read."""
    server = registered_server()
    if server is None:
        return None
    if not isinstance(server, dict):
        return False
    command = server_command()
    env = server.get("env") if isinstance(server.get("env"), dict) else {}
    want_home = str(paths.home()) if os.environ.get("VIBETRACK_HOME") else None
    return (server.get("command") == command[0] and server.get("args") == command[1:]
            and env.get("VIBETRACK_HOME") == want_home)


def user_config() -> dict | None:
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    path = Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def registered_server():
    """The registered server's entry; False when there is none, None when the
    config file cannot be read."""
    data = user_config()
    if data is None:
        return None
    servers = data.get("mcpServers")
    return servers.get(NAME, False) if isinstance(servers, dict) else False


def is_registered() -> bool | None:
    """Cheap check without starting `claude` (which would health-check every
    server): looks for the server in the user config file. None when that file
    cannot be read; its format belongs to Claude Code and may change."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    path = Path(config_dir) / ".claude.json" if config_dir else Path.home() / ".claude.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return None
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return isinstance(servers, dict) and NAME in servers
