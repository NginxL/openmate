"""Neutral HTTP/1.1 + SSE external backend package for openmate-feishu (pure Python 3.9+ stdlib)."""

from .backend import ExternalBackend, create
from .client import BadSetting, ExternalClient, ExternalClientError, ExternalDown, ExternalWriteClient
from .cursors import CursorStore
from .media_ref import MediaRef, decode_ref, encode_ref
from . import write_guard

__all__ = [
    "BadSetting",
    "CursorStore",
    "ExternalBackend",
    "ExternalClient",
    "ExternalClientError",
    "ExternalDown",
    "ExternalWriteClient",
    "MediaRef",
    "create",
    "decode_ref",
    "encode_ref",
    "write_guard",
]
