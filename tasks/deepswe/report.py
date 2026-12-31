#!/usr/bin/env python3
"""The scores of DeepSWE attempts: one submission per team, and what was not graded kept apart.

An attempt is a directory with attempt.json (how the team's run went: runner.py) and, once it is graded,
evaluation.json (grading.py):

    <out>/                              one attempt (runner.py run, all)
    <out>/<task>/n<N>/trial-<k>/        a suite's attempts (runner.py suite)

Only an attempt that finished and was graded has a result, the verifier's reward of 0 or 1: an attempt that
failed is an error, not a zero, and what it had merged is no result even when it was graded. For each team
size the report gives the resolved attempts over the graded ones, the accuracy (the mean over the trials of
each trial's resolved share; unknown while an attempt of a trial is ungraded), the mean latency and the
tokens per submission, with their cost when the model's prices are given. pass@k is reported for the
one-agent team, over its trials of each task. The report notes when attempts of one team size were asked
for different skills, not which skills ran.

    report.py <out> [--prices input=5,cached_input=0.5,cache_write=6.25,output=25]     (US dollars per million tokens)
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import datetime
import hashlib
import itertools
import json
import math
from pathlib import Path
import statistics
import sys

PRICES = ('input', 'cached_input', 'cache_write', 'output')


def read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def attempts(root: Path) -> list[Path]:
    """The attempt directories under `root`: itself, or a suite's."""
    if (root / 'attempt.json').is_file():
        return [root]
    return sorted(path.parent for path in root.glob('*/n*/trial-*/attempt.json'))


def parse_prices(text: str | None) -> dict[str, float] | None:
    if not text:
        return None
    prices = {}
    for item in text.split(','):
        name, separator, value = item.partition('=')
        if not separator or name.strip() not in PRICES:
            raise ValueError(f'--prices takes {", ".join(f"{name}=<dollars>" for name in PRICES)}, not {item!r}')
        prices[name.strip()] = float(value)
    missing = [name for name in PRICES if name not in prices]
    if missing:
        raise ValueError(f'--prices is missing {", ".join(missing)}')
    return prices


def cost(usage: dict, prices: dict[str, float] | None) -> float | None:
    """What the attempt's model calls cost. A call's input counts every input token: the ones read from the
    cache and written to it have prices of their own."""
    if not prices or not usage or not usage.get('calls'):
        return None
    cached, written = usage.get('cached_input_tokens') or 0, usage.get('cache_creation_input_tokens') or 0
    fresh = max((usage.get('input_tokens') or 0) - cached - written, 0)
    return (fresh * prices['input'] + cached * prices['cached_input'] + written * prices['cache_write']
            + (usage.get('output_tokens') or 0) * prices['output']) / 1e6


def with_writes(usage: dict, directory: Path) -> dict:
    """An attempt's usage, with what it wrote to the cache. The ledger of an earlier run has that of Messages calls alone;
    the records that the workers' harnesses kept have it of every call."""
    if not usage or usage.get('cache_creation_input_tokens'):
        return usage
    written = [read(path).get('cache_creation_input_tokens') for path in (directory / 'team/trajectories').glob('*/*/usage.json')]
    return dict(usage, cache_creation_input_tokens=sum(tokens for tokens in written if isinstance(tokens, int)))


def seconds_between(start: str | None, end: str | None) -> float | None:
    try:
        return (datetime.datetime.fromisoformat(end) - datetime.datetime.fromisoformat(start)).total_seconds()
    except (TypeError, ValueError):
        return None


