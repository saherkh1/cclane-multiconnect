"""install.sh: refuses without cclane, links once, changes nothing on a second run, uninstalls."""
from __future__ import annotations

import os
import subprocess

from conftest import ROOT

INSTALL = ROOT / "install.sh"


def run(tmp_path, *args, path=None, session=None):
    env = {**os.environ, "HOME": str(tmp_path), "PREFIX": str(tmp_path / "bin"),
           "CLAUDE_SKILL_DIR": str(tmp_path / "skills"), "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
           "STAMP": "20261216-000000", "PATH": path or os.environ["PATH"]}
    env.pop("CC_SESSION", None)
    if session:
        env["CC_SESSION"] = session
    return subprocess.run(["bash", str(INSTALL), *args], env=env, capture_output=True, text=True)


def test_refuses_without_cclane(tmp_path):
    r = run(tmp_path, path="/usr/bin:/bin")
    assert r.returncode == 1
    assert r.stderr == ("install.sh: cclane is not installed (no `cclane` command on PATH).\n"
                        "Install cclane first: https://github.com/saherkh1/cclane\n")
    assert not (tmp_path / "bin").exists()


def test_installs_hub_twice_then_uninstalls(tmp_path, cclane_install):
    path = f"{cclane_install}:{os.environ['PATH']}"
    first = run(tmp_path, "--hub", path=path)
    assert first.returncode == 0, first.stderr
    cmd = tmp_path / "bin" / "cclane-multiconnect"
    assert os.readlink(cmd) == str(ROOT / "bin" / "cclane-multiconnect")
    assert os.readlink(tmp_path / "skills" / "cclane-multiconnect") == \
        str(ROOT / "skills" / "cclane-multiconnect")
    unit = tmp_path / "cfg" / "systemd" / "user" / "cclane-multiconnect-hub.service"
    assert f"ExecStart={ROOT}/bin/cclane-multiconnect hub" in unit.read_text().splitlines()

    second = run(tmp_path, "--hub", path=path)
    assert second.returncode == 0
    assert [ln for ln in second.stdout.splitlines() if ln.startswith("  ")] == [
        f"  ok       {cmd}", f"  ok       {tmp_path / 'skills' / 'cclane-multiconnect'}",
        f"  ok       {unit}",
        "  cclane-multiconnect setup-hub --url https://<this device>.<tailnet>.ts.net:8445",
        "  systemctl --user daemon-reload && systemctl --user enable --now "
        "cclane-multiconnect-hub.service",
        "  loginctl enable-linger \"$USER\"   (keeps the hub running after logout and reboot)",
        "  sudo tailscale serve --bg --https=8445 unix:<the serve.sock path setup-hub prints>"]
    assert not any(ln.startswith("Environment=CC_SESSION") for ln in unit.read_text().splitlines())
    assert not list(tmp_path.rglob("*.bak-*"))

    gone = run(tmp_path, "--uninstall", path=path)
    assert gone.returncode == 0
    assert [ln for ln in gone.stdout.splitlines() if ln.startswith("  removed")] == [
        f"  removed  {cmd}", f"  removed  {tmp_path / 'skills' / 'cclane-multiconnect'}",
        f"  removed  {unit}"]
    assert not cmd.exists() and not unit.exists()
    assert not (tmp_path / "skills" / "cclane-multiconnect").is_symlink()


def test_hub_unit_keeps_the_installing_shells_cclane_session(tmp_path, cclane_install):
    r = run(tmp_path, "--hub", path=f"{cclane_install}:{os.environ['PATH']}", session="work")
    assert r.returncode == 0, r.stderr
    unit = tmp_path / "cfg" / "systemd" / "user" / "cclane-multiconnect-hub.service"
    assert "Environment=CC_SESSION=work" in unit.read_text().splitlines()
