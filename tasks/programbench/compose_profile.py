"""ProgramBench's part of the team Compose stack (core/tools/gen_compose_prod.py).

Workers rebuild a reference program that they can execute but not read: it is mounted at
/opt/pbench/executable. The networks take fixed subnets from the profile so that the tasks of one
launch do not collide on a host, and the model proxy takes its upstream, credential and limits from
the profile too (tasks/programbench/scripts/pbench_gen_env.sh).
"""

PROFILE = dict(
    board='pbench-top',
    channel='pbench-task',
    workers_variable='PBENCH_WORKERS_PER_TEAM',
    brief='../../tasks/programbench/prompts/benchmark_brief.txt',
    agent_mounts=['${PBENCH_BIN:-/dev/null}:/opt/pbench/executable:ro'],
    subnets=dict(
        default='${PBENCH_SUBNET_DEFAULT:-10.176.253.0/24}',
        egress='${PBENCH_SUBNET_EGRESS:-10.176.254.0/24}',
        edge='${PBENCH_SUBNET_EDGE:-10.176.255.0/24}',
    ),
    public_port_variable='PBENCH_PUBLIC_PORT',
    # No Actions runner: a job would run as root next to the reference executable (core/tools/gen_compose_prod.py).
    act_runner=False,
    # The host slice its host setup installs (tasks/programbench/docker/pbench.slice).
    slice='pbench.slice',
    proxy=dict(
        usage_log=True,
        environment={
            'UPSTREAM': '${PBENCH_LLM_UPSTREAM:?PBENCH_LLM_UPSTREAM required (the model gateway)}',
            'UPSTREAM_AUTH_TOKEN': '${UPSTREAM_AUTH_TOKEN:-}',
            'UPSTREAM_AUTH_STYLE': '${UPSTREAM_AUTH_STYLE:-bearer}',
            'UPSTREAM_RETRY_ATTEMPTS': '${UPSTREAM_RETRY_ATTEMPTS:-4}',
            'UPSTREAM_TOOL_OUTPUT_BYTES': '${TOOL_OUTPUT_BYTES:-1048576}',
            'UPSTREAM_AGENT_HARNESS': '${AGENT_HARNESS:-copilot}',
            # Messages requests carry the gateway's model name: the profile's, else Copilot's wire model.
            'UPSTREAM_ANTHROPIC_MODEL':
                '${UPSTREAM_ANTHROPIC_MODEL:-${COPILOT_PROVIDER_WIRE_MODEL:-${LLM_MODEL:-}}}',
            'UPSTREAM_ANTHROPIC_EFFORT': '${REASONING_EFFORT:-high}',
            'UPSTREAM_RESPONSE_VERBOSITY': '${UPSTREAM_RESPONSE_VERBOSITY:-}',
            'UPSTREAM_STRIP_REASONING': '${STRIP_REASONING:-0}',
            'UPSTREAM_MAX_MODEL_TOKENS': '${AGENSH_MAX_MODEL_TOKENS:-0}',
            'UPSTREAM_AGENT_MODELS': '${AGENSH_AGENT_MODELS:-}',
            'UPSTREAM_FINAL_OPEN_FILE': '${UPSTREAM_FINAL_OPEN_FILE:-/data/usage/final-evaluation.open}',
        },
    ),
)
