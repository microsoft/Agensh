#!/usr/bin/env python3
"""Pass run-scoped Compose settings explicitly across the privilege boundary."""

import argparse
import os
import shlex
import subprocess
import sys

RUN_VARIABLES = (
    'AGENSH_TASK_PROMPTS', 'PBENCH_BIN', 'AGENSH_RUN_START_MS',
    'AGENSH_RUN_NETWORK', 'AGENSH_ALLOW_DOMAINS', 'AGENSH_MAX_MODEL_TOKENS',
    'AGENSH_AGENT_MODELS', 'AGENSH_PUBLIC_PORT', 'AGENT_IMAGE', 'ACT_JOB_NETWORK', 'ACT_JOB_TIMEOUT',
)
LEGACY_VARIABLES = (
    'ANTHROPIC_BASE_URL', 'ANTHROPIC_MODEL', 'ANTHROPIC_API_KEY',
    'AGENT_HARNESS', 'COPILOT_PROVIDER_TYPE', 'GITEA_HOST', 'GITEA_TOKEN',
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sudo', default='', help='privilege command, empty for inspection')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command[:1] == ['--']:
        command = command[1:]
    if not command:
        parser.error('a Compose command is required')
    env = {key: value for key, value in os.environ.items() if key not in LEGACY_VARIABLES}
    privilege = shlex.split(args.sudo)
    if privilege:
        # These values are arguments to env *after* sudo, not environment kept by sudo.
        settings = [f'{key}={env[key]}' for key in RUN_VARIABLES if key in env]
        command = [*privilege, 'env', *settings, *command]
    code = subprocess.run(command, env=env).returncode
    return code if code >= 0 else 128 - code


if __name__ == '__main__':
    sys.exit(main())
