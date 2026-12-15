"""A relay the runtime runs inside the team's identity-service container, to reach the team's services.

The team's network is private: the board, the identity service, Mattermost and Gitea are reachable
only from inside it, and their credentials live in the identity service's environment and token
directory. The runtime starts this script there once (docker exec -i … python3 -u -c SOURCE) and
talks to it in JSON lines, so no port is published and no credential leaves the container.

    request   {"id": 1, "service": "board", "method": "POST", "path": "/system/events", "body": {...}}
    reply     {"id": 1, "status": 200, "body": {...}}

Services: board, accounts, mattermost (as the admin), gitea (as the site admin). Standard library only.
"""

import json
import os
import sys
import urllib.error
import urllib.request

AUTH = os.environ.get('SECRET_SERVICE_INTERNAL_AUTH', '')
BASES = dict(
    board=os.environ.get('RELAY_BOARD_URL', 'http://board-service:8660'),
    accounts=os.environ.get('RELAY_ACCOUNTS_URL', 'http://127.0.0.1:' + os.environ.get('SECRET_SERVICE_PORT', '8650')),
    mattermost=os.environ.get('MATTERMOST_HOST', 'http://mattermost:8065').rstrip('/') + '/api/v4',
    gitea=os.environ.get('GITEA_HOST', 'http://gitea:3000').rstrip('/') + '/api/v1')
TOKENS = os.environ.get('SECRET_SERVICE_TOKENS_DIR', '/data/tokens')
session = {}


MAX_RESPONSE_BYTES = 16 * 1024 * 1024


def http(method, url, body=None, headers=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, dict({'Content-Type': 'application/json'}, **(headers or {})),
                                     method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError('response exceeds 16 MiB')
            return response.status, (json.loads(raw) if raw else None), response.headers
    except urllib.error.HTTPError as error:
        return error.code, error.read(500).decode('utf-8', 'replace')[:500], error.headers


def mattermost_login():
    status, _, headers = http('POST', BASES['mattermost'] + '/users/login', dict(
        login_id=os.environ['MATTERMOST_ADMIN_USER'], password=os.environ['MATTERMOST_ADMIN_PASSWORD']))
    if status != 200 or not headers.get('Token'):
        raise RuntimeError('the Mattermost admin could not log in (HTTP %s)' % status)
    session['mattermost'] = headers['Token']


def handle(request):
    service, method, path = request['service'], request.get('method', 'GET'), request['path']
    timeout = request.get('timeout', 30)
    if service not in BASES:
        raise ValueError('unknown service ' + service)
    url, body = BASES[service] + path, request.get('body')
    if service in ('board', 'accounts'):
        status, value, _ = http(method, url, body, {'X-Internal-Auth': AUTH}, timeout)
    elif service == 'gitea':
        with open(os.path.join(TOKENS, 'admin.token')) as stream:
            token = stream.read().strip()
        status, value, _ = http(method, url, body, {'Authorization': 'token ' + token}, timeout)
    else:
        if 'mattermost' not in session:
            mattermost_login()
        status, value, _ = http(method, url, body, {'Authorization': 'Bearer ' + session['mattermost']}, timeout)
        if status == 401:
            mattermost_login()
            status, value, _ = http(method, url, body, {'Authorization': 'Bearer ' + session['mattermost']}, timeout)
    return dict(status=status, body=value)


def main():
    print(json.dumps(dict(ready=True)), flush=True)
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        try:
            reply = handle(request)
        except Exception as error:     # reported to the runtime, which decides what to do
            reply = dict(status=0, body='%s: %s' % (type(error).__name__, error))
        reply['id'] = request.get('id')
        print(json.dumps(reply), flush=True)


if __name__ == '__main__':
    main()
