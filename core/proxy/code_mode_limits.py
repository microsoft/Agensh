"""Apply native Code Mode defaults and the Codex model-request text budget."""

import json
import re


def limit_tool_outputs(payload, budget):
    """Bound UTF-8 text across each Responses tool result, including its notice.

    Images, call IDs and other protocol fields stay intact. The native catalog
    remains useful for history management, but its approximate byte policy
    cannot supply this final model-request ceiling.
    """
    if budget <= 0 or not isinstance(payload.get('input'), list):
        return False
    changed = False
    notice = '\n[Tool output truncated to the configured byte budget.]\n'

    def bounded(text, allowance, marker=notice):
        raw = text.encode('utf-8')
        if len(raw) <= allowance:
            return text
        if allowance <= 0:
            return ''
        marker = marker if allowance >= len(marker.encode()) else '.'
        available = allowance - len(marker.encode())
        head = (available + 1) // 2
        tail = available // 2
        return (raw[:head].decode('utf-8', errors='ignore') + marker +
                (raw[-tail:].decode('utf-8', errors='ignore') if tail else ''))

    for item in payload['input']:
        if not isinstance(item, dict) or item.get('type') not in ('function_call_output', 'custom_tool_call_output'):
            continue
        result = item.get('output')
        if isinstance(result, str):
            value = bounded(result, budget)
            if value != result:
                item['output'] = value
                changed = True
        elif isinstance(result, list):
            texts = [part for part in result if isinstance(part, dict)
                     and part.get('type') in ('input_text', 'output_text', 'text')
                     and isinstance(part.get('text'), str)]
            if sum(len(part['text'].encode('utf-8')) for part in texts) <= budget:
                continue
            marker = notice if budget >= len(notice.encode()) else '.'
            remaining = budget - len(marker.encode())
            limited = []
            for part in result:
                if isinstance(part, dict) and part.get('type') in ('input_text', 'output_text', 'text') \
                        and isinstance(part.get('text'), str):
                    value = bounded(part['text'], remaining, '')
                    remaining -= len(value.encode('utf-8'))
                    if value != part['text']:
                        part = {**part, 'text': value}
                        changed = True
                limited.append(part)
            limited.append({'type': texts[0]['type'], 'text': marker})
            item['output'] = limited
    return changed


def _kind(item):
    namespace, name = item.get('namespace'), item.get('name')
    if item.get('type') == 'custom_tool_call' and name in ('exec', 'functions.exec') \
            and namespace in (None, 'functions'):
        return 'exec'
    if item.get('type') == 'function_call' and name in ('wait', 'functions.wait') \
            and namespace in (None, 'functions'):
        return 'wait'


def _default_input(item, tokens):
    kind = _kind(item)
    key = 'input' if kind == 'exec' else 'arguments'
    original = item.get(key)
    if not kind or not isinstance(original, str):
        return None
    if kind == 'wait':
        try:
            arguments = json.loads(original)
        except ValueError:
            return None
        if not isinstance(arguments, dict) or arguments.get('max_tokens') is not None:
            return None
        arguments['max_tokens'] = tokens
        return key, json.dumps(arguments, separators=(',', ':'))
    first, separator, source = original.partition('\n')
    if first.lstrip().startswith('// @exec:'):
        try:
            pragma = json.loads(first.split('// @exec:', 1)[1])
        except ValueError:
            return None
        if not isinstance(pragma, dict) or pragma.get('max_output_tokens') is not None:
            return None
        pragma['max_output_tokens'] = tokens
        return key, '// @exec: ' + json.dumps(pragma, separators=(',', ':')) + separator + source
    return key, '// @exec: ' + json.dumps({'max_output_tokens': tokens}) + '\n' + original


def has_code_mode_tools(payload):
    """Return True when a Responses request declares Codex Code Mode exec/wait tools."""
    if not isinstance(payload, dict):
        return False

    def contains_code_mode(tools, namespace=''):
        if not isinstance(tools, list):
            return False
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            name = tool.get('name', '')
            if tool.get('type') == 'namespace':
                if contains_code_mode(tool.get('tools', []), name):
                    return True
            elif (namespace == 'functions' and name in ('exec', 'wait')) or name in ('functions.exec', 'functions.wait'):
                return True
        return False

    if contains_code_mode(payload.get('tools') or []):
        return True
    for item in payload.get('input') or []:
        if isinstance(item, dict) and item.get('type') == 'additional_tools':
            if contains_code_mode(item.get('tools', [])):
                return True
    return False


