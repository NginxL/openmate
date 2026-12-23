"""Short-handle cursor mapping with TTL and scope binding (keeps lookup.py cursors well under 8192 bytes)."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from typing import Any, Callable, Dict, Optional

from openmate_core.backend import BackendError

HANDLE_PREFIX = "h1:"
DEFAULT_TTL = 1800.0        # 30 minutes
MAX_RAW_CURSOR = 1 << 20    # 1 MiB
MAX_ROWS = 500


def scope_hash(scope: Dict[str, Any]) -> str:
    canonical = json.dumps(scope or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class CursorStore:
    """Maps arbitrarily long upstream pagination cursors (> 10,000 chars) to compact scoped local handles."""

    def __init__(self, store: Any = None, *, clock: Callable[[], float] = time.time, ttl: float = DEFAULT_TTL):
        self._store = store
        self._clock = clock
        self._ttl = float(ttl)
        self._lock = threading.Lock()
        # In-memory fallback when no SQLite Store is attached (e.g., standalone unit tests).
        self._mem: Dict[str, dict] = {}

    def attach_store(self, store: Any) -> None:
        with self._lock:
            self._store = store

    def put(
        self,
        raw_cursor: str,
        *,
        account_id: str,
        backend_id: str,
        kind: str,
        scope: Dict[str, Any],
        ttl: Optional[float] = None,
    ) -> str:
        raw = str(raw_cursor or "")
        if not raw:
            return ""
        if len(raw) > MAX_RAW_CURSOR:
            raise BackendError("远端翻页游标过大，无法继续翻页", "rejected")
        handle = HANDLE_PREFIX + secrets.token_hex(16)
        sh = scope_hash(scope)
        now = float(self._clock())
        effective_ttl = float(self._ttl if ttl is None else ttl)
        with self._lock:
            store = self._store
        if store is not None and hasattr(store, "search_cursor_put"):
            store.search_cursor_put(
                handle, account_id, backend_id, kind, sh, raw, ttl=effective_ttl, max_rows=MAX_ROWS, now=now
            )
            return handle
        with self._lock:
            self._mem = {k: v for k, v in self._mem.items() if v["expires_at"] > now}
            self._mem[handle] = {
                "handle": handle,
                "account_id": account_id,
                "backend_id": backend_id,
                "kind": kind,
                "scope_hash": sh,
                "raw_cursor": raw,
                "created_at": now,
                "expires_at": now + effective_ttl,
            }
            if len(self._mem) > MAX_ROWS:
                oldest = sorted(self._mem.items(), key=lambda kv: kv[1]["created_at"])[:len(self._mem) - MAX_ROWS]
                for k, _ in oldest:
                    self._mem.pop(k, None)
        return handle

    def get(
        self,
        handle: str,
        *,
        account_id: str,
        backend_id: str,
        kind: str,
        scope: Dict[str, Any],
    ) -> str:
        h = str(handle or "").strip()
        if not h:
            return ""
        if not h.startswith(HANDLE_PREFIX):
            raise BackendError("翻页游标已失效，请重新搜索", "rejected")
        now = float(self._clock())
        with self._lock:
            store = self._store
        if store is not None and hasattr(store, "search_cursor_get"):
            row = store.search_cursor_get(h, now=now)
        else:
            with self._lock:
                rec = self._mem.get(h)
                row = dict(rec) if rec and rec["expires_at"] > now else None
        if not row:
            raise BackendError("翻页游标已过期或无效，请重新搜索", "rejected")
        sh = scope_hash(scope)
        if (str(row.get("account_id") or "") != str(account_id or "")
                or str(row.get("backend_id") or "") != str(backend_id or "")
                or str(row.get("kind") or "") != str(kind or "")
                or str(row.get("scope_hash") or "") != sh):
            raise BackendError("翻页游标与当前搜索条件或账号不匹配，请重新搜索", "rejected")
        return str(row.get("raw_cursor") or "")
