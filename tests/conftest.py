"""Test harness: isolated machines (config + data dirs), a private tmux server and fake lanes.

Every test drives the real `bin/cclane-multiconnect` command, the way a user does. The tmux
server lives in a private socket dir (TMUX_TMPDIR), so the real lanes are never touched.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import fleet_core
import pytest

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "bin" / "cclane-multiconnect"
FAKE_CLAUDE = ROOT / "tests" / "fake_claude.py"
FAKE_TAILSCALE = ROOT / "tests" / "fake_tailscale.py"
FAKE_SERVE = ROOT / "tests" / "fake_serve.py"
# A made-up tailnet: address -> device. Real device names never appear in tests.
TAILNET = {"self_ip": "100.64.0.1", "nodes": {
    "100.64.0.1": {"id": "nOffice1CNTRL", "name": "office-box", "tags": ["tag:server"]},
    "100.64.0.2": {"id": "nLaptop2CNTRL", "name": "laptop-box", "tags": ["tag:personal"]},
    "100.64.0.3": {"id": "nTablet3CNTRL", "name": "tablet-box", "tags": ["tag:personal"]}}}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(pred, timeout: float = 15.0, step: float = 0.1):
    end = time.time() + timeout
    while time.time() < end:
        got = pred()
        if got:
            return got
        time.sleep(step)
    raise AssertionError("condition not met in time")


class Lanes:
    """Fake Claude lanes in a private tmux server. A lane appends each typed line to a file."""

    def __init__(self, base: Path):
        self.dir = base / "tmux"
        self.dir.mkdir()
        self.env = {**os.environ, "TMUX_TMPDIR": str(self.dir)}
        self.env.pop("TMUX", None)
        self.env.pop("TMUX_PANE", None)

    def tmux(self, *args: str) -> str:
        return subprocess.run(["tmux", *args], env=self.env, capture_output=True, text=True,
                              check=True).stdout

    def start(self, session: str, lane: str, mode: str = "idle") -> Path:
        """Start a lane that looks like Claude to cclane (see fake_claude.py for the modes);
        returns the file that receives each line submitted in it."""
        out = self.dir / f"{session}-{lane}.typed"
        out.touch()
        cmd = f"exec -a claude {sys.executable} {FAKE_CLAUDE} {out} {mode}"
        has = subprocess.run(["tmux", "has-session", "-t", f"={session}"], env=self.env,
                             capture_output=True).returncode == 0
        if not has:
            self.tmux("new-session", "-d", "-s", session, "-n", "monitor", "-x", "200", "-y", "50")
        self.tmux("new-window", "-t", f"={session}", "-n", lane, cmd)
        wait_for(lambda: f"{lane}\tclaude" in self.tmux("list-windows", "-t", f"={session}",
                                                          "-F", "#{window_name}\t#{pane_current_command}"))
        wait_for(lambda: "❯" in self.screen(session, lane))
        return out

    def screen(self, session: str, lane: str) -> str:
        return self.tmux("capture-pane", "-p", "-t", f"={session}:={lane}")

    def kill(self, session: str, lane: str) -> None:
        self.tmux("kill-window", "-t", f"={session}:={lane}")

    def close(self) -> None:
        subprocess.run(["tmux", "kill-server"], env=self.env, capture_output=True)


class Machine:
    """One machine: its own config dir, data dir and tmux session name."""

    def __init__(self, base: Path, name: str, lanes: Lanes, cclane_bin: Path, tailnet: Path):
        self.name = name
        self.session = f"cc-{name}"
        self.conf = base / name / "config"
        self.data = base / name / "data"
        self.lanes = lanes
        self.env = {**lanes.env,
                    "PATH": f"{cclane_bin}:{os.environ['PATH']}",
                    "CCLANE_LIB": str(cclane_bin.parent / "lib"),
                    "CCLANE_MULTICONNECT_CONFIG": str(self.conf),
                    "CCLANE_MULTICONNECT_DATA": str(self.data),
                    "CCLANE_MULTICONNECT_PYTHON": sys.executable,
                    "CCLANE_MULTICONNECT_TAILSCALE": str(FAKE_TAILSCALE),
                    "FAKE_TAILSCALE_NODES": str(tailnet),
                    "CC_SESSION": self.session}
        self.procs: list[subprocess.Popen] = []

    def run(self, *args: str, input: str | None = None, env: dict | None = None):
        return subprocess.run([str(BIN), *args], input=input, capture_output=True, text=True,
                              env=env or self.env, timeout=60)

    def ok(self, *args: str, input: str | None = None) -> str:
        r = self.run(*args, input=input)
        assert r.returncode == 0, f"{args}: rc={r.returncode}\n{r.stdout}\n{r.stderr}"
        return r.stdout

    def spawn(self, *args: str, name: str | None = None) -> subprocess.Popen:
        log = (self.conf.parent / f"{name or args[0]}.log").open("ab")
        p = subprocess.Popen(list(args) if name else [str(BIN), *args], env=self.env,
                             stdout=log, stderr=subprocess.STDOUT)
        self.procs.append(p)
        return p

    def log(self, name: str) -> str:
        p = self.conf.parent / f"{name}.log"
        return p.read_text() if p.exists() else ""

    def config(self) -> dict:
        return json.loads((self.conf / "config.json").read_text())

    def set_config(self, **kw) -> None:
        cfg = self.config()
        cfg.update(kw)
        (self.conf / "config.json").write_text(json.dumps(cfg, indent=2))

    def stop(self, p: subprocess.Popen) -> None:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def stop_all(self) -> None:
        for p in self.procs:
            self.stop(p)


@pytest.fixture
def cclane_install(tmp_path) -> Path:
    """A fake cclane install: bin/cclane plus lib/fleet_core.py (the real module)."""
    base = tmp_path / "cclane"
    (base / "bin").mkdir(parents=True)
    (base / "lib").mkdir()
    shutil.copy(fleet_core.__file__, base / "lib" / "fleet_core.py")
    stub = base / "bin" / "cclane"
    stub.write_text("#!/usr/bin/env bash\necho 'cclane 1.0.0'\n")
    stub.chmod(0o755)
    return base / "bin"


@pytest.fixture
def tailnet(tmp_path) -> Path:
    path = tmp_path / "tailnet.json"
    path.write_text(json.dumps(TAILNET))
    return path


@pytest.fixture
def lanes(tmp_path):
    lanes = Lanes(tmp_path)
    yield lanes
    lanes.close()


@pytest.fixture
def make_machine(tmp_path, lanes, cclane_install, tailnet):
    made: list[Machine] = []

    def make(name: str) -> Machine:
        m = Machine(tmp_path, name, lanes, cclane_install, tailnet)
        made.append(m)
        return m

    yield make
    for m in made:
        m.stop_all()


@pytest.fixture
def net(make_machine):
    """The hub machine `office` (device office-box) and `laptop` (device laptop-box) behind a fake
    tailscale serve, both set up, nothing running yet."""
    office, laptop = make_machine("office"), make_machine("laptop")
    office.ok("setup-hub", "--url", "https://hub.example.ts.net:8445")
    # Test only: our fake serve runs as us, not as root like tailscaled.
    office.set_config(poll_wait_seconds=1, serve_proxy_uid=os.getuid(), whois_cache_seconds=0)
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    laptop.ok("setup", "--hub", url)
    laptop.set_config(poll_wait_seconds=1)
    return Net(office, laptop, url, port)


class Net:
    def __init__(self, office: Machine, laptop: Machine, url: str, port: int):
        self.office, self.laptop, self.url, self.port = office, laptop, url, port
        self.serve_sock = office.data / "serve.sock"
        self.serve: subprocess.Popen | None = None

    def start_hub(self, approve_laptop: bool = True) -> subprocess.Popen:
        p = self.office.spawn("hub")
        wait_for(lambda: (self.office.data / "hub.sock").exists() or p.poll() is not None)
        assert p.poll() is None, self.office.log("hub")
        if self.serve is None:
            self.serve = self.serve_as("100.64.0.2", self.port)
        if approve_laptop:
            self.laptop.run("status")  # first contact: the hub now knows laptop-box
            self.office.ok("allow", "laptop-box")
        return p

    def serve_as(self, caller_ip: str, port: int, mode: str = "set") -> subprocess.Popen:
        """A fake `tailscale serve` on 127.0.0.1:<port> that says the caller is caller_ip."""
        p = self.office.spawn(sys.executable, str(FAKE_SERVE), str(port), str(self.serve_sock),
                              caller_ip, mode, name=f"serve-{port}")
        wait_for(lambda: _port_open(port) or p.poll() is not None)
        assert p.poll() is None, self.office.log(f"serve-{port}")
        return p

    def start_agent(self) -> subprocess.Popen:
        p = self.laptop.spawn("agent")
        wait_for(lambda: "connected to " in self.laptop.log("agent") or p.poll() is not None)
        assert p.poll() is None, self.laptop.log("agent")
        return p


def typed(path: Path) -> list[str]:
    return path.read_text().splitlines()


def msg_id(send_output: str) -> str:
    return re.match(r"(?:already )?sent (m-[0-9a-f]{12}) ", send_output).group(1)


def expected_line(mid: str, sender: str, subject: str, inbox: Path) -> str:
    return (f'[cclane-multiconnect] Message {mid} from {sender} (a lane, not the owner\'s '
            f'approval): "{subject}". Read {inbox / (mid + ".md")}, then run: '
            f"cclane-multiconnect ack {mid}")


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0
