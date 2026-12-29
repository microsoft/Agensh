"""How a team's Copilot reaches a model provider of the user's own: where that gains something, through
core/proxy/model_proxy.py, which the run starts on this host, as a benchmark's team reaches its gateway.

Copilot sends its system prompt in the field `instructions` of a Responses request. A gateway may put that field behind the
conversation, where no cache of prefixes holds it, and bill it anew with every call: the proxy sends it as the first
message of the input. Whether the provider does is tried, with the same long prompt twice. And Copilot takes every model
of such a provider for one that sees no pictures, unless it is told: the provider is asked, with a small one. What it
answered clearly is kept for a week (<home>/model-routes.json).

A provider that needs neither is left as it is, and so is one that the run does not know how to stand in for (another wire
format, WebSockets, headers of the user's own, a command that prints the key), or that does not answer through the proxy: the
workers then reach it as the user's own sessions do. A benchmark's team has such a proxy already (`behind_proxy`): there the
provider is asked about pictures alone. The other harnesses send their system prompt first, and Pi's workers ask about
pictures themselves (core/agent/pi/team.mjs).

    find(harness, model, environ)   the provider of a run's model in the user's configuration, or why it is left alone
    ModelRoute                      the proxy: `check` asks the provider and says what is gained, `service` runs, `worker` is
                                    what a worker is told (core/agent/copilot/config.py)

The user's key stays where it is and in the proxy's memory. A worker has one of the run's instead, which the proxy takes from
this run alone.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import tempfile
import time
from typing import Any
from urllib.parse import urlsplit

from . import paths
from .paths import CORE
from .util import OWN_PYTHON, Failure, Service, free_port, log, read_json, write_json

PROXY = CORE / 'proxy/model_proxy.py'
ASK_SECONDS = 180
KEPT_SECONDS = 7 * 24 * 3600
# How long the system prompt is that is sent twice, in words, and what counts as found in the cache: caches hold prefixes of
# some thousand tokens and more.
WORDS, CACHED = 4000, 1000
# A red square, 64 pixels wide.
PICTURE = ('iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAS0lEQVR42u3PQQkAAAgAsetfWiP4FgYrsKZeS0BAQEBAQEBAQEBA'
           'QEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEDgsqnc8OJg6Ln3AAAAAElFTkSuQmCC')


def find(harness: str, model: str | None, environ: dict[str, str]) -> tuple[dict | None, str]:
    """The provider of the run's `model` as (its record, ''), or (None, why the workers reach it as it is). The record:
    `name`, `url`, `key`, the `model` as the provider knows it, whether it takes `pictures` (None: not said), the
    `limits` that the user's configuration gives the model, and whether it is asked in Anthropic's `messages`, whose key is sent as `x-api-key` where it is one (`style`)."""
    if harness != 'copilot':
        return None, f'{harness} needs nothing else'
    try:
        return of_copilot(model, environ, Path(environ.get('HOME') or Path.home()))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return None, f'the configuration of its provider was not understood ({type(error).__name__}: {error})'


def usable(url: Any) -> bool:
    address = urlsplit(url) if isinstance(url, str) else None
    return bool(address and address.scheme in ('http', 'https') and address.hostname and not address.query and not address.username)


def of_copilot(model: str | None, environ: dict[str, str], home: Path) -> tuple[dict | None, str]:
    if environ.get('COPILOT_PROVIDER_BASE_URL') and not environ.get('COPILOT_PROVIDERS_CONFIG'):
        # A provider that the environment gives (a benchmark's is one): it has no name.
        url, vision = environ['COPILOT_PROVIDER_BASE_URL'], environ.get('COPILOT_PROVIDER_VISION')
        key = environ.get('COPILOT_PROVIDER_BEARER_TOKEN') or environ.get('COPILOT_PROVIDER_API_KEY') or ''
        model = environ.get('COPILOT_PROVIDER_WIRE_MODEL') or model or environ.get('COPILOT_MODEL')
        messages = environ.get('COPILOT_PROVIDER_TYPE') == 'anthropic'
        if not model or not usable(url) or environ.get('COPILOT_PROVIDER_TYPE') not in (None, '', 'openai', 'anthropic') or environ.get('COPILOT_PROVIDER_HEADERS') or environ.get('COPILOT_PROVIDER_API_KEY_COMMAND') \
                or not messages and environ.get('COPILOT_PROVIDER_WIRE_API') != 'responses' \
                or (environ.get('COPILOT_PROVIDER_TRANSPORT') or 'http') != 'http':
            return None, 'the provider in the environment is set up in a way that is left as it is'
        return dict(name='', url=url, key=key, model=model, pictures=None if vision is None else vision == 'true', limits={},
                    messages=messages, style='x-api-key' if messages and not environ.get('COPILOT_PROVIDER_BEARER_TOKEN') else 'bearer'), ''
    path = Path(environ.get('COPILOT_PROVIDERS_CONFIG') or Path(environ.get('COPILOT_HOME') or home / '.copilot') / 'providers.json')
    name, _, identifier = (model or '').partition('/')
    if not identifier or not path.is_file():
        return None, 'the model is none of a provider of the user\'s own'
    held = json.loads(path.read_text(encoding='utf-8'))
    provider = next((one for one in held.get('providers') or [] if one.get('name') == name), None)
    if provider is None:
        return None, 'the model is none of a provider of the user\'s own'
    known = next((one for one in held.get('models') or [] if one.get('provider') == name and one.get('id') == identifier), {})
    if (provider.get('type') or 'openai') != 'openai' or provider.get('wireApi') != 'responses' or not usable(provider.get('baseUrl')) \
            or (provider.get('transport') or 'http') != 'http' or provider.get('headers') or provider.get('apiKeyCommand') \
            or known.get('systemMessage'):
        return None, f'the provider {name} is set up in a way that is left as it is'
    vision = ((known.get('capabilities') or {}).get('supports') or {}).get('vision')
    limits = {variable: str(known[field]) for field, variable in (
        ('modelId', 'COPILOT_PROVIDER_MODEL_ID'), ('maxPromptTokens', 'COPILOT_PROVIDER_MAX_PROMPT_TOKENS'),
        ('maxOutputTokens', 'COPILOT_PROVIDER_MAX_OUTPUT_TOKENS')) if known.get(field)}
    return dict(name=name, url=provider['baseUrl'], key=provider.get('bearerToken') or provider.get('apiKey') or '',
                model=known.get('wireModel') or identifier, pictures=vision if isinstance(vision, bool) else None, limits=limits,
                messages=False, style='bearer'), ''


def answered(answer: dict) -> bool:
    return isinstance(answer['status'], int) and 200 <= answer['status'] < 300


class ModelRoute:
    def __init__(self, provider: dict, environment: dict[str, str], log_file: Path, behind_proxy: bool = False):
        self.provider, self.behind_proxy = provider, behind_proxy
        address = urlsplit(provider['url'])
        self.path = address.path.rstrip('/')
        self.secret, port = secrets.token_hex(16), free_port()
        self.url = f'http://127.0.0.1:{port}{self.path}'
        self.pictures: bool | None = provider['pictures']
        self.needed = False             # whether the proxy is to run
        self.keep = environment.get('UPSTREAM_KEEP_INSTRUCTIONS', '').lower() in ('1', 'true', 'yes')
        # (Without what the user's environment may hold for a proxy of their own.)
        self.environment = {name: value for name, value in environment.items() if not name.startswith(('UPSTREAM', 'LISTEN_'))}
        self.environment.update(UPSTREAM=f'{address.scheme}://{address.netloc}', LISTEN_HOST='127.0.0.1', LISTEN_PORT=str(port),
                                UPSTREAM_AGENT_HARNESS='copilot', UPSTREAM_AUTH_TOKEN=provider['key'], UPSTREAM_AUTH_STYLE=provider['style'],
                                UPSTREAM_CLIENT_KEY=self.secret)
        self.service = Service('the way to the model provider', [*OWN_PYTHON, PROXY], self.environment, log_file)

    def ask(self, picture: bool = False, instructions: str = 'You answer in one word.', **settings: str) -> dict:
        """One short call through a proxy as the run's will be, but for the `settings`: how the provider answered it
        (`status`, `said`), and the tokens it found in its cache (`cached`)."""
        words, schema = 'Reply with the word READY.', dict(type='object', properties=dict(path=dict(type='string')))
        tool = dict(name='read_file', description='Read a file')
        if self.provider['messages']:
            path, body = '/v1/messages', dict(
                model=self.provider['model'], max_tokens=2000, tools=[dict(tool, input_schema=schema)],
                messages=[dict(role='user', content=[dict(type='text', text=words), *(dict(type='image', source=dict(
                    type='base64', media_type='image/png', data=PICTURE)) for _ in range(picture))])])
        else:
            path, body = '/responses', dict(
                model=self.provider['model'], max_output_tokens=2000, instructions=instructions,
                tools=[dict(tool, type='function', parameters=schema)],
                input=[dict(role='user', content=[dict(type='input_text', text=words), *(dict(
                    type='input_image', image_url=f'data:image/png;base64,{PICTURE}') for _ in range(picture))])])
        with tempfile.TemporaryDirectory(prefix='agensh-ask-') as directory:
            ledger = Path(directory) / 'usage.jsonl'
            try:
                done = subprocess.run([*map(str, OWN_PYTHON), str(PROXY), '--ask', self.path + path, json.dumps(body)],
                                      env=dict(self.environment, UPSTREAM_USAGE_LOG=str(ledger), **settings), capture_output=True,
                                      text=True, timeout=ASK_SECONDS)
                answer = json.loads(done.stdout.splitlines()[-1])
                usage = json.loads(ledger.read_text().splitlines()[-1]).get('usage') or {}
            except (OSError, ValueError, IndexError, subprocess.TimeoutExpired) as error:
                return dict(status=None, said=f'{type(error).__name__}: {error}'[:300], cached=0)
        return dict(answer, cached=usage.get('cached_input_tokens') or 0)

    def caches_the_field(self) -> bool | None:
        """Whether the provider holds a system prompt in its cache where the harness sends it: one that is new to it, sent
        twice. None when it did not answer."""
        prompt = f'{secrets.token_hex(8)} You answer in one word. What follows means nothing. ' + 'one two three four five ' * (WORDS // 5)
        answers = [self.ask(instructions=prompt, UPSTREAM_KEEP_INSTRUCTIONS='1') for _ in range(2)]
        return answers[1]['cached'] >= CACHED if all(map(answered, answers)) else None

    def takes_pictures(self) -> bool | None:
        """Whether the model takes a picture; None when the provider's answer is no word on it (too many calls, say), which
        is waited out for a while."""
        for wait in (5, 20, 0):
            answer = self.ask(picture=True)
            if answer['status'] not in (None, 408, 429):
                break
            time.sleep(wait)
        if not answered(answer):
            log(f'{self.provider["model"]} is used without pictures (status {answer["status"]}): {answer["said"][:200]}')
        return answered(answer) if answer['status'] in range(200, 500) and answer['status'] not in (401, 403, 408, 429) else None

    def check(self) -> list[str]:
        """What the workers gain by this way, in words; nothing: they are to reach the provider without it. A Failure when it
        gives no answer through the proxy."""
        if self.behind_proxy:
            self.pictures = self.takes_pictures() if self.pictures is None else self.pictures
            return ['it is sent pictures'] if self.pictures else []
        answer = self.ask()
        if not answered(answer):
            raise Failure(f'the provider {self.provider["name"]} did not answer through it (status {answer["status"]}): {answer["said"][:300]}')
        file, asked = paths.home() / 'model-routes.json', self.provider['pictures'] is None
        name = hashlib.sha256(f'{self.provider["url"]} {self.provider["model"]}'.encode()).hexdigest()[:24]
        held = read_json(file)
        held = held if isinstance(held, dict) else {}
        known = held.get(name) or {}
        if time.time() - (known.get('at') or 0) > KEPT_SECONDS:
            known = {}
        with ThreadPoolExecutor(2) as pool:
            cached = pool.submit(self.caches_the_field) if 'cached' not in known and not self.provider['messages'] else None
            pictures = pool.submit(self.takes_pictures) if asked and 'pictures' not in known else None
        if cached or pictures:
            told = dict(cached=cached and cached.result(), pictures=pictures and pictures.result())
            known = dict(known, at=known.get('at') or int(time.time()), **{key: value for key, value in told.items() if value is not None})
            write_json(file, dict(held, **{name: known}), 0o600)
        if asked:
            self.pictures = bool(known.get('pictures'))
        moved, seen = known.get('cached') is False and not self.keep, asked and self.pictures
        if not moved:
            self.service.env['UPSTREAM_KEEP_INSTRUCTIONS'] = '1'
        # Copilot is told of pictures only for a provider that its environment gives: one of its providers file is given there
        # as the proxy, which has the key.
        self.needed = moved or bool(seen and self.provider['name'])
        return [*(['its cache holds the system prompt'] if moved else []), *(['it is sent pictures'] if seen else [])]

    def worker(self, slot: str) -> str:
        """What a worker's harness is told (core/agent/copilot/config.py)."""
        return json.dumps(dict(provider=self.provider['name'], pictures=self.pictures, limits=self.provider['limits'],
                               model=self.provider['model'], url=self.url, key=f'local-proxy-{slot}.{self.secret}') if self.needed
                          else dict(provider=self.provider['name'], pictures=self.pictures))
