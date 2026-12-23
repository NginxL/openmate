"""Neutral HTTP/1.1 + SSE external backend package for openmate-feishu (pure Python 3.9+ stdlib)."""

from .backend import ExternalBackend, create
from .client import BadSetting, ExternalClient, ExternalClientError, ExternalDown
from .cursors import CursorStore
from .media_ref import MediaRef, decode_ref, encode_ref

__all__ = [
    "BadSetting",
    "CursorStore",
    "ExternalBackend",
    "ExternalClient",
    "ExternalClientError",
    "ExternalDown",
    "MediaRef",
    "create",
    "decode_ref",
    "encode_ref",
]
