#!/usr/bin/env python3
# The model proxy: a team's workers reach the model gateway (UPSTREAM) only through it.
# - Credential. The workers' local placeholder key is replaced by the gateway's
#   (UPSTREAM_AUTH_TOKEN), which never enters the team's container. Where the proxy has a key
#   of its run (UPSTREAM_CLIENT_KEY), a request is forwarded only when its placeholder key
#   carries it (`local-proxy-<agent>.<key>`): the proxy is also on a network that reaches the
#   gateway, and whoever else is there must not call the gateway with the credential it holds.
#   Only an absolute path is
#   accepted as a request target, and a redirect is followed only within UPSTREAM's origin, so
#   the credential is sent to UPSTREAM and nowhere else. Only the endpoints a harness calls are
#   forwarded (POST to a model endpoint or Messages' token count, GET of the model list); any
#   other request is refused.
# - Request limits. Output-token and tool-output caps, the model and effort that Messages
#   requests carry, declarations of tools that ask a human, and Codex Code Mode defaults;
#   `metadata` is removed, and Responses reasoning replay too when UPSTREAM_STRIP_REASONING is
#   set. The output limit of Messages requests can be raised above the client's own cap.
#   Requests under /raw, where the proxy has that route, are forwarded unchanged apart from the
#   credential and the encoding asked for (always none, so that every answer can be metered).
# - Usage ledger. Per-agent token totals (GET /usage, UPSTREAM_USAGE_LOG) and the team's
#   token budget (UPSTREAM_MAX_MODEL_TOKENS).
# - Delivery. Event-stream responses are streamed as they arrive, merging and pacing bursts
#   so Copilot's event stream does not overflow; other responses are buffered. Selected
#   transient failures are retried, only before anything is forwarded.
# The usage the gateway reports for each call, including failed ones, is logged in whole,
# time-stamped lines with each stream's timing, so stalls can be timed: Messages calls as
# "usage", Responses calls as "usage-responses" (their input count includes cached tokens).

import datetime, gzip, http.client, http.server, json, os, re, secrets, sys, threading, time, urllib.error, urllib.parse, urllib.request, zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from code_mode_limits import (
    CodeModeSSETransformer,
    advertise_defaults,
    has_code_mode_tools,
    limit_tool_outputs,
    response_defaults,
)
from usage_meter import (FINAL_LABEL, UsageLedger, agent_identity, is_model_path, normalize_usage, parse_usage,
                         proxy_keys, run_secret)

UPSTREAM = os.environ.get("UPSTREAM", "").strip()
if not UPSTREAM:
    sys.exit("FATAL: UPSTREAM is not set (the LLM endpoint to forward to)")
try:
    _upstream_parts = urllib.parse.urlsplit(UPSTREAM)
    _upstream_ok = _upstream_parts.scheme in ("http", "https") and bool(_upstream_parts.hostname)
except ValueError:
    _upstream_ok = False
if not _upstream_ok:
    sys.exit("FATAL: UPSTREAM must be an http:// or https:// URL with a host")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "4180"))
LISTEN_HOST = os.environ.get("LISTEN_HOST", "127.0.0.1")
UPSTREAM_AUTH_TOKEN = os.environ.get("UPSTREAM_AUTH_TOKEN", "").strip()
UPSTREAM_AUTH_STYLE = os.environ.get("UPSTREAM_AUTH_STYLE", "bearer").strip().lower()
# The key of the run this proxy serves: a request without it is not the run's, and is not forwarded.
CLIENT_KEY = os.environ.get("UPSTREAM_CLIENT_KEY", "").strip()
UPSTREAM_DISABLED_TOOLS = frozenset(name.strip() for name in os.environ.get("UPSTREAM_DISABLED_TOOLS", "").split(",") if name.strip())
MAX_OUTPUT_TOKENS = int(os.environ.get('UPSTREAM_MAX_OUTPUT_TOKENS', '0') or '0')
ANTHROPIC_MODEL = os.environ.get('UPSTREAM_ANTHROPIC_MODEL', '')
# Per-role models: "agent=model,..." sends those agents' model requests to their model.
AGENT_MODELS = dict(item.split('=', 1) for item in os.environ.get('UPSTREAM_AGENT_MODELS', '').split(',')
                    if '=' in item)