def row(directory: Path, root: Path, prices: dict[str, float] | None) -> dict:
    """One attempt, as the report has it."""
    attempt, evaluation = read(directory / 'attempt.json'), read(directory / 'evaluation.json')
    state = attempt.get('state') or 'unknown'
    reward = evaluation.get('reward') if evaluation.get('status') == 'graded' and state == 'exported' else None
    if type(reward) not in (int, float) or reward not in (0, 1):
        reward = None
    usage = attempt.get('usage') or {}
    run = read(directory / 'run.json')
    skills = run.get('skills')
    requested = None
    if isinstance(skills, list) and all(isinstance(value, str) for value in skills):
        names = {name for value in skills for name in value.replace(',', ' ').split()}
        if run.get('max_tokens'):
            names.add('token_budget')
        requested = sorted(names)
    config = None
    if run.get('skill_config'):
        # The file can enable skills even when --skills named none.
        try:
            config = hashlib.sha256((directory / 'skill_config.py').read_bytes()).hexdigest()[:8]
        except OSError:
            config = 'unknown'
    return dict(task=attempt.get('task'), workers=attempt.get('workers'), trial=attempt.get('trial') or 1,
                state=state, evaluation=evaluation.get('status', 'pending'), reward=reward,
                requested_skills=requested, skill_config=config,
                latency_seconds=seconds_between(attempt.get('started'), attempt.get('ended')),
                input_tokens=usage.get('input_tokens'), output_tokens=usage.get('output_tokens'),
                calls=usage.get('calls'), failed_calls=usage.get('failed'), reason=attempt.get('reason'),
                cost_usd=cost(with_writes(usage, directory), prices) if prices else None,
                partial_submission=bool(attempt.get('partial_submission')),
                directory=str(directory.relative_to(root)) if directory != root else '.')


def skill_names(item: dict) -> str:
    """The skills an attempt was asked for, not necessarily the ones that ran."""
    names = item['requested_skills']
    if names is None:
        return 'not recorded'
    if item['skill_config']:
        names = [*names, f'skill_config.py@{item["skill_config"]}']
    return ', '.join(names) or 'none'


def skills_differ(left: dict, right: dict) -> bool | None:
    """Whether two attempts asked for different skills, or None when the records cannot tell."""
    if left['requested_skills'] is None or right['requested_skills'] is None:
        return None
    first, second = left['skill_config'], right['skill_config']
    if left['requested_skills'] != right['requested_skills'] or (first is None) != (second is None):
        return True
    return None if 'unknown' in (first, second) else first != second


def mean_known(values):
    return None if not values or any(value is None for value in values) else statistics.mean(values)


def pass_at(by_task: list[list], k: int):
    """The chance that at least one of k trials of a task resolves it, averaged over the tasks."""
    if not by_task or any(len(values) < k for values in by_task):
        return None
    return statistics.mean(1 - math.comb(len(values) - values.count(1), k) / math.comb(len(values), k)
                           for values in by_task)


def summarize(root: Path, prices: dict[str, float] | None = None) -> dict:
    rows = [row(directory, root, prices) for directory in attempts(root)]
    conditions = []
    for count in sorted({item['workers'] for item in rows if isinstance(item['workers'], int)}):
        condition = [item for item in rows if item['workers'] == count]
        trials, by_task = defaultdict(list), defaultdict(list)
        skills = defaultdict(int)
        for item in condition:
            skills[skill_names(item)] += 1
            trials[item['trial']].append(item)
            by_task.setdefault(item['task'], [])
            if item['reward'] is not None:
                by_task[item['task']].append(item['reward'])
        mixed = False
        for left, right in itertools.combinations(condition, 2):
            different = skills_differ(left, right)
            if different:
                mixed = True
                break
            if different is None:
                mixed = None
        repeats = [dict(trial=index, accuracy=mean_known([item['reward'] for item in group]),
                        latency_seconds=mean_known([item['latency_seconds'] for item in group]),
                        input_tokens=mean_known([item['input_tokens'] for item in group]),
                        output_tokens=mean_known([item['output_tokens'] for item in group]),
                        cost_usd=mean_known([item['cost_usd'] for item in group]))
                   for index, group in sorted(trials.items())]
        conditions.append(dict(
            workers=count, attempts=len(condition),
            skill_selections=dict(sorted(skills.items())), mixed_skills=mixed,
            graded=sum(item['reward'] is not None for item in condition),
            ungraded=sum(item['reward'] is None and item['state'] == 'exported' for item in condition),
            failed=sum(item['state'] != 'exported' for item in condition),
            evaluation_errors=sum(item['state'] == 'exported' and item['evaluation'] == 'error' for item in condition),
            resolved=sum(item['reward'] == 1 for item in condition), repeats=repeats,
            task_accuracy={name: mean_known(values) if values else None for name, values in by_task.items()},
            accuracy=mean_known([repeat['accuracy'] for repeat in repeats]),
            # pass@k needs several trials of one team size; it is reported for the one-agent team.
            pass_at={str(k): pass_at(list(by_task.values()), k) for k in (1, 2, 4, 5, 8)} if count == 1 else None))
    return dict(submission_unit='one integrated committed patch per run', prices=prices, conditions=conditions,
                attempts=rows)


