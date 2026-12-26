"""Software-project example: the skill pack of a task that is a real repository rather than a benchmark.

A team works on an imported repository and its result is delivered back upstream: setup, the task's texts,
lifecycle hooks (`prepare` / `sync` / `export` / `evaluate`) and runtime hooks, in the single-file Python
`SkillConfig` model. Most of those are task-agnostic skills (skills/library/): the CI gate, path-based peer
review (which also holds the protected paths for the owner), backlog claim->assignee sync, the token budget,
the issue #1 guard, progress digests for a human owner, deadline reminders and the idle and silence
watchdogs. Its own is the scheduled upstream sync. Its texts are inline, and what only this pack uses is
beside it (tasks/software_project_example/tools/).

Validate it with `python3 -m skills check --skill-config tasks/software_project_example/skill_pack.py`;
its lifecycle hooks run with `python3 -m skills lifecycle`. Import or copy it and customize params and
`config.setup(...)` for your project repository.

The lifecycle hooks are for the runner that drives the project. They take their inputs from the context
(`--context-json`) or the environment: AGENSH_TASK_OUT (the task's output directory), AGENSH_GITEA_URL
(the team repository, for sync and export), AGENSH_PROFILE and AGENSH_DATA_DIR (the stack and its data,
for evaluate), AGENT_IMAGE and DOCKER. `prepare` writes what the stack is to be rendered with to
`<task_out>/compose.env`, and the scheduled sync runs when the skill runtime has AGENSH_GITEA_URL and
AGENSH_TASK_OUT (the same directory as `export`'s). `before_pause` and `resume` are texts for that runner, for
when it pauses a run (the token budget asks it to) and resumes it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any
import urllib.request

from skills.infra.config import SkillConfig, minutes
from skills.infra.context import SkillContext, format_duration
from skills.infra.host import ROOT, SkillError
from skills.infra.run_state import write_json_atomic
from skills.library import (register_backlog_sync, register_ci_gate, register_deadline, register_idle_watchdog,
                            register_issue_guard, register_peer_review, register_progress_digest,
                            register_silence_watchdog, register_token_budget, register_worker)
from skills.library.ci_gate import FIX_LABEL, REQUIRED_CHECKS, WORKFLOW_PATH, main_check, render_workflow
from skills.library.peer_review import REVIEW_CHECK, matches_any
from tasks.software_project_example.tools.policy import (ALLOWLIST_PROXY, CODEOWNERS_PATH, FINAL_MODEL_ROUTE,
                                                          MODEL_ROUTE, proxy_environment, render_codeowners)


IDENTITY = ('-c', 'user.name=Agensh', '-c', 'user.email=agensh@localhost')
NO_LFS = (
    '-c', 'filter.lfs.process=',
    '-c', 'filter.lfs.smudge=',
    '-c', 'filter.lfs.clean=',
    '-c', 'filter.lfs.required=false',
)
GH_CREDENTIAL = ('-c', 'credential.helper=', '-c', 'credential.helper=!gh auth git-credential')
WORKFLOW_COMMITS = '^(Add|Remove) the Agensh team workflow$'
TRUSTED_RUN = 'git config --global --add safe.directory "*" && eval "$1"'
GITHUB_REPO_RE = re.compile(r'^(?:https?://github\.com/|git@github\.com:|github\.com/)([^/\s]+/[^/\s]+?)(?:\.git)?/?$')
# The user and password a URL may carry (the team repository's, as a driver passes it).
URL_CREDENTIAL_RE = re.compile(r'(?<=://)[^/@\s]+@')
NETWORK_MODES = ('auto', 'open', 'allowlist', 'offline')

NETWORK_RULES = {
    'open': (
        "The network is open: install dependencies with the project's own package manager, "
        'and pin what you add.'
    ),
    'allowlist': (
        'The network reaches only package registries (PyPI, npm, crates.io, the Go proxy, '
        'Debian and Ubuntu mirrors) and these project domains: {domains}. Install dependencies '
        "with the project's own package manager and pin what you add; other sites are refused, "
        'so do not depend on them.'
    ),
    'offline': 'There is no internet access: use only the toolchain already installed in the container.',
}

# ---------------------------------------------------------------------------
# SkillConfig definition
# ---------------------------------------------------------------------------

# The pack's own texts are inline (below); the rest are the skills' own (skills/library/).
config = SkillConfig('software-project-example')

# What both the stack (a setup field) and the skills (a parameter of the same name) read: set it here, once. A
# run that changes one at launch changes both (AGENSH_HUMAN and SKILL_PARAMS human=..., say).
HUMAN = ''            # the human product owner's account ('' = fully autonomous)
NETWORK = 'auto'      # auto | open | allowlist | offline
ALLOW_DOMAINS = []    # domains the allowlist network reaches besides the package registries
PROJECT_MODEL_ROUTE = True  # the project's own model calls through AGENSH_MODEL_BASE
MAX_MODEL_TOKENS = 0  # the team's model-token budget (0 = none): the proxy's hard cap and the token_budget skill's

config.setup(
    hours='2h',
    workers=4,
    wake_schedule={5: [None, None]},  # 5 seconds between two workers' wakes
    board_id='team',
    channel='team-task',
    network=NETWORK,
    allow_domains=ALLOW_DOMAINS,
    model_route=PROJECT_MODEL_ROUTE,
    event_context='inline',
    import_history=True,
    ci_gate=True,
    # The peer review's status passes every PR when there are no review paths, so it can always be required
    # (disabling the peer_review skill needs it taken out of here).
    required_checks=[*REQUIRED_CHECKS, REVIEW_CHECK],
    labels=[FIX_LABEL],
    evaluate_with_services=True,
    max_model_tokens=MAX_MODEL_TOKENS,
    human=HUMAN or None,
)

# ---------------------------------------------------------------------------
# Parameters (override in this file or via SKILL_PARAMS="key=val,...")
# ---------------------------------------------------------------------------

# Project & repository parameters (used by lifecycle + runtime hooks)
config.param('project_name', 'software-project', description='Display name of the target project')
config.param('goal', '', description='Project goal text placed in issue #1 and the brief')
config.param('seed', 'git', description='Seed mode: "git" (clone upstream) or "empty" (new repo)')
config.param('upstream', '', description='Upstream git URL or github.com/owner/repo')
config.param('base_branch', 'main', description='Upstream base branch to import/sync')
config.param('delivery_branch', 'agensh/{run_id}', description='Delivery branch template on upstream')
config.param('history', 'full', description='Import history mode: "full" or "snapshot"')
config.param('sanitize', '', description='Optional host sanitize script path (snapshot mode only)')
config.param('acceptance_pr', [], description='PR check commands (run on every PR)')
config.param('acceptance_main', [], description='Full suite commands (run on push to main)')
config.param('acceptance_final', [], description='Optional final evaluation commands (defaults to acceptance_main)')
config.param('private_dir', '', description='Optional host held-out directory mounted read-only at /private during eval')
config.param('ci_timeout_minutes', 15, description='Gitea Actions job timeout in minutes (the CI gate\'s workflow)')
config.param('network', NETWORK, description='Network mode: auto | open | allowlist | offline')
config.param('allow_domains', list(ALLOW_DOMAINS), description='Extra allowed domains for allowlist egress mode')
config.param('model_route', PROJECT_MODEL_ROUTE, description='Expose AGENSH_MODEL_BASE for project model calls')
config.param('protected_paths', ['.gitea/workflows/**', '.gitea/CODEOWNERS', '.agensh/**'],
             description="File globs a PR changes only with the owner's approval, or never without an owner (agensh/review)")
config.param('human', HUMAN, description='Optional human product owner username (empty = fully autonomous)')
config.param('delivery_enabled', True, description='Push delivery branch / open PR on export (False = local only)')

# Runtime coordination. The skills registered at the end of this file declare their own parameters there
# (ci_gate_enabled, review_paths, backlog_sync_enabled, max_model_tokens, fixed_length, landing_left,
# idle_after, silent_after, ...; `human` and `protected_paths`, above, are theirs too); a value here or in
# SKILL_PARAMS changes them.
config.param('acceptance_timeout', minutes(60), description='Seconds each final acceptance command may run')

config.param('sync_before_end', minutes(30), description='Trigger scheduled upstream sync before run end (0 disables)')
config.param('delivery_phase_window', minutes(45), description='Delivery-phase idle prompt window before run end')

# ---------------------------------------------------------------------------
# Prompts (the kickoff, the idle and deadline notices, and the runner's pause and resume texts)
# ---------------------------------------------------------------------------

config.prompt('task_brief', """Project: ${TASK}

