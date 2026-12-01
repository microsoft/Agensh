"""Publish checkpoints atomically, with an explicit publication boundary."""

import json
import os
from pathlib import Path
import tempfile


class RunStateError(ValueError):
    pass


def read_run_state(path):
    path = Path(path)
    try:
        record = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(record, dict):
            raise ValueError('checkpoint must contain a JSON object')
        segments = record.get('segments', [])
        if not isinstance(segments, list) or not all(isinstance(item, dict) for item in segments):
            raise ValueError('checkpoint segments must be a list of objects')
        return record
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        raise RunStateError(f'cannot read run state {path}: {error}; file preserved for diagnosis') from error


def _warn(callback, message):
    # A reporting error must not turn an already-published checkpoint into failure.
    try:
        callback(message)
    except Exception:
        pass


def write_run_state(path, record, on_warning):
    path = Path(path)
    temporary = None
    descriptor = None
    try:
        text = json.dumps(record, indent=2) + '\n'
        descriptor, name = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as output:
            descriptor = None
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        # Closing buffered output must also succeed before publishing it.
        os.replace(temporary, path)
        temporary = None
    except (OSError, ValueError, TypeError) as error:
        raise RunStateError(f'cannot publish run state {path} before atomic replacement: {error}') from error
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
        parent = os.open(path.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except OSError as error:
        _warn(on_warning, f'WARN: run state published to {path}; directory durability unconfirmed: {error}')
