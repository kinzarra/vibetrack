"""Ready-made agents: the built-in role library, rule snippets and skills.

Three helpers for the "New agent" screens:

  * the built-in roles (`role_library/roles.toml`), validated with the same
    rules as an agent made in the dashboard, so a bad entry fails at startup;
  * one-line rule snippets the form offers as stickers;
  * the Claude Code skills installed for the user, read from their config
    folder (never installed or changed here). A picked skill is kept inside
    the working rules as one line, so no new column is needed.
"""

import json
import os
import re
import tomllib
from functools import lru_cache
from pathlib import Path

from vibetrack import access, agents, store

LIBRARY = Path(__file__).parent / "role_library" / "roles.toml"
KEY_RE = re.compile(r"[a-z][a-z0-9-]{0,30}")
STICKERS = ("files", "shell", "web")  # the always-available ones; never connectors or the browser
RULE_LINES = (8, 15)

RULE_GROUPS = (
    ("Quality", (
        "Write tests first.",
        "Keep changes minimal.",
        "Run the linter and the tests before finishing.",
        "Explain what you changed.",
    )),
    ("Safety", (
        "Never touch database migrations without asking.",
        "Ask before deleting files.",
        "Never commit or push.",
        "Never print secrets.",
    )),
    ("Style", (
        "Answer in Russian.",
        "Write code comments in English.",
        "Write commit messages in English.",
    )),
)

SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
SKILLS_PREFIX = "Use these skills when relevant: "
SKILLS_LINE = re.compile(r"^Use these skills when relevant: (.+?)\.?\s*$")
SKILLS_MAX = 100


class BadLibrary(ValueError):
    """The packaged role library is broken: a bug, not user input."""


# ------------------------------------------------------------- the library


def check_role(entry: dict) -> dict:
    """One library entry as agent fields plus gallery details, or BadLibrary."""
    if not isinstance(entry, dict):
        raise BadLibrary("a role is not a table")
    key = entry.get("key")
    if not isinstance(key, str) or not KEY_RE.fullmatch(key):
        raise BadLibrary(f"bad role key {key!r}")
    stickers = entry.get("stickers", [])
    if not isinstance(stickers, list) or any(s not in STICKERS for s in stickers):
        raise BadLibrary(f"role {key}: stickers may only be {', '.join(STICKERS)}")
    extra = entry.get("extra_tools", "")
    skills = entry.get("skills", [])
    if not isinstance(extra, str) or not isinstance(skills, list) or not all(isinstance(s, str) for s in skills):
        raise BadLibrary(f"role {key}: extra_tools must be text and skills a list of names")
    rules = entry.get("rules")
    if not isinstance(rules, str):
        raise BadLibrary(f"role {key}: rules are missing")
    lines = [line for line in rules.strip().splitlines() if line.strip()]
    if not RULE_LINES[0] <= len(lines) <= RULE_LINES[1]:
        raise BadLibrary(f"role {key}: rules must be {RULE_LINES[0]}-{RULE_LINES[1]} lines, not {len(lines)}")
    summary = entry.get("summary", "")
    if not isinstance(summary, str) or len(summary) > 120:
        raise BadLibrary(f"role {key}: summary must be text up to 120 characters")
    try:
        fields = store.clean_agent_fields({
            "name": entry.get("name"), "role": entry.get("role"), "color": entry.get("color", 0),
            "icon": entry.get("icon") or None,
            "model": entry.get("model") or None, "effort": entry.get("effort") or None,
            "permission_mode": entry.get("access"),
            "allowed_tools": access.join(stickers, extra), "use_browser": False, "skip_review": False,
            "max_parallel": 1,
            "instructions": rules,
        })
    except store.Invalid as exc:
        raise BadLibrary(f"role {key}: {exc}") from None
    return {"key": key, "summary": summary, "stickers": list(stickers), "skills": list(skills), **fields}


def load(path: Path = LIBRARY) -> list[dict]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise BadLibrary(f"cannot read {path.name}: {exc}") from None
    roles = [check_role(entry) for entry in data.get("role", [])]
    keys = [r["key"] for r in roles]
    names = [r["name"].casefold() for r in roles]
    if not roles or len(set(keys)) != len(keys) or len(set(names)) != len(names):
        raise BadLibrary("the role library is empty or has repeated keys or names")
    return roles


@lru_cache(maxsize=1)
def builtin() -> tuple[dict, ...]:
    return tuple(load())


def get(key: str | None) -> dict | None:
    return next((r for r in builtin() if r["key"] == key), None)


def titles() -> list[str]:
    """The standard role titles, offered as stickers on the role field."""
    return list(dict.fromkeys(r["role"] for r in builtin() if r["role"]))


