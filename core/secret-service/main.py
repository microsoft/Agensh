#!/usr/bin/env python3
# Serve each worker slot's current account to its router and to the harness, and rotate, retire,
# terminate and reopen accounts (identities.py), on the private service network.
# Every request requires X-Internal-Auth except the health endpoint.

from __future__ import annotations

import os
import re
import secrets
import sys
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AUTH = os.environ.get("SECRET_SERVICE_INTERNAL_AUTH", "")
TOKENS_DIR = os.environ.get("SECRET_SERVICE_TOKENS_DIR", "/data/tokens")
PORT = int(os.environ.get("SECRET_SERVICE_PORT", "8650"))
IDENTITIES = None
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write("[secret-service] " + (fmt % args) + "\n")

    def _send(self, code: int, body: bytes, content_type: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if code >= 400:
            # Rejected requests must not leave unread bytes on a reusable connection.
            self.close_connection = True
            self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _check_auth(self) -> bool:
        if not AUTH:
            self._send(500, b"server misconfigured: no auth secret\n")
            return False
        # As bytes: compare_digest refuses text outside ASCII, which a header may carry.
        given = self.headers.get("X-Internal-Auth", "")
        if not secrets.compare_digest(given.encode(), AUTH.encode()):
            self._send(401, b"unauthorized\n")
            return False
        return True

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send(200, b"ok\n")
            return
        if not self._check_auth():
            return
        if not self.path.startswith('/identities/') or IDENTITIES is None:
            self._send(404, b"not found\n")
            return
        name = self.path[len('/identities/'):]
        if not NAME_RE.fullmatch(name):
            self._send(400, b'bad agent name\n')
            return
        try:
            identity = IDENTITIES.current(name)
        except KeyError:
            self._send(404, b'unknown worker\n')
        else:
            self._send(200, json.dumps(identity).encode(), 'application/json')

    def _body(self, limit: int) -> dict:
        """The request's JSON object, of at most `limit` bytes (none: an empty object)."""
        size = int(self.headers.get('Content-Length', '0') or 0)
        if not 0 <= size <= limit:
            raise ValueError('invalid request size')
        body = json.loads(self.rfile.read(size)) if size else {}
        if not isinstance(body, dict):
            raise ValueError('the request must be a JSON object')
        return body

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        match = re.fullmatch(r'/identities/([A-Za-z0-9._-]{1,64})/(rotate|reopen|terminate)', self.path)
        if IDENTITIES is None or match is None:
            self._send(404, b'not found\n')
            return
        worker, action = match[1], match[2]
        # The request is checked first: only its faults are the caller's (400); what fails after is ours.
        try:
            if worker not in IDENTITIES.workers:
                raise KeyError(worker)
            # A note on a termination is cut to its first 500 characters (identities.py), however it is encoded.
            body = self._body(65536 if action == 'terminate' else 1024)
            if action == 'rotate':
                turn_id = body['turn_id']
                if not isinstance(turn_id, str) or not re.fullmatch(r'[A-Za-z0-9.-]{1,96}', turn_id):
                    raise ValueError('invalid turn id')
            elif action == 'terminate':
                username = body['username']
                if not isinstance(username, str) or not NAME_RE.fullmatch(username):
                    raise ValueError('invalid account')
        except (KeyError, ValueError, TypeError):
            self._send(400, f'invalid worker or request for {action}\n'.encode())
            return
        try:
            if action == 'rotate':
                answer = IDENTITIES.rotate(worker, turn_id)
            elif action == 'reopen':
                answer = dict(worker=worker, reopened=IDENTITIES.reopen(worker))
            else:
                answer = dict(worker=worker, terminating=IDENTITIES.terminate(
                    worker, username, str(body.get('reason') or ''), cancel=bool(body.get('cancel'))))
        except Exception as error:
            self.log_message('%s of %s failed: %s: %s', action, worker, type(error).__name__, str(error)[:300])
            self._send(503, f'{action} incomplete; retry\n'.encode())
        else:
            self._send(200, json.dumps(answer).encode(), 'application/json')


def main() -> None:
    global IDENTITIES
    if not AUTH:
        sys.stderr.write("FATAL: SECRET_SERVICE_INTERNAL_AUTH unset\n")
        sys.exit(2)
    os.makedirs(TOKENS_DIR, exist_ok=True)
    if os.environ.get('AGENTS'):
        from identities import Identities
        IDENTITIES = Identities(TOKENS_DIR,
            os.environ.get('SECRET_SERVICE_IDENTITY_DIR', '/data/identities'),
            os.environ['AGENTS'].split(','))
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write(f"[secret-service] listening on :{PORT}\n")
    srv.serve_forever()


if __name__ == "__main__":
    main()
