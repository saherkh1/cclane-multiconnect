"""The hub's state: tailnet devices (approved or waiting) and messages, plus an append-only log.

Messages refer to devices by their Tailscale StableID, so a renamed device keeps its messages;
names are looked up when a message is shown.

A message moves queued -> typing -> delivered | unconfirmed -> read.
  typing       the receiving machine claimed it and is typing the line
  unconfirmed  that machine stopped in the middle of typing and cannot tell whether the line
               went in; it is never typed again, so a message is never delivered twice
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from . import config
from .errors import Conflict, Forbidden, NotFound
from .tailnet import Device

SCHEMA = """
create table if not exists devices (
  id text primary key,
  name text not null,
  approved integer not null default 0,
  is_hub integer not null default 0,
  first_seen real not null,
  last_seen real
);
create table if not exists messages (
  id text primary key,
  from_machine text not null, from_lane text not null,
  to_machine text not null, to_lane text not null,
  subject text not null, body text not null,
  state text not null default 'queued',
  sent_at real not null, delivered_at real, read_at real,
  note text not null default ''
);
create index if not exists messages_to on messages (to_machine, state);
"""

DELIVERED = ("delivered", "unconfirmed")
_PUBLIC = ("id", "from_machine", "from_lane", "to_machine", "to_lane", "subject", "state",
           "sent_at", "delivered_at", "read_at", "note")




def open_store() -> "Store":
    d = config.data_dir()
    return Store(d / "hub.db", d / "messages.jsonl")


class Store:
    """All access goes through one connection under one lock."""

    def __init__(self, db_path: Path, log_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode=wal")
        self.db.executescript(SCHEMA)
        db_path.chmod(0o600)
        self.log_path = log_path
        self.lock = threading.Lock()
        self.changed = threading.Condition(self.lock)
        self.boot = secrets.token_hex(4)
        self.counter = 0
        self.closing = False

    def close(self) -> None:
        """Wake every waiting long poll so the hub can stop."""
        with self.lock:
            self.closing = True
            self.changed.notify_all()

    # ---- devices

    def set_hub(self, device: Device) -> None:
        """The hub's own device: always approved."""
        with self.lock:
            self.db.execute("update devices set is_hub=0 where id<>?", (device.id,))
            self.db.execute(
                "insert into devices (id, name, approved, is_hub, first_seen) values (?,?,1,1,?)"
                " on conflict(id) do update set name=excluded.name, approved=1, is_hub=1",
                (device.id, device.name, time.time()))

    def hub(self) -> Device:
        with self.lock:
            row = self.db.execute("select id, name from devices where is_hub=1").fetchone()
        if not row:
            raise NotFound("the hub has no device yet: run setup-hub")
        return Device(row["id"], row["name"])

    def seen(self, device: Device) -> bool:
        """Record a contact (a new device starts out waiting) and refresh its name.
        True if the device is approved."""
        with self.lock:
            self.db.execute("insert into devices (id, name, first_seen) values (?,?,?)"
                            " on conflict(id) do update set name=excluded.name",
                            (device.id, device.name, time.time()))
            row = self.db.execute("select approved from devices where id=?", (device.id,)).fetchone()
            return bool(row["approved"])

    def approve(self, name: str) -> None:
        with self.lock:
            if self.db.execute("update devices set approved=1 where name=?", (name,)).rowcount == 0:
                raise NotFound(f"no device named {name} has contacted the hub")

    def forget(self, name: str) -> None:
        """Remove a device: its next contact waits for approval again."""
        with self.lock:
            if self.db.execute("delete from devices where name=? and is_hub=0",
                               (name,)).rowcount == 0:
                raise NotFound(f"no device named {name} (the hub's own device cannot be forgotten)")

    def device_id(self, name: str) -> str:
        """The approved device with this name."""
        with self.lock:
            row = self.db.execute("select id from devices where name=? and approved=1",
                                  (name,)).fetchone()
        if not row:
            raise NotFound(f"no approved machine named {name}")
        return row["id"]

    def devices(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.db.execute(
                "select name, approved, is_hub, last_seen from devices order by name")]

    def public(self, row: dict, with_body: bool = False) -> dict:
        """A message as callers see it: device names instead of ids."""
        with self.lock:
            names = {r["id"]: r["name"] for r in self.db.execute(
                "select id, name from devices where id in (?, ?)",
                (row["from_machine"], row["to_machine"]))}
        out = {k: row[k] for k in _PUBLIC}
        for k in ("from_machine", "to_machine"):
            out[k] = names.get(row[k], "(forgotten device)")
        if with_body:
            out["body"] = row["body"]
        return out

    # ---- messages

    def add(self, mid: str, from_machine: str, from_lane: str, to_machine: str, to_lane: str,
            subject: str, body: str) -> tuple[dict, bool]:
        """(message, created). Sending the same id again returns the stored message."""
        with self.lock:
            old = self._get(mid)
            if old:
                same = (old["from_machine"], old["to_machine"], old["to_lane"], old["body"]) == \
                       (from_machine, to_machine, to_lane, body)
                if not same:
                    raise Conflict("message id already used for another message")
                return old, False
            self.db.execute(
                "insert into messages (id, from_machine, from_lane, to_machine, to_lane, subject,"
                " body, sent_at) values (?,?,?,?,?,?,?,?)",
                (mid, from_machine, from_lane, to_machine, to_lane, subject, body, time.time()))
            row = self._get(mid)
            self._log("sent", row, body=body)
            self.counter += 1
            self.changed.notify_all()
            return row, True

    def get(self, mid: str) -> dict | None:
        with self.lock:
            return self._get(mid)

    def _get(self, mid: str) -> dict | None:
        row = self.db.execute("select * from messages where id=?", (mid,)).fetchone()
        return dict(row) if row else None

    def visible(self, mid: str, machine: str) -> dict:
        """A message its sender or receiver may see; NotFound for anyone else."""
        row = self.get(mid)
        if not row or machine not in (row["from_machine"], row["to_machine"]):
            raise NotFound(f"no message {mid}")
        return row

    def sent_by(self, machine: str, limit: int = 50) -> list[dict]:
        with self.lock:
            rows = self.db.execute("select * from messages where from_machine=?"
                                   " order by sent_at desc limit ?", (machine, limit))
            return [dict(r) for r in rows]

    def version(self) -> str:
        return f"{self.boot}-{self.counter}"

    def inbox(self, machine: str, since: str | None, wait: float) -> tuple[str, list[dict]]:
        """Pending messages for a machine, without bodies. Waits up to `wait` seconds while
        nothing new arrived since the version the caller saw; a new hub process answers at once."""
        with self.lock:
            self.db.execute("update devices set last_seen=? where id=?", (time.time(), machine))
            if since == self.version() and wait > 0:
                self.changed.wait_for(lambda: self.closing or since != self.version(),
                                      timeout=wait)
            rows = self.db.execute(
                "select * from messages where to_machine=? and state in ('queued','typing')"
                " order by sent_at", (machine,))
            rows = [dict(r) for r in rows]
        return self.version(), [self.public(r) for r in rows]

    def claim(self, mid: str, machine: str) -> bool:
        """queued -> typing for the receiving machine. A message already typing for that same
        machine is its own unfinished claim (one delivery loop per machine), so it is claimed
        again. False when the message is past typing."""
        with self.lock:
            row = self._own(mid, machine)
            if row["state"] == "typing":
                return True
            if row["state"] != "queued":
                return False
            self.db.execute("update messages set state='typing', note='' where id=?", (mid,))
            self._log("typing", row)
            return True

    def release(self, mid: str, machine: str, note: str) -> bool:
        """typing -> queued: nothing was typed after all. Not logged: no delivery happened."""
        with self.lock:
            self._own(mid, machine)
            return self.db.execute("update messages set state='queued', note=? where id=? and"
                                   " state='typing'", (note, mid)).rowcount == 1

    def hold(self, mid: str, machine: str, note: str) -> None:
        with self.lock:
            self._own(mid, machine)
            self.db.execute("update messages set note=? where id=? and state='queued'", (note, mid))

    def report(self, mid: str, machine: str, confirmed: bool) -> str:
        """typing -> delivered (line typed) or unconfirmed. Repeating a report is harmless."""
        state = "delivered" if confirmed else "unconfirmed"
        with self.lock:
            row = self._own(mid, machine)
            if row["state"] == "typing":
                self.db.execute("update messages set state=?, delivered_at=?, note='' where id=?",
                                (state, time.time(), mid))
                self._log(state, row)
                return state
            if row["state"] in DELIVERED + ("read",):
                return row["state"]
            raise Conflict(f"{mid} is {row['state']}, not being typed")

    def read(self, mid: str, machine: str) -> bool:
        """delivered|unconfirmed -> read. True if newly read, False if it already was."""
        with self.lock:
            row = self._get(mid)
            if not row:
                raise NotFound(f"no message {mid}")
            if row["to_machine"] != machine:
                raise Forbidden(f"{mid} was not sent to this machine")
            if row["state"] == "read":
                return False
            if row["state"] not in DELIVERED:
                raise Conflict(f"{mid} has not been delivered yet")
            self.db.execute("update messages set state='read', read_at=? where id=?",
                            (time.time(), mid))
            self._log("read", row)
            return True

    def _own(self, mid: str, machine: str) -> dict:
        row = self._get(mid)
        if not row or row["to_machine"] != machine:
            raise NotFound(f"no message {mid} for this machine")
        return row

    def _log(self, event: str, row: dict, body: str | None = None) -> None:
        """One JSON line per event, in a file only the owner can read. Called with the lock held."""
        names = {r["id"]: r["name"] for r in self.db.execute("select id, name from devices")}
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, "id": row["id"],
                 "from": f"{names.get(row['from_machine'], row['from_machine'])}/{row['from_lane']}",
                 "to": f"{names.get(row['to_machine'], row['to_machine'])}/{row['to_lane']}",
                 "subject": row["subject"]}
        if body is not None:
            entry["body"] = body
        fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
