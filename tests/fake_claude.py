"""A stand-in for Claude Code in a tmux pane: draws a prompt box like Claude's and, on Enter,
appends what was in the box to a file. Run as `exec -a claude python3 fake_claude.py OUT MODE`.

MODE: idle (empty prompt), draft (prompt starts with unsent text), busy (shows "esc to
interrupt"), menu (shows a permission menu and takes no input).
"""
import os
import sys
import termios
import tty

out, mode = sys.argv[1], sys.argv[2]
RULE = "─" * 60


def draw(buf: str) -> None:
    status = "  ✻ Working… (esc to interrupt)\r\n" if mode == "busy" else ""
    sys.stdout.write("\x1b[2J\x1b[H" + status + RULE + "\r\n❯ " + buf + "\r\n" + RULE + "\r\n")
    sys.stdout.flush()


if mode == "menu":
    sys.stdout.write("Do you want to proceed?\r\n❯ 1. Yes\r\n  2. No\r\n")
    sys.stdout.flush()
    __import__("time").sleep(600)
    sys.exit(0)

buf = "owner draft" if mode == "draft" else ""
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
        for ch in text:
            if ch == "\r":
                with open(out, "a", encoding="utf-8") as f:
                    f.write(buf + "\n")
                buf = ""
            elif ch in ("\x7f", "\x08"):
                buf = buf[:-1]
            else:
                buf += ch
        draw(buf)
finally:
    termios.tcsetattr(fd, termios.TCSADRAIN, old)
