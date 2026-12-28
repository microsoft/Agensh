"""The peer review: a PR that touches one of the paths in `review_paths` needs one peer's approval.

The skill posts the status `agensh/review` on every open PR: success when it touches none of the paths or a
peer approved it, pending otherwise. Paths rather than changed-line counts decide, because agents could split
PRs to stay under a size threshold. Only approvals by someone other than the author count, and a later change
request by the same reviewer withdraws theirs. Without paths every PR passes, so that the stack's merge rules
may always require `REVIEW_CHECK` (the setup field `required_checks`), which they must for the status to hold
a merge back. A PR whose files or reviews Gitea does not list keeps the status it had, until it does. A PR that
changes 1,000 files or more (FILE_LIMIT) is not read whole, so it is held back for its author to split.

A PR that touches one of the `protected_paths` (the CI workflow, say) needs the approval of the human owner
(`human`), and with no owner it cannot merge: the status is the rule, since Gitea's own protected file
patterns would also refuse the administrator's push of an imported history. The task tells its workers
which paths are protected.

What the workers are told is the prompt `peer_review_brief` (${PATHS}): its text is at the end of this file,
unless the task has its own.
"""

from __future__ import annotations

import re
from typing import Any

from ..infra.config import SkillConfig
from ..infra.context import SkillContext

REVIEW_CHECK = 'agensh/review'
# How many of a PR's files are read (50 to a page). A PR that changes this many or more is not checked against
# the paths: it is held back, for its author to split.
FILE_LIMIT = 1000
TOO_MANY = 'too many files'
STRICTER = ('success', 'pending', 'failure')


def glob_regex(pattern):
    """A path glob (Gitea's protected-file syntax) as an anchored regular expression."""
    out, i = '^', 0
    while i < len(pattern):
        if pattern.startswith('**/', i) and (i == 0 or pattern[i - 1] == '/'):
            # Any directories, also none: `**/auth.py` is auth.py at the top as well, `src/**/x` is src/x.
            out, i = out + '(?:.*/)?', i + 3
        elif pattern.startswith('**', i):
            out, i = out + '.*', i + 2
        elif pattern[i] == '*':
            out, i = out + '[^/]*', i + 1
        elif pattern[i] == '?':
            out, i = out + '[^/]', i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return out + '$'


def spelled(pattern):
    """The globs a path is meant with, in the ways of .gitignore and CODEOWNERS too: `/docs/**` begins at the top as all
    do, `src/core/` and `src/core` are the directory with all that is in it, and `*.{js,ts}` is two globs."""
    braces = re.search(r'\{([^{}]*,[^{}]*)\}', pattern)
    if braces:
        return [glob for one in braces[1].split(',') for glob in spelled(pattern[:braces.start()] + one + pattern[braces.end():])]
    pattern = pattern.lstrip('/')
    if pattern.endswith('/'):
        return [pattern + '**']
    return [pattern] if re.search(r'[*?]', pattern) else [pattern, pattern + '/**']


def matches_any(path, patterns):
    # (A name may have a line break.)
    return any(re.fullmatch(glob_regex(glob), path, re.DOTALL) for pattern in patterns for glob in spelled(pattern))


def _listed(paths):
    return ', '.join(paths[:3]) + (' …' if len(paths) > 3 else '')


def review_status(files, reviews, author, patterns, protected=(), owner=''):
    """The agensh/review status for a PR: (state, description)."""
    latest = {}
    for review in sorted(reviews or [], key=lambda r: (r.get('submitted_at') or '', r.get('id', 0))):
        login = (review.get('user') or {}).get('login', '')
        if login and login != author and review.get('state') in ('APPROVED', 'REQUEST_CHANGES'):
            latest[login] = review
    approvers = sorted(login for login, review in latest.items()
                       if review['state'] == 'APPROVED' and not review.get('stale') and not review.get('dismissed'))
    guarded = [f for f in files if matches_any(f, protected)]
    if guarded:
        if not owner:
            return 'failure', f'changes protected paths, which no PR may change: {_listed(guarded)}'
        # (Gitea takes a name without regard to case.)
        if owner.lower() not in (author.lower(), *(login.lower() for login in approvers)):
            return 'pending', f'changes protected paths, needs the approval of {owner}: {_listed(guarded)}'
    touched = [f for f in files if matches_any(f, patterns)]
    if not touched:
        return 'success', 'no path that needs peer review'
    if approvers:
        return 'success', f'approved by {", ".join(approvers)}'
    return 'pending', f'needs one peer approval: touches {_listed(touched)}'


