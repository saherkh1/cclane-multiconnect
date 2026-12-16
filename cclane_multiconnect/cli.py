"""`cclane multiconnect <command>` (or `cclane-multiconnect <command>`)."""
from __future__ import annotations

import argparse
import secrets
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import VERSION, cclane_env, config, message, tailnet
from .client import Hub, check_url
from .errors import Fail
from .store import open_store

PROG = "cclane-multiconnect"


# ---- setup

def _client_id(old: dict) -> str:
    """This machine's random id, used only to make message ids; kept once made."""
    return old.get("client_id") or secrets.token_hex(8)


def cmd_setup_hub(a, fc) -> str:
    """Make this machine the hub. Its device comes from tailscale. Safe to run again."""
    url = check_url(a.url)
    old = config.load_file()
    if old and old.get("role") != "hub":
        raise Fail(f"this machine is already set up to use the hub at {old.get('hub_url')}; "
                   f"remove {config.config_path()} to start over")
    device = tailnet.this_device()
    data = config.private_data_dir()
    open_store().set_hub(device)
    config.save({**old, "role": "hub", "hub_url": url, "client_id": _client_id(old)})
    port = urllib.parse.urlsplit(url).port or 443
    return (f"hub set up for this device, {device.name}; sockets in {data}\n"
            f"publish it once with: tailscale serve --bg --https={port} "
            f"unix:{config.serve_socket()}\n"
            f"start it with: systemctl --user enable --now cclane-multiconnect-hub.service "
            f"(or in the foreground: {PROG} hub)")


def cmd_setup(a, fc) -> str:
    """Point this machine at the hub. Nothing to carry: tailscale tells the hub who we are."""
    url = check_url(a.hub)
    old = config.load_file()
    if old.get("role") == "hub":
        raise Fail("this machine is the hub; it needs no setup --hub")
    config.save({**old, "role": "machine", "hub_url": url, "client_id": _client_id(old)})
    return (f"this machine uses the hub at {url}\n"
            f"Contact it once with `{PROG} status`: it answers that this device waits for "
            f"approval, and names the `{PROG} allow <device>` command to run on the hub.\n"
            f"Then start delivery with: {PROG} agent")


def _hub_only() -> dict:
    cfg = config.load()
    if cfg.get("role") != "hub":
        raise Fail("run this on the hub machine")
    return cfg


def cmd_allow(a, fc) -> str:
    _hub_only()
    open_store().approve(a.device)
    return f"allowed {a.device}"


def cmd_forget(a, fc) -> str:
    _hub_only()
    cancelled = open_store().forget(a.device)
    return f"forgot {a.device}" + (f"; cancelled {cancelled} pending messages" if cancelled else "")


# ---- running

def cmd_hub(a, fc) -> str:
    from .hub import serve
    serve(_hub_only(), fc)
    return ""


def cmd_agent(a, fc) -> str:
    from . import agent as delivery
    from .logs import log
    cfg = config.load()
    if cfg.get("role") == "hub":
        raise Fail("the hub delivers on its own machine; no agent is needed here")
    lock = delivery.single_loop_lock(config.lock_path())
    loop = delivery.for_machine(cfg, fc, delivery.HttpTransport(_hub(cfg)))
    log(f"agent: delivering to lanes of tmux session "
        f"'{cfg['cc_session']}'. Stop with Ctrl-C.")
    stop = threading.Event()
    try:
        loop.run_forever(float(cfg["poll_wait_seconds"]), cfg["hub_url"], stop)
    except KeyboardInterrupt:
        pass
    finally:
        lock.close()
    log("agent stopped")
    return ""


# ---- messages

def _hub(cfg: dict) -> Hub:
    """On the hub machine, its local socket; elsewhere, the hub's tailnet URL."""
    if cfg.get("role") == "hub":
        return Hub(f"unix:{config.hub_socket()}")
    return Hub(cfg["hub_url"])


def _read_body(path: str | None) -> bytes:
    if path:
        try:
            return Path(path).expanduser().read_bytes()
        except OSError as e:
            raise Fail(f"cannot read {path}: {e.strerror}") from None
    if sys.stdin.isatty():
        raise Fail("give a file, or pipe the message on stdin")
    return sys.stdin.buffer.read(message.BODY_LIMIT + 1)


def cmd_send(a, fc) -> str:
    from .lane import current_lane
    cfg = config.load()
    to_machine, to_lane = message.parse_address(a.address)
    body = message.check_body(_read_body(a.file))
    from_lane = a.from_lane or current_lane()
    if not from_lane:
        raise Fail("not inside a cclane lane: pass --from <lane>")
    if not message.valid_lane(from_lane):
        raise Fail(f"lane name '{from_lane}' cannot be used: letters, digits, '_' and '-' only")
    mid = message.new_id(cfg["client_id"], from_lane, f"{to_machine}/{to_lane}", body, a.again)
    status, row = _hub(cfg).call("POST", "/v1/messages", {
        "id": mid, "from_lane": from_lane, "to_machine": to_machine, "to_lane": to_lane,
        "subject": message.subject_of(body, a.subject), "body": body})
    to = f"{row['to_machine']}/{row['to_lane']}"
    if status == 201:
        return f"sent {mid} to {to} ({row['state']})"
    return f"already sent {mid} to {to} ({row['state']})"


def cmd_ack(a, fc) -> str:
    mid = message.require_id(a.id)
    got = _hub(config.load()).post(f"/v1/messages/{mid}/read")
    return f"read {mid}" if got["read"] else f"read {mid} (already)"