ANTHROPIC_EFFORT = os.environ.get('UPSTREAM_ANTHROPIC_EFFORT', '')
TOOL_OUTPUT_BYTES = int(os.environ.get('UPSTREAM_TOOL_OUTPUT_BYTES', '0') or '0')
_RAW_CODE_MODE_OUTPUT_TOKENS = int(os.environ.get('UPSTREAM_CODE_MODE_OUTPUT_TOKENS', '0') or '0')
CODE_MODE_OUTPUT_TOKENS = (
    _RAW_CODE_MODE_OUTPUT_TOKENS
    if _RAW_CODE_MODE_OUTPUT_TOKENS > 0
    else (max(1, TOOL_OUTPUT_BYTES // 4) if TOOL_OUTPUT_BYTES > 0 else 0)
)
AGENT_HARNESS = os.environ.get('UPSTREAM_AGENT_HARNESS', '')
RESPONSE_VERBOSITY = os.environ.get('UPSTREAM_RESPONSE_VERBOSITY', '')
# A Responses request's system prompt goes to the gateway as its first message (system_prompt_first), unless this is set.
KEEP_INSTRUCTIONS = os.environ.get('UPSTREAM_KEEP_INSTRUCTIONS', '').strip().lower() in ('1', 'true', 'yes')
STRIP_REASONING = os.environ.get('UPSTREAM_STRIP_REASONING', '').strip().lower() in ('1', 'true', 'yes')
REQUEST_TIMEOUT_SECONDS = float(os.environ.get('UPSTREAM_REQUEST_TIMEOUT_SECONDS', '600'))
CONNECT_TIMEOUT_SECONDS = float(os.environ.get('UPSTREAM_CONNECT_TIMEOUT_SECONDS', '15'))
LEDGER = UsageLedger(os.environ.get('UPSTREAM_USAGE_LOG', '').strip() or None)
# Team token budget (input + output); 0 means unlimited. At the limit model requests
# are refused, and the token_budget skill ends the run.
MAX_MODEL_TOKENS = int(os.environ.get('UPSTREAM_MAX_MODEL_TOKENS', '0') or 0)
# Requests under /raw (for example a project's own experiment code) are forwarded
# unchanged apart from the credential: no harness rewriting of request or response.
# They are still metered (as `project` unless they carry a worker label) and budgeted.
RAW_PREFIX = '/raw'
# Only a proxy started with UPSTREAM_RAW_ROUTES has the /raw routes.
RAW_ROUTES = os.environ.get('UPSTREAM_RAW_ROUTES', '').strip().lower() in ('1', 'true', 'yes')
# The final evaluation's own route: also unmodified. While the driver has opened it, its
# requests are labelled final-evaluation and are outside the token budget (workers are stopped
# by then and cannot write this file, which lives in the proxy's usage volume). At any other
# time it is /raw under another name: labelled, counted and budgeted like the team's requests.
FINAL_PREFIX = '/raw-final'
FINAL_OPEN_FILE = os.environ.get('UPSTREAM_FINAL_OPEN_FILE', '/data/usage/final-evaluation.open')
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "te", "trailer",
              "transfer-encoding", "upgrade", "content-length"}
# A slow gateway can release a whole answer at once: tens of thousands of deltas in
# a burst. Copilot then drops its ACP event stream ("lagged and lost N event(s)") and
# the turn is lost. After an initial burst allowance, forward at most this many
# server-sent events per second; a stream arriving at model speed is never delayed.
SSE_EVENTS_PER_SECOND = float(os.environ.get("SSE_EVENTS_PER_SECOND", "2000"))
SSE_EVENT_BURST = int(os.environ.get("SSE_EVENT_BURST", "500"))
SSE_EVENT_END = re.compile(rb"\r?\n\r?\n")
# An event is held until it is complete, up to this size; a larger one is forwarded in pieces.
SSE_MAX_PENDING = 1 << 20
# Copilot sends max_tokens=48000 (32000 before) on Anthropic Messages requests whatever it is told,
# and a long thinking call that reaches it ends the turn with nothing but thinking.
# When set, raise max_tokens to this value. If the upstream rejects the raised limit
# with a 400 that names max_tokens, the request is resent with the client's own value.
MESSAGES_MAX_TOKENS = int(os.environ.get("MESSAGES_MAX_TOKENS", "0"))
# Requests are served on concurrent threads: write each log line whole, in one call.
_LOG_LOCK = threading.Lock()


def log(message):
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
    with _LOG_LOCK:
        sys.stdout.write(stamp.replace("+00:00", "Z") + " " + message + "\n")
        sys.stdout.flush()


# Copilot turns every streamed delta into an event on an internal channel that holds
# about a thousand. Thinking fragments arriving together in one burst overflow it, and
# the turn is lost. Merging consecutive fragments of one content block that are already
# here costs no latency and loses nothing: Copilot concatenates them anyway.
MERGEABLE_DELTAS = {"thinking_delta": "thinking", "text_delta": "text", "input_json_delta": "partial_json"}


def _mergeable(raw):
    if not raw.startswith(b"event: content_block_delta"):
        return None
    try:
        lines = [line.rstrip("\r") for line in raw.decode().rstrip("\r\n").split("\n")]
        if len(lines) != 2 or not lines[1].startswith("data: "):
            return None
        value = json.loads(lines[1][6:])
        if value.get("type") == "content_block_delta" and value["delta"]["type"] in MERGEABLE_DELTAS:
            return value
    except (UnicodeDecodeError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None


def coalesce(batch):
    """Merge runs of same-block text, thinking or tool-input deltas into one event each."""
    out, run, parts = [], None, []

    def flush():
        if run is not None:
            field = MERGEABLE_DELTAS[run["delta"]["type"]]
            run["delta"][field] = "".join(parts)
            out.append(b"event: content_block_delta\ndata: " + json.dumps(run).encode() + b"\n\n")

    for raw in batch:
        value = _mergeable(raw)
        if (value is not None and run is not None and value["index"] == run["index"]
                and value["delta"]["type"] == run["delta"]["type"]):
            parts.append(value["delta"][MERGEABLE_DELTAS[value["delta"]["type"]]])
            continue
        flush()
        run, parts = None, []
        if value is None:
            out.append(raw)
        else:
            run, parts = value, [value["delta"][MERGEABLE_DELTAS[value["delta"]["type"]]]]
    flush()
    return out


# A call whose stream fails part-way is retried by Copilot, which records usage only
# for the retry. Log what the gateway reported for every streamed call, keyed by its
# message id, so cost accounting can include calls the client never recorded.
USAGE_EVENTS = (b"event: message_start", b"event: message_delta", b"event: message_stop", b"event: error")
# The Responses API reports a call's usage once, in the event that ends the answer. Its
# input count includes the tokens read from cache, unlike a Messages count, so these calls
# are logged under their own word (usage-responses), whether streamed or held back whole.
RESPONSES_FINAL = ("response.completed", "response.incomplete", "response.failed")


def _event_data(raw):
    """The JSON value of an event's data lines, else None."""
    data = b"\n".join(line[5:].lstrip() for line in raw.split(b"\n") if line.startswith(b"data:"))
    if not data or data.strip() == b"[DONE]":
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


MESSAGES_TYPES = ("message_start", "message_delta", "message_stop", "error")


def account(call, raw):
    """Track one streamed call's message id, reported usage and ending from an event."""
    messages = raw.startswith(USAGE_EVENTS)
    value = None
    if not messages and b'"type"' in raw[:400] and any(name.encode() in raw[:400] for name in MESSAGES_TYPES):
        # A data-only event (no `event:` line) of a Messages stream.
        value = _event_data(raw)
        messages = isinstance(value, dict) and value.get("type") in MESSAGES_TYPES
    if not messages:
        head = raw[:400]
        if any(name.encode() in head for name in RESPONSES_FINAL):
            final = responses_usage(raw, "text/event-stream")
            if final:
                call["id"], call["ended"], call["usage"] = final
                call["api"] = "responses"
            return
        if b'"usage"' in raw:
            for line in raw.splitlines():
                if not line.startswith(b'data:'):
                    continue
                payload_raw = line[5:].strip()
                if not payload_raw or payload_raw == b'[DONE]':
                    continue
                try:
                    value = json.loads(payload_raw)
                except ValueError:
                    continue
                if isinstance(value, dict) and isinstance(value.get('usage'), dict):
                    call["usage"] = value["usage"]
                    call["api"] = "chat"
                    if value.get("id"):
                        call["id"] = value["id"]
        return
    try:
        value = value if value is not None else _event_data(raw)
        kind = value["type"]
        if kind == "message_start":
            call["id"] = value["message"]["id"]
            call["usage"].update(value["message"].get("usage") or {})
        elif kind == "message_delta":
            # Deltas carry cumulative counts; a zero does not undo what the start reported.
            call["usage"].update({k: v for k, v in (value.get("usage") or {}).items()
                                  if v is not None and (v != 0 or k not in call["usage"])})
        elif kind == "message_stop":
            call["ended"] = "message_stop"
        elif kind == "error":
            call["ended"] = "error:" + str((value.get("error") or {}).get("type"))
    except (IndexError, ValueError, KeyError, TypeError, AttributeError):
        pass


def responses_usage(body, content_type):
    """What a Responses answer reports at its end: (response id, how it ended, usage), else None."""
    try:
        if "text/event-stream" in content_type:
            for event in reversed(SSE_EVENT_END.split(body)):
                if b"response." not in event[:400]:
                    continue
                data = b"\n".join(line[5:].lstrip() for line in event.splitlines() if line.startswith(b"data:"))
                value = json.loads(data)
                if value.get("type") in RESPONSES_FINAL:
                    response = value.get("response") or {}
                    return response.get("id"), value["type"], response.get("usage") or {}
        elif "json" in content_type:
            value = json.loads(body)
            if isinstance(value, dict) and isinstance(value.get("usage"), dict):
                return value.get("id"), "response." + str(value.get("status") or "completed"), value["usage"]
    except (ValueError, TypeError, AttributeError):
        pass
    return None


# The event that ends a Responses answer repeats the whole answer and so can exceed
# SSE_MAX_PENDING. Quotes inside a JSON string are escaped, so these match keys of the event
# itself, never text of the answer.
SPLIT_USAGE = re.compile(rb'"usage"\s*:\s*(?=\{)')
SPLIT_RESPONSE_ID = re.compile(rb'"response"\s*:\s*\{[^{}]*?"id"\s*:\s*"([^"\\]*)"')


class SplitEvent:
    """What is kept of an event forwarded in pieces: its start, which names the event and the
    response, and the last usage object in it."""
    SPAN = 4096  # longer than a usage object, and than the event's start up to the response's id

    def __init__(self):
        self.head, self.carry, self.usage = b'', b'', None

    def add(self, piece):
        if len(self.head) < self.SPAN:
            self.head += piece[:self.SPAN - len(self.head)]
        # A usage object cut by the end of one piece is whole in the next window.
        window = self.carry + piece
        for match in SPLIT_USAGE.finditer(window):
            text = window[match.end():match.end() + self.SPAN].decode('utf-8', errors='replace')
            try:
                usage, _ = json.JSONDecoder().raw_decode(text)
            except ValueError:
                continue
            if isinstance(usage, dict) and ('input_tokens' in usage or 'output_tokens' in usage):
                self.usage = usage
        self.carry = window[-self.SPAN:]


def account_split(call, split):
    """Track a Responses call's id, reported usage and ending from its last event, forwarded in pieces."""
    kind = next((name for name in RESPONSES_FINAL if name.encode() in split.head[:400]), None)
    if kind is None:
        return
    identifier = SPLIT_RESPONSE_ID.search(split.head)
    call["id"] = identifier[1].decode('utf-8', errors='replace') if identifier else None
    call["ended"], call["usage"], call["api"] = kind, split.usage or {}, "responses"


def limit_anthropic_tool_outputs(payload, budget):
    """Bound UTF-8 text per tool result while preserving image and error fields."""
    changed = False
    notice = "\n[Tool output truncated to the configured byte budget.]"
    def bounded(text, allowance):
        raw = text.encode('utf-8', 'replace')       # (half a character, which JSON can hold)
        if len(raw) <= allowance:
            return text
        if allowance <= 0:
            return ''
        marker = notice if allowance >= len(notice.encode()) else '.'
        prefix = raw[:max(0, allowance - len(marker.encode()))].decode('utf-8', errors='ignore')
        return prefix + marker
    for message in payload.get('messages', []):
        if not isinstance(message, dict) or not isinstance(message.get('content'), list):
            continue
        for block in message['content']:
            if not isinstance(block, dict) or block.get('type') != 'tool_result':
                continue
            result = block.get('content')
            if isinstance(result, str):
                limited = bounded(result, budget)
                if limited != result:
                    block['content'] = limited
                    changed = True
            elif isinstance(result, list):
                remaining = budget
                limited = []
                for part in result:
                    if isinstance(part, dict) and part.get('type') == 'text':
                        if remaining == 0 and part.get('text'):
                            changed = True
                            continue
                        text = part.get('text', '')
                        value = bounded(text, remaining)
                        remaining = max(0, remaining - len(value.encode()))
                        if value != text:
                            part = {**part, 'text': value}
                            changed = True
                    limited.append(part)
                block['content'] = limited
    return changed


def model_request_metadata(payload):
    """Record effective request settings without prompts, tool data or credentials."""
    reasoning = payload.get('reasoning') or payload.get('output_config')
    text_options = payload.get('text')
    inputs = payload.get('input', payload.get('messages'))
    tools = payload.get('tools')
    tool_count = len(tools) if isinstance(tools, list) else 0
    if isinstance(inputs, list):
        tool_count += sum(len(item['tools']) for item in inputs if isinstance(item, dict)
                          and item.get('type') == 'additional_tools' and isinstance(item.get('tools'), list))
    return {'model': payload.get('model'),
            'reasoning_effort': reasoning.get('effort') if isinstance(reasoning, dict)
                                else payload.get('reasoning_effort'),
            'max_output_tokens': payload.get('max_output_tokens', payload.get('max_tokens')),
            'verbosity': text_options.get('verbosity') if isinstance(text_options, dict) else None,
            'tool_count': tool_count,
            'input_items': len(inputs) if isinstance(inputs, list) else None,
            'reasoning_items': sum(1 for item in inputs if isinstance(item, dict)
                                   and item.get('type') == 'reasoning') if isinstance(inputs, list) else None}


def filter_tool_declarations(payload, disabled):
    """Hide unsupported frontend tools in standard and Responses Lite declarations."""
    if not disabled:
        return False

    def filtered(tools, namespace=""):
        output = []
        changed = False
        for tool in tools:
            if not isinstance(tool, dict):
                output.append(tool)
                continue
            name = tool.get("name") or (tool.get("function") or {}).get("name", "")
            qualified = namespace + "." + name if namespace else name
            if qualified in disabled:
                changed = True
                continue
            if tool.get("type") == "namespace" and isinstance(tool.get("tools"), list):
                nested, nested_changed = filtered(tool["tools"], qualified)
                if nested_changed:
                    changed = True
                    if not nested:
                        continue
                    tool = dict(tool, tools=nested)
            output.append(tool)
        return output, changed

    changed = False
    if isinstance(payload.get("tools"), list):
        tools, modified = filtered(payload["tools"])
        if modified:
            payload["tools"] = tools
            changed = True
    if isinstance(payload.get("input"), list):
        for item in payload["input"]:
            if isinstance(item, dict) and item.get("type") == "additional_tools" and isinstance(item.get("tools"), list):
                tools, modified = filtered(item["tools"])
                if modified:
                    item["tools"] = tools
                    changed = True
    return changed


def filter_disabled_tool_guidance(payload, disabled):
    """Clean pinned harness guidance for question tools hidden by this proxy.

    Only recognized harness text in system/developer instructions is changed.
    User messages, assistant messages and tool results are preserved.
    """
    if not disabled:
        return False

    def hidden(name):
        return name in disabled or "functions." + name in disabled

    def clean(text):
        if hidden("request_user_input_async"):
            paragraphs = text.split("\n\n")
            for index, paragraph in enumerate(paragraphs):
                if paragraph.startswith("When available, you can use the `functions.request_user_input_async` tool"):
                    paragraphs[index] = (
                        "This worker runs unattended. Continue using the task instructions and available tools; "
                        "resolve optional preferences with reasonable assumptions within the task scope."
                    )
            text = "\n\n".join(paragraphs)
        if hidden("request_user_input"):
            start = text.find("## request_user_input availability")
            end = text.find("</collaboration_mode>", start) if start >= 0 else -1
            if start >= 0 and end >= 0 and "<collaboration_mode>" in text[:start]:
                text = text[:start].rstrip() + "\n" + text[end:]
        return text

    changed = False
    if isinstance(payload.get("instructions"), str):
        previous = payload["instructions"]
        payload["instructions"] = clean(previous)
        changed |= payload["instructions"] != previous
    for field in ("input", "messages"):
        items = payload.get(field)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("role") not in ("system", "developer"):
                continue
            content = item.get("content")
            if isinstance(content, str):
                updated = clean(content)
                if updated != content:
                    item["content"] = updated
                    changed = True
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        previous = part["text"]
                        part["text"] = clean(previous)
                        changed |= part["text"] != previous
    return changed


def system_prompt_first(payload):
    """Put a Responses request's `instructions` at the head of its input, as a developer message: the same text in the
    same place, for the API has them stand before the input. A gateway may put the field behind the conversation instead,
    where no cache of prefixes can hold it, and bill the system prompt anew with every call of a session."""
    text, items = payload.get('instructions'), payload.get('input')
    if not isinstance(text, str) or not text or payload.get('previous_response_id'):
        return False
    if isinstance(items, str):
        items = [dict(type='message', role='user', content=[dict(type='input_text', text=items)])]
    if not isinstance(items, list):
        return False
    payload['input'] = [dict(type='message', role='developer', content=[dict(type='input_text', text=text)]), *items]
    del payload['instructions']
    return True


def read_with_timeout(response, timeout_seconds, message='model request idle timeout exceeded'):
    """Read the next upstream chunk with a bounded socket timeout."""
    if timeout_seconds <= 0:
        raise TimeoutError(message)
    stream = getattr(response, 'fp', None)
    for _ in range(3):
        sock = getattr(getattr(stream, 'raw', None), '_sock', None)
        if sock is not None:
            sock.settimeout(timeout_seconds)
            break
        stream = getattr(stream, 'fp', None)
    return response.read1(65536)


def read_upstream_response(response, deadline):
    chunks = []
    while chunk := read_with_timeout(response, deadline - time.monotonic(), 'model request deadline exceeded'):
        chunks.append(chunk)
    body = b''.join(chunks)
    # An answer whose connection ended before its Content-Length is not relayed as a whole one.
    target = response if isinstance(response, http.client.HTTPResponse) else getattr(response, 'fp', None)
    missing = getattr(target, 'length', None) if isinstance(target, http.client.HTTPResponse) else None
    if isinstance(missing, int) and missing > 0:
        raise http.client.IncompleteRead(body, missing)
    return body


def decoded(body, encoding):
    """A body as its Content-Encoding (gzip, or none) says, else None."""
    encoding = (encoding or '').strip().lower()
    if encoding in ('', 'identity'):
        return body
    if encoding == 'gzip':
        try:
            return gzip.decompress(body)
        except (OSError, EOFError):
            return None
    return None


class ConnectTimeoutError(TimeoutError):
    """Raised only when TCP/TLS connection setup times out before any HTTP request is sent."""


def _connect_with_timeout(conn, super_connect):
    saved_timeout = conn.timeout
    if CONNECT_TIMEOUT_SECONDS > 0:
        conn.timeout = min(CONNECT_TIMEOUT_SECONDS, saved_timeout) if saved_timeout is not None else CONNECT_TIMEOUT_SECONDS
    try:
        super_connect()
    except TimeoutError as exc:
        raise ConnectTimeoutError(str(exc) or 'upstream connect timed out') from exc
    finally:
        conn.timeout = saved_timeout
    if conn.sock is not None and saved_timeout is not None:
        conn.sock.settimeout(saved_timeout)


class _ConnectTimedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        _connect_with_timeout(self, super().connect)


class _ConnectTimedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        _connect_with_timeout(self, super().connect)


class _ConnectTimedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_ConnectTimedHTTPConnection, req)


class _ConnectTimedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_ConnectTimedHTTPSConnection, req, context=self._context)