def spread(values, scale=1.0, prefix='', digits=2):
    value = mean_known(values)
    if value is None:
        return 'unknown'
    deviation = f' ± {statistics.stdev(values) * scale:.{digits}f}' if len(values) > 1 else ''
    return f'{prefix}{value * scale:.{digits}f}{deviation}'


def markdown(summary: dict) -> str:
    """One row for each team size, then the attempts."""
    priced = bool(summary.get('prices'))
    lines = ['| Agents | Resolved / graded | Ungraded | Failed | Accuracy (%) | Latency (min) | Input tokens (M) '
             '| Output tokens (M) |' + (' Cost / submission |' if priced else '') + ' Requested skills |',
             '|---:|---:|---:|---:|---:|---:|---:|---:|' + ('---:|' if priced else '') + ':---|']
    for condition in summary['conditions']:
        repeats = condition['repeats']
        cells = [str(condition['workers']), f'{condition["resolved"]} / {condition["graded"]}',
                 str(condition['ungraded']), str(condition['failed']),
                 spread([repeat['accuracy'] for repeat in repeats], 100),
                 spread([repeat['latency_seconds'] for repeat in repeats], 1 / 60),
                 spread([repeat['input_tokens'] for repeat in repeats], 1e-6),
                 spread([repeat['output_tokens'] for repeat in repeats], 1e-6, digits=3)]
        if priced:
            cells.append(spread([repeat['cost_usd'] for repeat in repeats], prefix='$'))
        skills = condition['skill_selections']
        if condition['mixed_skills'] is False:
            cells.append(next(iter(skills)))
        else:
            prefix = 'mixed: ' if condition['mixed_skills'] else 'possibly mixed: '
            cells.append(prefix + '; '.join(f'{names} ({count})' for names, count in skills.items()))
        lines.append('| ' + ' | '.join(cells) + ' |')
    lines.append('')
    for item in summary['attempts']:
        if item['reward'] is not None:
            outcome = 'resolved' if item['reward'] == 1 else 'not resolved'
        elif item['state'] != 'exported':
            outcome = f'no result: the attempt {item["state"]}' + (f': {item["reason"]}' if item.get('reason') else '') + (
                ' (what it had merged is kept, and is no result)' if item['partial_submission'] else '')
        else:
            outcome = f'not graded yet ({item["evaluation"]})'
        # Model calls that the gateway refused: a few are retried and cost nothing but time; many say that
        # the team worked less than its time.
        refused = (f'; {item["failed_calls"]} of {item["calls"]} model calls failed'
                   if item.get('failed_calls') and item.get('calls') else '')
        lines.append(f'- {item["task"]}, {item["workers"]} agent(s), trial {item["trial"]}: {outcome}{refused}'
                     f'; requested skills: {skill_names(item)} [{item["directory"]}]')
    return '\n'.join(lines) + '\n'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='report.py', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('out', type=Path, help='an attempt\'s directory, or a suite\'s')
    parser.add_argument('--prices', help='the model\'s prices in US dollars per million tokens: '
                        'input=..,cached_input=..,cache_write=..,output=..')
    args = parser.parse_args(argv)
    root = args.out.expanduser().resolve()
    try:
        prices = parse_prices(args.prices)
    except ValueError as error:
        parser.error(str(error))
    summary = summarize(root, prices)
    if not summary['attempts']:
        print(f'report.py: {root} holds no attempt', file=sys.stderr)
        return 1
    (root / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    print(markdown(summary), end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
