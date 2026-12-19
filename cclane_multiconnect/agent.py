"""The delivery loop: take this machine's pending messages from the hub and type each one into
its lane, exactly once.

A local journal records how far each message got, before each risky step, with the claim token
this loop made for it (only that token can finish the claim on the hub):
  claiming  about to claim it on the hub        -> nothing typed: safe to try again
  sending   about to type the line              -> the line may be in: never typed again,
                                                   reported "unconfirmed" if the run stopped here
  typed     the line and Enter went in          -> reported "delivered" (again, until it lands)
So a message is never typed twice, and a message that was never typed is still delivered after
a crash, a lost answer from the hub or a tmux error. One loop runs per data dir (a lock
file), and the claim token keeps any second loop of the same device from typing the same message;
the hub runs one for its own machine (LocalTransport), `cclane-multiconnect agent` on every other
machine (HttpTransport).
"""
from __future__ import annotations

import fcntl
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Callable, Protocol

from . import config, message
from .client import Hub
from .errors import Conflict, Fail, NotFound
from .lane import SAFE_STATE, NotSafe, Tmux, hold_note
from .logs import log


class Transport(Protocol):
    def me(self) -> str: ...
    def inbox(self, since: str | None, wait: float) -> tuple[str, list[dict]]: ...
    def body(self, mid: str) -> str: ...
    def claim(self, mid: str, token: str) -> bool: ...
    def release(self, mid: str, token: str, note: str) -> None: ...
    def hold(self, mid: str, note: str) -> None: ...
    def report(self, mid: str, token: str, confirmed: bool) -> None: ...


class LocalTransport:
    """Talks to the hub's store directly (the hub delivering on its own machine)."""

    def __init__(self, store, device_id: str):
        self.store, self.device_id = store, device_id

    def me(self):
        return self.store.hub().name

    def inbox(self, since, wait):
        return self.store.inbox(self.device_id, since, wait)

    def body(self, mid):
        return self.store.visible(mid, self.device_id)["body"]

    def claim(self, mid, token):
        return self.store.claim(mid, self.device_id, token)

    def release(self, mid, token, note):
        self.store.release(mid, self.device_id, token, note)

    def hold(self, mid, note):
        self.store.hold(mid, self.device_id, note)

    def report(self, mid, token, confirmed):
        self.store.report(mid, self.device_id, token, confirmed)


class HttpTransport:
    """Talks to the hub over its tailnet URL: always an outgoing connection from this machine."""

    def __init__(self, hub: Hub):
        self.hub = hub

    def me(self):
        return self.hub.get("/v1/me")["name"]

    def inbox(self, since, wait):
        got = self.hub.get("/v1/inbox", {"since": since, "wait": wait}, timeout=wait + 15)
        return got["version"], got["messages"]

    def body(self, mid):
        return self.hub.get(f"/v1/messages/{mid}")["body"]

    def claim(self, mid, token):
        return self.hub.post(f"/v1/messages/{mid}/claim", {"token": token})["claimed"]

    def release(self, mid, token, note):
        self.hub.post(f"/v1/messages/{mid}/release", {"token": token, "note": note})

    def hold(self, mid, note):
        self.hub.post(f"/v1/messages/{mid}/hold", {"note": note})

    def report(self, mid, token, confirmed):
        self.hub.post(f"/v1/messages/{mid}/report", {"token": token, "confirmed": confirmed})


