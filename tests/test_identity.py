"""Who is calling: the Tailscale device behind tailscale serve, or this machine on the local socket.
Includes the forge attempts: no caller can make the hub believe it is another device."""
from __future__ import annotations

import http.client
import json
import socket
import stat
import urllib.request

from conftest import free_port, msg_id, typed, wait_for


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=10)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(self.path))


def over_socket(path, method, url, headers=None, body=None) -> tuple[int, dict]:
    conn = UnixConnection(path)
    data = json.dumps(body).encode() if body is not None else None
    conn.request(method, url, body=data, headers={"Content-Type": "application/json",
                                                  **(headers or {})})
    r = conn.getresponse()
    return r.status, json.loads(r.read())


def over_http(url, headers=None) -> tuple[int, dict]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_me_names_the_device_through_serve_and_this_machine_locally(net):
    net.start_hub()
    assert over_http(net.url + "/v1/me") == (200, {"name": "laptop-box", "via": "tailscale"})
    assert over_socket(net.office.data / "hub.sock", "GET", "/v1/me") == (
        200, {"name": "office-box", "via": "local"})


def test_a_new_device_waits_until_it_is_allowed(net, make_machine):
    net.start_hub()
    tablet = make_machine("tablet")
    port = free_port()
    net.serve_as("100.64.0.3", port)
    tablet.ok("setup", "--hub", f"http://127.0.0.1:{port}")

    r = tablet.run("status")
    assert r.returncode == 1
    assert r.stderr == ("cclane-multiconnect: this device (tablet-box) is waiting for approval: "
                        "on the hub run `cclane-multiconnect allow tablet-box`\n")
    assert ("  tablet-box  WAITING FOR APPROVAL (on the hub: cclane-multiconnect allow tablet-box)"
            in net.office.ok("status").splitlines())
    refused = net.laptop.run("send", "tablet-box/x", "--from", "client", input="hi\n")
    assert refused.stderr == "cclane-multiconnect: no approved machine named tablet-box\n"

    assert net.office.ok("allow", "tablet-box") == "allowed tablet-box\n"
    assert tablet.ok("status").splitlines() == [
        "machines:",
        "  laptop-box  NOT CONNECTED (agent off; messages wait until it connects)",
        "  office-box  connected (hub)",
        "  tablet-box  NOT CONNECTED (agent off; messages wait until it connects)",
        "sent from tablet-box:",
        "  (none)"]


def test_a_device_not_in_the_tailnet_is_refused(net):
    net.start_hub()
    port = free_port()
    net.serve_as("100.64.0.99", port)
    assert over_http(f"http://127.0.0.1:{port}/v1/me") == (
        403, {"error": "caller is not a device of this tailnet"})


def test_forged_address_is_replaced_by_serve(net):
    net.start_hub()
    got = over_http(net.url + "/v1/me", {"X-Forwarded-For": "100.64.0.1"})
    assert got == (200, {"name": "laptop-box", "via": "tailscale"})


def test_forged_address_kept_by_an_appending_proxy_is_refused(net):
    net.start_hub()
    port = free_port()
    net.serve_as("100.64.0.2", port, mode="append")
    assert over_http(f"http://127.0.0.1:{port}/v1/me", {"X-Forwarded-For": "100.64.0.1"}) == (
        403, {"error": "no caller address from tailscale serve"})


def test_two_forwarded_for_headers_are_refused(net):
    net.start_hub(approve_laptop=False)
    conn = UnixConnection(net.serve_sock)
    conn.putrequest("GET", "/v1/me")
    conn.putheader("X-Forwarded-For", "100.64.0.1")
    conn.putheader("X-Forwarded-For", "100.64.0.2")
    conn.endheaders()
    r = conn.getresponse()
    assert (r.status, json.loads(r.read())) == (
        403, {"error": "no caller address from tailscale serve"})


def test_the_hub_device_coming_through_serve_is_refused(net):
    net.start_hub()
    port = free_port()
    net.serve_as("100.64.0.1", port)  # a local process that went out to the tailnet URL
    assert over_http(f"http://127.0.0.1:{port}/v1/me") == (
        403, {"error": "the hub's own device must use the local socket, not tailscale serve"})


def test_a_device_of_another_tailnet_is_refused(net, tailnet):
    data = json.loads(tailnet.read_text())
    data["nodes"]["100.64.0.4"] = {"id": "nShared4CNTRL", "name": "laptop-box",
                                   "domain": "other.ts.net"}
    tailnet.write_text(json.dumps(data))
    net.start_hub()
    port = free_port()
    net.serve_as("100.64.0.4", port)
    assert over_http(f"http://127.0.0.1:{port}/v1/me") == (
        403, {"error": "caller is not a device of this tailnet"})


def test_a_new_device_cannot_take_an_approved_device_name(net, tailnet):
    data = json.loads(tailnet.read_text())
    data["nodes"]["100.64.0.5"] = {"id": "nImpost5CNTRL", "name": "laptop-box"}
    tailnet.write_text(json.dumps(data))
    net.start_hub()
    port = free_port()
    net.serve_as("100.64.0.5", port)
    assert over_http(f"http://127.0.0.1:{port}/v1/me") == (403, {"error": (
        "this device (laptop-box~nImpost5) is waiting for approval: on the hub run "
        "`cclane-multiconnect allow laptop-box~nImpost5`")})
    assert over_http(net.url + "/v1/me") == (200, {"name": "laptop-box", "via": "tailscale"})


