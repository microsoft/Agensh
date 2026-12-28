#!/usr/bin/env python3
r"""Report BOTH scores ProgramBench can produce for one eval.json, using the
tool's OWN functions rather than re-deriving either.

WHY THIS EXISTS
The CLI prints one number and the leaderboard computes a different one from the
same file, and they are far apart -- the raw/CLI figure can be about twice
the canonical-kept one. Quoting the wrong one, or
hand-rolling the arithmetic from a partial read of the source, is
how a run gets reported as roughly twice as good as it is.

  RAW / CLI      programbench.eval.eval_batch._summary_from_existing
                 -> n_resolved / n_tests over TEST ROWS, after active-branch and
                    ignored-branch/test filtering. This is what `programbench
                    eval` prints in its summary table.

  CANONICAL-KEPT programbench.submission.score_instance
                 -> the same filtering, then keyed into a dict by
                    "<branch>/<test_name>". The dict COLLAPSES DUPLICATE
                    full_names, so a test that appears on many rows counts once.
                    This is the leaderboard's basis (score_run -> score_instance).

The gap is entirely that dedup: rows >> canonical names. Neither is "wrong";
they answer different questions. Report the canonical one for anything that gets
compared across runs. With the pinned evaluator (ProgramBench v1.2.5) the two
agree when no test repeats, which is the usual case.

An evaluation that ended in an error, or whose test branches did not all run,
has no score: it is reported as an error, and the exit status is 1. So is what
a run that failed left (<run_dir>/<instance>/RUN_FAILED), when it was evaluated
all the same: its numbers are printed, and are no result. The
evaluator's file is read from a copy (its own summary rewrites the file it reads).

Usage (`runner.py report` runs it so):
  uv run --project "${PROGRAMBENCH_REPO:-$HOME/programbench}" \
      python tasks/programbench/score_report.py <run_dir> [instance_id ...]

Run it in the evaluator's Python environment, so registry filtering and deduplication match the
recorded ProgramBench revision used for cross-run comparisons.
"""

import argparse
import shutil
import sys
import tempfile
from pathlib import Path


def report(run_dir: Path, iid: str, inst: dict) -> bool:
    """Print the instance's scores; False when it has none."""
    ej = run_dir / iid / f"{iid}.eval.json"
    if not ej.exists():
        print(f"{iid}: no eval.json under {run_dir}")
        return False
    with tempfile.TemporaryDirectory(prefix="pbench-score-") as tmp:
        copy = Path(tmp) / iid / ej.name
        copy.parent.mkdir()
        shutil.copy2(ej, copy)
        scored = report_copy(copy, iid, inst)
    failed = run_dir / iid / "RUN_FAILED"
    if failed.is_file():
        print(f"  NO RESULT        the run failed ({failed.read_text().strip()[:200]}): these are the numbers of "
              "what its main held then")
        return False
    return scored


def report_copy(ej: Path, iid: str, inst: dict) -> bool:
    from programbench.eval.eval import EvaluationResult
    from programbench.eval.eval_batch import _summary_from_existing
    from programbench.submission import score_instance, test_results_map
    from programbench.utils.load_data import get_active_branches, get_ignored_branches, get_ignored_tests

    raw = EvaluationResult.model_validate_json(ej.read_text())
    if raw.error_code:
        print(f"{iid}: ERROR {raw.error_code}: {str(raw.error_details)[:120]}")
        return False
    if raw.test_branch_errors:
        print(f"{iid}: ERROR test branches that did not run: {', '.join(sorted(raw.test_branch_errors))}")
        return False

    branches = get_active_branches(inst)
    bdata = inst.get("branches", {})
    summary = _summary_from_existing(
        iid,
        ej,
        get_ignored_tests(inst),
        current_branches=branches,
        tests_by_branch={b: bdata[b]["tests"] for b in branches if b in bdata},
        ignored_branches=get_ignored_branches(inst),
    )

    kept = test_results_map(ej, inst)
    # Canonical names collapse repeated attempts that remain separate in the raw view.
    canon = score_instance(ej, inst)

    print(f"{iid}")
    print(f"  RAW / CLI        {summary.n_resolved}/{summary.n_tests} = {summary.score * 100:.2f}"
          f"   (CLI table prints {summary.score * 100:.0f})")
    print(f"  CANONICAL-KEPT   {sum(kept.values())}/{len(kept)} = {canon * 100:.2f}")
    print(f"  dedup            {summary.n_tests} rows -> {len(kept)} canonical names")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_dir", type=Path, help="the directory holding <instance_id>/<instance_id>.eval.json")
    parser.add_argument("instance_id", nargs="*", help="the instances to report (default: every one found in run_dir)")
    args = parser.parse_args()
    if not args.run_dir.is_dir():
        parser.error(f"{args.run_dir} is not a directory")
    try:
        from programbench.utils.load_data import load_all_instances
    except ImportError as error:
        print(f"score_report: {error}; run it in the evaluator's Python environment (see --help)", file=sys.stderr)
        return 1
    by_id = {}
    for i in load_all_instances():
        key = i.get("instance_id") or i.get("id")
        if key:
            by_id[key] = i
    ids = args.instance_id or sorted(d.name for d in args.run_dir.iterdir() if d.is_dir() and d.name in by_id)
    scored = True
    for iid in ids:
        if iid not in by_id:
            print(f"{iid}: not in the registry")
            scored = False
            continue
        scored = report(args.run_dir, iid, by_id[iid]) and scored
    return 0 if scored else 1


if __name__ == "__main__":
    raise SystemExit(main())
