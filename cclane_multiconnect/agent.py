"""The delivery loop: take this machine's pending messages from the hub and type each one into
its lane, exactly once.

A local journal records how far each message got, before each risky step:
  claiming  about to claim it on the hub        -> nothing typed: safe to try again
  sending   about to type the line              -> the line may be in: never typed again,
                                                   reported "unconfirmed" if the run stopped here
  typed     the line and Enter went in          -> reported "delivered" (again, until it lands)
So a message is never typed twice, and a message that was never typed is still delivered after
a crash, a lost answer from the hub or a tmux error. One loop runs per machine (a lock file);
the hub runs one for its own machine (LocalTransport), `cclane-multiconnect agent` on every other
machine (HttpTransport).
"""
from __future__ import annotations

import fcntl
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
    def claim(self, mid: str) -> bool: ...
    def release(self, mid: str, note: str) -> None: ...
    def hold(self, mid: str, note: str) -> None: ...
    def report(self, mid: str, confirmed: bool) -> None: ...


class LocalTransport:
    """Talks to the hub's store directly (the hub delivering on its own machine)."""

    def __init__(self, store, machine: str):
        self.store, self.machine = store, machine

    def me(self):
        return self.store.hub().name

    def inbox(self, since, wait):
        return self.store.inbox(self.machine, since, wait)

    def body(self, mid):
        return self.store.visible(mid, self.machine)["body"]

    def claim(self, mid):
        return self.store.claim(mid, self.machine)

    def release(self, mid, note):
        self.store.release(mid, self.machine, note)

    def hold(self, mid, note):
        self.store.hold(mid, self.machine, note)

    def report(self, mid, confirmed):
        self.store.report(mid, self.machine, confirmed)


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

    def claim(self, mid):
        return self.hub.post(f"/v1/messages/{mid}/claim")[1]["claimed"]

    def release(self, mid, note):
        self.hub.post(f"/v1/messages/{mid}/release", {"note": note})

    def hold(self, mid, note):
        self.hub.post(f"/v1/messages/{mid}/hold", {"note": note})

    def report(self, mid, confirmed):
        self.hub.post(f"/v1/messages/{mid}/report", {"confirmed": confirmed})


def lock_path() -> Path:
    return config.data_dir() / "delivery.lock"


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
        self.machine: str | None = None  # this device's name, asked of the hub on connect
        self.transport = transport
        self.typist = typist
        self.inbox_dir = inbox_dir
        self.say = say
        self.since: str | None = None
        journal.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.journal = sqlite3.connect(str(journal), isolation_level=None, check_same_thread=False)
        self.journal.execute("create table if not exists journal (id text primary key,"
                             " stage text not null, reported integer not null default 0)")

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
                connected, self.machine = False, None
                stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            if not connected:
                self.say(f"connected to {hub_name} as {self.machine}")
                connected, loss_announced, backoff = True, False, 1.0

    def run_once(self, wait: float) -> None:
        """Report what is pending, then handle each pending message on its own: one bad
        message never blocks the ones behind it. A hub that cannot be reached ends the pass."""
        if self.machine is None:
            self.machine = self.transport.me()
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

    def _stage(self, mid: str) -> str | None:
        row = self.journal.execute("select stage from journal where id=?", (mid,)).fetchone()
        return row[0] if row else None

    def _set(self, mid: str, stage: str) -> None:
        self.journal.execute("insert into journal (id, stage) values (?, ?) on conflict(id)"
                             " do update set stage=excluded.stage", (mid, stage))

    def _forget(self, mid: str) -> None:
        self.journal.execute("delete from journal where id=?", (mid,))

    def _report(self, mid: str, confirmed: bool) -> None:
        """Report once; a hub that no longer knows the message makes the report final too."""
        try:
            self.transport.report(mid, confirmed)
        except (NotFound, Conflict) as e:
            self.say(f"{mid}: report dropped: {e}")
        self.journal.execute("update journal set reported=1 where id=?", (mid,))

    def _flush_reports(self) -> None:
        rows = self.journal.execute("select id from journal where stage='typed' and reported=0")
        for (mid,) in rows.fetchall():
            self._report(mid, True)

    # ---- one message

    def _handle(self, msg: dict) -> None:
        mid, lane = msg["id"], msg["to_lane"]
        if not message.ID_RE.match(mid) or not message.valid_lane(lane):
            self.say(f"skipped a message with a bad id or lane from the hub: {mid!r}")
            return
        stage = self._stage(mid)
        if stage == "typed":
            self._report(mid, True)
            return
        if stage == "sending":  # stopped while typing: the line may be in; never type it again
            self._report(mid, False)
            return
        state = self.typist.lane_state(lane)
        if state != SAFE_STATE:
            self._hold(msg, hold_note(state, lane, self.machine))
            return
        self._set(mid, "claiming")
        if not self.transport.claim(mid):
            self._forget(mid)
            return
        path = self.inbox_dir / f"{mid}.md"
        config.write_private(path, self.transport.body(mid))
        sender = f"{msg['from_machine']}/{msg['from_lane']}"
        line = message.typed_line(mid, sender, msg["subject"], str(path))
        self._set(mid, "sending")
        try:
            self.typist.type_line(lane, line)
        except NotSafe as e:
            self.transport.release(mid, hold_note(str(e), lane, self.machine))
            self._forget(mid)
            return
        self._set(mid, "typed")
        self._report(mid, True)

    def _hold(self, msg: dict, note: str) -> None:
        if msg.get("note") != message.clean(note):
            self.transport.hold(msg["id"], note)

