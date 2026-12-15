"""DeepSWE's part of the team Compose stack (core/tools/gen_compose_prod.py).

Workers start in the task repository /app, which the DeepSWE entrypoint fetches from the team's
Gitea main; the role prompt stays in /work. Session refresh keeps the dependencies the task image
installed as ignored files in /app, and the shutdown archive leaves ignored files (those and build
output) out. The task's own tests replace a CI runner. The runner gives each attempt its brief
(AGENSH_PROMPT_DIR; the role is the run's skills', in /opt/skills) and the model gateway's credential as
a file (MODEL_ENV_FILE).
"""

PROFILE = dict(
    board='deepswe-top',
    channel='deepswe-task',
    brief='${AGENSH_PROMPT_DIR:?}/benchmark_brief.txt',
    agent_entrypoint=['/opt/agensh/deepswe_entrypoint.sh'],
    agent_environment={
        'DEEPSWE_MODE': 'team',
        'DEEPSWE_BASE_COMMIT': '${DEEPSWE_BASE_COMMIT:?}',
        'DEEPSWE_REPO_URL': 'http://gitea:3000/${ORG_NAME}/main.git',
        'AGENT_WORKSPACE': '/app',
        'AGENT_WORKSPACE_KEEP_IGNORED': 'true',
    },
    archive_ignored='false',
    router_environment={'AGENT_WORKSPACE': '/app'},
    # Quick retirement lets a tester's release reopen a slot whose worker left early.
    secret_service_environment={'QUICK_RETIREMENT_SECONDS': '${QUICK_RETIREMENT_SECONDS:-600}'},
    host_gateway=False,
    act_runner=False,
    # The host slice ProgramBench's host setup installs (tasks/programbench/docker/pbench.slice).
    slice='pbench.slice',
    proxy=dict(
        image='${PROXY_IMAGE:-python:3.13-slim}',
        restart=None,
        mem_limit='1g',
        env_file='${MODEL_ENV_FILE:?}',
        environment={
            # With Claude Code: the gateway's model name and the effort for every Messages request.
            'UPSTREAM_ANTHROPIC_MODEL': '${UPSTREAM_ANTHROPIC_MODEL:-}',
            'UPSTREAM_ANTHROPIC_EFFORT': '${UPSTREAM_ANTHROPIC_EFFORT:-}',
            # With Codex: the harness, whose Responses tool outputs the proxy holds to the byte limit.
            'UPSTREAM_AGENT_HARNESS': '${UPSTREAM_AGENT_HARNESS:-}',
            'UPSTREAM_TOOL_OUTPUT_BYTES': '${UPSTREAM_TOOL_OUTPUT_BYTES:-0}',
        },
    ),
)
