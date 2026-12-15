#!/usr/bin/env python3
"""The wake-up ramp of a team: how many seconds apart its workers' wakes begin, by the minute of the ramp.

A schedule maps a stagger (the seconds from the start of one worker's wake to the start of the next one's) to
the minutes of the ramp it holds for, first and last, counted from 1: the first worker's wake begins at the
start of minute 1, and an end left out is open. The default, 30 seconds apart in the first hour and 3 seconds
after it, is written

    {30: [None, 60], 3: [61, None]}       in a skill config's setup(wake_schedule=...)
    {"30": [null, 60], "3": [61, null]}   in a JSON run configuration
    30:-60,3:61-                          in a profile (AGENSH_WAKE_SCHEDULE) or on the command line

The ranges must cover every minute from 1 on, each once. A worker whose wake begins in minute m of the ramp
is followed after the stagger of minute m; a stagger of 0 wakes the next worker at once. ProgramBench's runner
reads it from its profile and waits the planned staggers (`staggers`) between the wakes it starts; DeepSWE's
reads it from the run configuration and takes the minute on the ramp's clock, since each of its wakes waits
for the worker to be up. Standard library only.

    wake_schedule.py check [SCHEDULE]              the schedule as a profile writes it
    wake_schedule.py describe [SCHEDULE]           the schedule in words
    wake_schedule.py staggers WORKERS [SCHEDULE]   the seconds after each wake but the last, when all are on time
    wake_schedule.py ramp WORKERS [SCHEDULE]       seconds from the first worker's wake to the last one's
"""

from __future__ import annotations

import json
import re
import sys

DEFAULT = {30: [None, 60], 3: [61, None]}
_PART = re.compile(r'(\d+):(\d*)-(\d*)')


def _minute(value, what: str) -> int | None:
    if value is None or value == '':
        return None
    if type(value) is int or (isinstance(value, str) and value.isdigit()):
        if int(value) >= 1:
            return int(value)
    raise ValueError(f'{what} must be a minute from 1, or left out, not {value!r}')


def parse(value=None) -> tuple[tuple[int, int, int | None], ...]:
    """(stagger, first minute, last minute or None) for each range, in minute order. Raises ValueError for a
    schedule that is not one: a stagger that is not a whole number of seconds, or minutes left without a
    stagger or given two."""
    if value is None:
        value = DEFAULT
    if isinstance(value, str):
        text = value.strip()
        if text.startswith('{'):
            value = json.loads(text)
        else:
            ranges = {}
            for part in text.split(','):
                match = _PART.fullmatch(part.strip())
                if not match:
                    raise ValueError(f'{part.strip()!r} is not <seconds>:<first minute>-<last minute>')
                ranges.setdefault(match[1], []).append([match[2], match[3]])
            value = {stagger: spans[0] if len(spans) == 1 else spans for stagger, spans in ranges.items()}
    if not isinstance(value, dict) or not value:
        raise ValueError('a wake schedule maps seconds apart to the minutes of the ramp, such as {30: [None, 60], 3: [61, None]}')
    found = []
    for stagger, spans in value.items():
        if not (type(stagger) is int or (isinstance(stagger, str) and stagger.isdigit())) or int(stagger) < 0:
            raise ValueError(f'a stagger must be a whole number of seconds from 0, not {stagger!r}')
        if not isinstance(spans, (list, tuple)):
            raise ValueError(f'the minutes of stagger {stagger} must be [first, last], not {spans!r}')
        # A stagger may hold for more than one range when it is written more than once (30:-10,3:11-20,30:21-).
        for span in (spans if spans and isinstance(spans[0], (list, tuple)) else [spans]):
            if not isinstance(span, (list, tuple)) or len(span) != 2:
                raise ValueError(f'the minutes of stagger {stagger} must be [first, last], not {span!r}')
            first = _minute(span[0], f'the first minute of stagger {stagger}') or 1
            last = _minute(span[1], f'the last minute of stagger {stagger}')
            if last is not None and last < first:
                raise ValueError(f'stagger {stagger}: minute {last} comes before minute {first}')
            found.append((first, last, int(stagger)))
    # An open end sorts after every closed one that starts at the same minute.
    found.sort(key=lambda span: (span[0], span[1] is None, span[1] or 0))
    expected = 1
    for first, last, stagger in found:
        if expected is None or first < expected:
            raise ValueError(f'minute {first} of the ramp has two staggers')
        if first > expected:
            raise ValueError(f'minute {expected} of the ramp has no stagger')
        expected = None if last is None else last + 1
    if expected is not None:
        raise ValueError(f'minute {expected} of the ramp and after have no stagger')
    return tuple((stagger, first, last) for first, last, stagger in found)


def stagger_at(schedule, elapsed: float) -> int:
    """The stagger after a worker whose wake begins `elapsed` seconds into the ramp."""
    minute = int(max(0.0, elapsed) // 60) + 1
    for stagger, first, last in schedule:
        if first <= minute and (last is None or minute <= last):
            return stagger
    raise ValueError(f'minute {minute} of the ramp has no stagger')


def staggers(schedule, workers: int) -> list[int]:
    """The stagger after each of the first `workers - 1` wakes, when every wake begins on time."""
    elapsed, out = 0, []
    for _ in range(max(0, workers - 1)):
        out.append(stagger_at(schedule, elapsed))
        elapsed += out[-1]
    return out


def ramp_seconds(schedule, workers: int) -> int:
    """Seconds from the first worker's wake to the last one's, when every wake begins on time."""
    return sum(staggers(schedule, workers))


def text(schedule) -> str:
    """The schedule as a profile writes it: 30:-60,3:61-."""
    return ','.join(f'{stagger}:{"" if first == 1 else first}-{"" if last is None else last}'
                    for stagger, first, last in schedule)


def as_json(schedule) -> dict[str, list]:
    """The schedule as a JSON run configuration writes it (one range per stagger, or a list of them)."""
    out: dict[str, list] = {}
    for stagger, first, last in schedule:
        out.setdefault(str(stagger), []).append([None if first == 1 else first, last])
    return {stagger: spans[0] if len(spans) == 1 else spans for stagger, spans in out.items()}


def describe(schedule) -> str:
    parts = []
    for stagger, first, last in schedule:
        minutes = f'minute {first} on' if last is None else f'minutes {first}-{last}'
        parts.append(f'{stagger}s apart in {minutes}')
    return ', then '.join(parts)


def main(argv: list[str]) -> int:
    command, *rest = argv or ['check']
    try:
        if command in ('ramp', 'staggers'):
            schedule, workers = parse(rest[1] if len(rest) > 1 else None), int(rest[0])
            print(ramp_seconds(schedule, workers) if command == 'ramp' else ' '.join(map(str, staggers(schedule, workers))))
        elif command in ('check', 'describe'):
            schedule = parse(rest[0] if rest else None)
            print(text(schedule) if command == 'check' else describe(schedule))
        else:
            raise ValueError(f'unknown command {command!r}: check, describe, staggers or ramp')
    except (ValueError, IndexError) as error:
        print(f'wake schedule: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
