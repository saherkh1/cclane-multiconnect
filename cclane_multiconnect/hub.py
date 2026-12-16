"""The hub: a small HTTP API on two unix sockets, no network port at all.

  serve.sock  the only thing `tailscale serve` points at (tailnet only). A connection counts only
              if it comes from tailscaled itself (the socket peer is root, checked with
              SO_PEERCRED); then the caller is the device behind the LAST X-Forwarded-For
              address, asked of tailscaled with `tailscale whois`. Any other process is refused.
  hub.sock    this machine's own commands and lanes. The caller is always the hub's own device;
              headers such as X-Forwarded-For are never read here, so nothing local can pose as
              another device.
A device that is not approved yet is refused until the owner runs `cclane-multiconnect allow`.
Both sockets are mode 600 in a 700 folder.
"""
from __future__ import annotations

import json
import re
import signal
import socket
import socketserver
import struct
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import agent as delivery
from . import config, message, tailnet
from .errors import HTTP_STATUS, BadRequest, Fail, Forbidden, NotFound, TooLarge
from .logs import log
from .store import Store, open_store
from .tailnet import Device

# A 64 KiB body of non-ASCII text can be up to six times longer once JSON-escaped.
MAX_REQUEST = 6 * message.BODY_LIMIT + 16 * 1024
MAX_WAIT = 30.0
_MSG_PATH = re.compile(r"^/v1/messages/(m-[0-9a-f]{12})(?:/(claim|release|hold|report|read))?$")


def hub_socket() -> Path:
    return config.data_dir() / "hub.sock"


def serve_socket() -> Path:
    return config.data_dir() / "serve.sock"


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Handler(BaseHTTPRequestHandler):
    server_version = "cclane-multiconnect"
    timeout = MAX_WAIT + 30  # an idle connection does not hold a thread forever
    store: Store
    cfg: dict
    from_serve: bool  # True on serve.sock, False on hub.sock

    def log_message(self, fmt, *args):  # nothing per request: ids only, and noise
        pass

    def address_string(self) -> str:  # unix sockets have no client address
        return "unix"

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        try:
            caller = self._caller()
            url = urlsplit(self.path)
            status, body = self._route(method, url.path, parse_qs(url.query), caller)
            self._json(status, body)
        except Fail as e:
            self._json(HTTP_STATUS.get(type(e), 400), {"error": str(e)})
        except Exception:  # noqa: BLE001
            self._json(500, {"error": "server error"})
            raise

    def _caller(self) -> tuple[Device, str]:
        """(device, via). On hub.sock always the hub's own device; on serve.sock the whois
        answer for the address tailscaled appended, if that device is approved."""
        if not self.from_serve:
            return self.store.hub(), "local"
        if peer_uid(self.connection) != int(self.cfg["serve_proxy_uid"]):
            raise Forbidden("this socket is only for tailscale serve")
        ip = tailnet.caller_ip(self.headers.get("X-Forwarded-For"))
        if not ip:
            raise Forbidden("no caller address from tailscale serve")
        device = tailnet.whois(ip)
        if not device or not message.valid_machine(device.name):
            raise Forbidden("caller is not a device of this tailnet")
        if not self.store.seen(device):
            raise Forbidden(f"this device ({device.name}) is waiting for approval: on the hub run "
                            f"`cclane-multiconnect allow {device.name}`")
        return device, "tailscale"

    def _input(self) -> dict:
        raw_length = self.headers.get("Content-Length", "0")
        if not raw_length.isdigit():
            raise BadRequest("bad Content-Length")
        length = int(raw_length)
        if length > MAX_REQUEST:
            raise TooLarge("request too large")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except ValueError:
            raise BadRequest("body must be JSON") from None
        if not isinstance(data, dict):
            raise BadRequest("body must be a JSON object")
        return data

    def _route(self, method: str, path: str, query: dict, caller: tuple[Device, str]):
        s = self.store
        device, via = caller
        me = device.id
        if (method, path) == ("GET", "/v1/me"):
            return 200, {"name": device.name, "via": via}
        if (method, path) == ("GET", "/v1/machines"):
            return 200, {"machines": s.devices(),
                         "connected_seconds": self.cfg["connected_seconds"]}
        if (method, path) == ("GET", "/v1/inbox"):
            since = query.get("since", [None])[0]
            try:
                wait = min(max(float(query.get("wait", ["0"])[0]), 0.0), MAX_WAIT)
            except ValueError:
                raise BadRequest("wait must be a number") from None
            version, rows = s.inbox(me, since, wait)
            return 200, {"version": version, "messages": rows}
        if (method, path) == ("GET", "/v1/messages"):
            return 200, {"messages": [s.public(r) for r in s.sent_by(me)]}
        if (method, path) == ("POST", "/v1/messages"):
            return self._send(me, self._input())
        m = _MSG_PATH.match(path)
        if not m:
            raise NotFound("not found")
        mid, action = m.groups()
        if method == "GET" and action is None:
            return 200, s.public(s.visible(mid, me), with_body=True)
        if method != "POST" or action is None:
            raise BadRequest("method not allowed")
        data = self._input()
        note = message.clean(str(data.get("note", "")))
        if action == "claim":
            return 200, {"claimed": s.claim(mid, me)}
        if action == "release":
            return 200, {"released": s.release(mid, me, note)}
        if action == "hold":
            s.hold(mid, me, note)
            return 200, {"held": True}
        if action == "report":
            return 200, {"state": s.report(mid, me, bool(data.get("confirmed")))}
        if action == "read":
            return 200, {"read": s.read(mid, me)}
        raise NotFound("not found")

    def _send(self, me: str, data: dict):
        fields = {k: data.get(k) for k in ("id", "from_lane", "to_machine", "to_lane", "body",
                                           "subject")}
        if not all(isinstance(v, str) for v in fields.values()):
            raise BadRequest("id, from_lane, to_machine, to_lane, subject and body are required")
        to_name = fields["to_machine"]
        if not message.ID_RE.match(fields["id"]) or not message.valid_lane(fields["from_lane"]) \
                or (to_name and not message.valid_machine(to_name)) \
                or not message.valid_lane(fields["to_lane"]):
            raise BadRequest("bad id, lane or machine name")
        body = message.check_body(fields["body"].encode("utf-8"))
        to = self.store.device_id(to_name) if to_name else me
        row, created = self.store.add(fields["id"], me, fields["from_lane"], to,
                                      fields["to_lane"],
                                      message.clean(fields["subject"]) or "(no subject)", body)
        return (201 if created else 200), self.store.public(row)

    def _json(self, status: int, body) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def server_bind(self) -> None:
        path = Path(self.server_address)
        if path.exists():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(path))
                raise Fail(f"a hub is already running on {path}")
            except (ConnectionRefusedError, FileNotFoundError):
                path.unlink()  # left over from a crash
            finally:
                probe.close()
        super().server_bind()
        path.chmod(0o600)

    def server_close(self) -> None:
        super().server_close()
        Path(self.server_address).unlink(missing_ok=True)


