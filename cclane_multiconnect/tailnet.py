"""Who a tailnet caller is, asked of the local tailscaled (`tailscale whois`; no network call).

A device is its Tailscale StableID (it never changes) and its registered device name (the first
label of its MagicDNS name, as the owner named it; it can change, so it is refreshed on every
contact). Tagged devices carry no user login, so the device itself is the identity.
"""
from __future__ import annotations

import ipaddress
import json
import os
import subprocess
from typing import NamedTuple

from .errors import Fail


class Device(NamedTuple):
    id: str
    name: str


def _tailscale(*args: str) -> subprocess.CompletedProcess:
    cmd = os.environ.get("CCLANE_MULTICONNECT_TAILSCALE", "tailscale")
    try:
        return subprocess.run([cmd, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"cannot run tailscale: {e}") from None


def _name(node: dict) -> str:
    dns = (node.get("Name") or "").split(".")[0]
    return (dns or node.get("ComputedName") or "").lower()


def whois(ip: str) -> Device | None:
    """The device behind a tailnet address, or None when tailscaled knows no such device."""
    r = _tailscale("whois", "--json", ip)
    if r.returncode != 0:
        return None
    node = json.loads(r.stdout).get("Node") or {}
    if not node.get("StableID"):
        return None
    return Device(node["StableID"], _name(node))


def this_device() -> Device:
    """This machine's own device."""
    r = _tailscale("status", "--json")
    if r.returncode != 0:
        raise Fail("tailscale is not running here (tailscale status failed)")
    me = json.loads(r.stdout).get("Self") or {}
    ips = me.get("TailscaleIPs") or []
    found = whois(ips[0]) if ips else None
    if not found:
        raise Fail("tailscale does not report this device")
    return found


def caller_ip(forwarded_for: str | None) -> str | None:
    """The address tailscale serve appended: the LAST X-Forwarded-For entry. Earlier entries
    come from the caller and are never trusted."""
    if not forwarded_for:
        return None
    last = forwarded_for.split(",")[-1].strip()
    try:
        return str(ipaddress.ip_address(last))
    except ValueError:
        return None