${GOAL}
Repository: `${REPO}` on the team Gitea, imported from ${UPSTREAM}. Commit all
work to its default branch through PRs.

Settle the remaining requirements, split the work, decide, and ship. Do not
wait for instructions: the rules in AGENTS.md say whether there is a product
owner to ask.

First step: read the repository and the instructions in AGENTS.md.

Mattermost coordination: your team is `${MM_TEAM_ID}` and the shared task
channel is `${TASK_CHANNEL_ID}`. Pass those ids straight to the mattermost
tools — do not guess them and do not go looking them up. If a mattermost call
returns 403 or 404 you have used a wrong id, not lost access: you are a member
of that team and that channel.
""")

config.prompt('idle', (
    'There is always more to do toward the goal in issue #1: look at the open issues, '
    'the board and `main` for gaps, untested paths or failing checks, claim one and close it.\n'
))

config.prompt('idle_delivery', (
    'The run is in its delivery phase. Make sure finished work is merged into `main` and\n'
    'that `main` passes the full suite. Resolve remaining integration problems and report\n'
    'blockers. Do not start new features.\n'
))

# The deadline skill's landing reminder, in this pack's words: main is delivered upstream at the end.
config.prompt('deadline_15m', (
    'The run ends in ${MINUTES} minutes and `main` is then delivered upstream. Merge what is '
    'ready and keep `main` passing its full suite; do not start new large pieces. Note '
    'unfinished work as issues so reviewers see what is left.\n'
))

config.prompt('before_pause', (
    'The run pauses in ${GRACE} seconds (${REASON}). Push your work in progress to a branch, '
    'merge what is ready, and write down where you are: comment on the issue you are working on, '
    'or add a board entry. After the pause the team resumes with fresh sessions, so anything not '
    'in the repository, the issues or the board is lost.\n'
))

config.prompt('budget_warning', (
    'The team has used ${PERCENT}% of its model token budget (${USED} of ${LIMIT} tokens). Wrap '
    'up: finish and merge the work you are on, push anything worth keeping to a branch, and record '
    'open threads as issues or board entries. Do not start new large pieces. When the budget is '
    'spent the run pauses and later resumes from the repository, the issues and the board.\n'
))

config.prompt('resume', (
    'The run resumes after a pause. You start with a fresh session: earlier conversations are '
    'gone, and what the team did is in the repository, the issues and the board. The task is '
    'unchanged:\n\n${TASK_BRIEF}\n\n## State of the project\n\n${STATE_SUMMARY}\n\n'
    'Re-read the board and the open issues before you claim anything: earlier claims may be stale.\n'
))

# What the worker skill's role leaves to the task (skills/library/worker.py): the brief it carries and the parts
# of it. They are templates that `prepare` renders for the project into <task_out>/prompts/
# (benchmark_brief.txt, worker/<name>.txt), the directory the runner that drives the project puts first among
# the run's prompt directories (AGENSH_TASK_PROMPTS); the pack's own come after anything there.
config.prompt_defaults({'worker/requirements': '', 'benchmark_brief': """# Current task: ${PROJECT}

## Goal

${GOAL}
## How the result is judged

- Every change reaches `main` through a PR that passes the PR checks:
${ACCEPTANCE_PR}
- `main` must keep passing the full suite:
${ACCEPTANCE_MAIN}
- When the run ends, `main` is delivered upstream as a pull request that people review
  before anything is merged. Only work merged into `main` is delivered.

## Rules

1. ${HUMAN_RULE}
2. ${LANGUAGE}
3. ${NETWORK}
4. Follow the repository's conventions: its build, test and style tools, layout and
   commit style. Do not rewrite code the goal does not need.
5. Never commit secrets, credentials or personal data.
6. Keep each chat message under 100 words: decisions, direct questions and short
   conclusions. Put details, logs and reasoning in issues, PRs and board entries.${MODEL_RULE}

## The first step is always

Read issue #1 and the repository: the README, the build and test setup, and the code
the goal touches.
""", 'worker/work_cycle': """**Your work cycle.**

1. Read issue #1, the open issues and the board, and pick an open issue nobody has
   claimed. If the piece of the goal you want has no issue yet, open one for it.
2. Announce it as a `CLAIM` on the shared context board that cites the issue as `#<n>`
   (for example `CLAIM #7: add the --json flag`).