def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else ""


def machine_states(info: dict) -> list[tuple[str, str, bool]]:
    """(name, state, ok) for every device the hub knows; state is the text status shows."""
    now, limit = time.time(), info["connected_seconds"]
    out = []
    for m in info["machines"]:
        connected = m["last_seen"] is not None and now - m["last_seen"] <= limit
        if not m["approved"]:
            state, ok = f"WAITING FOR APPROVAL (on the hub: {PROG} allow {m['name']})", False
        elif m["is_hub"]:
            state, ok = ("connected (hub)" if connected
                         else "NOT CONNECTED (hub delivery loop is down)"), connected
        else:
            state, ok = ("connected" if connected
                         else "NOT CONNECTED (agent off; messages wait until it connects)"), connected
        out.append((m["name"], state, ok))
    return out


def cmd_status(a, fc) -> str:
    cfg = config.load()
    hub = _hub(cfg)
    if a.id:
        m = hub.get(f"/v1/messages/{message.require_id(a.id)}")
        rows = [("from", f"{m['from_machine']}/{m['from_lane']}"),
                ("to", f"{m['to_machine']}/{m['to_lane']}"), ("subject", m["subject"]),
                ("state", m["state"]), ("sent", _when(m["sent_at"])),
                ("delivered", _when(m["delivered_at"])), ("read", _when(m["read_at"])),
                ("note", m["note"])]
        return "\n".join([m["id"]] + [f"  {k + ':':<10} {v}" for k, v in rows if v])
    out = ["machines:"] + [f"  {name}  {state}"
                           for name, state, _ in machine_states(hub.get("/v1/machines"))]
    out.append(f"sent from {hub.get('/v1/me')['name']}:")
    sent = hub.get("/v1/messages")["messages"]
    for m in sent:
        note = f"  ({m['note']})" if m["note"] else ""
        out.append(f"  {m['id']}  to {m['to_machine']}/{m['to_lane']}  {m['state']}  "
                   f"{m['subject']}{note}")
    if not sent:
        out.append("  (none)")
    return "\n".join(out)


def cmd_doctor(a, fc) -> str:
    """Each check on its own line; exit 1 after printing if any check failed."""
    lines: list[str] = ["ok    cclane found"]

    def ok(text: str) -> None:
        lines.append("ok    " + text)

    def bad(text: str) -> None:
        lines.append("FAIL  " + text)

    cfg = config.load()
    if cfg.get("role") == "hub":
        ok(f"config: hub machine, sockets in {config.data_dir()}")
        if int(cfg["serve_proxy_uid"]) != 0:
            bad("serve_proxy_uid is not 0: the serve socket trusts a non-root process "
                "(test setting only)")
    else:
        ok(f"config: hub at {cfg['hub_url']}")
    hub = _hub(cfg)
    try:
        me = hub.get("/v1/me")
        info = hub.get("/v1/machines")
    except Fail as e:
        bad(str(e))
    else:
        ok(f"hub reachable; this device is {me['name']}")
        for name, state, fine in machine_states(info):
            (ok if fine else bad)(f"{name}: {state}")
    print("\n".join(lines))
    if any(x.startswith("FAIL") for x in lines):
        raise Fail("", 1)
    return ""


# ---- entry

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=PROG, description="Messages between cclane lanes on "
                                "different machines, over your tailnet.")
    p.add_argument("--version", action="version", version=f"{PROG} {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("setup-hub", help="make this machine the hub")
    s.add_argument("--url", required=True,
                   help="the hub's tailnet URL, e.g. https://<device>.<tailnet>.ts.net:8445")
    s.set_defaults(fn=cmd_setup_hub)

    s = sub.add_parser("setup", help="use the hub from this machine")
    s.add_argument("--hub", required=True, help="the hub's tailnet URL")
    s.set_defaults(fn=cmd_setup)

    s = sub.add_parser("allow", help="hub: approve a tailnet device that contacted the hub")
    s.add_argument("device", help="its tailscale device name")
    s.set_defaults(fn=cmd_allow)

    s = sub.add_parser("forget", help="hub: remove a device (it must be approved again)")
    s.add_argument("device")
    s.set_defaults(fn=cmd_forget)

    sub.add_parser("hub", help="run the hub (foreground)").set_defaults(fn=cmd_hub)
    sub.add_parser("agent", help="run delivery on a non-hub machine (foreground, Ctrl-C stops)"
                   ).set_defaults(fn=cmd_agent)

    s = sub.add_parser("send", help="send a text message to a lane")
    s.add_argument("address", help="<machine>/<lane>, or <lane> on this machine")
    s.add_argument("file", nargs="?", help="the message file (default: stdin)")
    s.add_argument("--from", dest="from_lane", help="sending lane (default: this tmux window)")
    s.add_argument("--subject", help="short subject (default: the first line)")
    s.add_argument("--again", action="store_true", help="send even if identical to an earlier one")
    s.set_defaults(fn=cmd_send)

    s = sub.add_parser("ack", help="confirm you read a message")
    s.add_argument("id")
    s.set_defaults(fn=cmd_ack)

    s = sub.add_parser("status", help="machines and your sent messages, or one message")
    s.add_argument("id", nargs="?")
    s.set_defaults(fn=cmd_status)

    sub.add_parser("doctor", help="check this machine's setup").set_defaults(fn=cmd_doctor)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        fc = cclane_env.require()
        out = args.fn(args, fc)
    except Fail as e:
        if str(e):
            print(f"{PROG}: {e}", file=sys.stderr)
        return e.code
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
