"""Command-line entry point for inspecting, exporting prompts, running, and cleaning skills."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from .config import load_config_file
from .docker_host import DockerHost, clean as clean_docker
from .host import RunConfig, SkillError, parse_selection
from .runtime import Runtime


def _load_run_config(path: str | Path) -> RunConfig:
    target = Path(path)
    if not target.is_file():
        raise SkillError(f'run configuration not found: {target}')
    try:
        value = json.loads(target.read_text(encoding='utf-8'))
    except ValueError as error:
        raise SkillError(f'{target} is not JSON: {error}') from None
    if not isinstance(value, dict):
        raise SkillError(f'{target} is not a JSON object')
    return RunConfig.from_dict(value)


def _load_skill_config(
    *,
    config_file: str | None = None,
    run_cfg: RunConfig | None = None,
    params: str | dict | None = None,
    enabled: list[str] | None = None,
    disabled: list[str] | None = None,
):
    """The config as a run uses it. A run.json holds the run's parameters and skill selection. Without
    one they come, as for a profile, from SKILL_PARAMS, SKILLS and SKILL_DISABLE, and for a variable
    that is not set from the file's own `setup(skills=..., disable_skills=...)`; flags outrank both."""
    target = config_file or (run_cfg.config_file if run_cfg else None) or os.environ.get('SKILL_CONFIG') or None
    # Validated once the run's parameters and selection are in (below), not with the file's own defaults.
    cfg = load_config_file(target, prompt_dirs=list(run_cfg.prompts if run_cfg else []), validate=False)
    if run_cfg is not None:
        base_params: str | dict | None = run_cfg.params
        base_enabled, base_disabled = run_cfg.enabled, list(run_cfg.disabled)
    else:
        setup, environ = cfg.resolve_setup(), os.environ
        base_params = environ.get('SKILL_PARAMS', '').strip() or None
        base_enabled = parse_selection(environ['SKILLS']) if 'SKILLS' in environ else setup.get('skills')
        base_disabled = (parse_selection(environ['SKILL_DISABLE']) if 'SKILL_DISABLE' in environ
                         else setup.get('disable_skills'))
    if base_params:
        cfg.apply_params(base_params)
    if params:
        cfg.apply_params(params)
    sel_enabled = enabled if enabled is not None else base_enabled
    sel_disabled = list(disabled or []) + list(base_disabled or [])
    if sel_enabled is not None or sel_disabled:
        cfg.select_hooks(enabled=sel_enabled, disabled=sel_disabled)
    cfg.validate()
    return cfg


