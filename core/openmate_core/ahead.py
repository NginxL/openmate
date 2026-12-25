"""Reads made at the same time, for a start that waits for all of them (/agent: agent.py, placement.py)."""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional


class Ahead:
    """Reads a start needs, made at the same time instead of one after the other: go() begins one on its own thread,
    take() waits for it and hands over what it returned or raised. took: the seconds each one lasted, for the log."""

    def __init__(self) -> None:
        self._calls: Dict[str, tuple] = {}
        self.took: Dict[str, float] = {}

    def go(self, name: str, fn: Callable[[], Any]) -> None:
        box: Dict[str, Any] = {}

        def run() -> None:
            began = time.monotonic()
            try:
                box["value"] = fn()
            except BaseException as e:  # take() raises it where it is asked for
                box["error"] = e
            finally:
                self.took[name] = time.monotonic() - began

        t = threading.Thread(target=run, name="openmate-ahead-" + name, daemon=True)
        self._calls[name] = (t, box)
        t.start()

    def take(self, name: str, timeout: Optional[float] = None) -> Any:
        """timeout: seconds to wait at most (TimeoutError; it goes on by itself, unheard)."""
        t, box = self._calls.pop(name)
        t.join(None if timeout is None else max(0.0, timeout))
        if t.is_alive():
            raise TimeoutError(name)
        if "error" in box:
            raise box["error"]
        return box.get("value")
