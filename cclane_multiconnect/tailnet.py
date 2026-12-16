"""Who a tailnet caller is, asked of the local tailscaled (`tailscale whois`; no network call).

A device is its Tailscale StableID (it never changes) and its registered device name (the first
label of its MagicDNS name, as the owner named it; it can change, so it is refreshed on every
contact). Tagged devices carry no user login, so the device itself is the identity. Only devices
of the hub's own tailnet (its MagicDNS domain) count; devices shared in from another tailnet, and
devices with no MagicDNS name, do not. A subnet router's LAN clients arrive as the router device.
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


def _named(device_id, dns_name) -> Device | None:
    """A device from its StableID and MagicDNS name; None without both (no name, no identity)."""
    label, _, domain = str(dns_name or "").rstrip(".").partition(".")
    if not device_id or not label or not domain:
        return None
    return Device(str(device_id), label.lower(), domain.lower())


def _device(node) -> Device | None:
    return _named(node.get("StableID"), node.get("Name")) if isinstance(node, dict) else None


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


def _status() -> dict:
    r = _tailscale("status", "--json")
    if r.returncode != 0:
        raise Fail("tailscale is not running here (tailscale status failed)")
    try:
        answer = json.loads(r.stdout)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Fail("tailscale status gave no answer it understands")
    return answer


def _domain(status: dict) -> str:
    domain = str(status.get("MagicDNSSuffix") or "").strip(".").lower()
    if not domain:
        raise Fail("this tailnet has no MagicDNS names; turn on MagicDNS in the Tailscale admin "
                   "console")
    return domain


def this_device() -> Device:
    """This machine's own device; its domain is the tailnet's MagicDNS domain."""
    status = _status()
    domain = _domain(status)
    me = status.get("Self") or {}
    found = _named(me.get("ID"), me.get("DNSName"))
    if not found or found.domain != domain:
        raise Fail("tailscale does not report this device")
    return found


def device_named(name: str) -> Device | None:
    """The device of this tailnet that holds this name right now (asked of tailscaled at once,
    so a rename never sends a message to the device that used to have the name)."""
    status = _status()
    domain = _domain(status)
    nodes = [status.get("Self") or {}] + list((status.get("Peer") or {}).values())
    for node in nodes:
        if not isinstance(node, dict) or node.get("ShareeNode"):
            continue
        found = _named(node.get("ID"), node.get("DNSName"))
        if found and found.domain == domain and found.name == name:
            return found
    return None


def caller_ip(forwarded_for: list[str]) -> str | None:
    """The caller's address from tailscale serve: exactly one X-Forwarded-For header holding
    exactly one address. Anything else (a caller adding its own header) is refused."""
    if len(forwarded_for) != 1 or "," in forwarded_for[0]:
        return None
    try:
        return str(ipaddress.ip_address(forwarded_for[0].strip()))
    except ValueError:
        return None
