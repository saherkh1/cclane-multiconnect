"""Through a REAL `tailscale serve` entry, from the hub's own (tagged) machine: the hub refuses
its own device on the serve path. It reaches that refusal only after the socket peer is root
(tailscaled), serve passed exactly one caller address, and whois named this tagged device, which
sends no user-login header, in the hub's own tailnet. Runs only when CCLANE_MULTICONNECT_LIVE_URL
names the live hub URL."""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request

import pytest

LIVE = os.environ.get("CCLANE_MULTICONNECT_LIVE_URL")


@pytest.mark.skipif(not LIVE, reason="set CCLANE_MULTICONNECT_LIVE_URL to the live hub URL")
def test_real_serve_names_the_hubs_own_tagged_device_and_refuses_it():
    status = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                       text=True, check=True).stdout)
    assert status["Self"].get("Tags"), "this check is meant for the hub's tagged device"
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(LIVE.rstrip("/") + "/v1/me", timeout=15)
    assert refused.value.code == 403
    assert json.loads(refused.value.read()) == {
        "error": "the hub's own device must use the local socket, not tailscale serve"}