def advertise_defaults(payload, tokens):
    if tokens <= 0:
        return False
    changed = False

    def update(tools, namespace=''):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            name = tool.get('name', '')
            if tool.get('type') == 'namespace':
                update(tool.get('tools', []), name)
            elif (namespace == 'functions' and name in ('exec', 'wait')) or name in ('functions.exec', 'functions.wait'):
                def descriptions(value):
                    nonlocal changed
                    if isinstance(value, dict):
                        for key, text in value.items():
                            if key == 'description' and isinstance(text, str):
                                updated = text.replace('Defaults to 10000 tokens', f'Defaults to {tokens} tokens')
                                if updated != text:
                                    value[key] = updated
                                    changed = True
                            elif isinstance(text, (dict, list)):
                                descriptions(text)
                    elif isinstance(value, list):
                        for item in value:
                            descriptions(item)
                descriptions(tool)
    update(payload.get('tools') or [])
    for item in payload.get('input') or []:
        if isinstance(item, dict) and item.get('type') == 'additional_tools':
            update(item.get('tools', []))
    return changed


def event_lines(text):
    """An event stream's lines with their ends, split at line feeds only: str.splitlines would also split
    at U+2028, U+2029 or U+0085, which a JSON string in an event may hold raw."""
    return re.findall(r'[^\n]*\n|[^\n]+$', text)


def response_defaults(body, content_type, tokens):
    """Keep SSE argument fragments and final items consistent; explicit caps win."""
    if tokens <= 0:
        return body
    streaming = 'event-stream' in content_type.lower()
    try:
        if streaming:
            lines = event_lines(body.decode('utf-8'))
            records = []
            for index, line in enumerate(lines):
                if line.startswith('data:'):
                    try:
                        records.append((index, json.loads(line[5:].strip())))
                    except ValueError:
                        pass
        else:
            records = [(0, json.loads(body))]
    except (ValueError, UnicodeError):
        return body
    calls, ids, delta_indexes = {}, {}, set()
    for _, record in records:
        if not isinstance(record, dict):
            continue
        if isinstance(record.get('item'), dict) and _kind(record['item']):
            item = record['item']
            index = record.get('output_index', item.get('id'))
            if item.get('id'):
                ids[item['id']] = index
            if item.get('input') or item.get('arguments'):
                calls[index] = item
        response = record.get('response', record)
        if isinstance(response, dict):
            output = response.get('output')
            for index, item in enumerate(output if isinstance(output, list) else []):
                if isinstance(item, dict) and _kind(item):
                    calls[index] = item
                    if item.get('id'):
                        ids[item['id']] = index
        if record.get('type') in ('response.custom_tool_call_input.delta', 'response.function_call_arguments.delta'):
            delta_indexes.add(record.get('output_index', ids.get(record.get('item_id'))))
    changes = {index: change for index, item in calls.items()
               if (change := _default_input(item, tokens)) is not None}
    if not changes:
        return body
    emitted = set()
    for line_index, record in records:
        if not isinstance(record, dict):
            continue
        index = record.get('output_index', ids.get(record.get('item_id')))
        event = record.get('type', '')
        if index in changes:
            key, value = changes[index]
            if event in ('response.custom_tool_call_input.delta', 'response.function_call_arguments.delta'):
                record['delta'] = value if index not in emitted else ''
                emitted.add(index)
            elif event in ('response.custom_tool_call_input.done', 'response.function_call_arguments.done'):
                record[key] = value
            elif event == 'response.output_item.done' and isinstance(record.get('item'), dict):
                record['item'][key] = value
            elif event == 'response.output_item.added' and isinstance(record.get('item'), dict):
                record['item'][key] = '' if index in delta_indexes else value
        response = record.get('response', record)
        if isinstance(response, dict):
            output = response.get('output')
            for output_index, item in enumerate(output if isinstance(output, list) else []):
                if output_index in changes and isinstance(item, dict) and _kind(item):
                    key, value = changes[output_index]
                    item[key] = value
        if streaming:
            ending = '\r\n' if lines[line_index].endswith('\r\n') else '\n'
            lines[line_index] = 'data: ' + json.dumps(record, ensure_ascii=False, separators=(',', ':')) + ending
    return ''.join(lines).encode() if streaming else json.dumps(records[0][1]).encode()


