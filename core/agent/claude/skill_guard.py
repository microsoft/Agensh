#!/usr/bin/env python3
"""Claude Code's PreToolUse hook for the Skill tool: refuse the skill that launches a team, and, where a
session has the reduced set of tools, a skill that would run forked.

A worker shares the user's Claude Code, and so sees the user's skills, the `agensh` skill among them:
a worker is a member of a team, and does not launch one.
A skill whose frontmatter says `context: fork` runs as a sub-agent. The reduced set has no sub-agents
(config.py), so the hook denies those and lets every inline skill run. Built-in agents are disabled as
well, so a fork that names no custom agent fails even where this hook finds no definition."""

import json
import os
from pathlib import Path
import re
import sys

# Directories whose contents are a tool's own, which Claude Code reads no skill from; pruned so large
# repositories stay quick to scan. A build or vendor directory may hold a project's skills, so is scanned.
SKIP = {'.git', 'node_modules', '.venv', '__pycache__'}
BLOCK = re.compile(r'[>|][+-]?[0-9]?')


def unquoted(text):
    text = text.strip()
    return text[1:-1] if len(text) > 1 and text[0] == text[-1] and text[0] in '\'"' else text


def frontmatter(path):
    """The top-level fields of a definition's YAML frontmatter, as text: quoted keys and values unquoted,
    comments dropped, and a block scalar (`>`, `|`) joined into one line."""
    try:
        text = path.read_text(errors='replace')
    except OSError:
        return {}
    match = re.match(r'---[ \t]*\r?\n(.*?)\r?\n---', text, re.S)
    lines = match.group(1).splitlines() if match else []
    fields = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if not line.strip() or line.lstrip().startswith('#') or line[:1].isspace():
            continue
        key, separator, value = line.partition(':')
        if not separator:
            continue
        value = re.sub(r'(^|\s)#.*$', '', value).strip()
        if not value or BLOCK.fullmatch(value):
            # A value on the lines below, indented: a block scalar or a plain value folded onto them.
            folded = []
            while index < len(lines) and (not lines[index].strip() or lines[index][:1].isspace()):
                folded.append(re.sub(r'(^|\s)#.*$', '', lines[index]).strip() if not BLOCK.fullmatch(value)
                              else lines[index].strip())
                index += 1
            value = ' '.join(part for part in folded if part)
        fields[unquoted(key)] = unquoted(value)
    return fields


def definitions(roots):
    """Every skill and command file under the roots: */skills/**/SKILL.md, */commands/**/*.md, through
    linked directories too (each directory once)."""
    seen, visited = set(), set()
    for root in roots:
        for directory, names, files in os.walk(root, followlinks=True):
            # Below the root, or the root itself: a repository that lies under a directory of that name
            # (/home/me/skills/project) is not a tree of skills for it.
            parts = (Path(root).name, *Path(directory).relative_to(root).parts)
            inside = 'skills' in parts or 'commands' in parts
            try:
                status = os.stat(directory)
            except OSError:
                names[:] = []
                continue
            # Each directory once outside skill directories and once inside (a link can put it in one).
            if (status.st_dev, status.st_ino, inside) in visited:
                names[:] = []
                continue
            visited.add((status.st_dev, status.st_ino, inside))
            names[:] = [name for name in names if name not in SKIP]
            if not inside:
                continue
            for name in files:
                path = Path(directory) / name
                if name.endswith('.md') and path not in seen:
                    seen.add(path)
                    yield path


def forked(skill, roots):
    """The definition that makes this skill run forked, if any."""
    name = skill.split(':')[-1]
    for path in definitions(roots):
        fields = frontmatter(path)
        declared = fields.get('name') or (path.parent.name if path.name == 'SKILL.md' else path.stem)
        if declared == name and fields.get('context', '').strip().lower() == 'fork':
            return path
    return None


# The skill that launches a team (agensh/skill/SKILL.md): not for a worker of one.
TEAM_SKILL = 'agensh'


def main():
    event = json.load(sys.stdin)
    skill = str((event.get('tool_input') or {}).get('skill') or '')
    if skill.split(':')[-1] == TEAM_SKILL:
        json.dump({'hookSpecificOutput': {
            'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
            'permissionDecisionReason': 'You are a worker of an Agensh team: you do not launch another team. '
                                        'Do the work yourself, with your peers.'}}, sys.stdout)
        return
    if os.environ.get('AGENT_HARNESS_TOOLS') == 'all':
        return
    config = os.environ.get('CLAUDE_CONFIG_DIR') or str(Path.home() / '.claude')
    roots = [root for root in dict.fromkeys((config, event.get('cwd') or '')) if root and Path(root).is_dir()]
    path = forked(skill, roots) if skill else None
    if path is None:
        return
    json.dump({'hookSpecificOutput': {
        'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
        'permissionDecisionReason': f'The skill "{skill}" runs forked ({path} sets context: fork), which starts a '
                                    'sub-agent; sub-agents are not available in this run. Follow its instructions '
                                    'yourself instead.'}}, sys.stdout)


if __name__ == '__main__':
    main()
