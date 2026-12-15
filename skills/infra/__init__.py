"""The building infrastructure of the skills: what every skill is built on and runs on.

    config       SkillConfig, the API a skill and a task's pack register on, and the loading of a skill config
    context      SkillContext, what a hook is given to act with
    runtime      the loop that runs a config's hooks on schedule and on events
    host         the Host interface, environments, artifacts and a run's configuration
    docker_host  the Host of a live team stack, with relay (its services) and acp (its agents' sessions)
    run_state    atomic, durable JSON records
    token_usage  the model proxy's usage ledger
    testing      FakeHost, an in-memory Host for tests
    cli          `python3 -m skills`

The skills themselves are in skills/library/, one per file.
"""
