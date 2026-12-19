"""The hub: a small HTTP API on two unix sockets, no network port at all.

  serve.sock  the only thing `tailscale serve` points at (tailnet only). A connection counts only
              if it comes from tailscaled itself (the socket peer is root, checked with
              SO_PEERCRED); then the caller is the device behind the LAST X-Forwarded-For
              address, asked of tailscaled with `tailscale whois`. Any other process is refused.
  hub.sock    this machine's own commands and lanes. The caller is always the hub's own device;
              headers such as X-Forwarded-For are never read here, so nothing local can pose as
              another device.
Also refused on serve.sock: the hub's own device (a local process that went out to the tailnet
URL; local callers use hub.sock), devices of another tailnet (shared in), and addresses tailscaled
cannot name. Every device of the hub's own tailnet is accepted at its first contact. Both sockets
are mode 600 in a 700 folder. Linux only (SO_PEERCRED).
"""
from __future__ import annotations

import json
import math
import re
import signal
import socket
import socketserver
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import agent as delivery
from . import config, message, tailnet
from .errors import (HTTP_STATUS, BadRequest, Fail, Forbidden, MethodNotAllowed, NotFound,
                     TooLarge)
from .logs import log
from .store import Store, open_store
from .tailnet import Device

# A 64 KiB body of non-ASCII text can be up to six times longer once JSON-escaped.
MAX_REQUEST = 6 * message.BODY_LIMIT + 16 * 1024
MAX_WAIT = 30.0
MAX_CONNECTIONS = 64  # per socket; more are closed at once
_MSG_PATH = re.compile(r"^/v1/messages/(m-[0-9a-f]{12})(?:/(claim|release|hold|report|read))?$")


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
        except Fail as e:  # the named kinds are the caller's fault; a plain Fail is the hub's
            self._json(HTTP_STATUS.get(type(e), 503), {"error": str(e)})
        except Exception:  # noqa: BLE001
            self._json(500, {"error": "server error"})
            raise

    def _caller(self) -> tuple[Device, str]:
        """(device, via). On hub.sock always the hub's own device; on serve.sock the device of
        this tailnet that tailscaled says is behind the forwarded address."""
        hub = self.store.hub()
        if not self.from_serve:
            return hub, "local"
        if peer_uid(self.connection) != int(self.cfg["serve_proxy_uid"]):
            raise Forbidden("this socket is only for tailscale serve")
        ip = tailnet.caller_ip(self.headers.get_all("X-Forwarded-For") or [])
        if not ip:
            raise Forbidden("no caller address from tailscale serve")
        device = tailnet.whois(ip, float(self.cfg["whois_cache_seconds"]))
        if not device or not device.domain or device.domain != self.cfg["tailnet_domain"]:
            raise Forbidden("caller is not a device of this tailnet")
        if device.id == hub.id:
            raise Forbidden("the hub's own device must use the local socket, not tailscale serve")
        if not message.valid_machine(device.name):
            raise Forbidden(f"device name {device.name!r} cannot be used as a machine name")
        if device.name == hub.name:  # the hub was renamed and another device has its old name
            self.store.set_hub(tailnet.this_device())
        self.store.seen(device)
        return device, "tailscale"

    def _input(self) -> dict:
        raw_length = self.headers.get("Content-Length", "0")
        if not (raw_length.isascii() and raw_length.isdigit()):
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
        caller_id = device.id
        if (method, path) == ("GET", "/v1/me"):
            return 200, {"name": device.name, "via": via}
        if (method, path) == ("GET", "/v1/machines"):
            # "connected" is judged here, on the hub's clock: callers' clocks may be off
            now, limit = time.time(), self.cfg["connected_seconds"]
            return 200, {"machines": [
                {**m, "connected": m["last_seen"] is not None and now - m["last_seen"] <= limit}
                for m in s.devices()]}
        if (method, path) == ("GET", "/v1/inbox"):
            since = query.get("since", [None])[0]
            try:
                wait = float(query.get("wait", ["0"])[0])
            except ValueError:
                wait = float("nan")
            if not math.isfinite(wait):
                raise BadRequest("wait must be a number")
            wait = min(max(wait, 0.0), MAX_WAIT)
            version, rows = s.inbox(caller_id, since, wait)
            return 200, {"version": version, "messages": rows}
        if (method, path) == ("GET", "/v1/messages"):
            return 200, {"messages": [s.public(r) for r in s.sent_by(caller_id)]}
        if (method, path) == ("POST", "/v1/messages"):
            return self._send(caller_id, self._input())
        m = _MSG_PATH.match(path)
        if not m:
            raise NotFound("not found")
        mid, action = m.groups()
        if method == "GET" and action is None:
            return 200, s.public(s.visible(mid, caller_id), with_body=True)
        if method != "POST" or action is None:
            raise MethodNotAllowed("method not allowed")
        data = self._input()
        note = message.clean(str(data.get("note", "")))
        token = str(data.get("token", ""))
        if action in ("claim", "release", "report") and not token:
            raise BadRequest("a claim token is required")
        if action == "claim":
            return 200, {"claimed": s.claim(mid, caller_id, token)}
        if action == "release":
            return 200, {"released": s.release(mid, caller_id, token, note)}
        if action == "hold":
            s.hold(mid, caller_id, note)
            return 200, {"held": True}
        if action == "report":
            return 200, {"state": s.report(mid, caller_id, token, bool(data.get("confirmed")))}
        return 200, {"read": s.read(mid, caller_id)}  # action == "read"

    def _send(self, caller_id: str, data: dict):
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
        to = self._recipient(to_name) if to_name else caller_id
        row, created = self.store.add(fields["id"], caller_id, fields["from_lane"], to,
                                      fields["to_lane"],
                                      message.clean(fields["subject"]) or "(no subject)", body)
        return (201 if created else 200), self.store.public(row)

    def _recipient(self, name: str) -> str:
        """The id of the device of this tailnet that holds the name now. A device that never
        contacted the hub is recorded, and its messages wait for its first contact."""
        device = tailnet.device_named(name)
        if not device:
            raise NotFound(f"no machine named {name} in this tailnet")
        hub = self.store.hub()
        if device.id != hub.id and device.name == hub.name:
            self.store.set_hub(tailnet.this_device())
        self.store.seen(device)
        return device.id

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

    def __init__(self, *args, **kw):
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args, **kw)

    def server_bind(self) -> None:
        path = Path(self.server_address)
        if path.exists() or path.is_symlink():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(path))
                raise Fail(f"a hub is already running on {path}")
            except (ConnectionRefusedError, FileNotFoundError):
                path.unlink()  # left over from a crash
            except PermissionError:
                raise Fail(f"{path} belongs to someone else; remove it by hand") from None
            finally:
                probe.close()
        super().server_bind()
        path.chmod(0o600)

    def process_request(self, request, client_address) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)  # too many connections at once
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def server_close(self) -> None:
        super().server_close()
        Path(self.server_address).unlink(missing_ok=True)


def _server(path: Path, store: Store, cfg: dict, from_serve: bool) -> UnixServer:
    handler = type("BoundHandler", (Handler,), {"store": store, "cfg": cfg,
                                                "from_serve": from_serve})
    return UnixServer(str(path), handler)


def serve(cfg: dict, fleet_core) -> None:
    """Run the hub and its own machine's delivery loop until SIGTERM or Ctrl-C."""
    if not hasattr(socket, "SO_PEERCRED"):
        raise Fail("the hub runs on Linux only (it needs SO_PEERCRED); other machines run `agent`")
    config.private_data_dir()
    lock = delivery.single_loop_lock(config.lock_path())
    store = open_store()
    me = tailnet.this_device()
    store.set_hub(me)  # its registered name may have changed
    cfg = {**cfg, "tailnet_domain": me.domain}
    servers = [_server(config.hub_socket(), store, cfg, False),
               _server(config.serve_socket(), store, cfg, True)]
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
    log(f"hub for {store.hub().name} on {config.hub_socket()} and {config.serve_socket()}")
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