3. Implement it on a branch from the latest `main`, with tests where the repository
   has them. You do not need to sync code with others during implementation.
4. Run the PR checks on your branch:
${ACCEPTANCE_PR}
5. Push and open a PR. Gitea Actions runs the PR checks on it (`agensh / pr`); merge to
   `main` once they pass, for example by merging with `merge_when_checks_succeed`. If the
   checks fail, fix the branch and push again. If the merge is refused, merge the latest
   `main` into your branch, re-run the checks, and push again.
6. Say what you finished as a `PATCH_SUMMARY` (`files= | idea= | evidence=`) on the board,
   then go back to 1.
""", 'worker/delivery': (
    'Only what is merged into `main` is delivered. Every push to `main` runs the full suite\n'
    '(`agensh / main`). If it fails, the author of the breaking merge is alerted first and only\n'
    'PRs titled `[fix-main] ...` or labeled `fix-main` can merge (`agensh/main-health`) until\n'
    '`main` passes again, so fixing `main` comes before new work. ${PROTECTED_RULE} '
    'Record the architecture and the decisions you make in the\n'
    'repository (for example in `ARCHITECTURE.md`) so reviewers and later runs can follow them.\n'
)})

# ---------------------------------------------------------------------------
# Git & helper utilities (shared by lifecycle hooks)
# ---------------------------------------------------------------------------


def git_url(repo: str) -> tuple[str, str | None]:
    """Return (clone_url, github_owner_repo_or_None)."""
    text = str(repo or '').strip()
    if not text:
        return '', None
    match = GITHUB_REPO_RE.match(text)
    if match:
        slug = match.group(1)
        return f'https://github.com/{slug}.git', slug
    return text, None


def _without_credential(text: str) -> str:
    return URL_CREDENTIAL_RE.sub('', str(text))


def _run_git(*args: str, cwd: Path | str | None = None, capture: bool = False) -> str | None:
    try:
        result = subprocess.run(['git', *args], cwd=cwd, text=True, capture_output=capture, check=True)
    except subprocess.CalledProcessError as error:
        # Said without the URLs' credentials, which the error's command line would carry into the logs.
        command = ' '.join(_without_credential(arg) for arg in args)
        raise SkillError(f'git {command} failed with exit status {error.returncode}') from None
    return result.stdout.strip() if capture else None


def _changed_paths(*args: str, cwd: Path | str) -> list[str]:
    """The paths `git diff --name-only` lists, each whole. With -z a space does not end a name and git does not
    quote a non-ASCII one. A byte that is not UTF-8 becomes a surrogate escape, so two names never become one."""
    try:
        result = subprocess.run(['git', 'diff', '--name-only', '-z', *args], cwd=cwd, capture_output=True, check=True)
    except subprocess.CalledProcessError as error:
        raise SkillError(f'git diff --name-only {" ".join(args)} failed with exit status {error.returncode}') from None
    return [name.decode('utf-8', 'surrogateescape') for name in result.stdout.split(b'\0') if name]


def _shown(path: str) -> str:
    """A path for a line of text that is written as UTF-8. A surrogate escape, which UTF-8 refuses, is spelled
    out, and so is a line break. A backslash in the name is doubled first, so no two names are shown alike."""
    escaped = path.replace('\\', '\\\\').replace('\n', '\\n').replace('\r', '\\r')
    return escaped.encode('utf-8', 'backslashreplace').decode('utf-8')


def _upstream_credentials(repo: str) -> tuple[str, ...]:
    _, github_repo = git_url(repo)
    return GH_CREDENTIAL if github_repo and shutil.which('gh') else ()


def _github_visibility(repo: str) -> bool | None:
    """Return True if private, False if public, None if unknown."""
    if shutil.which('gh'):
        result = subprocess.run(['gh', 'api', f'repos/{repo}', '--jq', '.private'], capture_output=True, text=True)
        if result.returncode == 0 and result.stdout.strip() in ('true', 'false'):
            return result.stdout.strip() == 'true'
    try:
        with urllib.request.urlopen(f'https://api.github.com/repos/{repo}', timeout=20) as response:
            return bool(json.load(response).get('private'))
    except (OSError, ValueError):
        return None


def resolve_network(mode: str, upstream: str, visibility_fn=_github_visibility) -> tuple[str, str]:
    chosen = (mode or 'auto').strip().lower()
    if chosen not in NETWORK_MODES:
        raise SkillError(f'network must be one of {", ".join(NETWORK_MODES)}, not {mode!r}')
    if chosen != 'auto':
        return chosen, f'{chosen} (configured)'
    if not upstream:
        return 'open', 'auto: new project without upstream repository'
    _, github_repo = git_url(upstream)
    private = visibility_fn(github_repo) if github_repo else None
    if private is False:
        return 'open', f'auto: {github_repo} is public'
    reason = (
        f'{github_repo} is private'
        if private
        else f'visibility of {upstream} is unknown, treated as private'
    )
    return 'allowlist', f'auto: {reason}'


def _bullets(commands: list[str] | tuple[str, ...]) -> str:
    if not commands:
        return "  - (none declared: use the repository's own test command)"
    return '\n'.join(f'  - `{cmd}`' for cmd in commands)


def _read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else default


def _add_workflow_and_codeowners(
    clone: Path,
    *,
    pr_commands: list[str],
    main_commands: list[str],
    timeout_minutes: int,
    network: str,
    model_route: bool,
    human: str,
    protected_paths: list[str],
) -> list[str]:
    # The jobs reach package registries through the allowlist proxy, and with the model route checks may
    # call models through AGENSH_MODEL_BASE.
    environment = proxy_environment(ALLOWLIST_PROXY) if network == 'allowlist' else {}
    if model_route:
        environment['AGENSH_MODEL_BASE'] = MODEL_ROUTE
    files = {WORKFLOW_PATH: render_workflow(pr_commands, main_commands, timeout_minutes=timeout_minutes,
                                            environment=environment)}
    if human:
        all_protected = list(dict.fromkeys([*protected_paths, CODEOWNERS_PATH]))
        files[CODEOWNERS_PATH] = render_codeowners(all_protected, human)
    for rel, text in files.items():
        dest = clone / rel
        if dest.exists():
            raise SkillError(f'{rel} already exists upstream; this pack adds its own for the run')
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding='utf-8')
        _run_git(*IDENTITY, 'add', rel, cwd=clone)
    _run_git(*IDENTITY, 'commit', '--quiet', '-m', 'Add the Agensh team workflow', cwd=clone)
    return list(files)


def _snapshot_tree(clone: Path, upstream: str, base_branch: str, base_sha: str, sanitize: str) -> str:
    if sanitize:
        subprocess.run([sanitize, str(clone)], cwd=clone, check=True)
    _run_git('checkout', '--quiet', '--orphan', 'agensh-snapshot', cwd=clone)
    _run_git('add', '--all', cwd=clone)
    _run_git(
        *IDENTITY, 'commit', '--quiet', '--allow-empty', '-m',
        f'Snapshot of {upstream} {base_branch} at {base_sha[:12]} (history not imported)',
        cwd=clone,
    )
    return _run_git('rev-parse', 'HEAD', cwd=clone, capture=True) or ''


def _remove_workflow_files(checkout: Path, paths: list[str]) -> bool:
    present = [rel for rel in paths if (checkout / rel).exists()]
    if not present:
        return False
    _run_git('rm', '--quiet', *present, cwd=checkout)
    _run_git(*IDENTITY, 'commit', '--quiet', '-m', 'Remove the Agensh team workflow', cwd=checkout)
    return True


def _diff_summary(checkout: Path, base_sha: str, upstream_sha: str | None = None) -> tuple[int | None, str]:
    target = upstream_sha or base_sha
    known = all(
        subprocess.run(['git', 'cat-file', '-e', f'{sha}^{{commit}}'], cwd=checkout).returncode == 0
        for sha in (base_sha, target)
    )
    if not known:
        return None, ''
    commits = int(_run_git(
        'rev-list', '--count', '--invert-grep', '-E', f'--grep={WORKFLOW_COMMITS}',
        '--grep=^Merge upstream ', 'HEAD', '--not', base_sha, target,
        cwd=checkout, capture=True,
    ) or '0')
    stat = _run_git('diff', '--stat', f'{target}..HEAD', cwd=checkout, capture=True) or ''
    return commits, stat


def _replay_onto_upstream(
    task_out: Path,
    checkout: Path,
    url: str,
    credentials: tuple[str, ...],
    prepare_meta: dict[str, Any],
    run_id: str,
) -> Path:
    team_base = prepare_meta['team_base']
    work = task_out / '_replay'
    shutil.rmtree(work, ignore_errors=True)
    _run_git(*credentials, 'clone', *NO_LFS, '--quiet', '--branch', prepare_meta['base_branch'], url, str(work))
    _run_git('checkout', '--quiet', '--detach', prepare_meta['base_sha'], cwd=work)
    patch = subprocess.run(
        ['git', 'diff', '--binary', team_base, 'HEAD'], cwd=checkout, capture_output=True, check=True,
    ).stdout
    if not patch.strip():
        return work
    applied = subprocess.run(['git', 'apply', '--3way', '--index', '-'], cwd=work, input=patch, capture_output=True)
    if applied.returncode != 0:
        (task_out / 'delivery.patch').write_bytes(patch)
        raise SkillError(f'replay conflict: {applied.stderr.decode("utf-8", "replace").strip()[:300]}')
    subjects = _run_git(
        'log', '--reverse', '--format=- %s', '--invert-grep', '-E', f'--grep={WORKFLOW_COMMITS}',
        f'{team_base}..HEAD', cwd=checkout, capture=True,
    ) or ''
    _run_git(
        *IDENTITY, 'commit', '--quiet', '-m',
        f'Agensh team changes ({run_id})\n\nThe team worked on a sanitized snapshot of '
        f'{prepare_meta["base_branch"]} at {prepare_meta["base_sha"][:12]}. Its commits:\n\n{subjects}',
        cwd=work,
    )
    return work


# ---------------------------------------------------------------------------
# Lifecycle hooks: prepare / sync / export / evaluate
# ---------------------------------------------------------------------------


@config.lifecycle('prepare')
def prepare_project(cfg: SkillConfig, ctx: dict[str, Any]) -> dict[str, Any]:
    """Import upstream repository (or create empty seed), add CI/CODEOWNERS, render task prompts."""
    task_out = Path(ctx.get('task_out') or os.environ.get('AGENSH_TASK_OUT', '.')).resolve()
    task_out.mkdir(parents=True, exist_ok=True)
    project_name = str(ctx.get('project_name') or cfg.get('project_name') or 'software-project')
    goal = str(ctx.get('goal') if 'goal' in ctx else cfg.get('goal')).strip() + '\n'
    seed = str(ctx.get('seed') or cfg.get('seed') or 'git')
    upstream = str(ctx.get('upstream') if 'upstream' in ctx else cfg.get('upstream') or '').strip()
    base_branch = str(ctx.get('base_branch') or cfg.get('base_branch') or 'main')
    history = str(ctx.get('history') or cfg.get('history') or 'full')
    sanitize = str(ctx.get('sanitize') if 'sanitize' in ctx else cfg.get('sanitize') or '').strip()
    pr_cmds = list(ctx.get('acceptance_pr') if 'acceptance_pr' in ctx else cfg.get('acceptance_pr') or [])
    main_cmds = list(ctx.get('acceptance_main') if 'acceptance_main' in ctx else cfg.get('acceptance_main') or pr_cmds)
    timeout_min = int(ctx.get('ci_timeout_minutes') or cfg.get('ci_timeout_minutes') or 15)
    network_mode = str(ctx.get('network') or cfg.get('network') or 'auto')
    allow_domains = list(ctx.get('allow_domains') if 'allow_domains' in ctx else cfg.get('allow_domains') or [])
    model_route = bool(ctx.get('model_route') if 'model_route' in ctx else cfg.get('model_route'))
    ci_gate = bool(ctx.get('ci_gate') if 'ci_gate' in ctx else cfg.get('ci_gate_enabled'))
    protected = list(ctx.get('protected_paths') if 'protected_paths' in ctx else cfg.get('protected_paths') or [])
    human = str(ctx.get('human') if 'human' in ctx else cfg.get('human') or '').strip()
    visibility_fn = ctx.get('visibility_fn') or _github_visibility

    if sanitize and history != 'snapshot':
        raise SkillError('sanitize requires history="snapshot" so removed files do not stay in imported history')
    if sanitize:
        # A relative path is the caller's, not a file of the same name in the clone it runs in.
        sanitize = str(Path(sanitize).expanduser().resolve())

    clone = task_out / '_seed'
    shutil.rmtree(clone, ignore_errors=True)
    if seed == 'git':
        if not upstream:
            raise SkillError('seed="git" requires upstream repository URL or path')
        url, _ = git_url(upstream)
        _run_git(*_upstream_credentials(upstream), 'clone', *NO_LFS, '--quiet',
                 '--branch', base_branch, '--single-branch', url, str(clone))
        source_label = upstream
    else:
        clone.mkdir(parents=True)
        _run_git('init', '--quiet', '--initial-branch=main', str(clone))
        (clone / 'README.md').write_text(f'# {project_name}\n\n{goal}', encoding='utf-8')
        _run_git(*IDENTITY, 'add', 'README.md', cwd=clone)
        _run_git(*IDENTITY, 'commit', '--quiet', '-m', f'Start {project_name}', cwd=clone)
        source_label = 'a new, empty repository'

    base_sha = _run_git('rev-parse', 'HEAD', cwd=clone, capture=True) or ''
    team_base = (
        _snapshot_tree(clone, upstream, base_branch, base_sha, sanitize)
        if history == 'snapshot' and seed == 'git'
        else base_sha
    )
    network, network_reason = resolve_network(network_mode, upstream, visibility_fn=visibility_fn)
    agensh_files = (
        _add_workflow_and_codeowners(
            clone,
            pr_commands=pr_cmds,
            main_commands=main_cmds,
            timeout_minutes=timeout_min,
            network=network,
            model_route=model_route,
            human=human,
            protected_paths=protected,
        )
        if ci_gate
        else []
    )
    (task_out / '.seed_git').write_text(f'{clone}\n', encoding='utf-8')

    protected_list = ', '.join(f'`{p}`' for p in protected) or '(none)'
    template_vars = {
        'PROJECT': project_name,
        'GOAL': goal,
        'ACCEPTANCE_PR': _bullets(pr_cmds),
        'ACCEPTANCE_MAIN': _bullets(main_cmds),
        'LANGUAGE': (
            'Use the language, frameworks and tooling the repository already uses.'
            if seed == 'git'
            else 'This is a new project: use Python unless the goal says otherwise.'
        ),
        'NETWORK': NETWORK_RULES[network].format(domains=', '.join(allow_domains) or 'none'),
        'HUMAN_RULE': (
            f'**Product owner**: `{human}` owns the goal. When a requirement is ambiguous, ask in '
            f'the task channel and mention `@{human}`, then continue with other work instead of '
            'waiting; look for their answers in the channel and on the issues. Do not ask about '
            'things the goal, the repository or your peers can settle.'
            if human
            else '**Fully autonomous**: there is no human to ask during this run. Settle open\n'
                 '   questions yourselves from the goal and the repository, decide, and ship.'
        ),
        'MODEL_RULE': (
            "\n7. Model calls made by the project's own code (experiments, evaluation scripts) go to "
            '`$AGENSH_MODEL_BASE`, which forwards them unchanged with the credential added; use it as the '
            "API base URL and send no key. These calls count against the team's token budget."
            if model_route
            else ''
        ),
        'PROTECTED_RULE': (
            f'Changes to these protected paths need the approval of `{human}`: '
            f'{protected_list}. Avoid them; when one must change, open the PR, say why '
            f'in it, mention `@{human}` in the channel, and keep working on something else.'
            if human
            else f'These paths are protected and no PR can change them: {protected_list}. '
                 'If one needs to change, open an issue that explains why instead.'
        ),
    }

    # The brief and the role's parts for this project; the run's prompt directories put these first.
    prompts_dir = task_out / 'prompts'
    (prompts_dir / 'worker').mkdir(mode=0o755, parents=True, exist_ok=True)
    for name in ('benchmark_brief', 'worker/work_cycle', 'worker/delivery'):
        dest = prompts_dir / f'{name}.txt'
        dest.write_text(cfg.render_prompt(name, template_vars), encoding='utf-8')
        dest.chmod(0o644)

    (task_out / 'compose.env').write_text(
        f'AGENSH_TASK_PROMPTS={prompts_dir}\n'
        f'AGENSH_RUN_NETWORK={network}\n'
        f'AGENSH_ALLOW_DOMAINS={",".join(allow_domains)}\n',
        encoding='utf-8',
    )
    write_json_atomic(task_out / 'brief_vars.json', {'GOAL': goal, 'UPSTREAM': source_label})
    run_id = str(ctx.get('run_id') or os.environ.get('RUN_ID') or time.strftime('%Y%m%dt%H%M%Sz', time.gmtime()))
    meta = {
        'run_id': run_id,
        'seed': seed,
        'upstream': upstream,
        'base_branch': base_branch,
        'base_sha': base_sha,
        'history': history,
        'team_base': team_base,
        'network': network,
        'network_reason': network_reason,
        'allow_domains': allow_domains,
        'agensh_files': agensh_files,
        'human': human,
    }
    write_json_atomic(task_out / 'prepare.json', meta)
    return meta


@config.lifecycle('sync')
def sync_upstream(cfg: SkillConfig, ctx: dict[str, Any]) -> dict[str, Any]:
    """Fetch upstream base_branch and merge into team Gitea main (or open a conflict issue)."""
    task_out = Path(ctx.get('task_out') or os.environ.get('AGENSH_TASK_OUT', '.')).resolve()
    upstream = str(ctx.get('upstream') if 'upstream' in ctx else cfg.get('upstream') or '').strip()
    base_branch = str(ctx.get('base_branch') or cfg.get('base_branch') or 'main')
    history = str(ctx.get('history') or cfg.get('history') or 'full')
    phase = str(ctx.get('phase') or os.environ.get('AGENSH_SYNC_PHASE') or 'manual')
    gitea_url = str(ctx.get('gitea_url') or os.environ.get('AGENSH_GITEA_URL') or '').strip()
    gitea_api = ctx.get('gitea_api')  # optional callable(method, path, body) -> (status, data)

    if not upstream:
        return {'result': 'skipped', 'reason': 'no_upstream'}
    if history == 'snapshot':
        return {'result': 'skipped', 'reason': 'snapshot_import'}
    if not gitea_url:
        raise SkillError('sync requires gitea_url or AGENSH_GITEA_URL')

    sync_path = task_out / 'sync.json'
    record = _read_json(sync_path, {'history': []})
    url, _ = git_url(upstream)
    checkout = task_out / '_sync'
    shutil.rmtree(checkout, ignore_errors=True)
    _run_git('clone', *NO_LFS, '--quiet', '--branch', 'main', gitea_url, str(checkout))
    _run_git(*_upstream_credentials(upstream), 'fetch', '--quiet', url, base_branch, cwd=checkout)
    upstream_sha = _run_git('rev-parse', 'FETCH_HEAD', cwd=checkout, capture=True) or ''
    _run_git('push', '--quiet', '--force', 'origin', f'{upstream_sha}:refs/heads/upstream/{base_branch}', cwd=checkout)

    entry: dict[str, Any] = {
        'upstream_sha': upstream_sha,
        'phase': phase,
        'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    }
    if subprocess.run(['git', 'merge-base', '--is-ancestor', upstream_sha, 'HEAD'], cwd=checkout).returncode == 0:
        entry['result'] = 'up-to-date'
    else:
        merged = subprocess.run(
            ['git', *IDENTITY, 'merge', '--no-ff', '--quiet', '-m',
             f'Merge upstream {base_branch} at {upstream_sha[:12]}', upstream_sha],
            cwd=checkout, capture_output=True, text=True,
        )
        if merged.returncode != 0:
            files = _changed_paths('--diff-filter=U', cwd=checkout)
            subprocess.run(['git', 'merge', '--abort'], cwd=checkout)
            issue_num = None
            known = [h for h in record['history'] if h.get('upstream_sha') == upstream_sha and h.get('issue')]
            if known:
                issue_num = known[0]['issue']
            elif callable(gitea_api):
                listing = '\n'.join(f'- `{_shown(f)}`' for f in files) or '- (git reported no file names)'
                body = (
                    f'`{base_branch}` on {upstream} moved to `{upstream_sha[:12]}`, and merging it '
                    f'into `main` conflicts in:\n\n{listing}\n\nThe upstream head is on the branch '
                    f'`upstream/{base_branch}`. Merge it into a branch from the latest `main`, resolve '
                    'the conflicts, run the checks, and merge the PR as usual.\n'
                )
                code, reply = gitea_api('POST', '/issues', {
                    'title': f'Merge upstream {base_branch} ({upstream_sha[:12]}): conflicts',
                    'body': body,
                })
                if 200 <= code < 300 and isinstance(reply, dict):
                    issue_num = reply.get('number')
            entry.update(result='conflict', files=files, issue=issue_num)
        else:
            pushed = subprocess.run(
                ['git', 'push', '--quiet', 'origin', 'HEAD:refs/heads/main'],
                cwd=checkout, capture_output=True, text=True,
            )
            if pushed.returncode == 0:
                entry.update(result='merged', main=_run_git('rev-parse', 'HEAD', cwd=checkout, capture=True))
            else:
                entry.update(result='push-refused', error=pushed.stderr.strip()[-300:])

    record['history'].append(entry)
    record['last'] = entry
    write_json_atomic(sync_path, record)
    return entry


@config.lifecycle('export')
def export_delivery(cfg: SkillConfig, ctx: dict[str, Any]) -> dict[str, Any]:
    """Strip team workflow files, summarize changes (highlighting protected paths), and deliver."""
    task_out = Path(ctx.get('task_out') or os.environ.get('AGENSH_TASK_OUT', '.')).resolve()
    prepare_meta = _read_json(task_out / 'prepare.json')
    if not isinstance(prepare_meta, dict):
        raise SkillError('prepare.json is missing; prepare hook must run before export')
    gitea_url = str(ctx.get('gitea_url') or os.environ.get('AGENSH_GITEA_URL') or '').strip()
    if not gitea_url:
        raise SkillError('export requires gitea_url or AGENSH_GITEA_URL')

    project_name = str(ctx.get('project_name') or cfg.get('project_name') or 'software-project')
    goal = str(ctx.get('goal') if 'goal' in ctx else cfg.get('goal') or '').strip()
    upstream = str(ctx.get('upstream') if 'upstream' in ctx else prepare_meta.get('upstream') or '').strip()
    delivery_branch_tpl = str(ctx.get('delivery_branch') or cfg.get('delivery_branch') or 'agensh/{run_id}')
    protected = list(ctx.get('protected_paths') if 'protected_paths' in ctx else cfg.get('protected_paths') or [])
    delivery_on = (
        bool(ctx['delivery_enabled'])
        if 'delivery_enabled' in ctx
        else (os.environ.get('AGENSH_DELIVERY', 'on') != 'off' and bool(cfg.get('delivery_enabled')))
    )

    checkout = task_out / '_deliver'
    shutil.rmtree(checkout, ignore_errors=True)
    _run_git('clone', *NO_LFS, '--quiet', '--branch', 'main', gitea_url, str(checkout))
    # The final acceptance runs the team's code over this checkout: no credential stays in its configuration.
    _run_git('remote', 'set-url', 'origin', _without_credential(gitea_url), cwd=checkout)
    team_head = _run_git('rev-parse', 'HEAD', cwd=checkout, capture=True) or ''
    _remove_workflow_files(checkout, list(prepare_meta.get('agensh_files') or []))
    head = _run_git('rev-parse', 'HEAD', cwd=checkout, capture=True) or ''

    sync_record = _read_json(task_out / 'sync.json', {})
    synced_sha = None
    for item in reversed(sync_record.get('history') or []):
        sha = item.get('upstream_sha')
        if sha and subprocess.run(
            ['git', 'merge-base', '--is-ancestor', sha, 'HEAD'], cwd=checkout, capture_output=True,
        ).returncode == 0:
            synced_sha = sha
            break

    team_base = prepare_meta.get('team_base') or prepare_meta['base_sha']
    commits, stat = _diff_summary(checkout, team_base, synced_sha)
    sensitive: list[str] = []
    if commits is not None and protected:
        changed = _changed_paths(f'{synced_sha or team_base}..HEAD', cwd=checkout)
        sensitive = [p for p in changed if matches_any(p, protected)]

    run_id = prepare_meta['run_id']
    delivery: dict[str, Any] = {
        'head': head,
        'team_head': team_head,
        'base_sha': prepare_meta['base_sha'],
        'commits': commits,
        'stat': stat,
        'run_id': run_id,
        'upstream_sha': synced_sha or prepare_meta['base_sha'],
        'sync': (sync_record.get('last') or {}).get('result'),
        'sensitive_changes': sensitive,
    }

    if not delivery_on:
        delivery['mode'] = 'local'
    elif upstream:
        url, github_repo = git_url(upstream)
        branch = delivery_branch_tpl.format(run_id=run_id)
        creds = _upstream_credentials(upstream)
        source = checkout
        if prepare_meta.get('history') == 'snapshot':
            try:
                source = _replay_onto_upstream(task_out, checkout, url, creds, prepare_meta, run_id)
            except SkillError as err:
                delivery.update(mode='patch', patch=str(task_out / 'delivery.patch'), error=str(err))
                write_json_atomic(task_out / 'delivery.json', delivery)
                return delivery
            delivery['delivered_head'] = _run_git('rev-parse', 'HEAD', cwd=source, capture=True)
        # The run's own branch: an export run again (after a failed PR, say) replaces it.
        _run_git(*creds, 'push', '--quiet', '--force', url, f'HEAD:refs/heads/{branch}', cwd=source)
        delivery.update(mode='branch', upstream=upstream, branch=branch)
        if github_repo and shutil.which('gh') and commits and not ctx.get('skip_pr'):
            sensitive_block = (
                'This change touches protected paths — inspect these first:\n'
                + '\n'.join(f'- `{_shown(p)}`' for p in sensitive)
                if sensitive
                else 'No protected paths were changed.'
            )
            body_text = (
                f'Delivered by an Agensh team run (`{run_id}`) for **{project_name}**.\n\n'
                f'## Goal\n\n{goal}\n\n## Changes\n\n{commits} team commit(s) on top of '
                f'`{prepare_meta["base_branch"]}` at `{prepare_meta["base_sha"][:12]}`.\n\n'
                f'```\n{stat or "(no file changes)"}\n```\n\n'
                f'## Sensitive paths\n\n{sensitive_block}\n'
            )
            with tempfile.NamedTemporaryFile('w', suffix='.md', delete=False, encoding='utf-8') as handle:
                handle.write(body_text)
                body_path = Path(handle.name)
            try:
                created = subprocess.run(
                    ['gh', 'pr', 'create', '--repo', github_repo, '--base', prepare_meta['base_branch'],
                     '--head', branch, '--title', f'Agensh: {project_name} ({run_id})',
                     '--body-file', str(body_path)],
                    capture_output=True, text=True,
                )
            finally:
                body_path.unlink(missing_ok=True)
            if created.returncode != 0:
                # Delivered again: the branch's pull request is already open.
                existing = subprocess.run(['gh', 'pr', 'view', '--repo', github_repo, branch, '--json', 'url',
                                           '--jq', '.url'], capture_output=True, text=True)
                if existing.returncode != 0 or not existing.stdout.strip():
                    raise SkillError(f'gh pr create failed: {created.stderr.strip()[:300]}')
                created = existing
            delivery.update(mode='pull_request', pull_request=created.stdout.strip())
    else:
        bundle = task_out / 'delivery.bundle'
        _run_git('bundle', 'create', '--quiet', str(bundle), 'HEAD', 'main', cwd=checkout)
        delivery.update(mode='bundle', bundle=str(bundle))

    write_json_atomic(task_out / 'delivery.json', delivery)
    return delivery


def _final_route_gate(path: Path, opened: bool, docker: list[str]) -> bool:
    """Create or remove the file that opens the proxy's final-evaluation route (core/proxy/model_proxy.py).
    The stack may have created its directory as root: then it is written as Docker is run."""
    command = ['touch', str(path)] if opened else ['rm', '-f', str(path)]
    for prefix in ([], docker[:-1]) if docker[:1] == ['sudo'] else ([],):
        try:
            if subprocess.run([*prefix, *command], capture_output=True).returncode == 0:
                return True
        except OSError:
            pass
    return False


def _terminated(signum, frame):
    raise SystemExit(128 + signum)


def _text(value) -> str:
    return value.decode('utf-8', 'replace') if isinstance(value, bytes) else (value or '')


@config.lifecycle('evaluate')
def evaluate_delivery(cfg: SkillConfig, ctx: dict[str, Any]) -> dict[str, Any]:
    """Run final acceptance commands inside the worker image (with optional /private and /raw-final).

    The run's network policy holds for them as it did for the team. With the stack up (`profile`), the
    commands of an allowlist run join the team network behind its filtering proxy, and `model_route` gives
    them the final evaluation's route. That route is open while they run, which leaves their model calls
    out of the team's token budget, when the proxy keeps its ledger in the profile's data directory
    (`data_dir` or AGENSH_DATA_DIR; by default `<profile>` under DATA_ROOT or the repository's data root).
    Without the stack only an open run's commands have a network. Run this once the workers are stopped:
    while the route is open, it is open to everything on the team network.
    """
    task_out = Path(ctx.get('task_out') or os.environ.get('AGENSH_TASK_OUT', '.')).resolve()
    checkout = task_out / '_deliver'
    if not checkout.is_dir():
        raise SkillError(f'{checkout} is missing; export must run before evaluate')
    prepare_meta = _read_json(task_out / 'prepare.json', {})
    delivery_meta = _read_json(task_out / 'delivery.json', {})
    commands = list(
        ctx.get('commands')
        or cfg.get('acceptance_final')
        or cfg.get('acceptance_main')
        or cfg.get('acceptance_pr')
        or []
    )
    image = str(ctx.get('image') or os.environ.get('AGENT_IMAGE') or '').strip()
    if not image and commands:
        raise SkillError('evaluate requires image or AGENT_IMAGE')
    docker = shlex.split(str(ctx.get('docker') or os.environ.get('DOCKER') or 'sudo -n docker'))
    profile = str(ctx.get('profile') or os.environ.get('AGENSH_PROFILE') or '').strip()
    model_route = bool(ctx.get('model_route') if 'model_route' in ctx else cfg.get('model_route'))
    private_dir = str(ctx.get('private_dir') if 'private_dir' in ctx else cfg.get('private_dir') or '').strip()
    runner = ctx.get('runner')  # optional test override: fn(cmd_list) -> CompletedProcess

    data_dir = str(ctx.get('data_dir') or os.environ.get('AGENSH_DATA_DIR')
                   or (ctx.get('run_config') or {}).get('data') or '').strip()
    if not data_dir and profile:
        # Where the stack generator keeps a profile's data (core/tools/gen_compose_prod.py).
        data_dir = str(Path(os.environ.get('DATA_ROOT') or ROOT / '.claude-team-data') / profile)

    policy = str(prepare_meta.get('network') or 'open')
    team_net = f'agensh-{profile}_default' if profile else ''
    stack = bool(team_net) and (
        runner is not None
        or subprocess.run([*docker, 'network', 'inspect', team_net], capture_output=True).returncode == 0
    )
    environment = {}
    if model_route and stack:
        environment['AGENSH_MODEL_BASE'] = FINAL_MODEL_ROUTE
    if policy == 'allowlist' and stack:
        environment.update(proxy_environment(ALLOWLIST_PROXY))
    if environment:
        network, network_args = 'team', ['--network', team_net]
    elif policy == 'open':
        network, network_args = 'default', []
    else:
        # Offline, or an allowlist that only the team's stack can filter.
        network, network_args = 'none', ['--network', 'none']
    for name, value in environment.items():
        network_args += ['-e', f'{name}={value}']
    private_args = ['-v', f'{private_dir}:/private:ro', '-e', 'AGENSH_PRIVATE_DIR=/private'] if private_dir else []
    limit = float(ctx.get('acceptance_timeout') or cfg.get('acceptance_timeout') or 3600)

    # The proxy looks for the gate in its usage volume, which a stack that keeps the token ledger has.
    gate = Path(data_dir) / 'usage' / 'final-evaluation.open' if data_dir and 'AGENSH_MODEL_BASE' in environment else None
    if gate is not None and not gate.parent.is_dir():
        gate = None
    # A gate that somebody else opened is theirs to close.
    already = gate is not None and gate.exists()
    results = []
    # A SIGTERM ends the evaluation through the `finally` below, which closes the route it opened (in the main
    # thread; elsewhere its caller handles the signals).
    try:
        previous, terminate = signal.signal(signal.SIGTERM, _terminated), True
    except ValueError:
        previous, terminate = None, False
    ours = False
    try:
        ours = bool(commands) and gate is not None and not already and _final_route_gate(gate, True, docker)
        for index, cmd in enumerate(commands, 1):
            started = time.monotonic()
            name = f'agensh-acceptance-{os.getpid()}-{index}'
            argv = [
                *docker, 'run', '--rm', *network_args, '--entrypoint', 'bash', '--name', name,
                '-v', f'{checkout}:/work', *private_args, '-w', '/work',
                image, '-lc', TRUSTED_RUN, 'bash', cmd,
            ]
            timed_out = False
            try:
                proc = runner(argv) if runner is not None else subprocess.run(
                    argv, capture_output=True, text=True, errors='replace', timeout=limit)
            except subprocess.TimeoutExpired as expired:
                # Docker's client ends with the timeout; its container would not.
                subprocess.run([*docker, 'rm', '--force', name], capture_output=True)
                timed_out = True
                proc = subprocess.CompletedProcess(argv, 124, _text(expired.stdout), _text(expired.stderr))
            tail = ((proc.stdout or '') + (proc.stderr or ''))[-4000:]
            results.append({
                'command': cmd,
                'exit_status': int(proc.returncode),
                'seconds': round(time.monotonic() - started, 1),
                'timed_out': timed_out,
                'output_tail': tail,
            })
    finally:
        if ours:
            _final_route_gate(gate, False, docker)
        if terminate:
            # None is a handler that was not set from Python: the default takes its place.
            signal.signal(signal.SIGTERM, signal.SIG_DFL if previous is None else previous)

    report = {
        'head': delivery_meta.get('head'),
        'image': image,
        'network': network,
        'final_route_open': already or ours,
        # No command is no evidence: nothing passed.
        'all_passed': bool(results) and all(item['exit_status'] == 0 for item in results),
        'results': results,
    }
    write_json_atomic(task_out / 'acceptance.json', report)
    return report


# ---------------------------------------------------------------------------
# Runtime hooks of this pack's own
# ---------------------------------------------------------------------------


@config.at(
    lambda cfg, end: max(0.0, end - float(cfg.get('sync_before_end') or 0)),
    name='scheduled_sync',
    group='upstream_sync',
    enabled=lambda cfg: (
        float(cfg.get('sync_before_end') or 0) > 0
        and bool(str(cfg.get('upstream') or '').strip())
        and str(cfg.get('history') or 'full') != 'snapshot'
    ),
)
def run_scheduled_sync(ctx: SkillContext) -> None:
    """Trigger the scheduled pre-delivery upstream sync so conflicts can be resolved in a PR."""
    if ctx.end <= float(ctx.params['sync_before_end']):
        return
    gitea_url = os.environ.get('AGENSH_GITEA_URL', '').strip()
    # The task's output directory, where export reads the sync's record, not the runtime's own.
    task_out = os.environ.get('AGENSH_TASK_OUT', '').strip()
    if not gitea_url or not task_out:
        ctx.log('scheduled_sync skipped: AGENSH_GITEA_URL and AGENSH_TASK_OUT are not both set')
        return
    try:
        result = sync_upstream(
            ctx.config,
            {
                'task_out': task_out,
                'phase': 'scheduled',
                'gitea_url': gitea_url,
                'gitea_api': ctx.gitea,
            },
        )
        ctx.log(f'scheduled sync: {result.get("result")}')
    except Exception as err:
        ctx.log(f'WARN: scheduled upstream sync failed: {err}')


# ---------------------------------------------------------------------------
# The task-agnostic skills this pack uses (skills/library/), with its defaults
# ---------------------------------------------------------------------------


def _ci_line(ctx: SkillContext) -> list[str]:
    """The progress digest's line on main's full suite, when the run has the CI gate."""
    if not ctx.params.get('ci_gate_enabled'):
        return []
    sha, state = main_check(ctx)
    return [f'- `main` {sha[:12]}: full suite {state or "not run yet"}'] if sha else []


register_worker(config)
register_ci_gate(config)
register_peer_review(config)
register_backlog_sync(config)
register_token_budget(config)
register_issue_guard(config)
register_progress_digest(config, lines=_ci_line)
# One reminder, a quarter of an hour before the end, as the project's notice before delivery was.
register_deadline(config, landing_left=minutes(15), final_left=minutes(0))
register_idle_watchdog(
    config,
    check_every=minutes(1),
    after=minutes(10),
    repeat_after=minutes(10),
    prompt_name=lambda ctx: (
        'idle_delivery'
        if ctx.remaining <= (
            float(ctx.params['delivery_phase_window'])
            if ctx.end > float(ctx.params['delivery_phase_window'])
            else 300.0
        )
        else 'idle'
    ),
    dm_prompt=True,
)
register_silence_watchdog(
    config,
    check_every=minutes(1),
    after=minutes(20),
    repeat_after=None,
    notice=lambda _ctx, idle: (
        f'Your previous turn was interrupted after {format_duration(idle)} with no output. '
        'Continue from the current repository, issues, and board state.'
    ),
    log_interrupt=True,
)
