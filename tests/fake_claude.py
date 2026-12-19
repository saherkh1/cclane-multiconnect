"""A stand-in for Claude Code in a tmux pane: draws a prompt box like Claude's and, on Enter,
appends what was in the box to a file. Run as `exec -a claude python3 fake_claude.py OUT MODE`.

MODE: idle (empty prompt), suggest (empty prompt showing a dimmed suggestion, like Claude's),
draft (prompt starts with unsent text), paste (prompt holds an unsent paste placeholder, which
one Backspace removes whole), garble (shows typed text in capitals, so it never verifies), busy
(shows "esc to interrupt"), menu (shows a permission menu and takes no input). Every key that
arrives is also appended to OUT.keys.
"""
import os
import sys
import termios
import tty

out, mode = sys.argv[1], sys.argv[2]
RULE = "─" * 60


PASTE = "[Pasted text #1 +40 lines]"


def draw(buf: str) -> None:
    status = "  ✻ Working… (esc to interrupt)\r\n" if mode == "busy" else ""
    shown = buf.upper() if mode == "garble" else buf
    if not buf and mode == "suggest":
        shown = "\x1b[2mTry \"fix the lint errors\"\x1b[0m"
    sys.stdout.write("\x1b[2J\x1b[H" + status + RULE + "\r\n❯ " + shown + "\r\n" + RULE + "\r\n")
    sys.stdout.flush()


if mode == "menu":
    sys.stdout.write("Do you want to proceed?\r\n❯ 1. Yes\r\n  2. No\r\n")
    sys.stdout.flush()
    __import__("time").sleep(600)
    sys.exit(0)

buf = {"draft": "owner draft", "paste": PASTE}.get(mode, "")
fd = sys.stdin.fileno()
old = termios.tcgetattr(fd)
tty.setraw(fd)
pending = b""
try:
    draw(buf)
    while True:
        pending += os.read(fd, 4096)
        try:
            text, pending = pending.decode("utf-8"), b""
        except UnicodeDecodeError:
            continue
        with open(out + ".keys", "a", encoding="utf-8") as f:
            f.write(text)
        for ch in text:
            if ch == "\r":
                with open(out, "a", encoding="utf-8") as f:
                    f.write(buf + "\n")
                buf = ""
            elif ch in ("\x7f", "\x08"):
                buf = "" if buf == PASTE else buf[:-1]
            else:
                buf += ch
        draw(buf)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
