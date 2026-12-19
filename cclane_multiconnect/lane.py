"""The local lanes, through tmux and cclane's fleet_core: their state, and typing one line.

Typing is careful because the line lands in a Claude Code prompt:
  1. only an idle lane gets a line (a working lane gets it when its step ends, a lane in a menu
     after the menu is answered), so a line can never answer a permission menu;
  2. only an empty prompt gets a line: unsent text of the owner's (typed or pasted) holds the
     message before anything is typed; Claude's dimmed suggestion does not count as text;
  3. after typing, the prompt box must hold exactly that line; only then is Enter pressed;
  4. otherwise the line is removed again with Backspace until the prompt is empty, re-reading
     the screen between rounds, and the message is held.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from types import ModuleType

SAFE_STATE = "idle"
_RULE = re.compile(r"^\s*─{10,}\s*$")
_PROMPT = re.compile(r"^\s*❯[  ]?(.*)$")
_PASTED = re.compile(r"^\[Pasted text #\d+(?: \+\d+ lines)?\]$")
_SPACE = re.compile(r"[\s ]+")
_DIM = re.compile(r"\x1b\[2m.*?(?:\x1b\[(?:0|22)?m|$)", re.M)
_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
VERIFY_SECONDS = 3.0
REMOVE_ROUNDS = 20


class NotSafe(Exception):
    """Nothing was typed (or it was removed again); the reason is a lane state or a cause."""


HOLD_NOTES = {
    "working": "held: lane is busy; it gets the line when its current step ends",
    "waiting": "held: lane is waiting on a menu",
    "dead": "held: lane {lane} is not running Claude",
    "missing": "held: no lane named {lane} on {machine}",
    "draft": "held: lane has unsent input in its prompt",
    "noprompt": "held: lane shows no prompt box",
    "unverified": "held: could not confirm the typed line; it was removed again",
}


def hold_note(reason: str, lane: str, machine: str) -> str:
    return HOLD_NOTES.get(reason, "held: lane is {reason}").format(lane=lane, machine=machine,
                                                                   reason=reason)


def prompt_text(screen: str) -> str | None:
    """The text in the last Claude Code prompt box (between two rule lines, after '❯'), with
    wrapped rows joined; None when the screen shows no prompt box."""
    lines = screen.splitlines()
    rules = [i for i, ln in enumerate(lines) if _RULE.match(ln)]
    for top, bottom in reversed(list(zip(rules, rules[1:]))):
        if bottom - top < 2:
            continue
        m = _PROMPT.match(lines[top + 1])
        if m:
            return "".join([m.group(1).strip()] + [ln.strip() for ln in lines[top + 2:bottom]])
    return None


def without_dimmed(screen: str) -> str:
    """A screen captured with colours (`capture-pane -e`), as plain text without the dimmed
    parts: Claude Code dims its suggestion in an empty prompt."""
    return _ESCAPE.sub("", _DIM.sub("", screen))


def _squash(text: str) -> str:
    return _SPACE.sub("", text)


class Tmux:
    """Lanes of one cclane tmux session. Targets are exact (`=session:=lane`): plain tmux
    targets match by prefix, so a missing lane `api` would otherwise reach a lane `api2`."""

    def __init__(self, fleet_core: ModuleType, session: str):
        self.fc = fleet_core
        self.session = session

    def lane_state(self, lane: str) -> str:
        """idle | working | waiting | dead, or missing when there is no such lane (or tmux
        cannot show it)."""
        try:
            rows = _tmux("list-windows", "-t", f"={self.session}", "-F",
                         "#{window_name}\t#{pane_current_command}")
            for row in rows.splitlines():
                name, _, proc = row.partition("\t")
                if name == lane:
                    return self.fc.classify(proc, self._screen(lane))
        except (subprocess.SubprocessError, OSError):
            pass
        return "missing"

    def type_line(self, lane: str, line: str) -> None:
        """Type the line and press Enter, or raise NotSafe with nothing left typed. Any other
        error means the line may be half typed."""
        if "\n" in line or "\r" in line:
            raise ValueError("line must not contain newlines")
        state = self.lane_state(lane)
        if state != SAFE_STATE:
            raise NotSafe(state)
        try:
            before = prompt_text(without_dimmed(self._screen(lane, colours=True)))
        except (subprocess.SubprocessError, OSError):
            raise NotSafe("missing") from None
        if before is None:
            raise NotSafe("noprompt")
        if before.strip():
            raise NotSafe("draft")
        _tmux("send-keys", "-t", self._target(lane), "-l", "--", line)
        problem = self._verify(lane, line)
        if problem:
            self._empty_prompt(lane)
            raise NotSafe(problem)
        _tmux("send-keys", "-t", self._target(lane), "Enter")

    def _empty_prompt(self, lane: str) -> None:
        """Backspace until the prompt is empty again. The prompt was empty before typing, so
        everything in it is the typed line; one Backspace may remove a whole grapheme or paste
        placeholder, so the count comes from the screen each round, never from the line."""
        for _ in range(REMOVE_ROUNDS):
            got = prompt_text(without_dimmed(self._screen(lane, colours=True)))
            if not got:
                return
            keys = 1 if _PASTED.match(got) else len(got)
            _tmux("send-keys", "-t", self._target(lane), "-N", str(keys), "BSpace")
            time.sleep(0.1)

    def _verify(self, lane: str, line: str) -> str | None:
        """None when the prompt holds exactly the line, else why not (the screen may lag)."""
        want = _squash(line)
        end = time.monotonic() + VERIFY_SECONDS
        while time.monotonic() < end:
            got = prompt_text(self._screen(lane))
            if got is not None:
                squashed = _squash(got)
                # The prompt was empty before typing, so a paste placeholder can only be the line.
                if squashed == want or _PASTED.match(got):
                    return None
            time.sleep(0.1)
        return "unverified"

    def _screen(self, lane: str, colours: bool = False) -> str:
        return _tmux("capture-pane", "-p", *(["-e"] if colours else []), "-t", self._target(lane),
                     "-S", "-120")

    def _target(self, lane: str) -> str:
        return f"={self.session}:={lane}"


def _tmux(*args: str) -> str:
    return subprocess.run(["tmux", *args], check=True, capture_output=True, text=True,
                          timeout=10).stdout


def current_lane() -> str | None:
    """The name of the tmux window this command runs in, or None outside tmux."""
    pane = os.environ.get("TMUX_PANE")
    if not pane or not os.environ.get("TMUX"):
        return None
    try:
        return _tmux("display-message", "-p", "-t", pane, "#W").strip() or None
    except (subprocess.SubprocessError, OSError):
        return None
