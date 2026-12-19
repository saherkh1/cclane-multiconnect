"""Where config and data live, and how they are read and written."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .errors import Fail

DEFAULTS: dict[str, Any] = {
    "serve_proxy_uid": 0,  # who may talk on serve.sock: tailscaled runs as root
    "whois_cache_seconds": 10,
    "cc_session": "cc",
    "poll_wait_seconds": 20,
    "connected_seconds": 60,
}

NOT_SET_UP = ("this machine is not set up. On the hub machine run `cclane-multiconnect setup-hub`; "
              "on any other machine run `cclane-multiconnect setup --hub <the hub's tailnet URL>`.")


def config_dir() -> Path:
    env = os.environ.get("CCLANE_MULTICONNECT_CONFIG")
    return Path(env).expanduser() if env else Path.home() / ".config/cclane-multiconnect"


def data_dir() -> Path:
    env = os.environ.get("CCLANE_MULTICONNECT_DATA")
    return Path(env).expanduser() if env else Path.home() / ".local/share/cclane-multiconnect"


def private_data_dir() -> Path:
    """The data dir, created if needed and readable only by its owner (700)."""
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    return d


def hub_socket() -> Path:
    """The hub's socket for this machine's own commands and lanes."""
    return data_dir() / "hub.sock"


def serve_socket() -> Path:
    """The hub's socket for tailscale serve, and nothing else."""
    return data_dir() / "serve.sock"


def lock_path() -> Path:
    """Held by the one delivery loop (hub or agent) of this machine."""
    return data_dir() / "delivery.lock"


def config_path() -> Path:
    return config_dir() / "config.json"


def load_file() -> dict[str, Any]:
    """Exactly what config.json holds ({} when there is none)."""
    path = config_path()
    if not path.exists():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise Fail(f"{path}: config must be a JSON object")
    return loaded


def load() -> dict[str, Any]:
    """Defaults merged with config.json, or Fail when this machine was never set up."""
    loaded = load_file()
    if not loaded:
        raise Fail(NOT_SET_UP)
    session = os.environ.get("CC_SESSION")  # cclane's own setting for its tmux session
    return {**DEFAULTS, **({"cc_session": session} if session else {}), **loaded}


def save(cfg: dict[str, Any]) -> None:
    """Write only what differs from the defaults, so a changed default (or CC_SESSION) applies."""
    own = {k: v for k, v in cfg.items() if k not in DEFAULTS or DEFAULTS[k] != v}
    write_private(config_path(), json.dumps(own, indent=2) + "\n")


def write_private(path: Path, text: str) -> None:
    """Write a file only its owner can read (600), atomically."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
