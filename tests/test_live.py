"""Through a REAL `tailscale serve` entry, from this (tagged) machine: proves that serve passes
the caller's address to the hub's socket, and that a tagged device with no user-login header is
identified by whois. Runs only when CCLANE_MULTICONNECT_LIVE_URL names the live hub URL."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.request

import pytest

LIVE = os.environ.get("CCLANE_MULTICONNECT_LIVE_URL")


@pytest.mark.skipif(not LIVE, reason="set CCLANE_MULTICONNECT_LIVE_URL to the live hub URL")
def test_real_serve_identifies_this_tagged_device_by_whois():
    status = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                       text=True, check=True).stdout)
    me = status["Self"]
    assert me.get("Tags"), "this check is meant for a tagged device"
    with urllib.request.urlopen(LIVE.rstrip("/") + "/v1/me", timeout=15) as r:
        got = json.loads(r.read())
    assert got == {"name": me["DNSName"].split(".")[0], "via": "tailscale"}
