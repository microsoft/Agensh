# Account model token usage per agent for the model proxy (model_proxy.py).
# Parses Responses, Chat Completions and Anthropic Messages bodies, both JSON and
# SSE, and appends one JSONL record per model request without prompt content.

import gzip
import json
import os
import threading
import time

IDENTITY_PREFIX = 'local-proxy-'
# The final evaluation's requests: outside the team's token budget, so the proxy alone gives this
# label, to requests on the route the driver opens for the evaluation. No caller can claim it.
FINAL_LABEL = 'final-evaluation'
USAGE_FIELDS = ('input_tokens', 'cached_input_tokens', 'cache_creation_input_tokens',
                'output_tokens', 'reasoning_tokens')
MODEL_PATH_SUFFIXES = ('/responses', '/responses/compact', '/chat/completions', '/messages')


def is_model_path(path):
    return path.split('?', 1)[0].rstrip('/').endswith(MODEL_PATH_SUFFIXES)


def proxy_keys(headers):
    """The proxy keys a request carries, as (agent, secret): a worker sends `local-proxy-<agent>`, or, where
    the proxy takes calls of its run alone, `local-proxy-<agent>.<the run's key>` (an agent's name has no
    dot in it)."""
    candidates = [headers.get('x-api-key', '') or '', headers.get('api-key', '') or '']
    authorization = headers.get('authorization', '') or ''
    if authorization.lower().startswith('bearer '):
        candidates.insert(0, authorization[7:])
    for key in candidates:
        key = key.strip()
        if key.startswith(IDENTITY_PREFIX) and len(key) > len(IDENTITY_PREFIX):
            name, _, secret = key[len(IDENTITY_PREFIX):].partition('.')
            yield name, secret


def agent_identity(headers):
    """The agent a request is counted for: the name in its proxy key, which labels, not authenticates."""
    for name, _ in proxy_keys(headers):
        if name:
            return 'unlabelled' if name in ('no-auth', FINAL_LABEL) else name
    return 'unlabelled'


def run_secret(headers):
    """The run's key a request carries with its proxy key ('' when it carries none)."""
    return next((secret for _, secret in proxy_keys(headers) if secret), '')


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _from_usage(usage, api):
    if not isinstance(usage, dict):
        return None
    if api == 'messages':
        # Messages count the tokens read from and written to the cache apart from `input_tokens`;
        # here, as in the other APIs' counts, every input token is in `input_tokens`.
        read, written = _number(usage.get('cache_read_input_tokens')), _number(usage.get('cache_creation_input_tokens'))
        record = {'input_tokens': _number(usage.get('input_tokens')) + read + written,
                  'cached_input_tokens': read,
                  'cache_creation_input_tokens': written,
                  'output_tokens': _number(usage.get('output_tokens')),
                  'reasoning_tokens': 0}
    elif api == 'chat':
        record = {'input_tokens': _number(usage.get('prompt_tokens')),
                  'cached_input_tokens': _number((usage.get('prompt_tokens_details') or {}).get('cached_tokens')),
                  'cache_creation_input_tokens': _number((usage.get('prompt_tokens_details') or {}).get('cache_write_tokens')),
                  'output_tokens': _number(usage.get('completion_tokens')),
                  'reasoning_tokens': _number((usage.get('completion_tokens_details') or {}).get('reasoning_tokens'))}
    else:
        record = {'input_tokens': _number(usage.get('input_tokens')),
                  'cached_input_tokens': _number((usage.get('input_tokens_details') or {}).get('cached_tokens')),
                  'cache_creation_input_tokens': _number((usage.get('input_tokens_details') or {}).get('cache_write_tokens')),
                  'output_tokens': _number(usage.get('output_tokens')),
                  'reasoning_tokens': _number((usage.get('output_tokens_details') or {}).get('reasoning_tokens'))}
    return record



def normalize_usage(path, usage):
    """Normalize a raw provider usage dictionary for the endpoint's API family."""
    return _from_usage(usage, api_family(path))


def api_family(path):
    path = path.split('?', 1)[0].rstrip('/')
    if path.endswith('/messages'):
        return 'messages'
    if path.endswith(('/chat/completions', '/embeddings')):
        return 'chat'
    return 'responses'


def _sse_events(text):
    # Lines end at a line feed only: a JSON string may hold U+2028 and the like raw.
    for line in text.split('\n'):
        line = line.rstrip('\r')
        if line.startswith('data:'):
            data = line[5:].strip()
            if data and data != '[DONE]':
                try:
                    yield json.loads(data)
                except ValueError:
                    continue