def main(argv: list[str] | None = None) -> int:
    # Agents' files are unpacked with tarfile's extraction filters (docker_host.extract), which 3.11.4 brought.
    if sys.version_info < (3, 11, 4):
        sys.stderr.write(f'skills: needs Python 3.11.4 or later, not {sys.version.split()[0]}\n')
        return 1
    parser = argparse.ArgumentParser(
        prog='python3 -m skills',
        description='Agensh skills runtime. A skill config is a task\'s pack (tasks/<task>/skill_pack.py) or a file '
                    'that builds on one: name it with --skill-config or SKILL_CONFIG, or in a run.json.')
    sub = parser.add_subparsers(dest='command', required=True)

    def add_common(p):
        p.add_argument('--config', dest='run_config', help='Path to run.json')
        p.add_argument('--skill-config', dest='skill_config', help='Path to Python skill config file')
        p.add_argument('--params', help='Parameter overrides (e.g. "tester_interval=20m,tester_racers=2")')
        p.add_argument('--skills', help='Space- or comma-separated active skill/hook names')
        p.add_argument('--disable', help='Space- or comma-separated disabled skill/hook names')

    p_check = sub.add_parser('check', help='Validate the skill config and list its active skills')
    add_common(p_check)

    p_desc = sub.add_parser('describe', help='Print JSON summary of params, hooks, prompts, and environments')
    add_common(p_desc)

    p_briefs = sub.add_parser('briefs', help='Render worker briefs (${SKILL_BRIEFS})')
    add_common(p_briefs)
    p_briefs.add_argument('--out', help='Write briefs to this file instead of stdout')

    p_export = sub.add_parser('export-prompts', help="Export what a worker's session begins with (the role, the kickoff, "
                                                     'briefs.md, changed briefs) to a directory')
    add_common(p_export)
    p_export.add_argument('--out-dir', required=True, help='Destination directory (e.g. <data>/skills/shared)')

    p_prompt = sub.add_parser('prompt', help='Render one named prompt template')
    add_common(p_prompt)
    p_prompt.add_argument('name', help='Prompt name (e.g. idle, publish_nudge, deadline_15m)')
    p_prompt.add_argument('--var', action='append', default=[], help='Template variable KEY=VALUE')
    p_prompt.add_argument('--partial', action='store_true', help='Leave unspecified ${VARS} intact')

    p_setup = sub.add_parser('setup-env', help='Emit task/team/harness setup environment variables from a skill config')
    p_setup.add_argument('--skill-config', dest='skill_config', help='Path to Python skill config file')
    p_setup.add_argument('--task', help='Optional task ID to apply for_task() overrides')
    p_setup.add_argument('--format', choices=('shell', 'json'), default='shell', help='Output format (default: shell)')
    p_setup.add_argument('--only-unset', action='store_true', help='Skip variables already set in the current environment')

    p_run = sub.add_parser('run', help='Run the skills runtime against a live team stack')
    add_common(p_run)

    p_lifecycle = sub.add_parser('lifecycle', help='Run a task lifecycle hook (prepare, sync, export, evaluate)')
    add_common(p_lifecycle)
    p_lifecycle.add_argument('phase', choices=('prepare', 'sync', 'export', 'evaluate'), help='Lifecycle phase to run')
    p_lifecycle.add_argument('--context-json', dest='context_json', help='JSON object or @path passed to the hook')

    p_clean = sub.add_parser('clean', help='Remove leftover skill containers and isolated network for a run')
    p_clean.add_argument('--config', dest='run_config', required=True, help='Path to run.json')

    args = parser.parse_args(argv)

    try:
        if args.command == 'clean':
            run_cfg = _load_run_config(args.run_config)
            result = clean_docker(run_cfg)
            print(json.dumps(result))
            return 0

        if args.command == 'setup-env':
            target = args.skill_config or os.environ.get('SKILL_CONFIG') or None
            cfg = load_config_file(target)
            values = cfg.setup_env(task=args.task)
            if args.skill_config:
                values = {'SKILL_CONFIG': args.skill_config, **values}
            if args.only_unset:
                values = {k: v for k, v in values.items() if k not in os.environ or (k == 'SKILL_CONFIG' and args.skill_config)}
            if args.format == 'json':
                print(json.dumps(values, indent=2, sort_keys=True))
            else:
                for key, val in values.items():
                    print(f'export {key}={shlex.quote(val)}')
            return 0

        run_cfg = _load_run_config(args.run_config) if args.run_config else None
        enabled = parse_selection(args.skills)
        disabled = parse_selection(args.disable)
        cfg = _load_skill_config(
            config_file=args.skill_config,
            run_cfg=run_cfg,
            params=args.params,
            enabled=enabled,
            disabled=disabled,
        )

        if args.command == 'check':
            hooks = cfg.active_hooks()
            cfg.render_briefs()
            groups = []
            for h in hooks:
                label = h.group or h.name
                if label not in groups:
                    groups.append(label)
            print(', '.join(groups) if groups else '(none)')
            return 0

        if args.command == 'describe':
            print(json.dumps(cfg.describe(), indent=2))
            return 0

        if args.command == 'briefs':
            text = cfg.render_briefs()
            if args.out:
                out = Path(args.out)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(text, encoding='utf-8')
            else:
                sys.stdout.write(text)
            return 0

        if args.command == 'export-prompts':
            written = cfg.export_prompts(args.out_dir)
            print(json.dumps({k: str(v) for k, v in written.items()}))
            return 0

        if args.command == 'prompt':
            variables = {}
            for item in args.var:
                if '=' not in item:
                    raise SkillError(f'--var expects KEY=VALUE, got {item!r}')
                k, v = item.split('=', 1)
                variables[k] = v
            sys.stdout.write(cfg.render_prompt(args.name, variables, partial=args.partial))
            return 0

        if args.command == 'lifecycle':
            ctx_payload = {}
            if args.context_json:
                raw_ctx = args.context_json.strip()
                try:
                    if raw_ctx.startswith('@'):
                        ctx_payload = json.loads(Path(raw_ctx[1:]).read_text(encoding='utf-8'))
                    else:
                        ctx_payload = json.loads(raw_ctx)
                except (OSError, ValueError) as error:
                    raise SkillError(f'--context-json: {error}') from None
                if not isinstance(ctx_payload, dict):
                    raise SkillError('--context-json must decode to a JSON object')
            if run_cfg is not None:
                ctx_payload.setdefault('run_config', run_cfg.to_dict())
            results = cfg.run_lifecycle(args.phase, ctx_payload)
            print(json.dumps({'phase': args.phase, 'ran': len(results), 'results': results}, default=str, indent=2))
            return 0

        if args.command == 'run':
            if run_cfg is None:
                raise SkillError('`python3 -m skills run` requires --config <run.json>')
            # What a worker's session begins with is the runner's to write, once, before any worker starts
            # (export-prompts); the runtime does not write it again.
            host = DockerHost(run_cfg)
            runtime = Runtime(cfg, host, run_config=run_cfg, directory=host.directory)
            runtime.run_forever()
            return 0

        raise SkillError(f'unknown command: {args.command}')
    except SkillError as err:
        sys.stderr.write(f'skills: {err}\n')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
