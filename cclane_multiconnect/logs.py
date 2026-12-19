"""One timestamped line on stdout, for the long-running hub and agent."""
from __future__ import annotations

import time


def log(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)
