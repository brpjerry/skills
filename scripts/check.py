#!/usr/bin/env python3
"""Validate workspace layout and SKILL.md frontmatter for Claude Code and Codex.

A workspace is the repo root or any top-level directory with a skills/ folder
(or the .claude/.agents symlinks that point at one). Skills in global/ are
linked into the user-level skill folders and must declare the same invocation policy
for both tools: explicit-only unless they opt in to implicit invocation on both sides.
"""
import os
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
GLOBAL = ROOT / "global"
LINKS = (".claude/skills", ".agents/skills")
NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)^---[ \t]*$", re.S | re.M)

errors = []


def err(path, msg):
    errors.append(f"{path.relative_to(ROOT)}: {msg}")


def is_workspace(d):
    return any(os.path.lexists(d / p) for p in ("skills", *LINKS))


def check_layout(ws):
    skills = ws / "skills"
    if not skills.is_dir() or skills.is_symlink():
        err(ws, "missing skills/ directory")
    for link in LINKS:
        p = ws / link
        if not p.is_symlink() or os.readlink(p) != "../skills":
            err(ws, f"{link} must be a symlink to ../skills")
    agents, claude = ws / "AGENTS.md", ws / "CLAUDE.md"
    if agents.exists() != claude.exists():
        err(ws, "AGENTS.md and CLAUDE.md must both exist or both be absent")
    elif claude.exists() and "@AGENTS.md" not in claude.read_text():
        err(claude, "must import @AGENTS.md so Claude Code sees the same instructions as Codex")


def read_frontmatter(md):
    """Return (frontmatter dict, error message). Error is None on success."""
    try:
        text = md.read_text()
    except OSError as e:
        return None, str(e)
    m = FRONTMATTER_RE.match(text)
    if not m:
        return None, "must start with YAML frontmatter delimited by --- lines"
    try:
        fm = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError as e:
        return None, f"invalid YAML frontmatter: {e}"
    if not isinstance(fm, dict):
        return None, "frontmatter must be a YAML mapping"
    return fm, None


def read_implicit_policy(skill_dir):
    """Return agents/openai.yaml policy.allow_implicit_invocation, or None if unreadable/missing."""
    oa = skill_dir / "agents" / "openai.yaml"
    try:
        data = yaml.safe_load(oa.read_text()) or {}
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(data, dict):
        return None
    policy = data.get("policy")
    return policy.get("allow_implicit_invocation") if isinstance(policy, dict) else None


def is_auto_global(skill_dir):
    """True only when a global skill validly opts in to implicit invocation on both sides (fails closed)."""
    fm, error = read_frontmatter(skill_dir / "SKILL.md")
    if error is not None or fm.get("disable-model-invocation"):
        return False
    return read_implicit_policy(skill_dir) is True


def check_invocation_policy(skill_dir, fm):
    """A global skill loads in every session, so it must say how it may be invoked, the same way in both tools.

    Explicit-only (the default for global skills): disable-model-invocation: true in SKILL.md and
    policy.allow_implicit_invocation: false in agents/openai.yaml. A skill that should load on its own
    opts in on both sides: no disable-model-invocation, and allow_implicit_invocation: true.
    """
    oa = skill_dir / "agents" / "openai.yaml"
    implicit = read_implicit_policy(skill_dir)
    if not isinstance(implicit, bool):
        err(oa, "global skills must set policy.allow_implicit_invocation (false for explicit-only)")
    elif implicit is False and fm.get("disable-model-invocation") is not True:
        err(skill_dir / "SKILL.md", "explicit-only global skills must set disable-model-invocation: true")
    elif implicit is True and fm.get("disable-model-invocation"):
        err(skill_dir / "SKILL.md", "disable-model-invocation contradicts allow_implicit_invocation: true in agents/openai.yaml")


def check_skill(skill_dir, is_global=False):
    """Return the skill's name if its SKILL.md is valid, else None."""
    md = skill_dir / "SKILL.md"
    if not md.is_file():
        err(skill_dir, "missing SKILL.md")
        return None
    fm, error = read_frontmatter(md)
    if error is not None:
        err(md, error)
        return None

    ok = True
    name, desc = fm.get("name"), fm.get("description")
    if not isinstance(name, str) or not NAME_RE.match(name) or len(name) > 64:
        err(md, f"name {name!r} must be lowercase-hyphenated and at most 64 characters")
        ok = False
    elif name != skill_dir.name:
        err(md, f"name {name!r} must match its directory name {skill_dir.name!r}")
        ok = False
    if not isinstance(desc, str) or not desc.strip():
        err(md, "description is required")
        ok = False
    elif len(desc) > 1024:
        err(md, f"description is {len(desc)} characters; the limit is 1024")
        ok = False
    elif desc.lstrip().startswith("TODO"):
        err(md, "description is still the scaffold placeholder")
        ok = False
    if is_global:
        check_invocation_policy(skill_dir, fm)
    return name if ok else None


def skill_dirs(ws):
    skills = ws / "skills"
    if not skills.is_dir():
        return []
    return sorted(p for p in skills.iterdir() if p.is_dir())


def main(argv=()):
    if len(argv) == 2 and argv[0] == "--global-policy":
        skill_dir = Path(argv[1])
        if not skill_dir.is_dir():
            print(f"{skill_dir}: not a directory", file=sys.stderr)
            return 2
        print("auto" if is_auto_global(skill_dir) else "explicit")
        return 0
    if argv:
        print("usage: check.py [--global-policy <skill-dir>]", file=sys.stderr)
        return 2
    workspaces = [ROOT] + sorted(
        d for d in ROOT.iterdir()
        if d.is_dir() and not d.is_symlink() and not d.name.startswith(".") and d != GLOBAL and is_workspace(d)
    )
    for ws in workspaces:
        check_layout(ws)

    global_dirs = sorted(p for p in GLOBAL.iterdir() if p.is_dir()) if GLOBAL.is_dir() else []
    global_names = {name for d in global_dirs if (name := check_skill(d, is_global=True))}
    shared = set()
    for d in skill_dirs(ROOT):
        if name := check_skill(d):
            shared.add(name)
            if name in global_names:
                err(d, f"name {name!r} collides with the global skill global/{name}")
    count = len(global_names) + len(shared)
    for ws in workspaces[1:]:
        for d in skill_dirs(ws):
            name = check_skill(d)
            if name is None:
                continue
            count += 1
            if name in shared:
                err(d, f"name {name!r} collides with the shared skill skills/{name}")
            if name in global_names:
                err(d, f"name {name!r} collides with the global skill global/{name}")

    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 1
    print(f"ok: {len(workspaces) - 1} workspaces, {len(global_names)} global and {count} total skills")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
