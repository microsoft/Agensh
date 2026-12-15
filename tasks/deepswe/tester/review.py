"""The workers' review of a test release: how the suite fared on main, and every failing case with its
grounds, its command, its test files and what it printed.

DeepSWE's part of the tester skill (`tasks/deepswe/skill_pack.py`) calls it on what
run_cases.py --json wrote for three runs: the suite on main, the failing cases a second time
on main, and the failing cases on the base commit. Standard library only.
"""

import importlib.util
from pathlib import Path
import re

# The most of a review sent to workers; detail is reduced in this order until it fits (output, file,
# whether file contents are shown).
REVIEW_CHARACTERS = 24_000
DETAIL = ((2_000, 2_000, True), (600, 600, True), (250, 0, False), (120, 0, False))
HEAD = ('Every failing case is listed below. No one has reviewed these cases: each is its tester\'s reading '
        'of the task, and its grounds say what that reading rests on.\n\n')


def runner():
    spec = importlib.util.spec_from_file_location('agensh_run_cases', Path(__file__).with_name('run_cases.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def clip(text, limit):
    return text if len(text) <= limit else text[:limit] + f'\n… ({len(text) - limit:,} more characters)'


def fence(text, language='text'):
    longest = max((len(match.group()) for match in re.finditer(r'`+', text)), default=0)
    mark = '`' * max(3, longest + 1)
    return f'{mark}{language}\n{text.rstrip()}\n{mark}\n'


def evidence(result, failed_on):
    if result is None:
        return 'not run'
    if result['status'] == 'FAIL':
        return 'timed out' if result.get('timed_out') else f'{failed_on}, exit {result.get("exit")}'
    if result['status'] == 'PASS':
        return 'passed'
    return result['status'].lower() + (f' ({result["reason"]})' if result.get('reason') else '')


def render_failures(cases, output_limit, file_limit, show_files):
    parts = [f'## Failing cases ({len(cases)})\n\n'
             'A case puts its test files in place in the repository and runs its command from the repository '
             'root; it fails when the command exits non-zero.\n']
    for case in cases:
        parts.append('\n### ' + case['id'] + '\n\nGrounds: ' + case['grounds'].strip() + '\n\n'
                     + fence(case['command'], 'sh'))
        for path, text in case['files']:
            parts.append(f'\nInput `{path}`' + (':\n' + fence(clip(text, file_limit)) if show_files and file_limit
                                                   else f' ({len(text):,} characters, in the suite)\n'))
        parts.append('\nOutput on `main`:\n' + fence(clip(case['output'], output_limit)))
        parts.append(f'\nSecond run on `main`: {evidence(case["rerun"], "failed again")}. '
                     f'On base: {evidence(case["base"], "failed")}.\n')
    return ''.join(parts)


def review(suite, main, rerun=None, base=None, commit='', limit=REVIEW_CHARACTERS):
    """`suite` is the released suite's directory; `main`, `rerun` and `base` are the runs' results by case
    (the "cases" of a --json file; the last two may be missing). Returns the review's text and the counts:
    dict(text, ran, passed, failed (case ids), invalid, skipped)."""
    cases = runner()
    directories = cases.cases(Path(suite))
    counts = {status: sum(value['status'] == status for value in main.values())
              for status in ('PASS', 'FAIL', 'INVALID', 'SKIPPED')}
    failed = [case for case, value in main.items() if value['status'] == 'FAIL']
    head = (HEAD + '## Implementation\n'
            + f'- Main {commit[:12]}: {counts["PASS"]} of {counts["PASS"] + counts["FAIL"]} scored cases pass'
            + (f'; {counts["INVALID"]} invalid' if counts['INVALID'] else '')
            + (f'; {counts["SKIPPED"]} not run in time' if counts['SKIPPED'] else '') + '.\n\n')
    found = []
    for case in failed:
        value = cases.load(directories[case])
        found.append(dict(id=case, command=value['command'], grounds=value['grounds'],
                          files=[(path, data.decode()) for path, data in value['files']],
                          output=main[case].get('output', ''), rerun=(rerun or {}).get(case),
                          base=(base or {}).get(case)))
    if not found:
        text = head + 'No case fails.'
    else:
        for detail in DETAIL:
            body = render_failures(found, *detail)
            if len(head) + len(body) <= limit:
                text = head + body.rstrip('\n')
                break
        else:
            note = '\n[The list was cut here to fit; every case is in the released suite.]'
            text = head + body[:max(0, limit - len(head) - len(note))].rsplit('\n', 1)[0] + note
    return dict(text=text, ran=counts['PASS'] + counts['FAIL'], passed=counts['PASS'], failed=failed,
                invalid=counts['INVALID'], skipped=counts['SKIPPED'])
