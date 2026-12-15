"""A minimal JSON client for the team's Gitea and Mattermost, and safe diagnostics for its failures."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request


class ServiceRequestError(RuntimeError):
    """Safe service diagnostics without request headers, bodies, or credentials."""

    def __init__(self, method, path, status):
        self.context = dict(method=method, path=path, http_status=status)
        super().__init__(f"Service request {method} {path} failed with HTTP {status}")


def error_context(error) -> dict:
    """What an attempt's status may record about a failure: never a credential or a response body."""
    if isinstance(error, ServiceRequestError):
        return error.context
    if isinstance(error, subprocess.CalledProcessError):
        return dict(returncode=error.returncode)
    return dict(message=str(error)[:300]) if isinstance(error, (ValueError, RuntimeError)) else {}


class API:
    def __init__(self, base: str, headers=None):
        self.base, self.headers = base, headers or {}

    def request(self, method, path, value=None, timeout=30):
        payload = None if value is None else json.dumps(value).encode()
        headers = self.headers | {"Content-Type": "application/json"}
        request = urllib.request.Request(self.base + path, data=payload, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                return (json.loads(body) if body else {}), response.headers
        except urllib.error.HTTPError as error:
            # Do not include an authenticated request, credentials or response body in errors.
            raise ServiceRequestError(method, path, error.code) from None

    def json(self, method, path, value=None):
        return self.request(method, path, value)[0]
