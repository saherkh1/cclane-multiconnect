"""The hub's state: tailnet devices (approved or waiting) and messages, plus an append-only log.

Devices are keyed by their Tailscale StableID; a device name is unique at any moment, as in
Tailscale. Messages refer to devices by id (`from_device`, `to_device`), so a renamed device keeps
its messages; callers see names.

A message moves queued -> typing -> delivered | unconfirmed -> read, or to cancelled.
  typing       the receiving device claimed it with a claim token and is typing the line; only
               that token may finish (or retake) the claim, so two delivery loops on one device
               can never both type it
  unconfirmed  the receiver stopped in the middle of typing and cannot tell whether the line went
               in; it is never typed again, so a message is never delivered twice
  cancelled    its sender or receiver was forgotten before it was delivered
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
from .errors import Conflict, NotFound
from .tailnet import Device

SCHEMA = """
create table if not exists devices (
  id text primary key,
  name text not null unique,
  approved integer not null default 0,
  is_hub integer not null default 0,
  first_seen real not null,
  last_seen real
);
create table if not exists messages (
  id text primary key,
  from_device text not null, from_lane text not null,
  to_device text not null, to_lane text not null,
  subject text not null, body text not null,
  state text not null default 'queued',
  claim_token text,
  sent_at real not null, delivered_at real, read_at real,
  note text not null default ''
);
create index if not exists messages_to on messages (to_device, state);
"""

DELIVERED = ("delivered", "unconfirmed")
_PUBLIC = ("id", "from_lane", "to_lane", "subject", "state", "sent_at", "delivered_at",
           "read_at", "note")


def open_store() -> "Store":
    d = config.private_data_dir()
    return Store(d / "hub.db", d / "messages.jsonl")


def _aside(name: str, device_id: str) -> str:
    """The name a device gives up when another device takes it: never a valid machine name."""
    return f"{name}~{device_id[:8]}"


class Store:
    """All access in this process goes through one connection under one lock. Admin commands
    (allow, forget) open their own connection; SQLite serializes the writes."""

    def __init__(self, db_path: Path, log_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None,
                                  timeout=10)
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

    def _transaction(self):
        return _Transaction(self.db)

    # ---- devices

    def set_hub(self, device: Device) -> None:
        """The hub's own device: always approved. An earlier hub device loses that role."""
        with self.lock, self._transaction():
            self.db.execute("update devices set is_hub=0, approved=0 where is_hub=1 and id<>?",
                            (device.id,))
            self._take_name(device, approved=True)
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

    def seen(self, device: Device) -> Device | None:
        """Record a contact and refresh the device's name. Returns the device as stored when it
        is approved, None when it waits for approval (a new device always starts waiting)."""
        with self.lock, self._transaction():
            row = self.db.execute("select approved from devices where id=?",
                                  (device.id,)).fetchone()
            approved = bool(row and row["approved"])
            name = self._take_name(device, approved)
            self.db.execute("insert into devices (id, name, first_seen) values (?,?,?)"
                            " on conflict(id) do update set name=excluded.name",
                            (device.id, name, time.time()))
            return Device(device.id, name) if approved else None

    def _take_name(self, device: Device, approved: bool) -> str:
        """The name to store for a device. An approved device takes its name back from whoever
        holds it (that device renamed); a waiting device never takes an approved device's name."""
        holder = self.db.execute("select id, approved from devices where name=? and id<>?",
                                 (device.name, device.id)).fetchone()
        if not holder:
            return device.name
        if approved or not holder["approved"]:
            self.db.execute("update devices set name=? where id=?",
                            (_aside(device.name, holder["id"]), holder["id"]))
            return device.name
        return _aside(device.name, device.id)

    def waiting_name(self, device_id: str) -> str:
        """The name a waiting device is listed (and approved) under."""
        with self.lock:
            row = self.db.execute("select name from devices where id=?", (device_id,)).fetchone()
        return row["name"] if row else "?"

    def approve(self, name: str) -> None:
        with self.lock:
            if self.db.execute("update devices set approved=1 where name=?", (name,)).rowcount == 0:
                raise NotFound(f"no device named {name} has contacted the hub")

    def forget(self, name: str) -> int:
        """Remove a device and cancel the messages it sent or should receive. Its next contact
        waits for approval again. Returns how many messages were cancelled."""
        with self.lock, self._transaction():
            row = self.db.execute("select id, is_hub from devices where name=?", (name,)).fetchone()
            if not row or row["is_hub"]:
                raise NotFound(f"no device named {name} (the hub's own device cannot be forgotten)")
            pending = self.db.execute(
                "select * from messages where (from_device=? or to_device=?) and state in"
                " ('queued','typing')", (row["id"], row["id"])).fetchall()
            for msg in pending:
                self.db.execute("update messages set state='cancelled', note=? where id=?",
                                (f"cancelled: {name} was forgotten", msg["id"]))
                self._log("cancelled", dict(msg))
            self.db.execute("delete from devices where id=?", (row["id"],))
            self.counter += 1
            self.changed.notify_all()
            return len(pending)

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
        """A message as callers see it: device names (`from_machine`, `to_machine`), no ids."""
        with self.lock:
            names = {r["id"]: r["name"] for r in self.db.execute(
                "select id, name from devices where id in (?, ?)",
                (row["from_device"], row["to_device"]))}
        out = {k: row[k] for k in _PUBLIC}
        out["from_machine"] = names.get(row["from_device"], "(forgotten device)")
        out["to_machine"] = names.get(row["to_device"], "(forgotten device)")
        if with_body:
            out["body"] = row["body"]
        return out

    # ---- messages

    def add(self, mid: str, from_device: str, from_lane: str, to_device: str, to_lane: str,
            subject: str, body: str) -> tuple[dict, bool]:
        """(message, created). Sending the same id again returns the stored message."""
        with self.lock:
            old = self._get(mid)
            if old:
                same = (old["from_device"], old["to_device"], old["to_lane"], old["body"]) == \
                       (from_device, to_device, to_lane, body)
                if not same:
                    raise Conflict("message id already used for another message")
                return old, False
            self.db.execute(
                "insert into messages (id, from_device, from_lane, to_device, to_lane, subject,"
                " body, sent_at) values (?,?,?,?,?,?,?,?)",
                (mid, from_device, from_lane, to_device, to_lane, subject, body, time.time()))
            row = self._get(mid)
            self._log("sent", row, body=body)
            self.counter += 1
            self.changed.notify_all()
            return row, True

    def _get(self, mid: str) -> dict | None:
        row = self.db.execute("select * from messages where id=?", (mid,)).fetchone()
        return dict(row) if row else None

    def get(self, mid: str) -> dict | None:
        with self.lock:
            return self._get(mid)

    def visible(self, mid: str, device_id: str) -> dict:
        """A message its sender or receiver may see; NotFound for anyone else."""
        row = self.get(mid)
        if not row or device_id not in (row["from_device"], row["to_device"]):
            raise NotFound(f"no message {mid}")
        return row

    def sent_by(self, device_id: str, limit: int = 50) -> list[dict]:
        with self.lock:
            rows = self.db.execute("select * from messages where from_device=?"
                                   " order by sent_at desc limit ?", (device_id, limit))
            return [dict(r) for r in rows]

    def version(self) -> str:
        return f"{self.boot}-{self.counter}"

    def inbox(self, device_id: str, since: str | None, wait: float) -> tuple[str, list[dict]]:
        """Pending messages for a device, without bodies. Polling the inbox is what marks a
        device connected (last_seen). Waits up to `wait` seconds while nothing new arrived since
        the version the caller saw; a new hub process answers at once."""
        with self.lock:
            self.db.execute("update devices set last_seen=? where id=?", (time.time(), device_id))
            if since == self.version() and wait > 0:
                self.changed.wait_for(lambda: self.closing or since != self.version(),
                                      timeout=wait)
            rows = [dict(r) for r in self.db.execute(
                "select * from messages where to_device=? and state in ('queued','typing')"
                " order by sent_at", (device_id,))]
        return self.version(), [self.public(r) for r in rows]

    def claim(self, mid: str, device_id: str, token: str) -> bool:
        """queued -> typing under the caller's claim token. A message already typing under the
        same token is that caller's own unfinished claim and is claimed again. False otherwise."""
        with self.lock:
            row = self._own(mid, device_id)
            if row["state"] == "typing":
                return row["claim_token"] == token
            if row["state"] != "queued":
                return False
            self.db.execute("update messages set state='typing', claim_token=?, note=''"
                            " where id=?", (token, mid))
            self._log("typing", row)
            return True

    def release(self, mid: str, device_id: str, token: str, note: str) -> bool:
        """typing -> queued: nothing was typed after all. Not logged: no delivery happened."""
        with self.lock:
            self._own(mid, device_id)
            return self.db.execute(
                "update messages set state='queued', claim_token=null, note=? where id=? and"
                " state='typing' and claim_token=?", (note, mid, token)).rowcount == 1

    def hold(self, mid: str, device_id: str, note: str) -> None:
        with self.lock:
            self._own(mid, device_id)
            self.db.execute("update messages set note=? where id=? and state='queued'", (note, mid))

    def report(self, mid: str, device_id: str, token: str, confirmed: bool) -> str:
        """typing -> delivered (line typed) or unconfirmed, by the claim's holder. Repeating a
        report is harmless."""
        state = "delivered" if confirmed else "unconfirmed"
        with self.lock:
            row = self._own(mid, device_id)
            if row["state"] == "typing" and row["claim_token"] == token:
                self.db.execute("update messages set state=?, delivered_at=?, note='' where id=?",
                                (state, time.time(), mid))
                self._log(state, row)
                return state
            if row["state"] in DELIVERED + ("read",) and row["claim_token"] == token:
                return row["state"]
            raise Conflict(f"{mid} is {row['state']}, not being typed by this claim")

    def read(self, mid: str, device_id: str) -> bool:
        """delivered|unconfirmed -> read. True if newly read, False if it already was."""
        with self.lock:
            row = self._own(mid, device_id)
            if row["state"] == "read":
                return False
            if row["state"] not in DELIVERED:
                raise Conflict(f"{mid} has not been delivered yet")
            self.db.execute("update messages set state='read', read_at=? where id=?",
                            (time.time(), mid))
            self._log("read", row)
            return True

    def _own(self, mid: str, device_id: str) -> dict:
        row = self._get(mid)
        if not row or row["to_device"] != device_id:
            raise NotFound(f"no message {mid} for this machine")
        return row

    def _log(self, event: str, row: dict, body: str | None = None) -> None:
        """One JSON line per event, in a file only the owner can read. Called with the lock held."""
        names = {r["id"]: r["name"] for r in self.db.execute("select id, name from devices")}
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, "id": row["id"],
                 "from": f"{names.get(row['from_device'], row['from_device'])}/{row['from_lane']}",
                 "to": f"{names.get(row['to_device'], row['to_device'])}/{row['to_lane']}",
                 "subject": row["subject"]}
        if body is not None:
            entry["body"] = body
        fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


class _Transaction:
    """BEGIN IMMEDIATE ... COMMIT (ROLLBACK on error) on an autocommit connection."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db

    def __enter__(self):
        self.db.execute("begin immediate")

    def __exit__(self, exc_type, *_):
        self.db.execute("rollback" if exc_type else "commit")