def _origin(url):
    try:
        parts = urllib.parse.urlsplit(url)
        scheme = parts.scheme.lower()
        return scheme, (parts.hostname or '').lower(), parts.port or {'http': 80, 'https': 443}.get(scheme)
    except ValueError:
        return None


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within UPSTREAM's origin. urllib repeats the request's headers, the
    credential among them, to wherever a redirect points; any other redirect is the client's to see. So is one of
    a call with a body, which urllib would send on without it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.data is not None or _origin(newurl) is None or _origin(newurl) != _origin(UPSTREAM):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_UPSTREAM_OPENER = urllib.request.build_opener(_ConnectTimedHTTPHandler(), _ConnectTimedHTTPSHandler(),
                                               _SameOriginRedirects())


def open_upstream(req, timeout):
    return _UPSTREAM_OPENER.open(req, timeout=timeout)


def raised_limit():
    """The Messages output limit to raise to: MESSAGES_MAX_TOKENS, within UPSTREAM_MAX_OUTPUT_TOKENS."""
    return min(MESSAGES_MAX_TOKENS, MAX_OUTPUT_TOKENS) if MAX_OUTPUT_TOKENS > 0 else MESSAGES_MAX_TOKENS


def origin_form(target):
    """Whether a request target is an absolute path with an optional query (RFC 9112 origin-form).

    The upstream URL is UPSTREAM followed by the target, so any other target could complete
    another host's name or port (`.example.net/v1`, `:8080/v1`). Dot segments, written out or
    percent-encoded, could leave UPSTREAM's own path, and a fragment or a character outside
    visible ASCII would not be sent as it was received."""
    if not target.startswith('/') or target.startswith('//'):
        return False
    if any(not '!' <= character <= '~' or character in '\\#' for character in target):
        return False
    path = urllib.parse.unquote(target.split('?', 1)[0], encoding='latin-1')
    return not any(segment in ('.', '..') for segment in re.split(r'[/\\]', path))


