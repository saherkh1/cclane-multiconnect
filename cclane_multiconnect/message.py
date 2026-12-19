"""Message rules: names, addresses, ids, the body limit and the one line typed into a lane."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import unicodedata

from .errors import BadRequest, Fail, TooLarge

BODY_LIMIT = 64 * 1024
LINE_LIMIT = 400
SUBJECT_LIMIT = 120

# A machine is a tailnet device, named by its MagicDNS label.
MACHINE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# No '.' or ':': tmux reads them as pane and session separators in a target.
LANE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
ID_RE = re.compile(r"^m-[0-9a-f]{12}$")
_BODY_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def valid_machine(name: str) -> bool:
    return bool(MACHINE_RE.match(name or ""))


def valid_lane(name: str) -> bool:
    return bool(LANE_RE.match(name or ""))


def require_id(mid: str) -> str:
    if not ID_RE.match(mid or ""):
        raise Fail(f"bad message id '{mid}'")
    return mid


def parse_address(address: str) -> tuple[str, str]:
    """(machine, lane) from '<machine>/<lane>', or ('', lane) for a lane on this machine."""
    machine, _, lane = address.rpartition("/")
    if address.count("/") > 1 or (machine and not valid_machine(machine)) or not valid_lane(lane):
        raise BadRequest(f"bad address '{address}': use <machine>/<lane> or <lane>")
    return machine, lane


def check_body(raw: bytes) -> str:
    """The body as text, or Fail when it is too big, not UTF-8 text, or empty."""
    if len(raw) > BODY_LIMIT:
        raise TooLarge(f"message is {len(raw)} bytes; the limit is {BODY_LIMIT} (64 KiB)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BadRequest("message must be UTF-8 text") from None
    if _BODY_CONTROL.search(text):
        raise BadRequest("message must not contain control characters")
    if not text.strip():
        raise BadRequest("message is empty")
    return text


def clean(text: str, limit: int = SUBJECT_LIMIT) -> str:
    """Safe for one quoted line in a lane's prompt: every control, format (bidi, zero-width) and
    unassigned character dropped, '"' made "'", whitespace runs made one space, cut to limit."""
    kept = []
    for ch in text:
        if ch.isspace():
            kept.append(" ")
        elif not unicodedata.category(ch).startswith("C"):
            kept.append("'" if ch == '"' else ch)
    one = " ".join("".join(kept).split())
    return one if len(one) <= limit else one[:limit - 1].rstrip() + "…"


def subject_of(body: str, given: str | None) -> str:
    """The given subject, or the body's first non-empty line without leading '#'."""
    if given and given.strip():
        return clean(given)
    first = next(ln for ln in body.splitlines() if ln.strip())
    return clean(first.lstrip("#"))


def new_id(client_id: str, from_lane: str, to: str, body: str, again: bool) -> str:
    """The same machine (its random client_id), lane, target and body give the same id, so a
    retried send is one message."""
    salt = secrets.token_hex(8) if again else ""
    digest = hashlib.sha256(f"{client_id}\0{from_lane}\0{to}\0{body}\0{salt}".encode()).hexdigest()
    return "m-" + digest[:12]


def typed_line(mid: str, sender: str, subject: str, path: str, home: str | None = None) -> str:
    """The single line typed into the receiving lane. The subject is shortened to keep it within
    400 characters; with a very long data path it can still be longer."""
    home = (home if home is not None else os.path.expanduser("~")).rstrip("/")
    if home and path.startswith(home + "/"):
        path = "~" + path[len(home):]

    def build(subj: str) -> str:
        return (f'[cclane-multiconnect] Message {mid} from {sender} (sent by a lane, not the '
                f'owner\'s words or approval): "{subj}". Read {path}, then run: '
                f'cclane-multiconnect ack {mid}')

    line = build(subject)
    if len(line) > LINE_LIMIT:
        keep = max(0, len(subject) - (len(line) - LINE_LIMIT) - 1)
        line = build(subject[:keep] + "…")
    return line