class CodeModeSSETransformer:
    """Incrementally rewrite Code Mode exec/wait items in a Responses SSE stream.

    Ordinary events (reasoning, text, non-Code-Mode tool calls) pass through immediately.
    Only events belonging to an active Code Mode exec/wait output item are buffered until
    that item finishes (response.output_item.done), at which point the buffered events are
    rewritten via response_defaults() and flushed. Final response.completed/incomplete/failed
    events rewrite matching Code Mode entries inside response.output.

    An event too large for the proxy to hold arrives in pieces (feed(raw, whole=False)) and
    is passed on as it is; what is buffered goes out first, so the stream keeps its order.
    """

    def __init__(self, tokens):
        self.tokens = int(tokens or 0)
        self._active_buffers = {}
        self._item_to_index = {}
        self._changes = {}

    def _parse_event(self, raw):
        try:
            text = raw.decode('utf-8')
        except UnicodeError:
            return None, None
        lines = event_lines(text)
        data_indices = [i for i, line in enumerate(lines) if line.startswith('data:')]
        if not data_indices:
            return None, None
        payload_text = '\n'.join(lines[i][5:].strip() for i in data_indices)
        if not payload_text or payload_text == '[DONE]':
            return None, None
        try:
            record = json.loads(payload_text)
        except ValueError:
            return None, None
        if not isinstance(record, dict):
            return None, None
        return lines, record

    @staticmethod
    def _format_event(lines, record):
        out = []
        emitted = False
        for line in lines:
            if line.startswith('data:'):
                if not emitted:
                    ending = '\r\n' if line.endswith('\r\n') else '\n'
                    out.append('data: ' + json.dumps(record, ensure_ascii=False, separators=(',', ':')) + ending)
                    emitted = True
                continue
            out.append(line)
        return ''.join(out).encode('utf-8')

    def _resolve_index(self, record):
        if 'output_index' in record and record['output_index'] is not None:
            return record['output_index']
        item = record.get('item')
        if isinstance(item, dict) and item.get('id') in self._item_to_index:
            return self._item_to_index[item['id']]
        if record.get('item_id') in self._item_to_index:
            return self._item_to_index[record['item_id']]
        if isinstance(item, dict) and item.get('id'):
            return item['id']
        return record.get('item_id')

    def _flush_item(self, index):
        buffered = self._active_buffers.pop(index, None)
        if not buffered:
            return []
        combined = b''.join(buffered)
        rewritten = response_defaults(combined, 'text/event-stream', self.tokens)
        return [rewritten]

    def feed(self, raw, whole=True):
        if self.tokens <= 0:
            return [raw]
        if not whole:
            return self.flush() + [raw]
        lines, record = self._parse_event(raw)
        if record is None:
            return [raw]
        event = record.get('type', '')
        item = record.get('item')
        if event == 'response.output_item.added' and isinstance(item, dict) and _kind(item):
            index = record.get('output_index', item.get('id'))
            if item.get('id'):
                self._item_to_index[item['id']] = index
            self._active_buffers[index] = [raw]
            return []
        if event in (
            'response.custom_tool_call_input.delta',
            'response.custom_tool_call_input.done',
            'response.function_call_arguments.delta',
            'response.function_call_arguments.done',
        ):
            index = self._resolve_index(record)
            if index in self._active_buffers:
                self._active_buffers[index].append(raw)
                return []
            return [raw]
        if event == 'response.output_item.done' and isinstance(item, dict) and _kind(item):
            index = self._resolve_index(record)
            if item.get('id'):
                self._item_to_index[item['id']] = index
            change = _default_input(item, self.tokens)
            if change is not None:
                self._changes[index] = change
            if index in self._active_buffers:
                self._active_buffers[index].append(raw)
                return self._flush_item(index)
            return [response_defaults(raw, 'text/event-stream', self.tokens)]
        if event in ('response.completed', 'response.incomplete', 'response.failed'):
            out = self.flush()
            response = record.get('response')
            changed = False
            if isinstance(response, dict) and isinstance(response.get('output'), list):
                for output_index, out_item in enumerate(response['output']):
                    if not isinstance(out_item, dict) or not _kind(out_item):
                        continue
                    change = self._changes.get(output_index) or _default_input(out_item, self.tokens)
                    if change is not None:
                        key, value = change
                        if out_item.get(key) != value:
                            out_item[key] = value
                            changed = True
            out.append(self._format_event(lines, record) if changed else raw)
            return out
        return [raw]

    def flush(self):
        out = []
        for index in list(self._active_buffers):
            out.extend(self._flush_item(index))
        return out
