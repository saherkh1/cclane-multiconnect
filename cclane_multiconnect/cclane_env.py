"""Find the installed cclane and load its fleet_core (lane listing and state). Refuse without it."""
from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path
from types import ModuleType

from .errors import Fail

CCLANE_URL = "https://github.com/saherkh1/cclane"


def _lib_dirs() -> list[Path]:
    env = os.environ.get("CCLANE_LIB")
    if env:
        return [Path(env).expanduser()]
    dirs = []
    # cclane's lib/ sits next to its bin/; an install where `cclane` is a plain copy still
    # links fleet-watch from the checkout, so its location finds lib/ too.
    for cmd in ("cclane", "fleet-watch"):
        found = shutil.which(cmd)
        if found:
            dirs.append(Path(found).resolve().parent.parent / "lib")
    return dirs


def require() -> ModuleType:
    """The fleet_core module of the installed cclane, or Fail (exit 2) saying what is missing."""
    if not shutil.which("cclane"):
        raise Fail("cclane is not installed (no `cclane` command on PATH). "
                   f"Install cclane first: {CCLANE_URL}", 2)
    dirs = _lib_dirs()
    for d in dirs:
        path = d / "fleet_core.py"
        if path.is_file():
            spec = importlib.util.spec_from_file_location("fleet_core", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    if not os.environ.get("CCLANE_LIB"):
        try:
            import fleet_core  # cclane installed as a Python package
            return fleet_core
        except ImportError:
            pass
    looked = ", ".join(str(d) for d in dirs) or "nowhere"
    raise Fail("cclane is installed but its lib/fleet_core.py was not found "
               f"(looked in: {looked}). Set CCLANE_LIB to the folder that holds it.", 2)
