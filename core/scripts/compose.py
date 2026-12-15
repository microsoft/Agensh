#!/usr/bin/env python3
"""Run a Compose command with only the profile's settings and the run's own variables.

    compose.py [--sudo "sudo -n"] [--forward NAME ...] -- docker compose ...

Compose prefers the caller's environment to --env-file, so a variable left over in a shell would
silently replace the profile's value. The command therefore runs with a minimal environment: what
Docker needs, plus the run-scoped variables named here (AGENSH_RUN_START_MS always, and each
--forward NAME). With --sudo they are passed as arguments to `env`, because sudo does not keep the
caller's environment; credentials stay in the env file and never reach a command line.
"""

import argparse
import os
import shlex
import subprocess
import sys

# What the Docker CLI itself reads.
DOCKER_ENVIRONMENT = ('PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'TERM', 'TMPDIR', 'XDG_RUNTIME_DIR',
                      'DOCKER_HOST', 'DOCKER_CONFIG', 'DOCKER_CONTEXT', 'DOCKER_CERT_PATH', 'DOCKER_TLS_VERIFY')
# Set by a runner while a run is in progress; no profile holds it.
RUN_VARIABLES = ('AGENSH_RUN_START_MS',)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--sudo', default='', help='privilege command, empty for inspection')
    parser.add_argument('--forward', action='append', default=[], metavar='NAME',
                        help='another run-scoped variable to pass to Compose when it is set')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command
    if command[:1] == ['--']:
        command = command[1:]
    if not command:
        parser.error('a Compose command is required')
    forwarded = {key: os.environ[key] for key in (*RUN_VARIABLES, *args.forward) if key in os.environ}
    env = {key: os.environ[key] for key in DOCKER_ENVIRONMENT if key in os.environ} | forwarded
    privilege = shlex.split(args.sudo)
    if privilege:
        command = [*privilege, 'env', *(f'{key}={value}' for key, value in forwarded.items()), *command]
    code = subprocess.run(command, env=env).returncode
    return code if code >= 0 else 128 - code


if __name__ == '__main__':
    sys.exit(main())