def _server(path: Path, store: Store, cfg: dict, from_serve: bool) -> UnixServer:
    handler = type("BoundHandler", (Handler,), {"store": store, "cfg": cfg,
                                                "from_serve": from_serve})
    return UnixServer(str(path), handler)


def serve(cfg: dict, fleet_core) -> None:
    """Run the hub and its own machine's delivery loop until SIGTERM or Ctrl-C."""
    data = config.data_dir()
    data.mkdir(parents=True, exist_ok=True)
    data.chmod(0o700)
    lock = delivery.single_loop_lock(delivery.lock_path())
    store = open_store()
    store.set_hub(tailnet.this_device())  # its registered name may have changed
    servers = [_server(hub_socket(), store, cfg, False), _server(serve_socket(), store, cfg, True)]
    stop = threading.Event()
    loop = delivery.for_machine(cfg, fleet_core, delivery.LocalTransport(store, store.hub().id))
    threads = [threading.Thread(target=srv.serve_forever, daemon=True) for srv in servers]
    worker = threading.Thread(target=loop.run_forever,
                              args=(float(cfg["poll_wait_seconds"]), "the hub store", stop))
    done = threading.Event()

    def shutdown(*_):
        done.set()

    signal.signal(signal.SIGTERM, shutdown)
    for t in threads + [worker]:
        t.start()
    log(f"hub for {store.hub().name} on {hub_socket()} and {serve_socket()}")
    try:
        done.wait()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        store.close()
        for srv in servers:
            srv.shutdown()
            srv.server_close()
        worker.join(timeout=10)  # let a line being typed finish
        lock.close()
        log("hub stopped")