# What a harness calls: POST to a model endpoint, Messages' token count, and GET of the model list.
# A /raw request (a project's own code) may also ask for embeddings.
COUNT_TOKENS = '/messages/count_tokens'
MODEL_LIST = re.compile(r'/models(/[A-Za-z0-9._:@+-]+)?$')


def forwarded_endpoint(method, target, raw=False):
    """'model' for a model call, 'other' for another endpoint the proxy forwards, else None. The path
    must be one a gateway reads as it is: no percent-encoding, no empty segment."""
    path = target.split('?', 1)[0].rstrip('/')
    if '%' in path or '//' in path or ';' in path:
        return None
    if method == 'POST':
        if is_model_path(path) or (raw and path.endswith('/embeddings')):
            return 'model'
        if path.endswith(COUNT_TOKENS):
            return 'other'
        return None
    if method == 'GET' and MODEL_LIST.search(path):
        return 'other'
    return None


def read_chunked(stream):
    """A chunked body, decoded; None when its framing is broken or it ends early."""
    chunks = []
    while True:
        line = stream.readline(1024)
        if not line.endswith(b'\n'):
            return None
        try:
            size = int(line.split(b';', 1)[0].strip(), 16)
        except ValueError:
            return None
        if size < 0:
            return None
        if size == 0:
            while True:
                trailer = stream.readline(8192)
                if not trailer.endswith(b'\n'):
                    return None
                if not trailer.strip():
                    return b''.join(chunks)
        data = stream.read(size)
        if len(data) != size or stream.readline(3).strip():
            return None
        chunks.append(data)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):    self._proxy()
    def do_GET(self):     self._proxy()
    def log_message(self, fmt, *args):
        pass

    def _write_chunk(self, data):
        if not data:
            return
        self.wfile.write(f"{len(data):x}\r\n".encode("ascii") + data + b"\r\n")
        self.wfile.flush()

    def _refuse(self, status, kind, message):
        """Answer a request that is not forwarded, then close the connection."""
        refusal = json.dumps({'error': {'type': kind, 'message': message}}).encode()
        self.close_connection = True
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(refusal)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(refusal)

    def _send_head(self, status, headers, skip=HOP_BY_HOP):
        """The status line and headers of a relayed answer. Its Server and Date are the gateway's,
        so this server's own are not sent beside them."""
        self.send_response_only(status)
        if not any(key.lower() == 'date' for key, _ in headers):
            self.send_header('Date', self.date_time_string())
        for key, value in headers:
            if key.lower() not in skip:
                self.send_header(key, value)

    def _stream_response(self, response, rid, sent, headers_at, code_mode_tokens=0,
                         metered=False, agent='unlabelled', request_model=None, raw=False):
        self.close_connection = True
        written = events = received = 0
        recorded_in_try = False
        paced = 0.0
        call = dict(id=None, ended=None, usage={})
        transformer = CodeModeSSETransformer(code_mode_tokens) if code_mode_tokens > 0 else None
        upstream_headers = response.getheaders()
        gzipped = any(
            key.lower() == 'content-encoding' and 'gzip' in value.lower()
            for key, value in upstream_headers
        )
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS) if gzipped else None
        skip_headers = HOP_BY_HOP | (
            {'content-encoding', 'content-md5', 'digest', 'etag'} if (gzipped or transformer is not None) else set()
        )
        # Upstream timing from the request: headers, first body byte, and the longest
        # time spent waiting on the upstream for a chunk (pacing and writes excluded).
        first_byte, max_gap, waiting = None, 0.0, None

        def timing():
            return dict(ttfb=round(headers_at - sent, 3),
                        first_byte=None if first_byte is None else round(first_byte - sent, 3),
                        duration=round(time.monotonic() - sent, 3), max_gap=round(max_gap, 3))

        try:
            self._send_head(response.status, upstream_headers, skip_headers)
            # HTTP/1.1 chunked encoding lets clients distinguish clean EOF (0\r\n\r\n)
            # from a premature upstream disconnect, while Connection: close keeps
            # socket lifecycle simple.
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.end_headers()
            pending, ready = b'', []
            # The event being forwarded in pieces, when one exceeded SSE_MAX_PENDING.
            split = None
            tokens, refilled = float(SSE_EVENT_BURST), time.monotonic()

            def account_batch(batch, oversized=False):
                """Account each entry, and return which of them are whole events."""
                nonlocal split
                whole = []
                for raw in batch:
                    account(call, raw)
                    whole.append(split is None and not oversized)
                    if whole[-1]:
                        continue
                    # A piece of one event: its last when this batch ends at an event's boundary.
                    split = split or SplitEvent()
                    split.add(raw)
                    if not oversized:
                        account_split(call, split)
                        split = None
                return whole

            def emit_ready():
                nonlocal written, events, paced, tokens, refilled
                while ready:
                    # A /raw answer is forwarded as it arrives: neither merged nor paced.
                    if SSE_EVENTS_PER_SECOND > 0 and not raw:
                        now = time.monotonic()
                        tokens = min(float(SSE_EVENT_BURST), tokens + (now - refilled) * SSE_EVENTS_PER_SECOND)
                        refilled = now
                        if tokens < 1:
                            wait = (1 - tokens) / SSE_EVENTS_PER_SECOND
                            time.sleep(wait)
                            paced += wait
                            continue
                        count = min(len(ready), int(tokens))
                        tokens -= count
                    else:
                        count = len(ready)
                    data = b''.join(ready[:count])
                    del ready[:count]
                    self._write_chunk(data)
                    written += len(data)
                    events += count

            while True:
                waiting = time.monotonic()
                chunk = read_with_timeout(response, REQUEST_TIMEOUT_SECONDS)
                arrived = time.monotonic()
                max_gap = max(max_gap, arrived - waiting)
                waiting = None
                if not chunk:
                    break
                if first_byte is None:
                    first_byte = arrived
                if decompressor is not None:
                    chunk = decompressor.decompress(chunk)
                    if not chunk:
                        continue
                pending += chunk
                ends = [match.end() for match in SSE_EVENT_END.finditer(pending)]
                oversized = not ends and len(pending) > SSE_MAX_PENDING
                if oversized:
                    ends = [len(pending)]  # too large to hold, or not event-framed: pass it through
                batch = [pending[a:b] for a, b in zip([0] + ends, ends)]
                pending = pending[ends[-1]:] if ends else pending
                received += len(batch)
                whole = account_batch(batch, oversized)
                if transformer is not None:
                    transformed = []
                    for event_bytes, entire in zip(batch, whole):
                        transformed.extend(transformer.feed(event_bytes, entire))
                    batch = transformed
                ready += batch if raw else coalesce(batch)
                emit_ready()
            if decompressor is not None:
                tail = decompressor.flush()
                if tail:
                    pending += tail
                    ends = [match.end() for match in SSE_EVENT_END.finditer(pending)]
                    if ends:
                        batch = [pending[a:b] for a, b in zip([0] + ends, ends)]
                        pending = pending[ends[-1]:]
                        received += len(batch)
                        whole = account_batch(batch)
                        if transformer is not None:
                            transformed = []
                            for event_bytes, entire in zip(batch, whole):
                                transformed.extend(transformer.feed(event_bytes, entire))
                            batch = transformed
                        ready += batch if raw else coalesce(batch)
                        emit_ready()
            if transformer is not None:
                flushed = transformer.flush()
                if flushed:
                    ready += coalesce(flushed)
                    emit_ready()
            if pending:
                account(call, pending)
            if split is not None:
                split.add(pending)
                account_split(call, split)
            if pending:
                self._write_chunk(pending)
                written += len(pending)
            t = timing()
            log(f'[proxy {rid}] {self.command} {self.path} -> {response.status} streamed={written}b '
                f'events={events} received={received} paced={paced:.1f}s ttfb={t["ttfb"]}s '
                f'first_byte={t["first_byte"]}s duration={t["duration"]}s max_gap={t["max_gap"]}s')
            if metered:
                normalized = normalize_usage(self.path, call["usage"]) if call["usage"] else None
                LEDGER.record(agent, self.path, response.status, request_model, normalized, time.monotonic() - sent)
                if normalized:
                    log(f"[proxy {rid}] USAGE agent={agent} " + json.dumps(normalized, separators=(',', ':')))
            if call.get("api") == "responses" or (not call["id"] and '/responses' in self.path):
                log(f'[proxy {rid}] usage-responses ' + json.dumps(dict(id=call["id"], ended=call["ended"] or "unfinished",
                                                                       usage=call["usage"], timing=timing())))
            elif call["id"]:
                log(f'[proxy {rid}] usage ' + json.dumps(dict(id=call["id"], ended=call["ended"] or "unfinished",
                                                             usage=call["usage"], timing=timing())))
            recorded_in_try = True
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception as error:
            # A stream already delivered to the client must never be retried.
            if waiting is not None:
                max_gap = max(max_gap, time.monotonic() - waiting)
            silent = f' after {time.monotonic() - waiting:.1f}s of upstream silence' if waiting is not None else ''
            log(f'[proxy {rid}] stream closed after {written}b: {type(error).__name__}{silent} '
                f'(duration={timing()["duration"]}s)')
        finally:
            response.close()
            if not recorded_in_try:
                if metered:
                    normalized = normalize_usage(self.path, call["usage"]) if call["usage"] else None
                    LEDGER.record(agent, self.path, response.status, request_model, normalized, time.monotonic() - sent)
                    if normalized:
                        log(f"[proxy {rid}] USAGE agent={agent} " + json.dumps(normalized, separators=(',', ':')))
                if call.get("api") == "responses" or (not call["id"] and '/responses' in self.path):
                    log(f'[proxy {rid}] usage-responses ' + json.dumps(dict(id=call["id"], ended=call["ended"] or "unfinished",
                                                                           usage=call["usage"], timing=timing())))
                elif call["id"]:
                    log(f'[proxy {rid}] usage ' + json.dumps(dict(id=call["id"], ended=call["ended"] or "unfinished",
                                                                 usage=call["usage"], timing=timing())))

    def _proxy(self):
        deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
        src_ip = self.client_address[0] if self.client_address else "?"
        src_port = self.client_address[1] if self.client_address else 0
        rid = f"{src_ip}:{src_port}#{id(self) & 0xffff:04x}"
        if not origin_form(self.path):
            log(f"[proxy {rid}] {self.command} refused: request target {self.path[:200]!r} is not an absolute path")
            self._refuse(400, 'invalid_request_target', 'the request target must be an absolute path')
            return
        if self.path == "/healthz":
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "3")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"ok\n")
            return
        if self.path == "/usage" and self.command == "GET":
            usage_payload = json.dumps(dict(LEDGER.snapshot(), limit=MAX_MODEL_TOKENS)).encode()
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(usage_payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(usage_payload)
            return
        final = self.path == FINAL_PREFIX or self.path.startswith(FINAL_PREFIX + '/') or self.path.startswith(FINAL_PREFIX + '?')
        raw = final or self.path == RAW_PREFIX or self.path.startswith(RAW_PREFIX + '/') or self.path.startswith(RAW_PREFIX + '?')
        if raw and not RAW_ROUTES:
            self._refuse(404, 'not_found', 'this proxy has no /raw route')
            return
        if raw:
            self.path = self.path[len(FINAL_PREFIX if final else RAW_PREFIX):] or '/'
            if not self.path.startswith('/'):
                self.path = '/' + self.path
        endpoint = forwarded_endpoint(self.command, self.path, raw)
        if endpoint is None:
            log(f"[proxy {rid}] {self.command} {self.path.split('?', 1)[0][:200]!r} refused: not an endpoint this proxy forwards")
            self._refuse(404, 'not_found', 'this proxy forwards model requests only')
            return
        lowered = {k.lower(): v for k, v in self.headers.items()}
        if CLIENT_KEY and not secrets.compare_digest(run_secret(lowered).encode(), CLIENT_KEY.encode()):
            log(f"[proxy {rid}] {self.command} {self.path.split('?', 1)[0][:200]!r} refused: not this run's key")
            self._refuse(401, 'authentication_error', 'this proxy forwards the requests of its own run only')
            return
        agent = agent_identity(lowered)
        exempt = final and os.path.exists(FINAL_OPEN_FILE)
        if exempt:
            agent = FINAL_LABEL
        elif raw and agent == 'unlabelled':
            agent = 'project'
        metered = endpoint == 'model'
        request_model = None
        te = self.headers.get("Transfer-Encoding", "").lower()
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            self._refuse(400, 'invalid_request', 'Content-Length must be a non-negative integer')
            return
        ua = self.headers.get("User-Agent", "")[:60]
        try:
            # Decode incoming chunks before forwarding a fixed Content-Length body.
            body = read_chunked(self.rfile) if "chunked" in te else (self.rfile.read(length) if length else b"")
        except (ConnectionError, TimeoutError) as gone:
            # A harness that is stopped in the middle of a request (a worker retiring, say) resets the connection.
            log(f"[proxy {rid}] CLIENT GONE while it sent the request: {type(gone).__name__}")
            self.close_connection = True
            return
        if body is None:
            # A body whose framing is broken is refused, not forwarded cut short.
            self._refuse(400, 'invalid_request', 'the chunked request body is malformed or incomplete')
            return
        if "chunked" not in te and len(body) != length:
            self._refuse(400, 'invalid_request', 'the request body is shorter than its Content-Length')
            return
        # Decided once the request has arrived whole: a client that is still sending when the
        # connection closes sees a broken connection instead of this answer.
        if metered and not exempt and MAX_MODEL_TOKENS > 0 and LEDGER.budget_tokens() >= MAX_MODEL_TOKENS:
            self._refuse(429, 'budget_exhausted', f'the team\'s model token budget ({MAX_MODEL_TOKENS} tokens) is spent')
            return
        ct = self.headers.get("Content-Type", "")
        raised_from = fallback = None
        code_mode_request = False
        # A model request's body is read as JSON whatever its Content-Type says, so its limits always apply.
        if raw and body and (metered or "json" in ct.lower()):
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and isinstance(parsed.get('model'), str):
                    request_model = parsed['model']
            except ValueError:
                pass
        elif body and self.command == 'POST':
            try:
                d = json.loads(body)
                if not isinstance(d, dict):
                    raise ValueError('not a JSON object')
                if isinstance(d, dict) and isinstance(d.get('model'), str):
                    request_model = d['model']
                mutated = False
                if isinstance(d, dict):
                    mutated = filter_tool_declarations(d, UPSTREAM_DISABLED_TOOLS)
                    mutated = filter_disabled_tool_guidance(d, UPSTREAM_DISABLED_TOOLS) or mutated
                    code_mode_request = (
                        AGENT_HARNESS in ('', 'codex')
                        and CODE_MODE_OUTPUT_TOKENS > 0
                        and '/responses' in self.path
                        and has_code_mode_tools(d)
                    )
                    if code_mode_request:
                        mutated = advertise_defaults(d, CODE_MODE_OUTPUT_TOKENS) or mutated
                    message_path = self.path.split('?', 1)[0].rstrip('/')
                    if message_path.endswith('/messages') or message_path.endswith('/messages/count_tokens'):
                        if ANTHROPIC_MODEL and d.get('model') != ANTHROPIC_MODEL:
                            d['model'] = ANTHROPIC_MODEL
                            mutated = True
                        if message_path.endswith('/messages'):
                            if ANTHROPIC_EFFORT:
                                output_config = d.setdefault('output_config', {})
                                if isinstance(output_config, dict) and output_config.get('effort') != ANTHROPIC_EFFORT:
                                    output_config['effort'] = ANTHROPIC_EFFORT
                                    mutated = True
                            cap = d.get('max_tokens')
                            if MAX_OUTPUT_TOKENS > 0 and (cap is None or isinstance(cap, int) and cap > MAX_OUTPUT_TOKENS):
                                d['max_tokens'] = MAX_OUTPUT_TOKENS
                                mutated = True
                        if TOOL_OUTPUT_BYTES > 0:
                            mutated = limit_anthropic_tool_outputs(d, TOOL_OUTPUT_BYTES) or mutated
                        limit = d.get("max_tokens")
                        if (MESSAGES_MAX_TOKENS and message_path.endswith("/messages")
                                and type(limit) is int and limit < raised_limit()):
                            raised_from = limit
                    if metered and agent in AGENT_MODELS and d.get('model') != AGENT_MODELS[agent]:
                        d['model'] = AGENT_MODELS[agent]
                        request_model = d['model']
                        mutated = True
                    elif isinstance(d.get('model'), str):
                        request_model = d['model']
                    if "metadata" in d:
                        d.pop("metadata", None)
                        mutated = True
                    if "/responses" in self.path:
                        if AGENT_HARNESS == 'codex' and message_path.endswith(('/responses', '/responses/compact')):
                            mutated = limit_tool_outputs(d, TOOL_OUTPUT_BYTES) or mutated
                        current_cap = d.get('max_output_tokens')
                        if (MAX_OUTPUT_TOKENS > 0 and self.path.split('?', 1)[0].rstrip('/').endswith('/responses')
                                and (current_cap is None or
                                isinstance(current_cap, int) and not isinstance(current_cap, bool)
                                and current_cap > MAX_OUTPUT_TOKENS)):
                            d['max_output_tokens'] = MAX_OUTPUT_TOKENS
                            mutated = True
                        if RESPONSE_VERBOSITY:
                            text_options = d.setdefault('text', {})
                            if isinstance(text_options, dict) and 'verbosity' not in text_options:
                                text_options['verbosity'] = RESPONSE_VERBOSITY
                                mutated = True
                        # Stateless clients (store: false) replay earlier reasoning as
                        # encrypted reasoning items; dropping them makes every call
                        # start without the model's prior reasoning. Strip only for
                        # upstreams that reject reasoning replay.
                        if STRIP_REASONING:
                            inc = d.get("include")
                            if isinstance(inc, list):
                                keep = [x for x in inc if "encrypted_content" not in str(x)]
                                if len(keep) != len(inc):
                                    if keep:
                                        d["include"] = keep
                                    else:
                                        d.pop("include", None)
                                    mutated = True
                            items = d.get("input")
                            if isinstance(items, list):
                                keep = [it for it in items
                                        if not (isinstance(it, dict) and it.get("type") == "reasoning")]
                                if len(keep) != len(items):
                                    d["input"] = keep
                                    mutated = True
                        if not KEEP_INSTRUCTIONS and message_path.endswith('/responses'):
                            mutated = system_prompt_first(d) or mutated
                if raised_from is not None:
                    fallback = json.dumps(d).encode()
                    d["max_tokens"] = raised_limit()
                    mutated = True
                if mutated:
                    body = json.dumps(d).encode()
                if isinstance(d, dict) and ('/responses' in self.path or self.path.split('?', 1)[0].rstrip('/').endswith('/messages')):
                    log(f"[proxy {rid}] REQUEST " + json.dumps(model_request_metadata(d), separators=(',', ':')))
            except Exception as e:
                # Forwarded as it is, the request would skip the model override and the output caps.
                log(f"[proxy {rid}] refused: the request body is not a JSON object the proxy can apply its limits to ({e})")
                self._refuse(400, 'invalid_request', 'a model request\'s body must be a JSON object')
                return

        url = UPSTREAM.rstrip("/") + self.path
        out_headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP_BY_HOP and k.lower() not in ("host", "accept-encoding")}
        out_headers["Content-Length"] = str(len(body))
        # An answer the proxy can read: it meters, limits and rewrites only what it can decode.
        out_headers["Accept-Encoding"] = "identity"
        if UPSTREAM_AUTH_TOKEN or any(proxy_keys(lowered)):
            # A key of this proxy's own is for nobody else, also where the upstream takes none.
            out_headers = {k: v for k, v in out_headers.items()
                           if k.lower() not in ("authorization", "x-api-key", "api-key")}
        if UPSTREAM_AUTH_TOKEN:
            if UPSTREAM_AUTH_STYLE == "api-key":
                out_headers["api-key"] = UPSTREAM_AUTH_TOKEN
            elif UPSTREAM_AUTH_STYLE == "x-api-key":
                out_headers["x-api-key"] = UPSTREAM_AUTH_TOKEN
            else:
                out_headers["Authorization"] = f"Bearer {UPSTREAM_AUTH_TOKEN}"

        req = urllib.request.Request(url, data=body, headers=out_headers, method=self.command)

        _attempts = int(os.environ.get("UPSTREAM_RETRY_ATTEMPTS", "4"))
        _backoff = [0, 2, 5, 12]
        resp_headers = []
        err = None
        _try = 0
        while True:
            sent = time.monotonic()
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('model request deadline exceeded')
                resp = open_upstream(req, timeout=remaining)
            except urllib.error.HTTPError as e:
                status = e.code
                try:
                    resp_body = read_upstream_response(e, deadline)
                    resp_headers = e.headers.items()
                except Exception as read_err:
                    try:
                        e.close()
                    except Exception:
                        pass
                    err = read_err
                    break
                if status == 400 and fallback is not None and b"max_tokens" in (decoded(resp_body, e.headers.get("Content-Encoding")) or b""):
                    # Not a transient failure, so it uses none of the retries.
                    log(f"[proxy {rid}] upstream refused max_tokens={raised_limit()}; "
                          f"resending with the client's {raised_from}")
                    body, fallback = fallback, None
                    out_headers["Content-Length"] = str(len(body))
                    req = urllib.request.Request(url, data=body, headers=out_headers, method=self.command)
                    continue
                if status in (429, 500, 502, 503, 504) and _try < _attempts - 1:
                    _d = _backoff[min(_try, len(_backoff) - 1)] or 1
                    log(f"[proxy {rid}] upstream {status}, retry {_try+1}/{_attempts-1} in {_d}s")
                    time.sleep(min(_d, max(0, deadline - time.monotonic())))
                    req = urllib.request.Request(url, data=body, headers=out_headers, method=self.command)
                    _try += 1
                    continue
                break
            except Exception as e:
                # Never retry read/response timeouts (upstream may still be running inference),
                # but do retry pure TCP/TLS connect timeouts because no request bytes were sent.
                reason = e.reason if isinstance(e, urllib.error.URLError) else e
                retryable_error = isinstance(reason, ConnectTimeoutError) or not isinstance(reason, TimeoutError)
                if retryable_error and _try < _attempts - 1:
                    _d = _backoff[min(_try, len(_backoff) - 1)] or 1
                    log(f"[proxy {rid}] upstream error {e}, retry {_try+1}/{_attempts-1} in {_d}s")
                    time.sleep(min(_d, max(0, deadline - time.monotonic())))
                    req = urllib.request.Request(url, data=body, headers=out_headers, method=self.command)
                    _try += 1
                    continue
                err = e
                break
            try:
                status = resp.status
                content_type = resp.headers.get('Content-Type', '').lower()
                if 200 <= status < 300 and 'text/event-stream' in content_type:
                    self._stream_response(
                        resp,
                        rid,
                        sent,
                        time.monotonic(),
                        code_mode_tokens=CODE_MODE_OUTPUT_TOKENS if (code_mode_request and not raw) else 0,
                        metered=metered,
                        agent=agent,
                        request_model=request_model,
                        raw=raw,
                    )
                    return
                resp_body = read_upstream_response(resp, deadline)
                resp_headers = resp.getheaders()
                resp.close()
            except Exception as e:
                resp.close()
                err = e
            break
        if err is not None:
            log(f"[proxy {rid}] {self.command} {self.path} in={len(body)}b({length}CL,{'chunked' if 'chunked' in te else 'plain'}) UA={ua!r} -> BAD: {err} duration={time.monotonic() - sent:.3f}s")
            if metered:
                LEDGER.record(agent, self.path, 502, request_model, None, time.monotonic() - sent)
            try:
                self.send_error(502, f"proxy error: {err}")
            except (BrokenPipeError, ConnectionResetError) as disconnected:
                log(f"[proxy {rid}] CLIENT GONE before the error was written: {disconnected}")
            return

        if status < 400 and self.command == 'POST' and '/responses' in self.path:
            # An answer held back whole (Code Mode, or not a stream): what it reported at its end.
            headers = dict((key.lower(), value) for key, value in resp_headers)
            plain = decoded(resp_body, headers.get('content-encoding')) or b''
            identifier, ended, usage = responses_usage(plain, headers.get('content-type', '').lower()) or (None, 'unfinished', {})
            log(f'[proxy {rid}] usage-responses ' + json.dumps(dict(
                id=identifier, ended=ended, usage=usage, timing=dict(duration=round(time.monotonic() - sent, 3)))))
        if status < 400 and code_mode_request and not raw:
            headers = dict((key.lower(), value) for key, value in resp_headers)
            encoded = headers.get('content-encoding', '').lower() == 'gzip'
            try:
                plain = gzip.decompress(resp_body) if encoded else resp_body
                updated = response_defaults(plain, headers.get('content-type', ''), CODE_MODE_OUTPUT_TOKENS)
                if updated != plain or encoded:
                    # Code Mode's native SSE decoder consumes UTF-8 bytes. Emit
                    # an ordinary uncompressed response after inspecting gzip.
                    resp_body = updated
                    resp_headers = [(key, value) for key, value in resp_headers
                                    if key.lower() not in ('content-encoding', 'content-md5', 'digest', 'etag')]
            except (OSError, EOFError):
                # Preserve an invalid upstream encoding for the native error path.
                pass
        if metered:
            headers = dict((key.lower(), value) for key, value in resp_headers)
            usage = parse_usage(self.path, headers.get('content-type', ''), resp_body,
                                headers.get('content-encoding', '')) if status < 400 else None
            LEDGER.record(agent, self.path, status, request_model, usage, time.monotonic() - sent)
            if usage:
                log(f"[proxy {rid}] USAGE agent={agent} " + json.dumps(usage, separators=(',', ':')))
        log(f"[proxy {rid}] {self.command} {self.path} in={len(body)}b({length}CL,{'chunked' if 'chunked' in te else 'plain'}) UA={ua!r} -> {status} out={len(resp_body)}b duration={time.monotonic() - sent:.3f}s")
        if status >= 400:
            try:
                _rb = body.decode('utf-8', 'replace')[:400]
                _resp = resp_body[:400].decode('utf-8','replace')
                log(f"[proxy {rid}]   REQ({len(body)}b): {_rb}")
                log(f"[proxy {rid}]   RESP({len(resp_body)}b): {_resp}")
            except Exception:
                pass
        self.close_connection = True
        self._send_head(status, resp_headers)
        self.send_header("Content-Length", str(len(resp_body)))
        self.send_header("Connection", "close")
        try:
            self.end_headers()
            self.wfile.write(resp_body)
            self.wfile.flush()
        except Exception as e:
            log(f"[proxy {rid}] CLIENT GONE before the response was written: {e}")


class ProxyServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer that closes connections cleanly when thread creation fails."""

    daemon_threads = True
    # Every call is a new connection, and a team's workers may all call at once.
    request_queue_size = 1024

    def process_request(self, request, client_address):
        try:
            super().process_request(request, client_address)
        except (RuntimeError, OSError) as error:
            log(f"[proxy] thread start failed for {client_address}: {error}; closing connection")
            self.shutdown_request(request)


def ask(path, body):
    """Send one request through this proxy, as a harness sends its own, and print how the gateway answered it:
    the status (none when there was no answer) and what it said to one it refused."""
    server = ProxyServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{path}", data=body.encode() or None, headers={
        "Content-Type": "application/json", "anthropic-version": "2023-06-01", "x-api-key": f"local-proxy-ask.{CLIENT_KEY}"})
    status, said = None, ""
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=120) as answer:
            status = answer.status
            answer.read()
    except urllib.error.HTTPError as error:
        # The proxy's own answer, when it reached no gateway, is a page.
        status, said = error.code, " ".join(re.sub(r"<[^>]*>", " ", error.read(2000).decode("utf-8", "replace")).split())[:600]
    except OSError as error:
        said = str(error)
    # The proxy has said what it has to say when its requests are done: the answer comes last.
    server.shutdown()
    server.server_close()
    print(json.dumps(dict(status=status, said=said)), flush=True)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--ask"]:
        # --ask <path> <body>: one request ('' as its body: a GET), and nothing served.
        ask(*sys.argv[2:4])
        sys.exit()
    addr = (LISTEN_HOST, LISTEN_PORT)
    auth_note = f" +auth-inject({UPSTREAM_AUTH_STYLE})" if UPSTREAM_AUTH_TOKEN else ""
    log(f"model proxy: listening on http://{addr[0]}:{addr[1]} -> {UPSTREAM}{auth_note}")
    ProxyServer(addr, Handler).serve_forever()
