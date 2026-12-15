"""Keep preparation, inference, and grading as separate explicit commands."""

import argparse
from pathlib import Path
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description="Agensh team runs on DeepSWE-Hard (one worker is a team of one).")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("download", "plan"):
        command = commands.add_parser(name, help="Resolve pinned task files" if name == "download" else "Freeze inputs and render prompts; no model calls")
        command.add_argument("--config", type=Path, required=True)
        # The run's skill config, as ProgramBench's scripts take it; SKILL_CONFIG names it too.
        command.add_argument("--skill-config", help="The run's skill config: DeepSWE's pack or a file that builds "
                                                    "on it, relative to the checkout")
    helps = dict(prepare="Build and pin the plan's images",
                 run="Run the planned attempts (inference), each team on a stack of its own",
                 evaluate="Grade the exported submissions with Harbor's verifier",
                 report="Print the run's results as Markdown",
                 campaign="Run the plan's attempts in chains of tasks and grade them as they finish")
    for name in ("prepare", "run", "evaluate", "report", "campaign"):
        command = commands.add_parser(name, help=helps[name])
        command.add_argument("--run-dir", type=Path, required=True)
        if name == "prepare":
            command.add_argument("--jobs", type=int, default=1, help="Build this many tasks' images at a time")
        if name in ("run", "evaluate"):
            command.add_argument("--workers", type=int, nargs="+", help="Only these preplanned team sizes")
        if name == "evaluate":
            command.add_argument("--include-failed", action="store_true",
                                 help="Also grade the partial submission of attempts that failed (never a result)")
        if name == "run":
            command.add_argument("--paired", action="store_true", help="Start all selected methods together for each task/repeat")
        if name == "campaign":
            command.add_argument("--stagger-seconds", type=int, default=300)
            command.add_argument("--evaluation-workers", type=int, default=4)
            command.add_argument("--chain-length", type=int, default=5, help="Consecutive suite tasks each chain runs")
            command.add_argument("--rotate-repeats", action="store_true",
                                 help="Each repeat starts its group of tasks one later, so that no two repeats run a task at once")
            command.add_argument("--recover-from", type=Path,
                                 help="Replace the attempts of another campaign's run directory that failed before "
                                      "their inference started; its other chains may still be running")
    args = parser.parse_args(argv)
    if args.command == "download":
        from .tasks import download_suite
        download_suite(args.config, args.skill_config)
    elif args.command == "plan":
        from .tasks import plan
        value = plan(args.config, args.skill_config)
        print(f"Planned {len(value['attempts'])} submissions in {value['config']['run_dir']}; no model calls made.")
    else:
        run_dir = args.run_dir.expanduser().resolve()
        if args.command == "prepare":
            from .prepare import prepare
            prepare(run_dir, jobs=args.jobs)
            print("Images prepared; no model calls made.")
        elif args.command == "run":
            from .runner import run_all
            run_all(run_dir, args.workers, paired=args.paired)
        elif args.command == "evaluate":
            from .evaluate import evaluate_all
            evaluate_all(run_dir, args.workers, include_failed=args.include_failed)
        elif args.command == "campaign":
            from .campaign import run_campaign
            run_campaign(run_dir, args.stagger_seconds, args.evaluation_workers,
                         args.recover_from.expanduser().resolve() if args.recover_from else None,
                         args.chain_length, args.rotate_repeats)
        else:
            from .report import summarize, markdown
            print(markdown(summarize(run_dir)), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
