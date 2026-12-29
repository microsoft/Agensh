#!/usr/bin/env python3
"""Start the user's Copilot CLI as a worker's ACP session.

Copilot speaks ACP itself, so this adapter only starts it (`copilot --acp ...`) with what the team adds to
the user's own Copilot (copilot/config.py), in place of itself: the bridge then talks to Copilot directly. A
session without a worker's configuration (a skill's own agent) gets no MCP servers and no role."""

import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import ARGUMENTS_FILE, arguments, session_environment
from harness_config import clean_environment, harness_binary, load_config


def main():
    binary = harness_binary('copilot')
    if binary is None:
        sys.exit('Copilot CLI is not installed on this system (no `copilot` on PATH; COPILOT_BIN names another)')
    settings = load_config(overrides={'harness': 'copilot'})
    directory = os.environ.get('AGENT_CONFIG_DIR')
    config = Path(directory) if directory else None
    path = config / ARGUMENTS_FILE if config is not None else None
    args = json.loads(path.read_text()) if path is not None and path.is_file() else arguments(settings)
    env = clean_environment() | session_environment(settings, config)
    os.execve(binary, [binary, *args], env)


if __name__ == '__main__':
    main()
