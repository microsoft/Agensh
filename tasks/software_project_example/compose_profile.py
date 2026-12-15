"""The software project example's part of the team Compose stack (core/tools/gen_compose_prod.py).

The neutral stack (board `team`, channel `team-task`) with what the example pack uses: the brief its
`prepare` renders for the project (AGENSH_TASK_PROMPTS, written to `<task_out>/compose.env`), the token
ledger in the profile's data directory (the pack's `evaluate` opens the final-evaluation route there),
and the Actions runner for its CI gate (setup `ci_gate`, AGENSH_CI_GATE). The runner runs the team's
workflows on the host's Docker: read the note on ACT_RUNNER in the generator before you use it.
"""

PROFILE = dict(
    brief='${AGENSH_TASK_PROMPTS:?AGENSH_TASK_PROMPTS required (prepare writes it to <task_out>/compose.env)}/benchmark_brief.txt',
    act_runner=True,
    proxy=dict(
        usage_log=True,
        env_file='${MODEL_ENV_FILE:?MODEL_ENV_FILE required (a file with UPSTREAM and its credential)}',
        environment={
            'UPSTREAM_AGENT_HARNESS': '${AGENT_HARNESS:-copilot}',
            'UPSTREAM_ANTHROPIC_MODEL': '${UPSTREAM_ANTHROPIC_MODEL:-}',
            'UPSTREAM_ANTHROPIC_EFFORT': '${REASONING_EFFORT:-}',
            'UPSTREAM_MAX_MODEL_TOKENS': '${AGENSH_MAX_MODEL_TOKENS:-0}',
            'UPSTREAM_FINAL_OPEN_FILE': '/data/usage/final-evaluation.open',
        },
    ),
)
