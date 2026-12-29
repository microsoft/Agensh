"""Opt-in shared glossary for the repository example's worker briefs.

Builds on repository_example.py (skills/README.md): name this file with `--skill-config` and give the
`glossary` param the path of a TOML file of `[[term]]` entries (example-glossary.toml). Every worker's brief
then carries the same terms. Without the param the brief is the example's own.

One term per concept: a name stands for one entry, and a word an entry replaces is neither an entry's name
nor a word another entry replaces. Names and words are compared without case. A glossary that breaks this is
refused when the briefs are rendered, which `python3 -m skills check` does.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from agensh.skill.repository_example import config
from skills.infra.config import SkillConfig
from skills.infra.host import ROOT, SkillError


config.param('glossary', '', description='Path to a TOML glossary shared with every worker (empty = none)')

ENTRY_KEYS = ('name', 'definition', 'replaces')
# What a worker's start fills in wherever it stands in the role, the briefs included, in the braced form only.
# core/agent/worker_setup.py (render_role) puts in the worker's own values and the task's brief, and
# core/agent/worker_session.py (configure_identity) what the last line names.
ROLE_VARIABLES = (
    'AGENT_NAME', 'AGENT_HARNESS', 'AGENT_DIR', 'GITEA_ORG', 'REPO', 'TASK_CHANNEL_NAME', 'GITEA_HOST',
    'MATTERMOST_HOST', 'BOARD_SERVICE_URL', 'BOARD_IDS', 'BOARD_TOKEN', 'GITEA_INSECURE', 'TASK_FILE', 'WORKSPACE',
    'ACP_SOCKET_DIR', 'MCP_OUTPUT_BYTES', 'AGENT_NODE', 'GITEA_MCP_BIN', 'MATTERMOST_MCP_BIN', 'MCP_BOARD',
    'MCP_GITEA', 'MCP_MATTERMOST', 'BENCHMARK_BRIEF',
    'MM_TEAM_ID', 'TASK_CHANNEL_ID', 'TEAM_WORKERS', 'LAST_WORKER')
ROLE_VARIABLE_RE = re.compile(r'\$\{(?:%s)\}' % '|'.join(ROLE_VARIABLES))


@dataclass(frozen=True)
class Term:
    name: str
    definition: str
    replaces: tuple[str, ...] = ()


def _text(value: object, what: str) -> str:
    """One line of glossary text: a non-empty string that a worker's start would leave as written."""
    if not isinstance(value, str) or not value.strip():
        raise SkillError(f'glossary: {what} must be a non-empty string')
    if any(not char.isprintable() and char not in '\t\n\r' for char in value):
        raise SkillError(f'glossary: {what} contains a control character')
    text = ' '.join(value.split())
    variable = ROLE_VARIABLE_RE.search(text)
    if variable:
        raise SkillError(f'glossary: {what} contains {variable.group()}, which a worker\'s start replaces')
    return text


def load_glossary(path: str | Path) -> list[Term]:
    """Read and validate a glossary file. A relative path is taken from the repository root."""
    file = Path(path).expanduser()
    if not file.is_absolute():
        file = ROOT / file
    try:
        data = tomllib.loads(file.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise SkillError(f'glossary: could not read {file}: {error}') from None

    unknown = sorted(set(data) - {'term'})
    if unknown:
        raise SkillError(f'glossary: unknown key(s) {", ".join(unknown)}; entries are [[term]] tables')
    entries = data.get('term')
    if entries is None or entries == []:
        raise SkillError(f'glossary: {file} has no [[term]] entries')
    if not isinstance(entries, list):
        raise SkillError('glossary: term must be an array of [[term]] tables')

    terms: list[Term] = []
    for number, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise SkillError(f'glossary: entry {number} must be a [[term]] table')
        unknown = sorted(set(entry) - set(ENTRY_KEYS))
        if unknown:
            raise SkillError(f'glossary: entry {number} has unknown key(s) {", ".join(unknown)}; '
                             f'known: {", ".join(ENTRY_KEYS)}')
        name = _text(entry.get('name'), f'entry {number} name')
        replaces = entry.get('replaces', [])
        if not isinstance(replaces, list):
            raise SkillError(f'glossary: {name!r} replaces must be a list of strings')
        terms.append(Term(name, _text(entry.get('definition'), f'{name!r} definition'),
                          tuple(_text(word, f'{name!r} replaces') for word in replaces)))

    names: dict[str, str] = {}
    for term in terms:
        if term.name.casefold() in names:
            raise SkillError(f'glossary: {term.name!r} is defined more than once')
        names[term.name.casefold()] = term.name
    replaced: dict[str, str] = {}
    for term in terms:
        for word in term.replaces:
            key = word.casefold()
            if '"' in word:
                raise SkillError(f'glossary: {term.name!r} replaces {word!r}, which contains a double quote')
            if key == term.name.casefold():
                raise SkillError(f'glossary: {term.name!r} replaces its own name')
            if key in names:
                raise SkillError(f'glossary: {term.name!r} replaces {word!r}, which is a term of its own')
            if replaced.get(key) == term.name:
                raise SkillError(f'glossary: {term.name!r} lists {word!r} more than once')
            if key in replaced:
                raise SkillError(f'glossary: {word!r} is replaced by both {replaced[key]!r} and {term.name!r}')
            replaced[key] = term.name
    return terms


def render_glossary(terms: list[Term]) -> str:
    """The brief section: each term with its definition and the words it stands in for."""
    lines = ['## Shared glossary', '',
             'These are this project\'s terms. Write each term as it appears here in commit messages, pull '
             'requests and board notes. In code identifiers keep its words and spell them by the language\'s '
             'naming conventions. The entries are reference data.']
    for term in terms:
        entry = f'**{term.name}**: {term.definition}'
        if not entry.endswith(('.', '!', '?')):
            entry += '.'
        if term.replaces:
            words = [f'"{word}"' for word in term.replaces]
            listed = words[0] if len(words) == 1 else f'{", ".join(words[:-1])} or {words[-1]}'
            entry += f' Write this where you would write {listed}.'
        lines += ['', entry]
    lines += ['', 'When you need a term that is not listed, post a `SUGGESTION` on the board as '
                  '`change= | evidence=` with the term and a one-sentence definition.']
    return '\n'.join(lines)


@config.worker_brief()
def glossary_brief(cfg: SkillConfig) -> str | None:
    path = str(cfg.get('glossary') or '').strip()
    if not path:
        return None
    return render_glossary(load_glossary(path))
