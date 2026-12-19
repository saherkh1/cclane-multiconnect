"""A stand-in for `tailscale serve`: an HTTP proxy from 127.0.0.1:<port> to the hub's serve socket
that puts the caller's tailnet address in X-Forwarded-For.

  python fake_serve.py <port> <serve.sock> <caller ip> [set|append]

set (default) replaces whatever the caller sent, as current tailscale serve does; append adds
the address after the caller's own value, as older proxies do.
"""
import http.client
import socket
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, SOCK, CALLER_IP = int(sys.argv[1]), sys.argv[2], sys.argv[3]
MODE = sys.argv[4] if len(sys.argv) > 4 else "set"
HOP = {"host", "connection", "keep-alive", "transfer-encoding"}


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCK)


class Proxy(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in HOP | {"x-forwarded-for"}}
        seen = self.headers.get("X-Forwarded-For")
        headers["X-Forwarded-For"] = (f"{seen}, {CALLER_IP}" if seen and MODE == "append"
                                      else CALLER_IP)
        conn = UnixConnection("hub", timeout=120)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
        except OSError:
            self.send_error(502)
            return
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in HOP | {"content-length"}:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _forward


httpd = ThreadingHTTPServer(("127.0.0.1", PORT), Proxy)
httpd.daemon_threads = True
print("ready", flush=True)
httpd.serve_forever()