def test_local_process_cannot_pose_as_another_device_on_the_local_socket(net, lanes):
    api = lanes.start(net.laptop.session, "client")
    net.start_hub()
    net.start_agent()
    status, row = over_socket(net.office.data / "hub.sock", "POST", "/v1/messages",
                              {"X-Forwarded-For": "100.64.0.2",
                               "Tailscale-User-Login": "owner@example.com"},
                              {"id": "m-0000000000aa", "from_lane": "client",
                               "to_machine": "laptop-box", "to_lane": "client",
                               "subject": "forged", "body": "forged\n"})
    assert status == 201
    assert row["from_machine"] == "office-box"
    wait_for(lambda: typed(api))
    assert " from office-box/client " in typed(api)[0]


def test_local_process_cannot_use_the_serve_socket(net):
    net.office.set_config(serve_proxy_uid=0)  # production: only root (tailscaled) may connect
    net.start_hub(approve_laptop=False)
    got = over_socket(net.serve_sock, "GET", "/v1/me", {"X-Forwarded-For": "100.64.0.2"})
    assert got == (403, {"error": "this socket is only for tailscale serve"})


def test_serve_without_a_caller_address_is_refused(net):
    net.start_hub(approve_laptop=False)
    assert over_socket(net.serve_sock, "GET", "/v1/me") == (
        403, {"error": "no caller address from tailscale serve"})


def test_forget_cancels_pending_messages_and_sends_the_device_back_to_waiting(net):
    net.start_hub()
    to_laptop = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", input="a\n"))
    from_laptop = msg_id(net.laptop.ok("send", "office-box/nolane", "--from", "client",
                                       input="b\n"))
    assert net.office.ok("forget", "laptop-box") == (
        "forgot laptop-box; cancelled 2 pending messages\n")
    lines = net.office.ok("status").splitlines()
    assert f"  {to_laptop}  to (forgotten device)/client  cancelled  a  (cancelled: laptop-box " \
           "was forgotten)" in lines
    assert "  state:     cancelled" in net.office.ok("status", to_laptop).splitlines()
    r = net.laptop.run("status")
    assert r.returncode == 1
    assert r.stderr == ("cclane-multiconnect: this device (laptop-box) is waiting for approval: "
                        "on the hub run `cclane-multiconnect allow laptop-box`\n")
    net.office.ok("allow", "laptop-box")
    r = net.laptop.run("status", from_laptop)
    assert "  state:     cancelled" in r.stdout.splitlines()


def test_admin_commands_refuse_what_they_cannot_do(net, make_machine):
    net.start_hub()
    assert net.office.run("allow", "nobody").stderr == (
        "cclane-multiconnect: no device named nobody has contacted the hub\n")
    assert net.office.run("forget", "office-box").stderr == (
        "cclane-multiconnect: no device named office-box (the hub's own device cannot be "
        "forgotten)\n")
    assert net.office.run("setup", "--hub", net.url).stderr == (
        "cclane-multiconnect: this machine is the hub; it needs no setup --hub\n")
    assert net.laptop.run("setup-hub", "--url", "https://hub.example.ts.net:8445").stderr == (
        f"cclane-multiconnect: this machine is already set up to use the hub at {net.url}; "
        f"remove {net.laptop.conf / 'config.json'} to start over\n")
    assert net.laptop.run("allow", "x").stderr == "cclane-multiconnect: run this on the hub machine\n"


def test_a_hub_url_off_the_tailnet_is_refused(make_machine):
    m = make_machine("careless")
    r = m.run("setup", "--hub", "http://hub.example.com")
    assert r.returncode == 1
    assert r.stderr == ("cclane-multiconnect: the hub URL must be "
                        "https://<device>.<tailnet>.ts.net[:port] or https://<tailnet address>[:port] "
                        "(got http://hub.example.com)\n")


def test_renamed_device_keeps_its_messages_and_takes_the_new_name(net, lanes, tailnet):
    client = lanes.start(net.laptop.session, "client")
    net.start_hub()
    mid = msg_id(net.office.ok("send", "laptop-box/client", "--from", "api", input="before\n"))
    data = json.loads(tailnet.read_text())
    data["nodes"]["100.64.0.2"]["name"] = "laptop-new"
    tailnet.write_text(json.dumps(data))
    net.start_agent()
    wait_for(lambda: typed(client))
    assert typed(client)[0].split()[2] == mid
    lines = net.office.ok("status").splitlines()
    assert "  laptop-new  connected" in lines
    assert f"  {mid}  to laptop-new/client  delivered  before" in lines


def test_sockets_are_private(net):
    net.start_hub()
    for sock in ("hub.sock", "serve.sock"):
        assert stat.S_IMODE((net.office.data / sock).stat().st_mode) == 0o600
    assert stat.S_IMODE(net.office.data.stat().st_mode) == 0o700
