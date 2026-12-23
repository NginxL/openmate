"""Bidirectional media ref codec supporting legacy 'lx1:' and neutral 'ext1:' refs (pure stdlib)."""

from __future__ import annotations

import dataclasses
import re
from typing import Optional
from urllib.parse import quote, unquote

LEGACY_PREFIX = "lx1"
NEUTRAL_PREFIX = "ext1"
SUPPORTED_PREFIXES = frozenset((LEGACY_PREFIX, NEUTRAL_PREFIX))
VALID_KINDS = frozenset(("image", "sticker", "video", "voice", "file"))
_ID_RE = re.compile(r"^[0-9A-Za-z_.-]{1,128}$")


@dataclasses.dataclass(frozen=True)
class MediaRef:
    prefix: str
    kind: str
    chat_id: str
    message_id: str
    resource_key: str


def _safe_id(value: str) -> bool:
    v = (value or "").strip()
    return bool(v) and bool(_ID_RE.fullmatch(v)) and ".." not in v


def _safe_key(value: str) -> bool:
    v = (value or "").strip()
    if not v or len(v) > 1024 or ".." in v:
        return False
    return not any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in v)


def encode_ref(kind: str, chat_id: str, message_id: str, resource_key: str, *, prefix: str = NEUTRAL_PREFIX) -> str:
    """Encode a media descriptor into a versioned neutral ref ('ext1:...')."""
    k = (kind or "").strip().lower()
    if prefix not in SUPPORTED_PREFIXES or k not in VALID_KINDS:
        return ""
    cid, mid, key = (chat_id or "").strip(), (message_id or "").strip(), (resource_key or "").strip()
    if not (_safe_id(cid) and _safe_id(mid) and _safe_key(key)):
        return ""
    return ":".join([prefix] + [quote(x, safe="") for x in (k, cid, mid, key)])


def decode_ref(ref: str) -> Optional[MediaRef]:
    """Decode either a legacy 'lx1:' ref or a neutral 'ext1:' ref with strict segment validation."""
    parts = (ref or "").split(":")
    if len(parts) != 5 or parts[0] not in SUPPORTED_PREFIXES:
        return None
    prefix = parts[0]
    kind, chat_id, message_id, resource_key = (unquote(p) for p in parts[1:])
    kind = kind.strip().lower()
    if kind not in VALID_KINDS:
        return None
    if not (_safe_id(chat_id) and _safe_id(message_id) and _safe_key(resource_key)):
        return None
    return MediaRef(prefix=prefix, kind=kind, chat_id=chat_id, message_id=message_id, resource_key=resource_key)
