"""The agensh launcher: what the skill calls to run a task with a team of agents on this system.

    install     what a team needs besides the harness, and the skill for the harnesses (install.sh)
    gitea       the long-running Gitea, which keeps every task's repository
    mattermost  a run's Mattermost with its PostgreSQL, both new for each run
    bootstrap   a task's organization and repository, and a run's accounts, team and channel
    team        a run's board, identity service, skills and workers, as processes of this user
    supervisor  one run from its start to its result
    results     what a run leaves for the user
    cli         the `agensh` command
"""

__version__ = '1.6.0'
