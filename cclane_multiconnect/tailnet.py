"""Who a tailnet caller is, asked of the local tailscaled (`tailscale whois`; no network call).

A device is its Tailscale StableID (it never changes) and its registered device name (the first
label of its MagicDNS name, as the owner named it; it can change, so it is refreshed on every
contact). Tagged devices carry no user login, so the device itself is the identity. Only devices
of the hub's own tailnet (same MagicDNS domain) count; devices shared in from another tailnet do
not. A subnet router's LAN clients arrive as the router device itself.
"""
from __future__ import annotations

import ipaddress
import json
import os
import subprocess
import threading
import time
from typing import NamedTuple

from .errors import Fail


class Device(NamedTuple):
    id: str
    name: str
    domain: str = ""  # its tailnet's MagicDNS domain, e.g. example.ts.net


def _tailscale(*args: str) -> subprocess.CompletedProcess:
    cmd = os.environ.get("CCLANE_MULTICONNECT_TAILSCALE", "tailscale")
    try:
        return subprocess.run([cmd, *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        raise Fail(f"cannot run tailscale: {e}") from None


def _device(node: dict) -> Device | None:
    if not isinstance(node, dict) or not node.get("StableID"):
        return None
    label, _, domain = (node.get("Name") or "").rstrip(".").partition(".")
    name = (label or node.get("ComputedName") or "").lower()
    return Device(str(node["StableID"]), name, domain.lower())


def _whois(ip: str) -> Device | None:
    r = _tailscale("whois", "--json", ip)
    if r.returncode != 0:
        return None
    try:
        answer = json.loads(r.stdout)
    except ValueError:
        return None
    return _device(answer.get("Node")) if isinstance(answer, dict) else None


_cache: dict[str, tuple[float, Device | None]] = {}
_cache_lock = threading.Lock()


def whois(ip: str, cache_seconds: float = 0) -> Device | None:
    """The device behind a tailnet address, or None when tailscaled knows no such device.
    Answers are kept for cache_seconds, so a flood of calls does not start a process each."""
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(ip)
        if hit and now - hit[0] < cache_seconds:
            return hit[1]
    found = _whois(ip)
    with _cache_lock:
        if len(_cache) > 1024:
            _cache.clear()
        _cache[ip] = (now, found)
    return found


def this_device() -> Device:
    """This machine's own device."""
    r = _tailscale("status", "--json")
    if r.returncode != 0:
        raise Fail("tailscale is not running here (tailscale status failed)")
    try:
        me = json.loads(r.stdout).get("Self") or {}
    except (ValueError, AttributeError):
        raise Fail("tailscale status gave no answer it understands") from None
    ips = me.get("TailscaleIPs") or []
    found = _whois(ips[0]) if ips else None
    if not found:
        raise Fail("tailscale does not report this device")
    return found


def caller_ip(forwarded_for: list[str]) -> str | None:
    """The caller's address from tailscale serve: exactly one X-Forwarded-For header holding
    exactly one address. Anything else (a caller adding its own header) is refused."""
    if len(forwarded_for) != 1 or "," in forwarded_for[0]:
        return None
    try:
        return str(ipaddress.ip_address(forwarded_for[0].strip()))
    except ValueError:
        return None