def free_name(conn, wanted: str) -> str:
    """`wanted`, or `wanted 2`, `wanted 3`... so it does not clash with an agent."""
    taken = {a["name"].casefold() for a in agents.all_agents(conn)}
    base = (wanted or "Agent").strip()[:agents.NAME_MAX] or "Agent"
    if base.casefold() not in taken:
        return base
    for n in range(2, 1000):
        suffix = f" {n}"
        name = base[:agents.NAME_MAX - len(suffix)].rstrip() + suffix
        if name.casefold() not in taken:
            return name
    return base  # validation will say the name is taken


# ------------------------------------------------------------------ skills


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def skill_name(skill_md: Path, fallback: str) -> str | None:
    """The `name:` of a SKILL.md, else its folder name; None if not a usable name."""
    from vibetrack import agent_import  # the frontmatter parser

    try:
        with skill_md.open("rb") as fh:
            head = fh.read(8192).decode("utf-8", errors="replace")
    except OSError:
        return None
    meta, _ = agent_import.frontmatter(head)
    name = meta.get("name") if isinstance(meta.get("name"), str) else ""
    name = name.strip() or fallback
    return name if SKILL_NAME.fullmatch(name) else None


def folder_skills(folder: Path, prefix: str = "") -> list[str]:
    names = []
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return names
    for entry in entries:
        skill_md = entry / "SKILL.md"
        if entry.is_dir() and skill_md.is_file():
            name = skill_name(skill_md, entry.name)
            if name and SKILL_NAME.fullmatch(prefix + name):
                names.append(prefix + name)
    return names


def plugin_skills(config: Path) -> list[str]:
    """Skills of enabled plugins, as `plugin:skill`. Reads Claude Code's own
    files (installed_plugins.json version 2 and settings.json enabledPlugins);
    any surprise in their format means no plugin skills."""
    plugins_dir = config / "plugins"
    try:
        installed = json.loads((plugins_dir / "installed_plugins.json").read_text(encoding="utf-8"))
        settings = json.loads((config / "settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(installed, dict) or installed.get("version") != 2 or not isinstance(settings, dict):
        return []
    enabled = settings.get("enabledPlugins")
    plugins = installed.get("plugins")
    if not isinstance(enabled, dict) or not isinstance(plugins, dict):
        return []
    root = plugins_dir.resolve()
    names = []
    for key, entries in sorted(plugins.items()):
        if enabled.get(key) is not True or not isinstance(entries, list) or not isinstance(key, str):
            continue
        plugin = key.split("@", 1)[0]
        for entry in entries:
            where = entry.get("installPath") if isinstance(entry, dict) else None
            if not isinstance(where, str):
                continue
            try:
                folder = Path(where).resolve()
            except OSError:
                continue
            if folder.is_relative_to(root):  # never follow a path out of the plugins folder
                names.extend(folder_skills(folder / "skills", f"{plugin}:"))
                break
    return names


def installed_skills() -> list[str]:
    """Names of the skills Claude Code has for this user: `<config>/skills/*/SKILL.md`
    and the skills of enabled plugins."""
    config = config_dir()
    names = folder_skills(config / "skills") + plugin_skills(config)
    return list(dict.fromkeys(names))[:SKILLS_MAX]


def matching_skills(wanted: list[str], installed: list[str]) -> list[str]:
    """Installed skills that match the wanted names (`x` matches `x` and `plugin:x`)."""
    return [name for name in installed
            if any(name == w or name.endswith(":" + w) for w in wanted)]


def split_skills(instructions: str | None) -> tuple[list[str], str]:
    """Working rules as (the skills in their skills line, the rest of the text)."""
    lines = (instructions or "").splitlines()
    for index in range(len(lines) - 1, -1, -1):
        match = SKILLS_LINE.match(lines[index].strip())
        if match:
            names = [n.strip() for n in match.group(1).split(",")]
            if names and all(SKILL_NAME.fullmatch(n) for n in names):
                rest = "\n".join(lines[:index] + lines[index + 1:]).strip()
                return list(dict.fromkeys(names)), rest
    return [], (instructions or "").strip()


def join_skills(text: str | None, skills: list[str]) -> str:
    """Working rules with the skills line (replacing an old one) at the end."""
    _, rest = split_skills(text)
    picked = [s for s in dict.fromkeys(s.strip() for s in skills) if SKILL_NAME.fullmatch(s)]
    if not picked:
        return rest
    line = SKILLS_PREFIX + ", ".join(picked) + "."
    return f"{rest}\n\n{line}" if rest else line
