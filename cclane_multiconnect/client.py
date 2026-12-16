"""HTTP calls to the hub: over the local socket on the hub machine (`unix:<path>`), or over the
hub's tailnet URL elsewhere (always an outgoing connection; tailscale tells the hub who we are).
HTTP errors come back as the error classes the hub raised (NotFound, Conflict...)."""
from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import urllib.parse
from typing import Any

from .errors import HTTP_STATUS, Fail

USER_AGENT = "cclane-multiconnect"
_BY_STATUS = {status: cls for cls, status in HTTP_STATUS.items()}


_TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
URL_RULE = ("the hub URL must be https://<device>.<tailnet>.ts.net[:port] or https://<tailnet "
            "address>[:port]")


def check_url(url: str) -> str:
    """The hub URL, if it stays on the tailnet: https to a *.ts.net name or a tailnet address.
    Plain http only to this machine (a local test proxy). Fail otherwise."""
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    try:
        on_tailnet = any(ipaddress.ip_address(host) in net for net in _TAILNET_NETS)
    except ValueError:
        on_tailnet = host.endswith(".ts.net")
    if parts.scheme == "https" and on_tailnet:
        return url.rstrip("/")
    if parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url.rstrip("/")
    raise Fail(f"{URL_RULE} (got {url})")


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


class Hub:
    def __init__(self, url: str):
        self.url = url if url.startswith("unix:") else check_url(url)

    def _connection(self, timeout: float) -> tuple[http.client.HTTPConnection, str]:
        if self.url.startswith("unix:"):
            return _UnixConnection(self.url[5:], timeout), ""
        parts = urllib.parse.urlsplit(self.url)
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(parts.netloc, timeout=timeout,
                                               context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(parts.netloc, timeout=timeout)
        return conn, parts.path.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None,
             timeout: float = 15) -> tuple[int, Any]:
        """(status, JSON answer) for a 2xx answer; a Fail subclass with the hub's reason else."""
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        try:
            conn, prefix = self._connection(timeout)
            conn.request(method, prefix + path, body=data, headers={
                "Content-Type": "application/json", "User-Agent": USER_AGENT})
            r = conn.getresponse()
            raw = r.read()
            conn.close()
        except (OSError, http.client.HTTPException):
            raise Fail(f"cannot reach the hub at {self.url}") from None
        try:
            answer = json.loads(raw or b"null")
        except ValueError:
            answer = None
        if 200 <= r.status < 300:
            return r.status, answer
        reason = answer.get("error", "") if isinstance(answer, dict) else ""
        if r.status >= 500 or not reason:
            raise Fail(f"the hub failed ({r.status}): {reason or 'no reason given'}")
        raise _BY_STATUS.get(r.status, Fail)(reason)

    def get(self, path: str, query: dict | None = None, timeout: float = 15) -> Any:
        q = {k: v for k, v in (query or {}).items() if v is not None}
        return self.call("GET", path + ("?" + urllib.parse.urlencode(q) if q else ""),
                         timeout=timeout)[1]

    def post(self, path: str, body: dict | None = None) -> Any:
        return self.call("POST", path, body or {})[1]
