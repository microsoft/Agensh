"""Publish JSON checkpoints atomically, with an explicit publication boundary."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable


class RunStateError(ValueError):
    pass


def read_run_state(path: Path | str) -> dict[str, Any]:
    target = Path(path)
    try:
        record = json.loads(target.read_text(encoding='utf-8'))
        if not isinstance(record, dict):
            raise ValueError('checkpoint must contain a JSON object')
        segments = record.get('segments', [])
        if not isinstance(segments, list) or not all(isinstance(item, dict) for item in segments):
            raise ValueError('checkpoint segments must be a list of objects')
        return record
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RunStateError(f'cannot read run state {target}: {error}; file preserved for diagnosis') from error


def _warn(callback: Callable[[str], Any] | None, message: str) -> None:
    # A reporting error must not turn an already-published checkpoint into failure.
    if callback is None:
        return
    try:
        callback(message)
    except Exception:
        pass


def write_json_atomic(
    path: Path | str,
    record: Any,
    *,
    on_warning: Callable[[str], Any] | None = None,
    sort_keys: bool = False,
) -> None:
    target = Path(path)
    temporary = None
    descriptor = None
    try:
        text = json.dumps(record, indent=2, sort_keys=sort_keys) + '\n'
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.tmp', dir=target.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as output:
            descriptor = None
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        # Closing buffered output must also succeed before publishing it.
        os.replace(temporary, target)
        temporary = None
    except (OSError, ValueError, TypeError) as error:
        raise RunStateError(f'cannot publish run state {target} before atomic replacement: {error}') from error
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as error:
                _warn(on_warning, f'WARN: cannot close staged run state {temporary}: {error}')
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as error:
                _warn(on_warning, f'WARN: cannot remove staged run state {temporary}: {error}')

    # Replacement is the commit point. Failure to seal its directory entry is a
    # durability warning, not a claim that the old checkpoint is still canonical.
    try:
        parent = os.open(target.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except OSError as error:
        _warn(on_warning, f'WARN: run state published to {target}; directory durability unconfirmed: {error}')