def parse_usage(path, content_type, body, content_encoding=''):
    """Return normalized token counts, or None when the body reports no usage.

    `input_tokens` is every input token of the call in each API: for Messages, which report cache
    reads and writes apart, their sum. `cached_input_tokens` and `cache_creation_input_tokens` say
    how many of them were read from or written to the cache.
    """
    api = api_family(path)
    try:
        if content_encoding.lower() == 'gzip':
            body = gzip.decompress(body)
        text = body.decode('utf-8', errors='replace')
    except (OSError, EOFError):
        return None
    if 'event-stream' in content_type.lower() or text.lstrip().startswith(('event:', 'data:')):
        usage = None
        counted: dict = {}
        for event in _sse_events(text):
            if not isinstance(event, dict):
                continue
            if api == 'messages':
                # The start's counts and the deltas' (cumulative output and, on some gateways, input) are one
                # usage object: read together, so that an input count a delta repeats does not stand without
                # the cached tokens the start named beside it. A zero does not undo what the start reported.
                if event.get('type') == 'message_start':
                    counted = dict((event.get('message') or {}).get('usage') or {})
                    usage = _from_usage(counted, api)
                elif event.get('type') == 'message_delta' and isinstance(event.get('usage'), dict):
                    counted.update({key: value for key, value in event['usage'].items()
                                    if value is not None and (value != 0 or key not in counted)})
                    usage = _from_usage(counted, api)
            elif api == 'chat':
                if isinstance(event.get('usage'), dict):
                    usage = _from_usage(event['usage'], api)
            elif isinstance(event.get('response'), dict) and event['response'].get('usage'):
                usage = _from_usage(event['response']['usage'], api)
        return usage
    try:
        document = json.loads(text)
    except ValueError:
        return None
    if not isinstance(document, dict):
        return None
    if api == 'responses' and isinstance(document.get('response'), dict):
        document = document['response']
    return _from_usage(document.get('usage'), api)


class UsageLedger:
    """Thread-safe per-agent totals, persisted as an append-only JSONL log."""

    def __init__(self, path=None):
        self.path = path or None
        self.lock = threading.Lock()
        self.totals = {}
        if self.path and os.path.exists(self.path):
            with open(self.path, encoding='utf-8') as stream:
                for line in stream:
                    try:
                        self._add(json.loads(line))
                    except (ValueError, KeyError, TypeError):
                        continue

    def _add(self, record):
        agent = self.totals.setdefault(record['agent'], dict(
            {'requests': 0, 'errors': 0, 'without_usage': 0, 'last_request_at': None},
            **{field: 0 for field in USAGE_FIELDS}))
        agent['requests'] += 1
        if record.get('status', 0) >= 400:
            agent['errors'] += 1
        usage = record.get('usage')
        if usage:
            for field in USAGE_FIELDS:
                agent[field] += _number(usage.get(field))
        elif record.get('status', 0) < 400:
            agent['without_usage'] += 1
        agent['last_request_at'] = record.get('ts')

    def record(self, agent, path, status, model, usage, seconds=None):
        entry = {'ts': round(time.time(), 3), 'agent': agent, 'path': path.split('?', 1)[0],
                 'status': status, 'model': model, 'usage': usage}
        if seconds is not None:
            entry['seconds'] = round(seconds, 3)        # how long the call took, to `ts`
        with self.lock:
            self._add(entry)
            if self.path:
                # Accounting must never break forwarding; totals stay in memory.
                try:
                    os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
                    with open(self.path, 'a', encoding='utf-8') as stream:
                        stream.write(json.dumps(entry, separators=(',', ':')) + '\n')
                except OSError as error:
                    print(f'[usage] could not append to {self.path}: {error}', flush=True)
        return entry

    def budget_tokens(self):
        # The token budget counts the team's input (cached included) and output tokens, not the final
        # evaluation's.
        with self.lock:
            return sum(v['input_tokens'] + v['output_tokens'] for name, v in self.totals.items()
                       if name != FINAL_LABEL)

    def snapshot(self):
        with self.lock:
            agents = {name: dict(values) for name, values in self.totals.items()}
        team = {field: sum(values[field] for values in agents.values())
                for field in ('requests', 'errors', 'without_usage', *USAGE_FIELDS)}
        return {'agents': agents, 'team': team}