def single_loop_lock(path: Path):
    """Hold an exclusive lock for this machine's one delivery loop, or Fail if one runs."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    f = open(path, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise Fail("another delivery loop (agent or hub) is already running on this machine")
    return f


def for_machine(cfg: dict, fleet_core, transport: Transport) -> "Agent":
    """The Agent for this machine, with its journal and inbox folder in the data dir."""
    data = config.data_dir()
    return Agent(transport, Tmux(fleet_core, cfg["cc_session"]), data / "agent.db",
                 data / "inbox")


class Agent:
    def __init__(self, transport: Transport, typist, journal: Path, inbox_dir: Path,
                 say: Callable[[str], None] = log):
        self.machine_name: str | None = None  # this device's name, asked of the hub on connect
        self.transport = transport
        self.typist = typist
        self.inbox_dir = inbox_dir
        self.say = say
        self.since: str | None = None
        journal.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.journal = sqlite3.connect(str(journal), isolation_level=None, check_same_thread=False)
        self.journal.execute("create table if not exists journal (id text primary key,"
                             " stage text not null, token text not null,"
                             " reported integer not null default 0)")

    # ---- loop

    def run_forever(self, wait: float, hub_name: str, stop: threading.Event) -> None:
        """Deliver until stopped, reconnecting by itself with backoff when the hub is away."""
        backoff, connected, loss_announced = 1.0, False, False
        while not stop.is_set():
            try:
                self.run_once(wait)
            except Exception as e:  # noqa: BLE001 - the loop must survive anything and retry
                if not loss_announced:
                    reason = str(e) if isinstance(e, Fail) else f"{type(e).__name__}: {e}"
                    self.say(f"lost {hub_name}: {reason}; retrying")
                    loss_announced = True
                connected, self.machine_name = False, None
                stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            if not connected:
                self.say(f"connected to {hub_name} as {self.machine_name}")
                connected, loss_announced, backoff = True, False, 1.0

    def run_once(self, wait: float) -> None:
        """Report what is pending, then handle each pending message on its own: one bad
        message never blocks the ones behind it. A hub that cannot be reached ends the pass."""
        if self.machine_name is None:
            self.machine_name = self.transport.me()
        self._flush_reports()
        self.since, pending = self.transport.inbox(self.since, wait)
        for msg in pending:
            try:
                self._handle(msg)
            except (NotFound, Conflict) as e:
                self.say(f"{msg.get('id')}: {e}")
            except Fail:
                raise
            except Exception as e:  # noqa: BLE001 - a tmux or disk error on one message
                self.say(f"{msg.get('id')}: {type(e).__name__}: {e}")

    # ---- journal

    def _entry(self, mid: str) -> tuple[str, str] | None:
        """(stage, claim token) of a message, or None."""
        row = self.journal.execute("select stage, token from journal where id=?", (mid,)).fetchone()
        return (row[0], row[1]) if row else None

    def _set(self, mid: str, stage: str, token: str) -> None:
        self.journal.execute("insert into journal (id, stage, token) values (?, ?, ?)"
                             " on conflict(id) do update set stage=excluded.stage", (mid, stage, token))

    def _forget(self, mid: str) -> None:
        self.journal.execute("delete from journal where id=?", (mid,))

    def _report(self, mid: str, token: str, confirmed: bool) -> None:
        """Report once; a hub that no longer knows the message makes the report final too."""
        try:
            self.transport.report(mid, token, confirmed)
        except (NotFound, Conflict) as e:
            self.say(f"{mid}: report dropped: {e}")
        self.journal.execute("update journal set reported=1 where id=?", (mid,))

    def _flush_reports(self) -> None:
        rows = self.journal.execute("select id, token from journal where stage='typed'"
                                    " and reported=0").fetchall()
        for mid, token in rows:
            self._report(mid, token, True)

    # ---- one message

    def _handle(self, msg: dict) -> None:
        mid, lane = msg["id"], msg["to_lane"]
        if not message.ID_RE.match(mid) or not message.valid_lane(lane):
            self.say(f"skipped a message with a bad id or lane from the hub: {mid!r}")
            return
        stage, token = self._entry(mid) or (None, secrets.token_hex(16))
        if stage == "typed":
            self._report(mid, token, True)
            return
        if stage == "sending":  # stopped while typing: the line may be in; never type it again
            self._report(mid, token, False)
            return
        state = self.typist.lane_state(lane)
        if state != SAFE_STATE:
            self._hold(msg, hold_note(state, lane, self.machine_name))
            return
        self._set(mid, "claiming", token)
        if not self.transport.claim(mid, token):  # another loop has it, or it is past typing
            self._forget(mid)
            return
        path = self.inbox_dir / f"{mid}.md"
        config.write_private(path, self.transport.body(mid))
        sender = f"{msg['from_machine']}/{msg['from_lane']}"
        line = message.typed_line(mid, sender, msg["subject"], str(path))
        self._set(mid, "sending", token)
        try:
            self.typist.type_line(lane, line)
        except NotSafe as e:
            self._set(mid, "claiming", token)  # nothing was typed: safe to retake if release fails
            self.transport.release(mid, token, hold_note(str(e), lane, self.machine_name))
            self._forget(mid)
            return
        self._set(mid, "typed", token)
        self._report(mid, token, True)

    def _hold(self, msg: dict, note: str) -> None:
        if msg.get("note") != message.clean(note):
            self.transport.hold(msg["id"], note)