def register_peer_review(
    config: SkillConfig,
    *,
    enabled: bool = True,
    check_every: float = 15.0,
    paths: list[str] | tuple[str, ...] = (),
    protected: list[str] | tuple[str, ...] = (),
) -> None:
    """Register the hook that posts `agensh/review` on every open PR, and the workers' brief about it.

    Prompt: `peer_review_brief`."""
    config.prompt_defaults(PROMPTS)
    config.param('peer_review_enabled', enabled, description='Hold PRs that touch review_paths until a peer approves them')
    config.param('peer_review_every', check_every, description='Seconds between peer-review status updates')
    config.param('review_paths', list(paths), description='File globs requiring one peer approval (agensh/review)')
    config.param('protected_paths', list(protected), description="File globs only the human owner's approval lets a PR change")
    config.param('human', '', description='The human owner (empty = fully autonomous)')
    config.state(peer_review_files={})  # head sha -> the files the PR changes there (null: FILE_LIMIT or more)

    @config.worker_brief(name='peer_review', when=lambda cfg: bool(cfg.get('peer_review_enabled')) and bool(cfg.get('review_paths')))
    def _peer_review_brief(cfg: SkillConfig) -> str:
        return cfg.render_prompt('peer_review_brief', dict(PATHS=', '.join(f'`{p}`' for p in cfg.get('review_paths'))),
                                 partial=True)

    def changed_files(ctx: SkillContext, pull: dict[str, Any]) -> list[str] | str | None:
        """The files the PR changes at its head, read once per head: None when Gitea did not list them, TOO_MANY
        when it lists FILE_LIMIT of them or more."""
        head = pull['head']['sha']
        cache: dict[str, list[str] | None] = ctx.state.setdefault('peer_review_files', {})
        if head not in cache:
            listed = ctx.gitea_list(f'/pulls/{pull["number"]}/files', pages=FILE_LIMIT // 50, partial=True)
            if listed is None:
                return None
            # As many as are read may not be all of them: they are not taken for the PR's files. A file that
            # was moved is changed under both of its names: moving one out of a path does not take the PR
            # out of the path's rule.
            cache[head] = (None if len(listed) >= FILE_LIMIT else list(dict.fromkeys(
                str(name) for item in listed for name in (item.get('filename'), item.get('previous_filename')) if name)))
        return TOO_MANY if cache[head] is None else cache[head]

    @config.every(
        lambda cfg: cfg.get('peer_review_every'),
        start=lambda cfg: cfg.get('peer_review_every'),
        name='peer_review',
        group='peer_review',
        serial=True,
        enabled=lambda cfg: bool(cfg.get('peer_review_enabled')),
    )
    def _peer_review(ctx: SkillContext) -> None:
        """Post `agensh/review` on every open PR head: without review paths, every PR passes."""
        pulls = ctx.open_pulls()
        if pulls is None:
            return
        patterns = list(ctx.params.get('review_paths') or [])
        protected = list(ctx.params.get('protected_paths') or [])
        owner = str(ctx.params.get('human') or '').strip()
        wanted: dict[str, tuple[str, str]] = {}
        heads = set()

        def want(head: str, status: tuple[str, str]) -> None:
            # A status is the commit's, whichever PR it is in: of two PRs with one head the stricter counts.
            if head not in wanted or STRICTER.index(status[0]) > STRICTER.index(wanted[head][0]):
                wanted[head] = status

        for pull in pulls:
            head = (pull.get('head') or {}).get('sha', '')
            # What a PR into another branch changes says nothing of what its commit changes on `main`.
            if not head or (pull.get('base') or {}).get('ref') != 'main':
                continue
            heads.add(head)
            if not patterns and not protected:
                want(head, ('success', 'no path that needs peer review'))
                continue
            files = changed_files(ctx, pull)
            if files == TOO_MANY:
                want(head, ('failure', f'changes {FILE_LIMIT} files or more, too many to check against the '
                                       'review and protected paths: split it'))
                continue
            reviews = ctx.gitea_list(f'/pulls/{pull["number"]}/reviews')
            if files is None or reviews is None:
                continue  # not known this time: the status stays as it was, and is looked at again next time
            want(head, review_status(files, reviews, (pull.get('user') or {}).get('login', ''), patterns,
                                     protected, owner))
        cache = ctx.state.setdefault('peer_review_files', {})
        for head in [head for head in cache if head not in heads]:
            del cache[head]
        ctx.commit_statuses(REVIEW_CHECK, wanted)


# ---- The skill's own texts. A task's prompt of the same name (tasks/<task>/prompts/<name>.txt, or
# config.prompt) takes the place of one.

PROMPTS = {
    'peer_review_brief': (
        '**Peer review.** PRs that touch ${PATHS} merge only after a peer approves them (`agensh/review`): '
        'ask one by direct message, and review peers\' PRs promptly when asked.\n'
    ),
}
