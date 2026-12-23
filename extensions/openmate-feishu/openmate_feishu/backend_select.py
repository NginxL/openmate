"""Shared backend selection rule for openmate-feishu (launch.py and __init__.py).

Pure Python 3.9+ standard library only so the launcher can decide before importing any heavy backend module.

Priority:
1. Explicit OPENMATE_BACKEND env var ("fixture", "external", "larkagentx", or unknown value passed through for error).
2. Non-empty config["hub_url"] -> "external".
3. Default -> "larkagentx".
"""

from __future__ import annotations

from typing import Any, Mapping, Optional


def select_backend(env: Optional[Mapping[str, str]], config: Optional[Mapping[str, Any]]) -> str:
    """Return the selected backend name: 'fixture', 'external', 'larkagentx', or an explicit unknown override."""
    explicit = str((env or {}).get("OPENMATE_BACKEND") or "").strip().lower()
    if explicit:
        return explicit
    if isinstance(config, Mapping) and str(config.get("hub_url") or "").strip():
        return "external"
    return "larkagentx"
