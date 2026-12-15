#!/usr/bin/env python3
"""Prepare a ProgramBench run's clock (control/run.json) and skills configuration (skills/run.json).

    pbench_skills.py --profile P --start-ms MS --seconds S --reference BIN \
        [--mm-team-id ID --task-channel-id ID] [--repo NAME] [--docker "sudo -n docker"]
    pbench_skills.py --profile P --check        check the profile's skill config, what it begins a worker's
                                                session with and the wake ramp, and print the active groups
    pbench_skills.py --profile P --export DIR   write what the profile's skills begin a worker's session with
                                                into DIR, as a run's export-prompts does (for a stack started by
                                                hand: make -C tasks/programbench/scripts up)

The run's skills are controlled via one Python config file (`SKILL_CONFIG`, default ProgramBench's
pack `tasks/programbench/skill_pack.py`), optional parameter overrides (`SKILL_PARAMS`), and optional
skill group allowlist (`SKILLS` / `PBENCH_SKILLS`).
"""
import argparse
import json
import os
from pathlib import Path
import shlex
import sys

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'core/agent'))
sys.path.insert(0, str(ROOT / 'core/common'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_config import load_config  # noqa: E402
from pbench_profile import RETIRED_WAKE_SETTINGS, stack_names, stack_slice  # noqa: E402
from run_control import write_control  # noqa: E402
import wake_schedule  # noqa: E402
from skills.infra.config import load_config_file, parse_param_string  # noqa: E402
from skills.infra.host import RunConfig, SkillError, parse_selection  # noqa: E402

DEFAULT_CONFIG_FILE = 'tasks/programbench/skill_pack.py'
# A skill's agent works within what the benchmark's evaluation gives a run of the tests, with room for its harness.
AGENT = dict(cpus=4, memory='16g')
COPILOT = ('COPILOT_PROVIDER_TYPE', 'COPILOT_PROVIDER_WIRE_MODEL', 'COPILOT_EFFORT_FLAG', 'COPILOT_NO_REMOTE_FLAG_ENABLED',
           'AGENT_DISABLE_WEB_SEARCH', 'AGENT_EXPLICIT_MODEL')


def data_directory(values, profile):
    root = Path(values.get('DATA_ROOT', '../../.claude-team-data'))
    # Relative Compose binds are resolved from core/docker/, the first compose file.
    return ((ROOT / 'core/docker' / root) if not root.is_absolute() else root).resolve() / profile


def agent_environment(values):
    """The model settings a worker's container gets from the profile (core/tools/gen_compose_prod.py)."""
    # The profile holds every harness setting; the file they once came from may be gone by now.
    settings = load_config(environ={key: value for key, value in values.items() if key != 'HARNESS_CONFIG'})
    environment = dict(
        settings.environment(),
        ANTHROPIC_BASE_URL=values['ANTHROPIC_BASE_URL'],
        ANTHROPIC_API_KEY=values.get('ANTHROPIC_API_KEY') or 'local-proxy-no-auth',
        ANTHROPIC_MODEL=values.get('ANTHROPIC_MODEL') or settings.model,
        JOBS=values.get('JOBS') or '8',
    )
    wire = settings.harness.upper() + '_PROVIDER_WIRE_API'
    for name in (wire, *(COPILOT if settings.harness == 'copilot' else ())):
        if values.get(name):
            environment[name] = values[name]
    return environment


def run_config(profile, values, start_ms, seconds, reference, channel=None, repository='main', docker=('sudo', '-n', 'docker')):
    org = values['ORG_NAME']
    config_file = (values.get('SKILL_CONFIG') or DEFAULT_CONFIG_FILE).strip() or DEFAULT_CONFIG_FILE
    params_raw = values.get('SKILL_PARAMS', '').strip()
    params = parse_param_string(params_raw) if params_raw else {}
    enabled = parse_selection(values.get('PBENCH_SKILLS') or values.get('SKILLS'))
    disabled = parse_selection(values.get('SKILL_DISABLE')) or []
    return dict(
        task='programbench',
        project='agensh-' + profile,
        data=str(data_directory(values, profile)),
        start_ms=start_ms,
        seconds=seconds,
        org=org,
        repository=repository,
        board=stack_names(values)['BOARD_ID'],
        channel=channel or None,
        workers=[f'{org}-worker{number}' for number in range(1, int(values['PBENCH_WORKERS_PER_TEAM']) + 1)],
        docker=list(docker),
        prompts=['tasks/programbench/prompts'],
        config_file=config_file,
        params=params,
        enabled=enabled,
        disabled=disabled,
        options=dict(reference=str(reference)),
        cgroup_parent=stack_slice(),
        agent=dict(
            AGENT,
            image=values['AGENT_IMAGE'],
            environment=agent_environment(values),
            **(dict(subnet=values['PBENCH_SUBNET_SKILLS']) if values.get('PBENCH_SUBNET_SKILLS') else {}),
        ),
    )


def validate_config(cfg_dict):
    """The run's skill config as the run loads it: its skills and parameters, what it tells the workers, and
    what it begins a worker's session with (the role, with the task's parts in it, and the kickoff)."""
    run_cfg = RunConfig.from_dict(cfg_dict)
    skill_cfg = load_config_file(
        run_cfg.config_file,
        params=run_cfg.params,
        prompt_dirs=run_cfg.prompts,
        enabled=run_cfg.enabled,
        disabled=run_cfg.disabled,
    )
    skill_cfg.render_briefs()
    skill_cfg.worker_texts()
    return run_cfg, skill_cfg


def check_wake(values, environ=os.environ):
    """The wake ramp the runner will read (the caller's AGENSH_WAKE_SCHEDULE outranks the profile's), and
    none of the settings it replaced."""
    for name in RETIRED_WAKE_SETTINGS:
        if environ.get(name) or values.get(name):
            raise SkillError(f'{name} is no longer a setting: the wake ramp is AGENSH_WAKE_SCHEDULE '
                             '(setup(wake_schedule=...)), such as 30:-60,3:61-')
    schedule = environ.get('AGENSH_WAKE_SCHEDULE') or values.get('AGENSH_WAKE_SCHEDULE') or None
    try:
        wake_schedule.parse(schedule)
    except ValueError as error:
        raise SkillError(f'AGENSH_WAKE_SCHEDULE={schedule!r}: {error}') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--profile', required=True)
    parser.add_argument('--check', action='store_true', help='validate the profile skill config and print active groups')
    parser.add_argument('--export', metavar='DIR', help="write what the profile's skills begin a worker's session with")
    parser.add_argument('--start-ms', type=int)
    parser.add_argument('--seconds', type=int)
    parser.add_argument('--reference', help='the staged reference program')
    parser.add_argument('--mm-team-id', help="the workers' Mattermost team, for their role prompts")
    parser.add_argument('--task-channel-id', help='the task channel')
    parser.add_argument('--repo', default='main')
    parser.add_argument('--docker', default='sudo -n docker')
    args = parser.parse_args()
    env_path = ROOT / ('.env.' + args.profile)
    values = dict(line.split('=', 1) for line in env_path.read_text().splitlines() if '=' in line and not line.startswith('#'))
    if args.check:
        try:
            check_wake(values)
            _, skill_cfg = validate_config(run_config(args.profile, values, 0, 3600, '/dev/null'))
            groups = []
            for hook in skill_cfg.active_hooks():
                label = hook.group or hook.name
                if label not in groups:
                    groups.append(label)
            print(', '.join(groups) if groups else '(none)')
        except SkillError as error:
            sys.exit(str(error))
        return
    if args.export:
        try:
            validate_config(run_config(args.profile, values, 0, 3600, '/dev/null'))[1].export_prompts(args.export)
        except SkillError as error:
            sys.exit(str(error))
        return
    if args.start_ms is None or args.reference is None or args.seconds is None or args.seconds <= 0:
        parser.error('a run needs --start-ms, a positive --seconds and --reference')
    data = data_directory(values, args.profile)
    write_control(
        data / 'control/run.json',
        args.start_ms,
        args.seconds,
        dict(team_id=args.mm_team_id, channel_id=args.task_channel_id)
        if args.mm_team_id and args.task_channel_id else None,
    )
    config = run_config(
        args.profile, values, args.start_ms, args.seconds, args.reference,
        args.task_channel_id, args.repo, shlex.split(args.docker),
    )
    # Fail fast before any worker starts if the skill config or params are invalid.
    try:
        validate_config(config)
    except SkillError as error:
        sys.exit(str(error))
    path = data / 'skills/run.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
    print(path)


if __name__ == '__main__':
    main()
