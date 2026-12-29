"""An example: a team on a repository of your own, under the rules of a project that several people work on.

Copy this file, put your project's commands and paths in, and start the team in a checkout of the repository:

    agensh start --task <name> --request-file request.md --skill-config <your copy>

  - `main` keeps passing the project's full suite, and a pull request merges once its quick checks have passed
    (ci_gate);
  - a pull request that touches a path of `review_paths` waits for a peer's approval, and one that touches a path
    of `protected_paths` for the owner's (peer_review);
  - the request is an issue, and the run goes on until the owner closes it or every worker has finished
    (issue_guard);
  - an issue has the worker whose claim on the shared context board names it as its assignee (backlog_sync).

What is set here can be set for one run too (`--param 'pr_checks=["make lint"]'`), and
`python3 -m skills describe --skill-config <your copy>` lists the rest.
"""

from agensh.skill.skill_pack import config

config.setup(workers=4, skills=['ci_gate', 'peer_review', 'issue_guard', 'backlog_sync'])
config.apply_params(dict(
    # The owner: an account of the task's Gitea. `agensh-admin` is yours: `agensh start` prints where to sign in.
    human='agensh-admin',
    # Commands, run from the top of a fresh checkout, as you.
    main_checks=['make test'],
    pr_checks=['make lint'],
    review_paths=['src/core/**'],
    protected_paths=['.github/**', 'LICENSE'],
))
# A rule of your own is a paragraph of the workers' role.
config.worker_brief('**Protected paths.** A pull request that changes `.github/**` or `LICENSE` merges only with the '
                    'approval of @agensh-admin: leave them as they are unless the request asks for a change.')
