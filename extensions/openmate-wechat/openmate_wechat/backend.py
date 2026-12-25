"""The WeChat backend: OpenMate's Backend over the matewechat-native program.

Phase one does two things with WeChat: /agent (the user's own message, from the phone or any device) and 自动代答 in
the groups the user marked (someone else's real @ of the user). So:
- mine is the message's direction (the account's own, wherever it was typed); at_me only from the message's own
  @-list, never from a typed name; a group member's id from the group envelope.
- Only live messages reach the core's on_message (and so /agent and 自动代答). What a reconnect catches up and the
  echo of our own sends are kept here, for history(), and never acted on.
- A send quotes the message it answers; in a group it also @s that message's sender when it is someone else (the
  自动代答 asker; never the user's own /agent message). A send whose outcome is unknown is never sent again.
- Everything this backend keeps (messages, names, the sync cursor) is in its own SQLite file in the extension's data
  directory; the sign-in itself only in the hub's sealed connector secrets, through the core.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from openmate_core.backend import (
    Account,
    Backend,
    BackendError,
    Chat,
    CredentialsExpired,
    IdentityProof,
    LoginDone,
    LoginQR,
    Media,
    Message,
    OnLink,
    OnMessage,
    OnRecalled,
    Person,
    RestoreReady,
    SendRejected,
    UncertainWriteError,
)
from openmate_core.store import cross_db_lock
from openmate_core.textutil import local_stamp
from openmate_core.write_gate import WritePolicy

from . import media as wm
from .hub import (
    OTHER_ACCOUNT,
    PENDING_KEEP,
    RECORD_MOST,
    BadSetting,
    HubClient,
    HubLink,
    group_note,
    parse_hub_message,
    strip_label,
)
from .native import Native, NativeError, NativeGone

log = logging.getLogger("openmate.wechat")

EXPIRED = "微信登录已失效，需要重新扫码登录"
NAME_TTL = 6 * 3600.0
NAME_RETRY = 600.0  # a chat WeChat gave no name for is asked about again after this long
GROUPS_EVERY = 6 * 3600.0  # the contacts' group list is read again this often (and on every contact change)
GROUPS_SPACING = 60.0
GROUPS_CHECK_EVERY = 600.0
GROUP_NAME_PAUSE = 0.3
CATALOG_STUCK_MOST = 3  # reads in a row that could not go on from the catalog's stopping point before starting over
CATALOG_BACKOFF = 900.0  # after such a read the next one waits this long per failure in a row
STUCK_KEY = "hub_stuck"  # the AgentWechat event that keeps failing after the kept cursor (hub.HubLink._stuck_keep)
MEMBER_EVERY = 6 * 3600.0  # each group's member list is read this often: one the account left (unseen) goes
MEMBER_MOST = 50  # at most this many groups' member lists per round
KINDS_LOOKUP_MOST = 20  # people_kinds asks WeChat about at most this many undescribed ids per call
SURE_PEOPLE = ("@openim", "@qy_u")  # WeCom accounts: people's (WeChat gives them no verify flag)
SEND_WAIT = 45.0
OWN_ID_KEEP = 2 * 86400.0  # a sent picture's id is kept on disk this long (its echo comes within moments)
IMAGE_SEND_WAIT = 150.0  # a picture through AgentWechat: staged and checked there first (hub.IMAGE_WAIT + room)
# Accounts that are WeChat's own or a program, never a person (official accounts are gh_…, ClawBot bots …@im.bot)
SERVICE_IDS = {"filehelper", "weixin", "weibo", "fmessage", "floatbottle", "medianote", "qmessage", "tmessage",
               "masssendapp", "newsapp", "blogapp", "qqmail", "qqsync", "lbsapp", "shakeapp", "brandsessionholder",
               "brandservicesessionholder", "appbrandcustomerservicemsg", "service_officialaccounts", "notifymessage",
               "notification_messages", "wa_app_kefu_message", "wxzhifu", "voip", "voipapp"}  # agent-wechat's list
SERVICE_SUFFIXES = ("@im.bot", "@stranger", "@kefu.openim", "@opencustomerservicemsg", "@placeholder_foldgroup",
                    "@weclaw", "@im.chatroom")
PERSON_ID = re.compile(r"^(wxid_[A-Za-z0-9_-]{4,64}|[A-Za-z][A-Za-z0-9_-]{5,31})$")

# Retention and safety caps for recalled_archive and raw_frames.
RECALLED_KEEP_DAYS = wm.MEDIA_KEEP_DAYS
RAW_FRAME_KEEP_DAYS = wm.MEDIA_KEEP_DAYS
RAW_FRAME_MAX_ROWS = 50_000
RAW_FRAME_MAX_BYTES = 128 << 20  # 128 MiB payload cap
RECALLED_TEXT_MOST = 16_000
RAW_FRAME_JSON_MOST = 256 << 10  # 256 KiB per raw frame
RETENTION_PRUNE_EVERY = 6 * 3600.0  # independent periodic retention sweep (seconds)
STRICT_LOCK_KV_KEY = "strict_account_lock"

_SENSITIVE_KEY_RE = re.compile(
    r"(?:token|cookie|authorization|password|passwd|secret|auth_?key|session_?key|"
    r"aes_?key|credential|bearer|private_?key|api_?key|cdn[a-z0-9_]*url|encrypturl|"
    r"filekey|tpurl|pass_?ticket|uin_?key|x-api-key|x-auth-token|x-access-token|"
    r"proxy-authorization|set-cookie)|^(?:inline|headers|pwd|sig|signature)$",
    re.IGNORECASE,
)
_DIGEST_AUTH_RE = re.compile(
    r"(?i)\b((?:Proxy-)?Authorization\s*:\s*Digest|Digest)\s+"
    r"(?:[A-Za-z0-9_-]+\s*=\s*(?:\\?\"(?:\\\\\\.|\\\\.|\\[^\"\r\n]|[^\"\\\r\n])*\\?\"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)(?:\s*,\s*)?)+"
)
_AWS4_AUTH_RE = re.compile(
    r"(?i)\b((?:Proxy-)?Authorization\s*:\s*AWS4-HMAC-SHA256|AWS4-HMAC-SHA256)\s+"
    r"(?:[A-Za-z0-9_-]+\s*=\s*[^\s,;}\]]+(?:\s*,\s*)?)+"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)\b((?:Proxy-)?Authorization\s*:\s*)"
    r"(?:(Bearer|Basic|Token|Digest|AWS4-HMAC-SHA256)\s+(?:\[REDACTED\]|[^\s,;\"'<>}\]]+)|[^\r\n]+)"
)
_BEARER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=:-]+", re.IGNORECASE)
_COOKIE_HDR_RE = re.compile(r"(?im)\b((?:set-)?cookie\s*:\s*)[^\r\n]+")
_COOKIE_DQ_KV_RE = re.compile(r'(?i)\b((?:set-)?cookie\s*=\s*)"(?:\\.|[^"\\])*"')
_COOKIE_SQ_KV_RE = re.compile(r"(?i)\b((?:set-)?cookie\s*=\s*)'(?:\\.|[^'\\])*'")
_COOKIE_KV_RE = re.compile(r"(?i)\b(cookie\s*=\s*)[^\s;\"'<>]+")
_API_HEADER_DQ_RE = re.compile(
    r'(?im)\b((?:x-api-key|x-auth-token|x-access-token|api-key)\s*[:=]\s*)"(?:\\.|[^"\\])*"'
)
_API_HEADER_SQ_RE = re.compile(
    r"(?im)\b((?:x-api-key|x-auth-token|x-access-token|api-key)\s*[:=]\s*)'(?:\\.|[^'\\])*'"
)
_API_HEADER_RE = re.compile(r"(?im)\b((?:x-api-key|x-auth-token|x-access-token|api-key)\s*[:=]\s*)[^\s,;\"'<>]+")
_SECRET_KEY_ALT = (
    r"access_?token|refresh_?token|id_?token|auth_?token|hub_?token|"
    r"token|client_?secret|secret|api_?key|auth_?key|session_?key|passwd|password|pwd|"
    r"pass_?ticket|uin_?key|cookie|set-cookie|authorization|proxy-authorization|credential|"
    r"private_?key|sig|signature"
)
_JSON_SECRET_ESC_DQ_RE = re.compile(
    r'(?i)(\\"(?:' + _SECRET_KEY_ALT + r')\\"\s*:\s*)\\"(?:\\\\\\"|\\\\\\\\|\\[^"]|[^"\\])*\\"'
)
_JSON_SECRET_ESC_SQ_RE = re.compile(
    r"(?i)(\\'(?:" + _SECRET_KEY_ALT + r")\\'\s*:\s*)\\'(?:\\\\\\'|\\\\\\\\|\\[^']|[^'\\])*\\'"
)
_JSON_SECRET_DQ_RE = re.compile(
    r'(?i)("(?:(?:' + _SECRET_KEY_ALT + r'))"\s*:\s*)"(?:\\.|[^"\\])*"'
)
_JSON_SECRET_SQ_RE = re.compile(
    r"(?i)('(?:(?:" + _SECRET_KEY_ALT + r"))'\s*:\s*)'(?:\\.|[^'\\])*'"
)
_QUOTED_SECRET_DQ_RE = re.compile(
    r'(?i)((?:^|[\s?&;,(\[{])(?:' + _SECRET_KEY_ALT + r')\s*[:=]\s*)"(?:\\.|[^"\\])*"'
)
_QUOTED_SECRET_SQ_RE = re.compile(
    r"(?i)((?:^|[\s?&;,(\[{])(?:" + _SECRET_KEY_ALT + r")\s*[:=]\s*)'(?:\\.|[^'\\])*'"
)
_SECRET_KV_RE = re.compile(
    r"(?i)((?:^|[\s?&;,(\"'\[{])(?:" + _SECRET_KEY_ALT + r")\s*=\s*)([^\s&;,\"'<>}\]]+)"
)
_XML_GENERIC_SECRET_TAG_RE = re.compile(
    r"(?is)(<(?:" + _SECRET_KEY_ALT + r")\b[^>]*>)(.*?)(</(?:" + _SECRET_KEY_ALT + r")>)"
)
_URL_USERINFO_RE = re.compile(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@")
_XML_ATTR_SECRET_RE = re.compile(
    r"(?i)(\b(?:cdn)?(?:thumb|mid|big|hd|video|attach|tp)?(?:aes_?key|auth_?key|cdn[a-z0-9_]*url|"
    r"encrypturl|filekey|tpurl)\s*=\s*)([\"'])([^\"']*)\2"
)
_XML_TAG_SECRET_RE = re.compile(
    r"(?is)(<(?:aeskey|authkey|cdnurl|cdnmidimgurl|cdnbigimgurl|cdnthumburl|cdnthumbaeskey|"
    r"cdnvideourl|cdnattachurl|tpauthkey|encrypturl|filekey)\b[^>]*>)(.*?)(</(?:aeskey|authkey|"
    r"cdnurl|cdnmidimgurl|cdnbigimgurl|cdnthumburl|cdnthumbaeskey|cdnvideourl|cdnattachurl|"
    r"tpauthkey|encrypturl|filekey)>)"
)
_PEM_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_DATA_URI_B64_RE = re.compile(r"(?i)data:[a-z0-9.+-]+/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]{64,}")
_REVOKEMSG_ID_RE = re.compile(r"<(?:newmsgid|msgid)>\s*([0-9]{1,24})\s*</(?:newmsgid|msgid)>", re.IGNORECASE)

_TRUNCATION_KEYS = (
    "truncated", "is_truncated", "bodyTruncated", "body_truncated",
    "content_truncated", "sourceTruncated", "source_truncated", "clipped",
)

# Explicit per-source field whitelists for raw_frames persistence (deny-by-default).
_HUB_MSG_ALLOWED_KEYS = frozenset((
    "id", "threadId", "serverId", "senderId", "direction", "type", "appMessageType",
    "body", "createdAt", "link", "mentions", "quote", "location", "summary", "recall",
    *_TRUNCATION_KEYS,
))
_HUB_SUMMARY_ALLOWED_KEYS = frozenset(("kind", "title", "text", "count", "items", "entries", "desc"))
_HUB_LINK_ALLOWED_KEYS = frozenset(("title", "url", "description"))
_HUB_MENTIONS_ALLOWED_KEYS = frozenset(("state", "self", "all", "userIds"))
_HUB_QUOTE_ALLOWED_KEYS = frozenset(("serverId", "senderId", "senderName", "embeddedText"))
_HUB_LOCATION_ALLOWED_KEYS = frozenset(("name", "address"))
_HUB_RECALL_ALLOWED_KEYS = frozenset(("replacementText", "observedAt"))
_HUB_RECALL_DATA_ALLOWED_KEYS = frozenset((
    "messageId", "threadId", "serverId", "observedAt", "replacementText", "origin",
))
_NATIVE_ALLOWED_KEYS = frozenset((
    "event", "origin", "id", "hub_id", "local_id", "chat", "group", "sender", "mine", "type", "wire_type",
    "app_type", "text", "at", "at_me", "at_all", "mentions_known", "parent",
    "quoted_sender", "quoted_text", "quotable", "content", "recalled", "recalled_id",
    "recalled_at", "summary", "quote", "media", "local_notice",
    *_TRUNCATION_KEYS,
))
_NATIVE_MEDIA_ALLOWED_KEYS = frozenset((
    "kind", "title", "desc", "name", "ext", "size", "width", "height", "ms", "seconds",
    "items", *_TRUNCATION_KEYS,
))
_RECORD_ITEM_ALLOWED_KEYS = frozenset(("type", "who", "when", "text", "title", "ext"))

# Write policies: BOTH Hub and Native WeChat modes strictly enforce single-use exact-card confirm_scopes.
HUB_WRITE_POLICY = WritePolicy(
    mode="wechat_hub",
    allow_confirmed_tools=True,
    allow_messaging_manual=True,
    allow_agent_implicit_writes=True,
    allow_auto_reply=True,
    allow_doc_auto_reply=True,
    allow_channel_writes=True,
    allow_outbound_writes=True,
    allow_inbox_writes=True,
    require_confirm_scope=True,
    require_exact_card_binding=True,
    allowed_op_kinds=None,
)

NATIVE_WRITE_POLICY = WritePolicy(
    mode="wechat_native",
    allow_confirmed_tools=True,
    allow_messaging_manual=True,
    allow_agent_implicit_writes=True,
    allow_auto_reply=True,
    allow_doc_auto_reply=True,
    allow_channel_writes=True,
    allow_outbound_writes=True,
    allow_inbox_writes=True,
    require_confirm_scope=True,
    require_exact_card_binding=True,
    allowed_op_kinds=None,
)


def _has_truncation_flag(obj: Any, _depth: int = 0) -> bool:
    """Normalize all upstream/downstream truncation indicators across nested raw frame payloads."""
    if _depth > 6 or not isinstance(obj, dict):
        return False
    for k in _TRUNCATION_KEYS:
        if obj.get(k):
            return True
    for nested_k in ("msg", "media", "data", "quote", "summary"):
        sub = obj.get(nested_k)
        if isinstance(sub, dict) and _has_truncation_flag(sub, _depth + 1):
            return True
    return False


_EMBEDDED_JSON_MAX_DEPTH = 6
_EMBEDDED_JSON_MAX_PROBES = 64


def _redact_json_object(obj: Any, _depth: int) -> Tuple[Any, bool]:
    """Recursively redact sensitive keys and nested string/JSON values inside parsed JSON objects/arrays."""
    if _depth > _EMBEDDED_JSON_MAX_DEPTH:
        return "[REDACTED_DEEP_JSON]", True
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        changed = False
        for k, v in obj.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                # Drop or redact sensitive keys completely (nested headers/creds/tokens never survive).
                out[ks] = "[REDACTED]"
                changed = True
                continue
            nv, ch = _redact_json_object(v, _depth + 1)
            if ch:
                changed = True
            out[ks] = nv
        return out, changed
    if isinstance(obj, list):
        out_list = []
        changed = False
        for item in obj:
            nv, ch = _redact_json_object(item, _depth + 1)
            if ch:
                changed = True
            out_list.append(nv)
        return out_list, changed
    if isinstance(obj, str):
        red, _ = _sanitize_text_checked(obj, limit=0, _json_depth=_depth)
        return red, (red != obj)
    return obj, False


def _redact_embedded_json_strings(s: str, *, _depth: int = 0) -> str:
    """Detect and recursively redact JSON objects/arrays embedded inside strings (whole string or inline fragments)."""
    if _depth >= _EMBEDDED_JSON_MAX_DEPTH or ("{" not in s and "[" not in s):
        return s
    dec = json.JSONDecoder()
    parts: List[str] = []
    out_pos = 0
    scan_pos = 0
    probes = 0
    n = len(s)
    while scan_pos < n and probes < _EMBEDDED_JSON_MAX_PROBES:
        i_obj = s.find("{", scan_pos)
        i_arr = s.find("[", scan_pos)
        if i_obj == -1 and i_arr == -1:
            break
        idx = i_obj if (i_arr == -1 or (i_obj != -1 and i_obj < i_arr)) else i_arr
        probes += 1
        try:
            parsed, end = dec.raw_decode(s, idx)
        except ValueError:
            scan_pos = idx + 1
            continue
        if isinstance(parsed, (dict, list)):
            cleaned, changed = _redact_json_object(parsed, _depth + 1)
            if changed:
                if idx > out_pos:
                    parts.append(s[out_pos:idx])
                parts.append(json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")))
                out_pos = end
                scan_pos = end
                continue
            scan_pos = end
            continue
        scan_pos = idx + 1
    if not parts:
        return s
    if out_pos < n:
        parts.append(s[out_pos:])
    return "".join(parts)


def _sanitize_text_checked(
    text: Any,
    *,
    limit: int = RECALLED_TEXT_MOST,
    _json_depth: int = 0,
) -> Tuple[str, bool]:
    """Redact inline credentials/cookies/Digest headers/mixed&escaped quotes/embedded JSON/XML tokens; returns (text, was_truncated)."""
    s = str(text or "")
    if not s:
        return "", False
    # 1. Recursively parse and redact embedded JSON objects/arrays first (handles arbitrarily nested escaped JSON).
    s = _redact_embedded_json_strings(s, _depth=_json_depth)
    # 2. Apply comprehensive regex redaction for non-JSON, malformed/partial JSON, mixed/escaped quotes, & HTTP headers.
    s = _PEM_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", s)
    s = _DATA_URI_B64_RE.sub("[REDACTED_DATA_URI]", s)
    s = _DIGEST_AUTH_RE.sub(r"\1 [REDACTED]", s)
    s = _AWS4_AUTH_RE.sub(r"\1 [REDACTED]", s)
    s = _AUTH_HEADER_RE.sub(lambda m: m.group(1) + ((m.group(2) + " ") if m.group(2) else "") + "[REDACTED]", s)
    s = _BEARER_RE.sub(r"\1 [REDACTED]", s)
    s = _COOKIE_HDR_RE.sub(r"\1[REDACTED]", s)
    s = _COOKIE_DQ_KV_RE.sub(r'\1"[REDACTED]"', s)
    s = _COOKIE_SQ_KV_RE.sub(r"\1'[REDACTED]'", s)
    s = _COOKIE_KV_RE.sub(r"\1[REDACTED]", s)
    s = _API_HEADER_DQ_RE.sub(r'\1"[REDACTED]"', s)
    s = _API_HEADER_SQ_RE.sub(r"\1'[REDACTED]'", s)
    s = _API_HEADER_RE.sub(r"\1[REDACTED]", s)
    s = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", s)
    s = _XML_ATTR_SECRET_RE.sub(r"\1\2[REDACTED]\2", s)
    s = _XML_TAG_SECRET_RE.sub(r"\1[REDACTED]\3", s)
    s = _XML_GENERIC_SECRET_TAG_RE.sub(r"\1[REDACTED]\3", s)
    s = _JSON_SECRET_ESC_DQ_RE.sub(r'\1\"[REDACTED]\"', s)
    s = _JSON_SECRET_ESC_SQ_RE.sub(r"\1\'[REDACTED]\'", s)
    s = _JSON_SECRET_DQ_RE.sub(r'\1"[REDACTED]"', s)
    s = _JSON_SECRET_SQ_RE.sub(r"\1'[REDACTED]'", s)
    s = _QUOTED_SECRET_DQ_RE.sub(r'\1"[REDACTED]"', s)
    s = _QUOTED_SECRET_SQ_RE.sub(r"\1'[REDACTED]'", s)
    s = _SECRET_KV_RE.sub(r"\1[REDACTED]", s)
    truncated = False
    if limit > 0 and len(s) > limit:
        s = s[: max(1, limit - 1)] + "…"
        truncated = True
    return s, truncated


def sanitize_text(text: Any, *, limit: int = RECALLED_TEXT_MOST) -> str:
    """Redact tokens, cookies, auth headers, and XML CDN secrets before persisting to archive tables."""
    return _sanitize_text_checked(text, limit=limit)[0]


def _sanitize_value(
    obj: Any,
    *,
    allowed_keys: Optional[frozenset] = None,
    _depth: int = 0,
    _str_limit: int = 65_536,
    _lossy: Optional[List[bool]] = None,
) -> Any:
    if _lossy is None:
        _lossy = [False]
    if _depth > 10:
        _lossy[0] = True
        return "[truncated]"
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        s, cut = _sanitize_text_checked(obj, limit=_str_limit)
        if cut:
            _lossy[0] = True
        return s
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _SENSITIVE_KEY_RE.search(ks):
                continue
            if allowed_keys is not None and ks not in allowed_keys:
                continue
            cleaned = _sanitize_value(v, _depth=_depth + 1, _str_limit=_str_limit, _lossy=_lossy)
            if cleaned is None and v is not None:
                continue  # drop values that cannot be safely redacted
            out[ks] = cleaned
            if len(out) >= 256:
                _lossy[0] = True
                break
        return out
    if isinstance(obj, (list, tuple)):
        if len(obj) > 512:
            _lossy[0] = True
        return [_sanitize_value(x, _depth=_depth + 1, _str_limit=_str_limit, _lossy=_lossy) for x in obj[:512]]
    # Unknown non-primitive object types cannot be reliably redacted -> drop conservatively.
    _lossy[0] = True
    return None


def _sanitize_hub_msg(msg: dict, lossy: List[bool]) -> dict:
    out: Dict[str, Any] = {}
    for k, v in msg.items():
        ks = str(k)
        if ks not in _HUB_MSG_ALLOWED_KEYS or _SENSITIVE_KEY_RE.search(ks):
            continue
        if ks == "link" and isinstance(v, dict):
            out[ks] = _sanitize_value(v, allowed_keys=_HUB_LINK_ALLOWED_KEYS, _depth=1, _lossy=lossy)
        elif ks == "mentions" and isinstance(v, dict):
            out[ks] = _sanitize_value(v, allowed_keys=_HUB_MENTIONS_ALLOWED_KEYS, _depth=1, _lossy=lossy)
        elif ks == "quote" and isinstance(v, dict):
            out[ks] = _sanitize_value(v, allowed_keys=_HUB_QUOTE_ALLOWED_KEYS, _depth=1, _lossy=lossy)
        elif ks == "location" and isinstance(v, dict):
            out[ks] = _sanitize_value(v, allowed_keys=_HUB_LOCATION_ALLOWED_KEYS, _depth=1, _lossy=lossy)
        elif ks == "recall" and isinstance(v, dict):
            out[ks] = _sanitize_value(v, allowed_keys=_HUB_RECALL_ALLOWED_KEYS, _depth=1, _lossy=lossy)
        elif ks == "summary" and isinstance(v, dict):
            out[ks] = _sanitize_value(v, allowed_keys=_HUB_SUMMARY_ALLOWED_KEYS, _depth=1, _lossy=lossy)
        else:
            cleaned = _sanitize_value(v, _depth=1, _lossy=lossy)
            if cleaned is not None or v is None:
                out[ks] = cleaned
    return out


def _sanitize_native_media(media: dict, lossy: List[bool]) -> dict:
    out: Dict[str, Any] = {}
    for k, v in media.items():
        ks = str(k)
        if ks not in _NATIVE_MEDIA_ALLOWED_KEYS or _SENSITIVE_KEY_RE.search(ks):
            continue
        if ks == "items" and isinstance(v, list):
            if len(v) > 512:
                lossy[0] = True
            items_clean = []
            for it in v[:512]:
                if isinstance(it, dict):
                    items_clean.append(
                        _sanitize_value(it, allowed_keys=_RECORD_ITEM_ALLOWED_KEYS, _depth=2, _lossy=lossy)
                    )
            out[ks] = items_clean
        else:
            out[ks] = _sanitize_value(v, _depth=2, _lossy=lossy)
    return out


def sanitize_frame_checked(obj: Any, *, source: str = "") -> Tuple[Any, bool]:
    """Whitelist-filter and credential-redact a raw frame; returns (clean_payload, was_lossy)."""
    lossy = [False]
    if not isinstance(obj, dict):
        return _sanitize_value(obj, _lossy=lossy), lossy[0]
    src = str(source or obj.get("source") or "").strip().lower()
    if src == "hub":
        msg = obj.get("msg")
        if isinstance(msg, dict):
            return {"source": "hub", "msg": _sanitize_hub_msg(msg, lossy)}, lossy[0]
        # Minimal fallback when tests pass bare hub payload dicts directly.
        return _sanitize_value(obj, allowed_keys=_HUB_MSG_ALLOWED_KEYS | {"source"}, _lossy=lossy), lossy[0]
    if src == "hub_recall":
        data = obj.get("data")
        if isinstance(data, dict):
            return {
                "source": "hub_recall",
                "data": _sanitize_value(data, allowed_keys=_HUB_RECALL_DATA_ALLOWED_KEYS, _depth=1, _lossy=lossy),
            }, lossy[0]
        return {"source": "hub_recall", "data": {}}, lossy[0]
    if src == "native":
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if ks not in _NATIVE_ALLOWED_KEYS or _SENSITIVE_KEY_RE.search(ks):
                continue
            if ks == "media" and isinstance(v, dict):
                out[ks] = _sanitize_native_media(v, lossy)
            elif ks == "quote" and isinstance(v, dict):
                out[ks] = _sanitize_value(v, allowed_keys=_HUB_QUOTE_ALLOWED_KEYS, _depth=1, _lossy=lossy)
            else:
                out[ks] = _sanitize_value(v, _depth=1, _lossy=lossy)
        return out, lossy[0]
    # Unknown source: strict conservative subset only.
    allowed_generic = _HUB_MSG_ALLOWED_KEYS | _NATIVE_ALLOWED_KEYS | {"source"}
    return _sanitize_value(obj, allowed_keys=allowed_generic, _lossy=lossy), lossy[0]


def sanitize_frame(obj: Any, *, source: str = "", _depth: int = 0) -> Any:
    """Whitelist-filter and strip all credentials/tokens/cookies/AES keys/inline blobs from a raw frame."""
    return sanitize_frame_checked(obj, source=source)[0]


def _tombstone_event(ev: dict, *, notice: str = "[撤回了一条消息]", recalled_at: int = 0) -> dict:
    """Return an irreversible sanitized tombstone event with content, quote fields, and media completely cleared."""
    clean_notice = str(notice or "").strip() or "[撤回了一条消息]"
    rec_ts = int(recalled_at or time.time())
    new = dict(ev)
    new.pop("media", None)
    new.pop("native_media", None)
    new.pop("inline", None)
    new.pop("client_id", None)
    new.update({
        "type": "SYSTEM",
        "text": clean_notice,
        "quotable": False,
        "recalled": True,
        "recalled_at": rec_ts,
        "content": "",
        "parent": "",
        "quoted_sender": "",
        "quoted_text": "",
        "msgsource": "",
        "at_me": False,
        "at_all": False,
    })
    return new


def _parse_legacy_record_xml(record_xml: str) -> Optional[dict]:
    """Best-effort stdlib XML parser for legacy native record_xml frames -> standard media dict for wm.record_text."""
    raw = str(record_xml or "").strip()
    if not raw or len(raw) > 256 * 1024:
        return None
    idx = raw.find("<")
    if idx < 0:
        return None
    try:
        root = ET.fromstring(raw[idx:])
    except ET.ParseError:
        return None
    title_el = root.find(".//title")
    title = (title_el.text or "").strip() if title_el is not None else "聊天记录"
    items: List[dict] = []
    for di in root.findall(".//datalist/dataitem")[:200]:
        def _t(tag: str) -> str:
            el = di.find(tag)
            return (el.text or "").strip() if el is not None and el.text else ""
        items.append({
            "type": str(di.attrib.get("datatype") or "1"),
            "who": _t("sourcename"),
            "when": _t("sourcetime"),
            "text": _t("datadesc"),
            "title": _t("datatitle"),
            "ext": _t("datafmt"),
        })
    return {"kind": "record", "title": title or "聊天记录", "items": items}


def _extract_native_recalled_id(ev: dict) -> str:
    """Return the target message id referenced by a native WeChat recall notification, or '' if absent."""
    for key in ("recalled_id", "target_id", "revoke_id", "revoked_id"):
        val = str(ev.get(key) or "").strip()
        if val:
            return val
    for field in ("content", "raw_xml", "xml", "text"):
        raw = str(ev.get(field) or "")
        if raw and ("revokemsg" in raw.lower() or "newmsgid" in raw.lower() or "msgid" in raw.lower()):
            m = _REVOKEMSG_ID_RE.search(raw)
            if m:
                return m.group(1)
    return ""


SCHEMA = (
    "CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY, chat TEXT NOT NULL, position INTEGER NOT NULL, at INTEGER NOT NULL, body TEXT NOT NULL,
        delivered INTEGER NOT NULL DEFAULT 1, row_version INTEGER NOT NULL DEFAULT 1)""",
    "CREATE INDEX IF NOT EXISTS messages_chat ON messages (chat, position)",
    "CREATE INDEX IF NOT EXISTS messages_chat_at ON messages (chat, at)",  # position_for counts a second's messages
    """CREATE TABLE IF NOT EXISTS chats (
        id TEXT PRIMARY KEY, last_at INTEGER NOT NULL, name TEXT NOT NULL DEFAULT '', named_at REAL NOT NULL DEFAULT 0,
        members INTEGER NOT NULL DEFAULT 0)""",
    "CREATE TABLE IF NOT EXISTS names (key TEXT PRIMARY KEY, name TEXT NOT NULL, mention TEXT NOT NULL, at REAL NOT NULL)",
    """CREATE TABLE IF NOT EXISTS tombstones (
        account_id TEXT NOT NULL DEFAULT '',
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        notice TEXT NOT NULL DEFAULT '[撤回了一条消息]',
        recalled_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (account_id, chat_id, message_id))""",
    """CREATE TABLE IF NOT EXISTS recalled_archive (
        account_id TEXT NOT NULL DEFAULT '',
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        sender_id TEXT NOT NULL DEFAULT '',
        sender_name TEXT NOT NULL DEFAULT '',
        original_text TEXT NOT NULL DEFAULT '',
        original_type TEXT NOT NULL DEFAULT 'TEXT',
        original_at INTEGER NOT NULL DEFAULT 0,
        recalled_at INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (account_id, chat_id, message_id))""",
    "CREATE INDEX IF NOT EXISTS recalled_archive_chat_at ON recalled_archive (chat_id, recalled_at DESC)",
    """CREATE TABLE IF NOT EXISTS raw_frames (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        received_at REAL NOT NULL,
        payload_json TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL DEFAULT 0,
        payload_hash TEXT NOT NULL DEFAULT '',
        lossy INTEGER NOT NULL DEFAULT 0)""",
    "CREATE INDEX IF NOT EXISTS raw_frames_chat_at ON raw_frames (chat_id, received_at)",
    "CREATE INDEX IF NOT EXISTS raw_frames_mid ON raw_frames (message_id)",
    "CREATE INDEX IF NOT EXISTS raw_frames_received ON raw_frames (received_at)",
    """CREATE TABLE IF NOT EXISTS raw_frames_stats (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        row_count INTEGER NOT NULL DEFAULT 0,
        total_bytes INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS message_id_aliases (
        account_id TEXT NOT NULL DEFAULT '',
        chat_id TEXT NOT NULL,
        alias_id TEXT NOT NULL,
        canonical_id TEXT NOT NULL,
        PRIMARY KEY (account_id, chat_id, alias_id))""",
    "CREATE INDEX IF NOT EXISTS message_id_aliases_canon ON message_id_aliases (account_id, chat_id, canonical_id)",
)


def _hub_synthetic_id(hub_id: str) -> str:
    hid = str(hub_id or "").strip()
    if not hid:
        return ""
    if hid.startswith("hub-") and len(hid) == 36:
        return hid
    return "hub-" + hashlib.sha256(hid.encode("utf-8")).hexdigest()[:32]


def _event_alias_ids(ev: dict) -> List[str]:
    """Collect all equivalent message identifiers carried by an event (server id, hub_id, local_id, hub-<hash>)."""
    out: List[str] = []
    for k in ("id", "server_id", "hub_id", "local_id"):
        v = str(ev.get(k) or "").strip()
        if v and v not in out:
            out.append(v)
    for k in ("hub_id", "local_id"):
        v = str(ev.get(k) or "").strip()
        if v:
            syn = _hub_synthetic_id(v)
            if syn and syn not in out:
                out.append(syn)
    return out


def _open_core_db_locked_for_wipe(data_dir: str) -> Tuple[Optional[sqlite3.Connection], List[Dict[str, str]]]:
    """Acquire an IMMEDIATE SQLite write lock on openmate.db and hold it open until the caller finishes wiping wechat.db.

    Must be called under cross_db_lock(data_dir) so CoreStore.account_lock_set() and Store.wipe() strictly follow
    the same cross-DB lock order (cross_db_lock -> openmate.db -> wechat.db). Holding BEGIN IMMEDIATE on openmate.db
    also blocks any independent raw sqlite3 writer from inserting a strict lock between inspection and wipe commit.
    Fail-closed on ANY error.
    """
    if not data_dir:
        return None, []
    db_path = os.path.join(data_dir, "openmate.db")
    if not os.path.exists(db_path):
        return None, []
    conn = None
    try:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_locks'"
        ).fetchone()
        if tbl is None:
            return conn, []
        rows = conn.execute(
            "SELECT backend_id, core_account_id, remote_user_id, hub_slot "
            "FROM account_locks WHERE strict_no_wipe = 1"
        ).fetchall()
        locks = [
            {
                "backend_id": str(r[0] or ""),
                "account_id": str(r[1] or r[2] or ""),
                "remote_user_id": str(r[2] or ""),
                "hub_slot": str(r[3] or ""),
            }
            for r in rows if (r[1] or r[2])
        ]
        return conn, locks
    except Exception as e:
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass
        raise BackendError(
            "无法读取或锁定核心数据库账号锁状态（%s），为保护本地数据已拒绝换号或清库" % type(e).__name__,
            "config",
        ) from e


def _read_core_strict_locks(data_dir: str) -> List[Dict[str, str]]:
    """Fail-closed read-only inspection of openmate.db account_locks.

    - Returns [] ONLY when openmate.db does not exist OR definitely has no account_locks table.
    - Any SQLite / OS / I/O error raises BackendError('config') so callers NEVER fail-open into wiping data.
    """
    if not data_dir:
        return []
    db_path = os.path.join(data_dir, "openmate.db")
    if not os.path.exists(db_path):
        return []
    conn = None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=2.0)
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_locks'"
        ).fetchone()
        if tbl is None:
            return []
        rows = conn.execute(
            "SELECT backend_id, core_account_id, remote_user_id, hub_slot "
            "FROM account_locks WHERE strict_no_wipe = 1"
        ).fetchall()
        return [
            {
                "backend_id": str(r[0] or ""),
                "account_id": str(r[1] or r[2] or ""),
                "remote_user_id": str(r[2] or ""),
                "hub_slot": str(r[3] or ""),
            }
            for r in rows if (r[1] or r[2])
        ]
    except Exception as e:
        raise BackendError(
            "无法读取核心数据库账号锁状态（%s），为保护本地数据已拒绝换号或清库" % type(e).__name__,
            "config",
        ) from e
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


GROUP_SQL = "(id GLOB '*@chatroom*' OR id GLOB '*@im.chatroom' OR id GLOB '*@qy_g')"  # literal, as is_group
HERE_SQL = "id NOT IN (SELECT substr(key, 6) FROM kv WHERE key GLOB 'gone:*')"  # not a group the account left


def is_group(chat_id: str) -> bool:
    """An ordinary group (…@chatroom), a WeCom interop group (…@im.chatroom) or a WeCom group (…@qy_g)."""
    return "@chatroom" in chat_id or chat_id.endswith(("@im.chatroom", "@qy_g"))


# What WeChat said about a contact when its name was read: a verified official / service account, or a person.
# One backend per program, so the platform's archive rule (openmate_wechat.archive_chat) reads them here.
BUSINESS: set = set()
PERSONS: set = set()


def kind_of(user_id: str) -> str:
    """"bot", "user" or "" (can't tell). Personal WeChat accounts are people's: a group's members are accounts people
    signed in to (an account someone automates still is one, as ours is; the core's AI marks and limits cover that)."""
    if not user_id:
        return ""
    if user_id in SERVICE_IDS or user_id.startswith("gh_") or user_id.endswith(SERVICE_SUFFIXES) or user_id in BUSINESS:
        return "bot"
    if is_group(user_id):
        return ""
    if user_id.endswith(SURE_PEOPLE):  # a WeCom member / account: a person's work account
        return "user"
    return "user" if PERSON_ID.match(user_id) else ""


class Store:
    """This backend's own small database (messages for history(), names, the cursor)."""

    def __init__(self, path: str):
        self.path = path
        self._mu = threading.Lock()
        self._active_account = ""
        self._active_gen = 0
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        for s in SCHEMA + wm.SCHEMA:
            self._db.execute(s)
        self._migrate_tables()
        row = self._db.execute("SELECT value FROM kv WHERE key='account'").fetchone()
        if row and row[0]:
            self._active_account = str(row[0])

    def _migrate_tables(self) -> None:
        cols = [r[1] for r in self._db.execute("PRAGMA table_info(messages)").fetchall()]
        if "delivered" not in cols:
            self._db.execute("ALTER TABLE messages ADD COLUMN delivered INTEGER NOT NULL DEFAULT 1")
        if "row_version" not in cols:
            self._db.execute("ALTER TABLE messages ADD COLUMN row_version INTEGER NOT NULL DEFAULT 1")

        acct_row = self._db.execute("SELECT value FROM kv WHERE key='account'").fetchone()
        cur_acct = str(acct_row[0]) if (acct_row and acct_row[0]) else ""

        ra_cols = [r[1] for r in self._db.execute("PRAGMA table_info(recalled_archive)").fetchall()]
        if ra_cols and "account_id" not in ra_cols:
            # Upgrade legacy recalled_archive table to account-scoped primary key (account_id, chat_id, message_id).
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    """CREATE TABLE recalled_archive_v2 (
                        account_id TEXT NOT NULL DEFAULT '',
                        chat_id TEXT NOT NULL,
                        message_id TEXT NOT NULL,
                        sender_id TEXT NOT NULL DEFAULT '',
                        sender_name TEXT NOT NULL DEFAULT '',
                        original_text TEXT NOT NULL DEFAULT '',
                        original_type TEXT NOT NULL DEFAULT 'TEXT',
                        original_at INTEGER NOT NULL DEFAULT 0,
                        recalled_at INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (account_id, chat_id, message_id))"""
                )
                self._db.execute(
                    """INSERT OR IGNORE INTO recalled_archive_v2
                       (account_id, chat_id, message_id, sender_id, sender_name, original_text,
                        original_type, original_at, recalled_at)
                       SELECT ?, chat_id, message_id, sender_id, sender_name, original_text,
                              original_type, original_at, recalled_at
                       FROM recalled_archive""",
                    (cur_acct,),
                )
                self._db.execute("DROP TABLE recalled_archive")
                self._db.execute("ALTER TABLE recalled_archive_v2 RENAME TO recalled_archive")
                self._db.execute(
                    "CREATE INDEX IF NOT EXISTS recalled_archive_chat_at ON recalled_archive (chat_id, recalled_at DESC)"
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS recalled_archive_acct_chat_at "
            "ON recalled_archive (account_id, chat_id, recalled_at DESC)"
        )

        rf_cols = [r[1] for r in self._db.execute("PRAGMA table_info(raw_frames)").fetchall()]
        if rf_cols and "account_id" not in rf_cols:
            self._db.execute("ALTER TABLE raw_frames ADD COLUMN account_id TEXT NOT NULL DEFAULT ''")
            if cur_acct:
                self._db.execute("UPDATE raw_frames SET account_id=? WHERE account_id=''", (cur_acct,))
        if rf_cols and "payload_bytes" not in rf_cols:
            self._db.execute("ALTER TABLE raw_frames ADD COLUMN payload_bytes INTEGER NOT NULL DEFAULT 0")
            self._db.execute("UPDATE raw_frames SET payload_bytes = LENGTH(CAST(payload_json AS BLOB)) WHERE payload_bytes = 0")
        if rf_cols and "payload_hash" not in rf_cols:
            self._db.execute("ALTER TABLE raw_frames ADD COLUMN payload_hash TEXT NOT NULL DEFAULT ''")
        if rf_cols and "lossy" not in rf_cols:
            self._db.execute("ALTER TABLE raw_frames ADD COLUMN lossy INTEGER NOT NULL DEFAULT 0")
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS raw_frames_dedup "
            "ON raw_frames (account_id, source, chat_id, message_id, payload_hash)"
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS raw_frames_acct_chat_at "
            "ON raw_frames (account_id, chat_id, received_at)"
        )

        st_row = self._db.execute("SELECT row_count, total_bytes FROM raw_frames_stats WHERE id = 1").fetchone()
        if st_row is None:
            agg = self._db.execute(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN payload_bytes > 0 THEN payload_bytes "
                "ELSE LENGTH(CAST(payload_json AS BLOB)) END), 0) FROM raw_frames"
            ).fetchone()
            self._db.execute(
                "INSERT OR REPLACE INTO raw_frames_stats (id, row_count, total_bytes) VALUES (1, ?, ?)",
                (int(agg[0] or 0), int(agg[1] or 0)),
            )

    def set_active_owner(self, account_id: str, auth_gen: int) -> None:
        """Atomically update the active (account_id, auth_generation) checked inside every write transaction."""
        with self._mu:
            self._active_account = str(account_id or "")
            self._active_gen = int(auth_gen)

    def active_owner(self) -> Tuple[str, int]:
        with self._mu:
            return self._active_account, self._active_gen

    def _owner_matches_locked(self, expected_account: Optional[str], expected_gen: Optional[int]) -> bool:
        """Must be called with self._mu held (inside SQLite transaction)."""
        if expected_gen is not None and int(expected_gen) != self._active_gen:
            return False
        if expected_account:
            if self._active_account and self._active_account != expected_account:
                return False
            row = self._db.execute("SELECT value FROM kv WHERE key='account'").fetchone()
            db_acct = str(row[0]) if (row and row[0]) else ""
            if db_acct and db_acct != expected_account:
                return False
        return True

    def strict_lock_info(self) -> Optional[dict]:
        raw = self.get(STRICT_LOCK_KV_KEY)
        if not raw:
            return None
        try:
            d = json.loads(raw)
        except ValueError:
            return None
        return d if isinstance(d, dict) and d.get("account_id") else None

    def set_strict_lock(self, account_id: str, hub_slot: str = "") -> None:
        acct = str(account_id or "").strip()
        new_slot = str(hub_slot or "").strip()
        if not acct:
            return
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur_raw = self._db.execute("SELECT value FROM kv WHERE key=?", (STRICT_LOCK_KV_KEY,)).fetchone()
                prev = {}
                if cur_raw and cur_raw[0]:
                    try:
                        prev = json.loads(cur_raw[0])
                    except ValueError:
                        prev = {}
                if isinstance(prev, dict):
                    prev_acct = str(prev.get("account_id") or "").strip()
                    if prev_acct and prev_acct != acct:
                        raise BackendError(
                            "当前共享数据目录已建立严格账号锁（已绑定 %s），禁止切换到 %s" % (prev_acct, acct),
                            "config",
                        )
                    prev_slot = str(prev.get("hub_slot") or "").strip()
                    if prev_slot and new_slot and prev_slot != new_slot:
                        raise BackendError(
                            "当前共享数据目录已锁定槽位（%s），禁止覆盖为不同槽位（%s）" % (prev_slot, new_slot),
                            "config",
                        )
                    eff_slot = prev_slot or new_slot
                    locked_at = float(prev.get("locked_at") or 0) or time.time()
                else:
                    eff_slot = new_slot
                    locked_at = time.time()
                doc = {
                    "account_id": acct,
                    "hub_slot": eff_slot,
                    "locked_at": locked_at,
                }
                self._db.execute(
                    "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
                    (STRICT_LOCK_KV_KEY, json.dumps(doc, ensure_ascii=False, separators=(",", ":"))),
                )
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._mu:
            self._db.close()

    def db(self, sql: str, args: tuple, fetch: bool) -> List[tuple]:
        """One statement under the lock (the media worker's table)."""
        with self._mu:
            cur = self._db.execute(sql, args)
            return cur.fetchall() if fetch else []

    def get(self, key: str) -> str:
        with self._mu:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else ""

    def keys(self, prefix: str) -> List[str]:
        with self._mu:
            return [r[0] for r in self._db.execute("SELECT key FROM kv WHERE key LIKE ?", (prefix + "%",)).fetchall()]

    def put(self, key: str, value: str) -> None:
        with self._mu:
            self._db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))

    def put_if_owner(
        self,
        key: str,
        value: str,
        *,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
        check_db_account: bool = True,
    ) -> bool:
        """Atomically write kv ONLY when (expected_account, expected_gen) matches active owner inside transaction."""
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if check_db_account:
                    ok = self._owner_matches_locked(expected_account, expected_gen)
                else:
                    ok = (
                        (expected_gen is None or int(expected_gen) == self._active_gen)
                        and (not expected_account or not self._active_account or self._active_account == expected_account)
                    )
                if not ok:
                    self._db.execute("ROLLBACK")
                    return False
                self._db.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))
                self._db.execute("COMMIT")
                return True
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def drop(self, key: str) -> None:
        with self._mu:
            self._db.execute("DELETE FROM kv WHERE key=?", (key,))

    def wipe(
        self,
        *,
        allow_locked: bool = False,
        extra_lock_check: Optional[Callable[[], None]] = None,
    ) -> None:
        data_dir = os.path.dirname(os.path.abspath(self.path)) if (self.path and self.path != ":memory:") else ""

        def _do_wipe_wechat() -> None:
            with self._mu:
                self._db.execute("BEGIN IMMEDIATE")
                try:
                    if not allow_locked:
                        lock_row = self._db.execute("SELECT value FROM kv WHERE key=?", (STRICT_LOCK_KV_KEY,)).fetchone()
                        if lock_row and lock_row[0]:
                            raise BackendError(
                                "当前共享数据目录已建立严格账号锁，禁止隐式换号清库（请换用独立数据目录或显式迁移）",
                                "config",
                            )
                    for t in ("messages", "chats", "names", "media", "recalled_archive",
                              "raw_frames", "tombstones", "message_id_aliases"):
                        self._db.execute("DELETE FROM " + t)
                    self._db.execute("UPDATE raw_frames_stats SET row_count = 0, total_bytes = 0 WHERE id = 1")
                    self._db.execute("DELETE FROM kv WHERE key IN ('cursor', 'hub_cursor', 'hub_stuck', 'groups_at', "
                                     "'catalog_cursor', "
                                     "'catalog_after', "
                                     "'catalog_stuck') "
                                     "OR key LIKE 'acked:%' OR key LIKE 'hub_unsure:%' "
                                     "OR key LIKE 'read:%' OR key LIKE 'biz:%' OR key LIKE 'person:%' "
                                     "OR key LIKE 'gone:%' OR key LIKE 'member_at:%' OR key LIKE 'answered:%'")
                    self._db.execute("COMMIT")
                except Exception:
                    self._db.execute("ROLLBACK")
                    raise

        if allow_locked:
            _do_wipe_wechat()
        else:
            # Strict cross-DB lock order: cross_db_lock(data_dir) -> openmate.db BEGIN IMMEDIATE -> wechat.db COMMIT.
            # Holding openmate.db's IMMEDIATE transaction open until wechat.db COMMIT completes makes it impossible for
            # any concurrent CoreStore.account_lock_set() or raw sqlite3 writer to slip in an account lock mid-wipe.
            with cross_db_lock(data_dir):
                core_conn: Optional[sqlite3.Connection] = None
                try:
                    core_conn, core_locks = _open_core_db_locked_for_wipe(data_dir)
                    if core_locks:
                        raise BackendError(
                            "当前共享数据目录核心库已建立严格账号锁（已绑定 %s），禁止隐式换号清库"
                            % (core_locks[0].get("account_id") or ""),
                            "config",
                        )
                    if callable(extra_lock_check):
                        extra_lock_check()
                    _do_wipe_wechat()
                finally:
                    if core_conn is not None:
                        try:
                            if core_conn.in_transaction:
                                core_conn.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        try:
                            core_conn.close()
                        except sqlite3.Error:
                            pass
        BUSINESS.clear()
        PERSONS.clear()

    def seen(self, mid: str) -> Optional[Tuple[int, bool]]:
        """(position, delivered) of a kept message, None when new."""
        with self._mu:
            row = self._db.execute("SELECT position, delivered FROM messages WHERE id=?", (mid,)).fetchone()
        return (row[0], bool(row[1])) if row else None

    def position_for(self, chat: str, at: int) -> int:
        with self._mu:
            n = self._db.execute("SELECT COUNT(*) FROM messages WHERE chat=? AND at=?", (chat, at)).fetchone()[0]
        return at * 1000 + min(n, 999)

    def mark_delivered(self, mid: str, *, expected_account: Optional[str] = None,
                       expected_gen: Optional[int] = None) -> bool:
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False
                self._db.execute("UPDATE messages SET delivered=1 WHERE id=?", (mid,))
                self._db.execute("COMMIT")
                return True
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def _expand_alias_ids_locked(self, account_id: str, chat_id: str, candidate_ids: Sequence[str]) -> List[str]:
        """Resolve all persisted bidirectional alias IDs (hub_id / hub-<hash> / server_id) for candidate_ids."""
        acct = str(account_id or "")
        cid = str(chat_id or "")
        seen: List[str] = []
        queue: List[str] = []
        for raw in candidate_ids:
            s = str(raw or "").strip()
            if s and s not in seen:
                seen.append(s)
                queue.append(s)
        if not cid or not queue:
            return seen
        while queue:
            cur = queue.pop(0)
            rows = self._db.execute(
                "SELECT alias_id, canonical_id FROM message_id_aliases "
                "WHERE (account_id=? OR account_id='') AND chat_id=? AND (alias_id=? OR canonical_id=?)",
                (acct, cid, cur, cur),
            ).fetchall()
            for a_id, c_id in rows:
                for nxt in (str(a_id or "").strip(), str(c_id or "").strip()):
                    if nxt and nxt not in seen:
                        seen.append(nxt)
                        queue.append(nxt)
        return seen

    def _record_aliases_locked(self, account_id: str, chat_id: str, ids: Sequence[str]) -> List[str]:
        """Persist alias mappings linking all equivalent message IDs (server_id, hub_id, hub-<hash>)."""
        acct = str(account_id or "")
        cid = str(chat_id or "")
        clean = list(dict.fromkeys(str(x or "").strip() for x in ids if str(x or "").strip()))
        if not cid or len(clean) < 2:
            return clean
        expanded = self._expand_alias_ids_locked(acct, cid, clean)
        # Prefer a real non-synthetic server id as canonical when available, else first key.
        canonical = next((x for x in expanded if not x.startswith("hub-") and x.isdigit()), expanded[0])
        for aid in expanded:
            if aid != canonical:
                self._db.execute(
                    "INSERT OR REPLACE INTO message_id_aliases (account_id, chat_id, alias_id, canonical_id) "
                    "VALUES (?, ?, ?, ?)",
                    (acct, cid, aid, canonical),
                )
        return expanded

    def _tombstone_row_locked(
        self,
        account_id: str,
        chat_id: str,
        message_id: str,
        *,
        alias_ids: Sequence[str] = (),
    ) -> Optional[tuple]:
        acct = str(account_id or "")
        cid = str(chat_id or "")
        all_ids = self._expand_alias_ids_locked(acct, cid, [message_id, *alias_ids])
        if not all_ids:
            return None
        ph = ",".join("?" * len(all_ids))
        row = self._db.execute(
            "SELECT notice, recalled_at FROM tombstones WHERE account_id=? AND chat_id=? AND message_id IN (" + ph + ") LIMIT 1",
            (acct, cid, *all_ids),
        ).fetchone()
        if row is not None or not acct:
            return row
        return self._db.execute(
            "SELECT notice, recalled_at FROM tombstones WHERE account_id='' AND chat_id=? AND message_id IN (" + ph + ") LIMIT 1",
            (cid, *all_ids),
        ).fetchone()

    def _write_tombstone_keys_locked(
        self,
        acct: str,
        cid: str,
        keys: Sequence[str],
        notice: str,
        rec_ts: int,
    ) -> None:
        for k in dict.fromkeys(str(x or "").strip() for x in keys if str(x or "").strip()):
            self._db.execute(
                """INSERT INTO tombstones (account_id, chat_id, message_id, notice, recalled_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(account_id, chat_id, message_id) DO UPDATE SET
                     notice = CASE WHEN tombstones.notice = '' THEN excluded.notice ELSE tombstones.notice END,
                     recalled_at = CASE WHEN tombstones.recalled_at = 0 THEN excluded.recalled_at ELSE tombstones.recalled_at END""",
                (acct, cid, k, notice, rec_ts),
            )

    def add_tombstone(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        notice: str = "[撤回了一条消息]",
        recalled_at: int = 0,
        alias_ids: Sequence[str] = (),
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> bool:
        cid, mid = str(chat_id or "").strip(), str(message_id or "").strip()
        if not cid or not mid:
            return False
        clean_notice = str(notice or "").strip() or "[撤回了一条消息]"
        rec_ts = int(recalled_at or time.time())
        acct_used = ""
        all_keys: List[str] = []
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False
                acct_used = str(account_id or expected_account or self._active_account or "")
                all_keys = self._record_aliases_locked(acct_used, cid, [mid, *alias_ids])
                self._write_tombstone_keys_locked(acct_used, cid, all_keys, clean_notice, rec_ts)
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        try:
            from openmate_core import spill as _spill
            for k in all_keys or [mid]:
                _spill.invalidate_chat_spills(acct_used, cid, message_id=k)
        except Exception:
            pass
        return True

    def get_tombstone(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        alias_ids: Sequence[str] = (),
    ) -> Optional[dict]:
        with self._mu:
            acct = str(account_id or self._active_account or "")
            row = self._tombstone_row_locked(acct, str(chat_id or ""), str(message_id or ""), alias_ids=alias_ids)
        if row is None:
            return None
        return {"notice": str(row[0] or "[撤回了一条消息]"), "recalled_at": int(row[1] or 0)}

    def alias_ids_for(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        alias_ids: Sequence[str] = (),
    ) -> List[str]:
        """Return all known equivalent IDs (server_id, hub_id, synthetic hub-<hash>) for (chat_id, message_id)."""
        cid, mid = str(chat_id or "").strip(), str(message_id or "").strip()
        if not cid or not mid:
            return []
        with self._mu:
            acct = str(account_id or self._active_account or "")
            return self._expand_alias_ids_locked(acct, cid, [mid, *alias_ids])

    def existing_message_ids(self, chat_id: str, candidate_ids: Sequence[str]) -> List[str]:
        """Return subset of candidate_ids that actually exist as rows in messages for chat_id."""
        cid = str(chat_id or "").strip()
        keys = list(dict.fromkeys(str(x or "").strip() for x in candidate_ids if str(x or "").strip()))
        if not cid or not keys:
            return []
        ph = ",".join("?" * len(keys))
        with self._mu:
            rows = self._db.execute(
                "SELECT id FROM messages WHERE chat=? AND id IN (" + ph + ")",
                (cid, *keys),
            ).fetchall()
        return [str(r[0]) for r in rows if r[0]]

    def messages_by_aliases(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        alias_ids: Sequence[str] = (),
    ) -> List[Tuple[dict, int]]:
        """Fetch all stored message rows matching any alias of (chat_id, message_id) (synthetic + official server ID)."""
        cid, mid = str(chat_id or "").strip(), str(message_id or "").strip()
        if not cid or not mid:
            return []
        with self._mu:
            acct = str(account_id or self._active_account or "")
            keys = self._expand_alias_ids_locked(acct, cid, [mid, *alias_ids])
            if not keys:
                return []
            ph = ",".join("?" * len(keys))
            rows = self._db.execute(
                "SELECT body, position FROM messages WHERE chat=? AND id IN (" + ph + ")",
                (cid, *keys),
            ).fetchall()
        return [(json.loads(b), int(p or 0)) for b, p in rows]

    def tombstone_all_messages(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        notice: str = "[撤回了一条消息]",
        recalled_at: int = 0,
        alias_ids: Sequence[str] = (),
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> Tuple[bool, List[Tuple[dict, int, bool]], List[str]]:
        """Atomically persist dual-key tombstones AND sanitize ALL existing rows matching any alias (synthetic + official).

        Never uses LIMIT 1: iterates to a fixed point across message_id_aliases and stored rows so both local synthetic
        ID rows and official server ID rows are scrubbed in the same SQLite transaction.
        Returns (accepted, [(sanitized_ev, position, was_delivered), ...], all_alias_keys).
        """
        cid, mid = str(chat_id or "").strip(), str(message_id or "").strip()
        if not cid or not mid:
            return False, [], []
        clean_notice = str(notice or "").strip() or "[撤回了一条消息]"
        rec_ts = int(recalled_at or time.time())
        acct_used = ""
        all_keys: List[str] = []
        sanitized_rows: List[Tuple[dict, int, bool]] = []
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False, [], []
                acct_used = str(account_id or expected_account or self._active_account or "")
                all_keys = self._record_aliases_locked(acct_used, cid, [mid, *alias_ids])
                found_rows: Dict[str, Tuple[dict, int, bool]] = {}
                while all_keys:
                    ph = ",".join("?" * len(all_keys))
                    rows = self._db.execute(
                        "SELECT id, body, position, delivered FROM messages WHERE chat=? AND id IN (" + ph + ")",
                        (cid, *all_keys),
                    ).fetchall()
                    discovered: List[str] = []
                    for r in rows:
                        fid = str(r[0] or "")
                        if not fid or fid in found_rows:
                            continue
                        old_ev = json.loads(r[1])
                        found_rows[fid] = (old_ev, int(r[2] or 0), bool(r[3]))
                        for ak in _event_alias_ids(old_ev):
                            if ak and ak not in all_keys and ak not in discovered:
                                discovered.append(ak)
                    if not discovered:
                        break
                    all_keys = self._record_aliases_locked(acct_used, cid, [*all_keys, *discovered])
                self._write_tombstone_keys_locked(acct_used, cid, all_keys, clean_notice, rec_ts)
                for fid, (old_ev, pos, delivered) in found_rows.items():
                    new_ev = _tombstone_event(old_ev, notice=clean_notice, recalled_at=rec_ts)
                    if new_ev != old_ev:
                        self._db.execute(
                            "UPDATE messages SET body=?, row_version=row_version+1 WHERE id=?",
                            (json.dumps(new_ev, ensure_ascii=False), fid),
                        )
                    sanitized_rows.append((new_ev, pos, delivered))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        try:
            from openmate_core import spill as _spill
            for k in all_keys or [mid]:
                _spill.invalidate_chat_spills(acct_used, cid, message_id=k)
        except Exception:
            pass
        return True, sanitized_rows, all_keys

    def tombstone_message(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        notice: str = "[撤回了一条消息]",
        recalled_at: int = 0,
        alias_ids: Sequence[str] = (),
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> Tuple[bool, Optional[dict], int, bool]:
        """Backward-compatible wrapper over tombstone_all_messages() that still scrubs ALL alias rows atomically."""
        accepted, rows, _ = self.tombstone_all_messages(
            chat_id,
            message_id,
            account_id=account_id,
            notice=notice,
            recalled_at=recalled_at,
            alias_ids=alias_ids,
            expected_account=expected_account,
            expected_gen=expected_gen,
        )
        if not accepted:
            return False, None, 0, False
        if not rows:
            return True, None, 0, False
        first_ev, first_pos, first_del = rows[0]
        return True, first_ev, first_pos, first_del

    def add_message(
        self,
        ev: dict,
        pos: Optional[int] = None,
        delivered: bool = True,
        *,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> Tuple[bool, int]:
        """Keep a message (once) with transactional owner-gen, alias recording, and dual-key tombstone enforcement."""
        mid, chat, at = str(ev.get("id") or ""), str(ev.get("chat") or ""), int(ev.get("at") or 0)
        aliases = _event_alias_ids(ev)
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False, 0
                acct = str(expected_account or self._active_account or "")
                expanded = self._record_aliases_locked(acct, chat, aliases)
                tomb = self._tombstone_row_locked(acct, chat, mid, alias_ids=expanded)
                if tomb is not None:
                    t_notice = str(tomb[0] or "[撤回了一条消息]")
                    t_ts = int(tomb[1] or 0)
                    # Complete dual-key tombstones for ALL aliases (server_id + hub_id + hub-<hash>) atomically.
                    self._write_tombstone_keys_locked(acct, chat, expanded, t_notice, t_ts)
                    # Also scrub any already-stored sibling alias rows in the same transaction.
                    if expanded:
                        ph = ",".join("?" * len(expanded))
                        sibs = self._db.execute(
                            "SELECT id, body FROM messages WHERE chat=? AND id IN (" + ph + ")",
                            (chat, *expanded),
                        ).fetchall()
                        for sid, sbody in sibs:
                            try:
                                sev = json.loads(sbody)
                            except ValueError:
                                continue
                            new_sev = _tombstone_event(sev, notice=t_notice, recalled_at=t_ts)
                            if new_sev != sev:
                                self._db.execute(
                                    "UPDATE messages SET body=?, row_version=row_version+1 WHERE id=?",
                                    (json.dumps(new_sev, ensure_ascii=False), str(sid)),
                                )
                row = self._db.execute("SELECT position FROM messages WHERE id=?", (mid,)).fetchone()
                if row:
                    self._db.execute("COMMIT")
                    return False, row[0]
                if pos is None:
                    n = self._db.execute("SELECT COUNT(*) FROM messages WHERE chat=? AND at=?", (chat, at)).fetchone()[0]
                    pos = at * 1000 + min(n, 999)
                stored_ev = (
                    _tombstone_event(ev, notice=str(tomb[0] or "[撤回了一条消息]"), recalled_at=int(tomb[1] or 0))
                    if tomb is not None else ev
                )
                self._db.execute(
                    "INSERT INTO messages (id, chat, position, at, body, delivered, row_version) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1)",
                    (mid, chat, pos, at, json.dumps(stored_ev, ensure_ascii=False), 1 if delivered else 0),
                )
                self._db.execute("INSERT INTO chats (id, last_at) VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET "
                                 "last_at=MAX(last_at, excluded.last_at)", (chat, at))
                self._db.execute("COMMIT")
                return True, pos
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def replace(
        self,
        mid: str,
        ev: dict,
        *,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
        allow_overwrite_tombstone: bool = False,
    ) -> bool:
        chat = str(ev.get("chat") or "")
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False
                if not allow_overwrite_tombstone and not ev.get("recalled"):
                    acct = str(expected_account or self._active_account or "")
                    if self._tombstone_row_locked(acct, chat, mid, alias_ids=_event_alias_ids(ev)) is not None:
                        self._db.execute("ROLLBACK")
                        return False
                    cur = self._db.execute("SELECT body FROM messages WHERE id=?", (mid,)).fetchone()
                    if cur is not None:
                        try:
                            cur_ev = json.loads(cur[0])
                        except ValueError:
                            cur_ev = {}
                        if cur_ev.get("recalled"):
                            self._db.execute("ROLLBACK")
                            return False
                acct_a = str(expected_account or self._active_account or "")
                self._record_aliases_locked(acct_a, chat, _event_alias_ids(ev))
                cur_u = self._db.execute(
                    "UPDATE messages SET body=?, row_version=row_version+1 WHERE id=?",
                    (json.dumps(ev, ensure_ascii=False), mid),
                )
                self._db.execute("COMMIT")
                return (cur_u.rowcount or 0) == 1
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def bump_message_version(
        self,
        mid: str,
        expected_version: int,
        *,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> Optional[int]:
        """Atomically increment row_version for an in-place media enrichment update; returns new version or None."""
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return None
                row = self._db.execute(
                    "SELECT chat, body, row_version FROM messages WHERE id=?",
                    (mid,),
                ).fetchone()
                if row is None or int(row[2] or 1) != int(expected_version):
                    self._db.execute("ROLLBACK")
                    return None
                chat = str(row[0] or "")
                try:
                    ev = json.loads(row[1])
                except ValueError:
                    ev = {}
                acct = str(expected_account or self._active_account or "")
                if ev.get("recalled") or self._tombstone_row_locked(acct, chat, mid, alias_ids=_event_alias_ids(ev)) is not None:
                    self._db.execute("ROLLBACK")
                    return None
                nxt = int(expected_version) + 1
                u = self._db.execute(
                    "UPDATE messages SET row_version=? WHERE id=? AND row_version=?",
                    (nxt, mid, int(expected_version)),
                )
                self._db.execute("COMMIT")
                return nxt if (u.rowcount or 0) == 1 else None
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def compare_and_replace_reprojected(
        self,
        mid: str,
        chat_id: str,
        new_ev: dict,
        expected_version: int,
        *,
        account_id: str = "",
        expected_gen: Optional[int] = None,
    ) -> bool:
        """Atomically write back a reprojected message ONLY if row_version matches, owner matches,
        and no tombstone or recall occurred concurrently."""
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(account_id or None, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False
                acct = str(account_id or self._active_account or "")
                if self._tombstone_row_locked(acct, chat_id, mid, alias_ids=_event_alias_ids(new_ev)) is not None:
                    self._db.execute("ROLLBACK")
                    return False
                ra = self._db.execute(
                    "SELECT 1 FROM recalled_archive WHERE (account_id=? OR account_id='') AND chat_id=? AND message_id=? LIMIT 1",
                    (acct, chat_id, mid),
                ).fetchone()
                if ra is not None:
                    self._db.execute("ROLLBACK")
                    return False
                cur = self._db.execute(
                    "SELECT body, row_version FROM messages WHERE id=? AND chat=?",
                    (mid, chat_id),
                ).fetchone()
                if cur is None or int(cur[1] or 1) != int(expected_version):
                    self._db.execute("ROLLBACK")
                    return False
                try:
                    cur_ev = json.loads(cur[0])
                except ValueError:
                    cur_ev = {}
                if cur_ev.get("recalled") or (cur_ev.get("type") == "SYSTEM" and "撤回" in str(cur_ev.get("text") or "")):
                    self._db.execute("ROLLBACK")
                    return False
                u = self._db.execute(
                    "UPDATE messages SET body=?, row_version=row_version+1 WHERE id=? AND chat=? AND row_version=?",
                    (json.dumps(new_ev, ensure_ascii=False), mid, chat_id, int(expected_version)),
                )
                self._db.execute("COMMIT")
                return (u.rowcount or 0) == 1
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def message_with_version(
        self,
        mid: str,
        *,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> Optional[Tuple[dict, int, int]]:
        with self._mu:
            if (expected_account is not None or expected_gen is not None) and not self._owner_matches_locked(
                expected_account, expected_gen
            ):
                return None
            row = self._db.execute("SELECT body, position, row_version FROM messages WHERE id=?", (mid,)).fetchone()
        return (json.loads(row[0]), int(row[1]), int(row[2] or 1)) if row else None

    def message(self, mid: str) -> Optional[Tuple[dict, int]]:
        with self._mu:
            row = self._db.execute("SELECT body, position FROM messages WHERE id=?", (mid,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def messages_with_version(self, chat: str, before: Optional[int], limit: int) -> List[Tuple[dict, int, int]]:
        q = "SELECT body, position, row_version FROM messages WHERE chat=? AND delivered=1"
        args: List[Any] = [chat]
        if before is not None:
            q += " AND position < ?"
            args.append(before)
        q += " ORDER BY position DESC LIMIT ?"
        args.append(max(1, min(limit, 200)))
        with self._mu:
            rows = self._db.execute(q, args).fetchall()
        return [(json.loads(b), int(p), int(v or 1)) for b, p, v in reversed(rows)]

    def messages(self, chat: str, before: Optional[int], limit: int) -> List[Tuple[dict, int]]:
        return [(ev, pos) for ev, pos, _ in self.messages_with_version(chat, before, limit)]

    def chats(self, limit: int) -> List[Tuple[str, str, int]]:
        with self._mu:
            return self._db.execute("SELECT id, name, members FROM chats ORDER BY last_at DESC LIMIT ?", (limit,)).fetchall()

    def chat(self, chat_id: str) -> Optional[Tuple[str, float, int]]:
        with self._mu:
            return self._db.execute("SELECT name, named_at, members FROM chats WHERE id=?", (chat_id,)).fetchone()

    def name_chat(self, chat_id: str, name: str, members: int) -> None:
        with self._mu:
            self._db.execute("INSERT INTO chats (id, last_at, name, named_at, members) VALUES (?, 0, ?, ?, ?) "
                             "ON CONFLICT(id) DO UPDATE SET name=excluded.name, named_at=excluded.named_at, "
                             "members=excluded.members", (chat_id, name, time.time(), members))

    def add_groups(self, ids: List[str]) -> int:
        """Groups from the contacts list: kept (with no message yet) so they can be marked; how many were new."""
        with self._mu:
            n = 0
            self._db.execute("BEGIN")
            try:
                for gid in ids:
                    cur = self._db.execute("INSERT OR IGNORE INTO chats (id, last_at) VALUES (?, 0)", (gid,))
                    n += cur.rowcount or 0
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            return n

    def groups(self, limit: int) -> List[Tuple[str, str, int]]:
        """(id, name, members) of every group kept: the ones with messages, newest first, then the rest by name."""
        with self._mu:
            return self._db.execute("SELECT id, name, members FROM chats WHERE " + GROUP_SQL + " AND " + HERE_SQL +
                                    " ORDER BY last_at DESC, name = '', name, id LIMIT ?", (limit,)).fetchall()

    def unnamed_groups(self, older_than: float, limit: int) -> List[str]:
        with self._mu:
            return [r[0] for r in self._db.execute(
                "SELECT id FROM chats WHERE " + GROUP_SQL + " AND " + HERE_SQL + " AND name = '' AND named_at < ? "
                "ORDER BY last_at DESC LIMIT ?", (older_than, limit)).fetchall()]

    def unclassified_people(self, known: set, limit: int) -> List[str]:
        """Direct chats with no kind learnt yet (kept from before kinds were read): to look up in the background."""
        with self._mu:  # every direct chat (a person's account has some thousands at most): none is left behind
            rows = self._db.execute("SELECT id FROM chats WHERE NOT (" + GROUP_SQL + ") ORDER BY last_at DESC").fetchall()
        return [r[0] for r in rows if r[0] not in known and kind_of(r[0]) == "user"
                and not r[0].endswith(SURE_PEOPLE)][:limit]

    def last_incoming(self, chat: str, at_me: bool = False) -> int:
        """When someone else last wrote in the chat (with at_me: last @-mentioned the account); 0: never, as far as
        kept here (the last 500 messages)."""
        with self._mu:
            rows = self._db.execute("SELECT body FROM messages WHERE chat=? ORDER BY position DESC LIMIT 500",
                                    (chat,)).fetchall()
        for (body,) in rows:
            ev = json.loads(body)
            if not ev.get("mine") and ev.get("type") != "SYSTEM" and (ev.get("at_me") or not at_me):
                return int(ev.get("at") or 0)
        return 0

    def set_chat_name(self, chat_id: str, name: str) -> None:
        """A name read now ("" when WeChat has none: an unnamed group), without touching the member count."""
        with self._mu:
            self._db.execute("UPDATE chats SET name = CASE WHEN ? != '' THEN ? ELSE name END, named_at = ? WHERE id = ?",
                             (name, name, time.time(), chat_id))

    def name(self, key: str) -> Optional[Tuple[str, str, float]]:
        with self._mu:
            return self._db.execute("SELECT name, mention, at FROM names WHERE key=?", (key,)).fetchone()

    def set_name(self, key: str, name: str, mention: str) -> None:
        with self._mu:
            self._db.execute("INSERT OR REPLACE INTO names (key, name, mention, at) VALUES (?, ?, ?, ?)",
                             (key, name, mention, time.time()))

    def search(self, query: str, limit: int) -> List[Tuple[str, str]]:
        """Chats by name or id: an exact id first, then the rest matched literally (% and _ are text here)."""
        like = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self._mu:
            return self._db.execute("SELECT id, name FROM chats WHERE id = ? OR name LIKE ? ESCAPE '\\' "
                                    "OR id LIKE ? ESCAPE '\\' ORDER BY id = ? DESC, last_at DESC LIMIT ?",
                                    (query, like, like, query, limit)).fetchall()

    def stale_named_groups(self, older_than: float, limit: int) -> List[str]:
        """Named groups whose name was read before then (a group renamed shows its new name in time)."""
        with self._mu:
            return [r[0] for r in self._db.execute(
                "SELECT id FROM chats WHERE " + GROUP_SQL + " AND " + HERE_SQL + " AND name != '' AND named_at < ? "
                "ORDER BY named_at LIMIT ?", (older_than, limit)).fetchall()]

    # ---- isolated recalled-message archive (controlled internal read-only query only; never feeds AI/inbox/archive) ----

    def add_recalled(
        self,
        chat_id: str,
        message_id: str,
        *,
        account_id: str = "",
        sender_id: str = "",
        sender_name: str = "",
        original_text: str = "",
        original_type: str = "TEXT",
        original_at: int = 0,
        recalled_at: int = 0,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> bool:
        """Persist a sanitized snapshot of a recalled message once (account-scoped, owner-gen checked)."""
        cid, mid = str(chat_id or "").strip(), str(message_id or "").strip()
        if not cid or not mid:
            return False
        safe_text = sanitize_text(original_text, limit=RECALLED_TEXT_MOST)
        safe_sender = sanitize_text(sender_name, limit=256)
        rec_ts = int(recalled_at or time.time())
        orig_ts = int(original_at or 0)
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return False
                acct = str(account_id or expected_account or self._active_account or "")
                cur = self._db.execute(
                    """INSERT OR IGNORE INTO recalled_archive
                       (account_id, chat_id, message_id, sender_id, sender_name, original_text,
                        original_type, original_at, recalled_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (acct, cid, mid, str(sender_id or ""), safe_sender,
                     safe_text, str(original_type or "TEXT"), orig_ts, rec_ts),
                )
                self._db.execute("COMMIT")
                return (cur.rowcount or 0) == 1
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def is_recalled(self, chat_id: str, message_id: str, *, account_id: str = "") -> bool:
        with self._mu:
            acct = str(account_id or self._active_account or "")
            if self._tombstone_row_locked(acct, str(chat_id or ""), str(message_id or "")) is not None:
                return True
            row = self._db.execute(
                "SELECT 1 FROM recalled_archive WHERE (account_id=? OR account_id='') AND chat_id=? AND message_id=? LIMIT 1",
                (acct, str(chat_id or ""), str(message_id or "")),
            ).fetchone()
        return row is not None

    def recalled_messages(
        self,
        chat_id: str,
        *,
        account_id: str = "",
        since: Optional[float] = None,
        until: Optional[float] = None,
        min_recalled_at: Optional[float] = None,
        query: str = "",
        limit: int = 20,
        offset: int = 0,
        batch_size: int = 200,
    ) -> List[Dict[str, Any]]:
        """Paginated read-only lookup of archived recalled messages for one chat & account (oldest first).

        Reads in bounded batches so the SQLite lock is never held across full-table scans.
        """
        cid = str(chat_id or "")
        acct = str(account_id or self._active_account or "")
        eff_since = since
        if min_recalled_at is not None:
            eff_since = max(float(eff_since), float(min_recalled_at)) if eff_since is not None else float(min_recalled_at)
        words = [w.casefold() for w in str(query or "").split()]
        lim = max(1, min(int(limit or 20), 200))
        skip = max(0, int(offset or 0))
        step = max(20, min(int(batch_size or 200), 500))

        base_where = "WHERE chat_id=?"
        base_args: List[Any] = [cid]
        if acct:
            base_where += " AND (account_id=? OR account_id='')"
            base_args.append(acct)
        if eff_since is not None:
            base_where += " AND recalled_at >= ?"
            base_args.append(float(eff_since))
        if until is not None:
            base_where += " AND recalled_at <= ?"
            base_args.append(float(until))

        items: List[Dict[str, Any]] = []
        matched = 0
        cursor_off = 0
        while len(items) < lim:
            sql = (
                "SELECT chat_id, message_id, sender_id, sender_name, original_text, original_type, "
                "original_at, recalled_at, account_id FROM recalled_archive "
                + base_where
                + " ORDER BY recalled_at DESC, original_at DESC, message_id DESC LIMIT ? OFFSET ?"
            )
            with self._mu:
                rows = self._db.execute(sql, base_args + [step, cursor_off]).fetchall()
            if not rows:
                break
            cursor_off += len(rows)
            for r in rows:
                rec = {
                    "chat_id": r[0],
                    "message_id": r[1],
                    "sender_id": r[2],
                    "sender_name": r[3],
                    "original_text": r[4],
                    "original_type": r[5],
                    "original_at": int(r[6] or 0),
                    "recalled_at": int(r[7] or 0),
                    "account_id": str(r[8] or ""),
                }
                if words:
                    hay = ("%s %s %s" % (rec["original_text"], rec["sender_name"], rec["sender_id"])).casefold()
                    if not all(w in hay for w in words):
                        continue
                if matched < skip:
                    matched += 1
                    continue
                matched += 1
                items.append(rec)
                if len(items) >= lim:
                    break
            if len(rows) < step:
                break
        items.reverse()
        return items

    def prune_recalled(self, retention_days: int = RECALLED_KEEP_DAYS, now: Optional[float] = None) -> int:
        """Delete recalled archive rows older than retention_days (retention_days == 0 clears all rows)."""
        ts = time.time() if now is None else float(now)
        with self._mu:
            if int(retention_days) <= 0:
                cur = self._db.execute("DELETE FROM recalled_archive")
                return int(cur.rowcount or 0)
            cutoff = int(ts - int(retention_days) * 86400.0)
            cur = self._db.execute("DELETE FROM recalled_archive WHERE recalled_at < ?", (cutoff,))
            return int(cur.rowcount or 0)

    # ---- append-only cold archive of sanitized raw message frames (transactional dedup + hard cap) ----

    def _evict_raw_frames_locked(self, max_rows: int, max_bytes: int) -> int:
        """Incrementally evict ONLY the minimal oldest prefix needed to satisfy max_rows and max_bytes."""
        deleted = 0
        st = self._db.execute("SELECT row_count, total_bytes FROM raw_frames_stats WHERE id = 1").fetchone()
        rc = int(st[0] or 0) if st else 0
        tb = int(st[1] or 0) if st else 0
        while (max_rows > 0 and rc > max_rows) or (max_bytes > 0 and tb > max_bytes):
            over_rows = max(0, rc - max_rows) if max_rows > 0 else 0
            fetch_n = max(1, min(max(over_rows, 64), 500))
            candidates = self._db.execute(
                "SELECT seq, payload_bytes FROM raw_frames ORDER BY seq ASC LIMIT ?",
                (fetch_n,),
            ).fetchall()
            if not candidates:
                rc, tb = 0, 0
                break
            seqs: List[int] = []
            for seq_val, pbytes_val in candidates:
                if not ((max_rows > 0 and rc > max_rows) or (max_bytes > 0 and tb > max_bytes)):
                    break
                seqs.append(int(seq_val))
                rc = max(0, rc - 1)
                tb = max(0, tb - int(pbytes_val or 0))
            if not seqs:
                break
            self._db.execute(
                "DELETE FROM raw_frames WHERE seq IN (%s)" % ",".join("?" * len(seqs)),
                seqs,
            )
            deleted += len(seqs)
        self._db.execute(
            "INSERT OR REPLACE INTO raw_frames_stats (id, row_count, total_bytes) VALUES (1, ?, ?)",
            (rc, tb),
        )
        return deleted

    def append_raw_frame(
        self,
        source: str,
        chat_id: str,
        message_id: str,
        payload: Any,
        *,
        account_id: str = "",
        received_at: Optional[float] = None,
        max_rows: int = RAW_FRAME_MAX_ROWS,
        max_bytes: int = RAW_FRAME_MAX_BYTES,
        expected_account: Optional[str] = None,
        expected_gen: Optional[int] = None,
    ) -> int:
        """Append one whitelist-sanitized raw frame with transactional dedup, exact stats, and hard-cap eviction."""
        src = str(source or "unknown")[:32]
        cid = str(chat_id or "")
        mid = str(message_id or "")
        if not cid or not mid:
            return 0
        raw_truncated = _has_truncation_flag(payload) if isinstance(payload, dict) else False
        clean, was_lossy = sanitize_frame_checked(payload, source=src)
        was_lossy = bool(was_lossy or raw_truncated or _has_truncation_flag(clean))
        encoded = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        enc_bytes = len(encoded.encode("utf-8"))
        if enc_bytes > RAW_FRAME_JSON_MOST:
            was_lossy = True
            encoded = json.dumps(
                {"truncated": True, "source": src, "chat_id": cid, "message_id": mid,
                 "preview": sanitize_text(encoded[:2048], limit=2048)},
                ensure_ascii=False, separators=(",", ":"),
            )
            enc_bytes = len(encoded.encode("utf-8"))
        if max_bytes > 0 and enc_bytes > max_bytes:
            return 0
        phash = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]
        ts = float(received_at if received_at is not None else time.time())
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if not self._owner_matches_locked(expected_account, expected_gen):
                    self._db.execute("ROLLBACK")
                    return 0
                acct = str(account_id or expected_account or self._active_account or "")
                dup = self._db.execute(
                    "SELECT seq FROM raw_frames WHERE account_id=? AND source=? AND chat_id=? "
                    "AND message_id=? AND payload_hash=? LIMIT 1",
                    (acct, src, cid, mid, phash),
                ).fetchone()
                if dup is not None:
                    self._db.execute("COMMIT")
                    return int(dup[0])
                cur = self._db.execute(
                    "INSERT INTO raw_frames (account_id, source, chat_id, message_id, received_at, "
                    "payload_json, payload_bytes, payload_hash, lossy) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (acct, src, cid, mid, ts, encoded, enc_bytes, phash, 1 if was_lossy else 0),
                )
                seq = int(cur.lastrowid or 0)
                self._db.execute(
                    "UPDATE raw_frames_stats SET row_count = row_count + 1, total_bytes = total_bytes + ? WHERE id = 1",
                    (enc_bytes,),
                )
                if max_rows > 0 or max_bytes > 0:
                    self._evict_raw_frames_locked(int(max_rows), int(max_bytes))
                self._db.execute("COMMIT")
                return seq
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def iter_raw_frames(
        self,
        *,
        chat_id: Optional[str] = None,
        since: Optional[float] = None,
        account_id: str = "",
        batch_size: int = 200,
    ) -> Iterator[Dict[str, Any]]:
        """Yield raw frames in append order (seq ASC) in bounded batches without holding the DB lock."""
        step = max(20, min(int(batch_size or 200), 1000))
        last_seq = 0
        acct = str(account_id or "")
        while True:
            q = (
                "SELECT seq, account_id, source, chat_id, message_id, received_at, payload_json, lossy "
                "FROM raw_frames WHERE seq > ?"
            )
            args: List[Any] = [last_seq]
            if acct:
                q += " AND (account_id=? OR account_id='')"
                args.append(acct)
            if chat_id:
                q += " AND chat_id=?"
                args.append(str(chat_id))
            if since is not None:
                q += " AND received_at >= ?"
                args.append(float(since))
            q += " ORDER BY seq ASC LIMIT ?"
            args.append(step)
            with self._mu:
                rows = self._db.execute(q, args).fetchall()
            if not rows:
                break
            for seq, r_acct, src, cid, mid, r_at, pjson, lossy in rows:
                last_seq = int(seq)
                try:
                    payload = json.loads(pjson)
                except ValueError:
                    payload = {}
                yield {
                    "seq": last_seq,
                    "account_id": str(r_acct or ""),
                    "source": str(src),
                    "chat_id": str(cid),
                    "message_id": str(mid),
                    "received_at": float(r_at or 0.0),
                    "payload": payload if isinstance(payload, dict) else {},
                    "lossy": bool(lossy) or (isinstance(payload, dict) and _has_truncation_flag(payload)),
                }
            if len(rows) < step:
                break

    def raw_frames(
        self,
        *,
        chat_id: Optional[str] = None,
        since: Optional[float] = None,
        account_id: str = "",
        limit: int = 0,
    ) -> List[Dict[str, Any]]:
        """Read raw frames in append order (seq ASC), optionally filtered by chat_id/since/account_id."""
        out: List[Dict[str, Any]] = []
        cap = int(limit or 0)
        for fr in self.iter_raw_frames(chat_id=chat_id, since=since, account_id=account_id):
            out.append(fr)
            if cap > 0 and len(out) >= cap:
                break
        return out

    def raw_frames_count(self) -> int:
        with self._mu:
            row = self._db.execute("SELECT row_count FROM raw_frames_stats WHERE id = 1").fetchone()
            if row is not None:
                return int(row[0] or 0)
            return int(self._db.execute("SELECT COUNT(*) FROM raw_frames").fetchone()[0])

    def raw_frames_bytes(self) -> int:
        with self._mu:
            row = self._db.execute("SELECT total_bytes FROM raw_frames_stats WHERE id = 1").fetchone()
            if row is not None:
                return int(row[0] or 0)
            return int(self._db.execute("SELECT COALESCE(SUM(payload_bytes), 0) FROM raw_frames").fetchone()[0])

    def prune_raw_frames(
        self,
        *,
        retention_days: int = RAW_FRAME_KEEP_DAYS,
        max_rows: int = RAW_FRAME_MAX_ROWS,
        max_bytes: int = RAW_FRAME_MAX_BYTES,
        now: Optional[float] = None,
    ) -> int:
        """Enforce age retention (0 days clears all), row cap, and total byte cap on raw_frames."""
        ts = time.time() if now is None else float(now)
        deleted = 0
        with self._mu:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if int(retention_days) <= 0:
                    cur = self._db.execute("DELETE FROM raw_frames")
                    deleted += int(cur.rowcount or 0)
                    self._db.execute("INSERT OR REPLACE INTO raw_frames_stats (id, row_count, total_bytes) VALUES (1, 0, 0)")
                    self._db.execute("COMMIT")
                    return deleted
                cutoff = ts - int(retention_days) * 86400.0
                cur = self._db.execute("DELETE FROM raw_frames WHERE received_at < ?", (cutoff,))
                deleted += int(cur.rowcount or 0)
                agg = self._db.execute(
                    "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM raw_frames"
                ).fetchone()
                self._db.execute(
                    "INSERT OR REPLACE INTO raw_frames_stats (id, row_count, total_bytes) VALUES (1, ?, ?)",
                    (int(agg[0] or 0), int(agg[1] or 0)),
                )
                deleted += self._evict_raw_frames_locked(int(max_rows), int(max_bytes))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return deleted


def parse_raw_frame(
    source: str,
    payload: dict,
    *,
    me: str = "",
    existing: Optional[dict] = None,
) -> Optional[dict]:
    """Run the latest WeChat message display parser on one archived raw frame.

    Returns a dict of normalized display fields (type, text, parent, quoted_sender, quoted_text,
    content, quotable) or None when the frame carries no displayable update (e.g. a recall frame).
    """
    if not isinstance(payload, dict) or _has_truncation_flag(payload):
        return None
    if source == "hub" and isinstance(payload.get("msg"), dict):
        ex_media = (existing or {}).get("media")
        file_fn = (lambda _hid, _title: dict(ex_media)) if (
            isinstance(ex_media, dict) and ex_media.get("kind") == "file"
        ) else None
        ev = parse_hub_message(
            payload["msg"],
            me=me,
            origin=str((existing or {}).get("origin") or "catchup"),
            file_media_fn=file_fn,
        )
        if ev is None or ev.get("recalled"):
            return None
        return {
            "type": ev["type"],
            "text": ev["text"],
            "parent": ev.get("parent", ""),
            "quoted_sender": ev.get("quoted_sender", ""),
            "quoted_text": ev.get("quoted_text", ""),
            "content": ev.get("content", ""),
            "quotable": bool(ev.get("quotable", False)),
        }
    if source == "native":
        if payload.get("recalled") or payload.get("wire_type") == 10002:
            return None
        wire = payload.get("wire_type") if isinstance(payload.get("wire_type"), int) else 0
        app_t = payload.get("app_type") if isinstance(payload.get("app_type"), int) else 0
        body = str(payload.get("content") or payload.get("body") or payload.get("text") or "")
        kind = str(payload.get("type") or (existing or {}).get("type") or "TEXT")
        text = str(payload.get("text") or (existing or {}).get("text") or "")
        summary = payload.get("summary")
        p_media = payload.get("media") if isinstance(payload.get("media"), dict) else None
        ex_media = (existing or {}).get("media") if isinstance((existing or {}).get("media"), dict) else None
        rec_media = (
            p_media if (p_media and p_media.get("kind") == "record")
            else (ex_media if (ex_media and ex_media.get("kind") == "record") else None)
        )
        if (wire == 49 and app_t == 53) or (isinstance(summary, dict) and summary.get("kind") == "group_note"):
            kind = "CARD"
            text = group_note(body, summary)
        elif rec_media is not None or (wire == 49 and app_t == 19):
            kind = "CARD"
            if rec_media is not None:
                text = wm.record_text(rec_media, full=True)
            elif payload.get("record_xml"):
                parsed_rec = _parse_legacy_record_xml(str(payload["record_xml"]))
                text = wm.record_text(parsed_rec, full=True) if parsed_rec else "[聊天记录]"
            else:
                cleaned = strip_label(body, "[Chat History]")
                text = "[聊天记录] %s" % cleaned if cleaned else "[聊天记录]"
        quote = payload.get("quote") if isinstance(payload.get("quote"), dict) else {}
        parent = str(payload.get("parent") or quote.get("serverId") or (existing or {}).get("parent") or "")
        q_sender = str(payload.get("quoted_sender") or quote.get("senderName") or quote.get("senderId")
                       or (existing or {}).get("quoted_sender") or "")
        q_text = str(payload.get("quoted_text") or quote.get("embeddedText")
                     or (existing or {}).get("quoted_text") or "")
        return {
            "type": kind,
            "text": text,
            "parent": parent,
            "quoted_sender": q_sender,
            "quoted_text": q_text,
            "content": str(payload.get("content") or (existing or {}).get("content") or ""),
            "quotable": bool(payload.get("quotable", (existing or {}).get("quotable", False))),
        }
    return None


def _is_tombstoned(store: Store, chat_id: str, message_id: str, row: dict, *, account_id: str = "") -> bool:
    if row.get("recalled"):
        return True
    if store.is_recalled(chat_id, message_id, account_id=account_id):
        return True
    if row.get("type") == "SYSTEM" and "撤回" in str(row.get("text") or ""):
        return True
    return False


def _is_local_notice_row(row: dict) -> bool:
    if row.get("local_notice"):
        return True
    if row.get("type") == "SYSTEM" and not row.get("recalled") and (
            row.get("origin") == "local_send" or bool(row.get("mine"))):
        return True
    return False


def _is_placeholder_text(text: str) -> bool:
    s = str(text or "").strip()
    return (not s) or (s.startswith("[") and s.endswith("]") and len(s) <= 32)


def _merge_quote_atomic(old: dict, patch: dict, *, frame_lossy: bool) -> Tuple[str, str, str]:
    """Atomically merge (parent, quoted_sender, quoted_text) as a single indivisible unit.

    Never splices fields across conflicting quote identities (e.g. sender A paired with sender B's text).
    """
    old_p = str(old.get("parent") or "").strip()
    old_s = str(old.get("quoted_sender") or "").strip()
    old_t = str(old.get("quoted_text") or "").strip()
    old_q = (old_p, old_s, old_t)
    if not any(k in patch and patch[k] is not None for k in ("parent", "quoted_sender", "quoted_text")):
        return old_q
    new_p = str(patch.get("parent") or "").strip()
    new_s = str(patch.get("quoted_sender") or "").strip()
    new_t = str(patch.get("quoted_text") or "").strip()
    new_q = (new_p, new_s, new_t)
    if not any(new_q):
        return old_q
    if not any(old_q):
        return old_q if frame_lossy else new_q
    # Both old and patch have quote info: reject any identity conflict by keeping the entire original quote intact.
    if old_p and new_p and old_p != new_p:
        return old_q
    if old_s and new_s and old_s != new_s:
        return old_q
    if frame_lossy:
        return old_q
    # Same quote identity: adopt the whole patch quote ONLY if it does not lose or shorten any existing non-empty field.
    if (old_p and not new_p) or (old_s and not new_s) or (old_t and len(new_t) < len(old_t)):
        return old_q
    return new_q


def reproject_messages(
    store: Store,
    *,
    chat_id: Optional[str] = None,
    since: Optional[float] = None,
    account_id: str = "",
    expected_gen: Optional[int] = None,
    me: str = "",
    fetcher: Any = None,
    parser: Optional[Callable[[str, dict, dict], Optional[dict]]] = None,
    on_updated: Optional[Callable[[dict, int], None]] = None,
    batch_size: int = 200,
) -> Dict[str, int]:
    """Re-run the latest display parser over archived raw_frames with paginated reads, per-frame error
    isolation, completeness/lossy protection, and optimistic version-checked atomic writeback."""
    latest: Dict[str, Dict[str, Any]] = {}
    for fr in store.iter_raw_frames(chat_id=chat_id, since=since, account_id=account_id, batch_size=batch_size):
        if fr["source"] == "hub_recall":
            continue
        prev = latest.get(fr["message_id"])
        # Prefer a non-lossy frame over a subsequent truncated/lossy frame for the same message.
        if prev is not None and not prev.get("lossy") and fr.get("lossy"):
            continue
        latest[fr["message_id"]] = fr

    stats = {
        "scanned": len(latest),
        "updated": 0,
        "skipped_tombstone": 0,
        "skipped_missing": 0,
        "skipped_lossy": 0,
        "skipped_race": 0,
        "unchanged": 0,
        "errors": 0,
    }
    for mid, fr in latest.items():
        try:
            got = store.message_with_version(mid)
            if got is None:
                stats["skipped_missing"] += 1
                continue
            old, pos, row_ver = got
            cid = str(old.get("chat") or fr["chat_id"] or "")
            if _is_tombstoned(store, cid, mid, old, account_id=account_id):
                stats["skipped_tombstone"] += 1
                continue
            if callable(parser):
                patch = parser(fr["source"], fr["payload"], dict(old))
            else:
                patch = parse_raw_frame(fr["source"], fr["payload"], me=me, existing=old)
            if not isinstance(patch, dict):
                if fr.get("lossy"):
                    stats["skipped_lossy"] += 1
                else:
                    stats["unchanged"] += 1
                continue
            frame_lossy = bool(fr.get("lossy")) or _has_truncation_flag(fr.get("payload")) or _has_truncation_flag(patch)
            old_text = str(old.get("text") or "")
            old_has_complete_text = bool(old_text) and not _is_placeholder_text(old_text)
            new = dict(old)
            for field in ("type", "text", "content", "quotable"):
                if field in patch and patch[field] is not None:
                    new[field] = patch[field]
            # Atomically merge quote tuple (parent, quoted_sender, quoted_text) as one indivisible unit:
            # NEVER mix fields by length across conflicting quote identities.
            q_parent, q_sender, q_text = _merge_quote_atomic(old, patch, frame_lossy=frame_lossy)
            if q_parent or "parent" in old or "parent" in patch:
                new["parent"] = q_parent
            if q_sender or "quoted_sender" in old or "quoted_sender" in patch:
                new["quoted_sender"] = q_sender
            if q_text or "quoted_text" in old or "quoted_text" in patch:
                new["quoted_text"] = q_text
            # Preserve local SYSTEM notices (e.g. "处理中...") against being flipped back to TEXT.
            if _is_local_notice_row(old) and str(new.get("type") or "") != "SYSTEM":
                new["type"] = "SYSTEM"
            # Re-apply media/voice transcript rendering when local fetched media state exists.
            if isinstance(new.get("media"), dict) and fetcher is not None:
                st = fetcher.state(mid)
                if st is not None:
                    rendered = wm.render(new, st)
                    if rendered:
                        new["text"] = rendered
            # Information-completeness guard:
            # - Lossy/truncated frames NEVER overwrite existing complete non-placeholder text.
            # - Non-lossy frames NEVER downgrade existing complete text to empty/placeholder, and default
            #   reprojection NEVER replaces longer valid text with shorter text.
            new_text = str(new.get("text") or "")
            if old_has_complete_text:
                if frame_lossy:
                    stats["skipped_lossy"] += 1
                    continue
                if _is_placeholder_text(new_text) or (not callable(parser) and len(new_text) < len(old_text)):
                    new["text"] = old_text
                    if len(str(new.get("content") or "")) < len(str(old.get("content") or "")):
                        new["content"] = old.get("content", "")
            if new == old:
                if frame_lossy:
                    stats["skipped_lossy"] += 1
                else:
                    stats["unchanged"] += 1
                continue
            # Atomic optimistic writeback: rejects concurrent recall/tombstone, version change, or owner switch.
            committed = store.compare_and_replace_reprojected(
                mid, cid, new, row_ver, account_id=account_id, expected_gen=expected_gen,
            )
            if not committed:
                if _is_tombstoned(store, cid, mid, old, account_id=account_id):
                    stats["skipped_tombstone"] += 1
                else:
                    stats["skipped_race"] += 1
                continue
            stats["updated"] += 1
            if callable(on_updated):
                new_ver = row_ver + 1
                try:
                    on_updated(new, pos, new_ver)  # type: ignore[misc]
                except TypeError:
                    on_updated(new, pos)
        except Exception:
            stats["errors"] += 1
            log.warning("reproject_messages isolated error on message %s", mid, exc_info=True)
    return stats


class WeChatBackend(Backend):
    render_version = "1"
    # a chat read on the phone (WeChat syncs the read to every device) after the last message from someone else
    # counts as 处理完 here, as Feishu's 完成 does; a new message brings it back
    done_marks = True
    # Leave channel questions in the chat: WeChat allows only two minutes to recall and leaves a notice.
    can_recall = False
    # a live message the core did not take comes again: the cursor stays before it (listen_with_recall's held)
    live_redelivered = True
    names_per_chat = True  # a member's name is the group's own nickname for them
    # Generic agent tools NEVER expose recalled_archive; use controlled internal list_recalled() instead.
    supports_recalled_archive = False
    # Backend owns independent retention stores (recalled_archive + raw_frames) pruned at startup & periodically.
    has_retention_store = True
    # QR sign-in freeze timeout bounds: auto-release candidate & unfreeze production sends on expiry or idle poll stop.
    QR_LOGIN_TIMEOUT = 300.0
    QR_POLL_IDLE_TIMEOUT = 45.0

    def __init__(self, native_path: Any, data_dir: str, ack_text: str = "", voice_cmd: str = "", hub_url: str = "",
                 retention_days: Optional[int] = None):
        """native_path: the program's path, or a callable that returns it (waiting for a download) or raises.
        ack_text: the line put in the chat when the user's /agent request is taken (the setting agent_ack_reaction; never
        for 自动代答: Platform.ack_auto is off for WeChat); WeChat has no reactions, so the core's "reaction" is this message.
        hub_url: an AgentWechat hub to connect to instead of the program (hub.py); its token is the secret hub_token.
        retention_days: None uses default (30 days); explicit 0 disables local recalled/raw_frame retention (0 days)."""
        self.ack_text = (ack_text or "").strip()
        self._native_path = native_path
        self._data_dir = data_dir
        self.hub_url = hub_url or ""  # as written: its checks see what was typed (control characters too)
        if retention_days is None:
            self._retention_days = RECALLED_KEEP_DAYS
        else:
            self._retention_days = max(0, min(3650, int(retention_days)))
        self._sealed: List[str] = []  # the accounts the core's saved sign-in names (restore tells them)
        os.makedirs(data_dir, exist_ok=True)
        media_dir = os.path.join(data_dir, "media")
        try:
            wm.restore_media_directory(media_dir)
        except Exception as e:
            log.warning("WeChat media directory repair deferred: %r", e)
        self.store = Store(os.path.join(data_dir, "wechat.db"))
        self._native: Optional[Native] = None
        BUSINESS.update(k[4:] for k in self.store.keys("biz:"))
        PERSONS.update(k[7:] for k in self.store.keys("person:"))
        self._mu = threading.RLock()
        self._state: Optional[dict] = None  # the sign-in, as last sealed (to restore a restarted program)
        # the computer this program signs in as, kept here (an id and a type, no key): a sign-in after a sign-out is
        # the same computer, not a new one in the account's device list
        try:
            dev = json.loads(self.store.get("device") or "null")
        except ValueError:
            dev = None
        self._device: Optional[dict] = dev if isinstance(dev, dict) else None
        # sign-in epochs & monotonic auth_generation: every adopt/logout bumps _auth_generation and updates Store's
        # transactional owner guard so stale callbacks from a prior account can NEVER write into the new store.
        self._auth_mu = threading.Lock()
        self._auth_epoch = 1
        self._auth_generation = 0
        self._signed_out = False
        self.me = ""
        self.me_name = ""
        self._gen = 0
        self._groups_mu = threading.Lock()
        self._groups_busy = False
        self._groups_pending = ""  # "full" or "names": asked for while the worker was busy
        self._kind_tried: set = set()  # direct chats asked about this run (WeChat may not say)
        self._groups_check_at = 0.0
        self._closed = False
        self._groups_full_at = 0.0  # the last time the contacts' group list was read (this run)
        self._ready_for: Optional[Native] = None  # the program that has the sign-in (restored or just signed in)
        self._login_in_progress = False  # freezes production writes while a QR sign-in candidate is active
        self._login_qr_gen = 0  # independent monotonic QR attempt generation (prevents stale timers unfreezing new QR)
        self._login_native: Optional[Native] = None  # isolated candidate native process during QR sign-in
        self._login_staged_state: Optional[dict] = None  # candidate-only in-memory staged credentials (never persisted early)
        self._login_staged_device: Optional[dict] = None  # candidate-only in-memory staged device
        self._login_timer: Optional[threading.Timer] = None
        self._login_deadline: float = 0.0
        # pictures, voice notes, videos and files, fetched into data/media (see media.py)
        self.fetcher = wm.Fetcher(
            media_dir,
            self.store.db,
            self._media_call,
            self._media_fetched,
            voice_cmd=voice_cmd,
            owner_check=self._is_active_owner,
        )
        init_acct = self.store.get("account")
        if init_acct:
            self.fetcher.set_owner(init_acct, self._auth_generation, signed_out=False)
        self._pruned_at = 0.0
        self._retention_pruned_at = 0.0
        self._last_sync_at = 0.0
        # Independent startup retention sweep (never depends on online media upkeep; periodic sweeps run via
        # ConnectorApp._prune_loop and _retention_prune_due without spawning extra background threads in __init__).
        try:
            self.prune_retention()
            self._retention_pruned_at = time.time()
        except Exception:
            log.debug("WeChat startup retention prune deferred", exc_info=True)

    @property
    def backend_id(self) -> str:  # type: ignore[override]
        return "hub" if self.hub_url else "default"

    @property
    def bound_account_slot(self) -> str:  # type: ignore[override]
        if not self.hub_url:
            return ""
        n = self._ready_for
        return str((getattr(n, "account", "") if n is not None else "") or self.store.get("hub_account") or "")

    def _is_active_owner(self, owner: str, auth_gen: Optional[int]) -> bool:
        """Verify that (owner, auth_gen) still matches the active signed-in session and store owner."""
        with self._auth_mu:
            if self._signed_out:
                return False
            if auth_gen is not None and int(auth_gen) != self._auth_generation:
                return False
            if owner:
                cur_me = self.me or self.store.get("account")
                if cur_me and cur_me != owner:
                    return False
                act_acct, act_gen = self.store.active_owner()
                if act_acct and act_acct != owner:
                    return False
                if auth_gen is not None and act_gen != int(auth_gen):
                    return False
            return True

    @property
    def forbids_account_switch(self) -> bool:  # type: ignore[override]
        if self.hub_url:
            return True
        try:
            return bool(self._strict_locked_account())
        except BackendError:
            # Fail-closed: if core account_locks cannot be queried, NEVER allow implicit account switch or wipe.
            return True

    @property
    def supports_client_id(self) -> bool:  # type: ignore[override]
        return bool(self.hub_url)

    def write_policy(self) -> Optional[WritePolicy]:
        return HUB_WRITE_POLICY if self.hub_url else NATIVE_WRITE_POLICY

    def _core_strict_locks(self) -> List[Dict[str, str]]:
        """Fail-closed read-only inspection of openmate.db account_locks in the same data_dir."""
        return _read_core_strict_locks(self._data_dir)

    def _strict_locked_account(self) -> str:
        """Return the strictly locked account_id in this shared data directory ('' if never strictly locked).
        Raises BackendError('config') fail-closed if openmate.db lock inspection fails."""
        local = self.store.strict_lock_info()
        if local and local.get("account_id"):
            return str(local["account_id"])
        for row in self._core_strict_locks():
            if row.get("account_id"):
                return str(row["account_id"])
        return ""

    def _strict_locked_slots(self) -> set:
        """Collect all non-empty locked hub slots from BOTH wechat.db and openmate.db (fail-closed on DB errors)."""
        slots = set()
        local = self.store.strict_lock_info()
        if local and str(local.get("hub_slot") or "").strip():
            slots.add(str(local["hub_slot"]).strip())
        for row in self._core_strict_locks():
            hs = str(row.get("hub_slot") or "").strip()
            if hs:
                slots.add(hs)
        return slots

    def _strict_locked_slot(self) -> str:
        local = self.store.strict_lock_info()
        if local and local.get("hub_slot"):
            return str(local["hub_slot"])
        for row in self._core_strict_locks():
            if row.get("backend_id") == "hub" and row.get("hub_slot"):
                return str(row["hub_slot"])
        for row in self._core_strict_locks():
            if row.get("hub_slot"):
                return str(row["hub_slot"])
        return ""

    def verify_identity(self, *, for_write: bool = False) -> Optional[IdentityProof]:
        """Authoritative account proof for core's four-tuple account_locks check (Hub mode only).
        Strictly trusts the detail endpoint's returned slot id (never falls back to list-selected slot)."""
        if not self.hub_url:
            return None
        n = self._ready_for
        if n is None:
            n = self._link(restore=False, wait=5.0)
        r = self._call(n, "account_check", 10)
        own = str(r.get("own_username") or "")
        auth = bool(r.get("authenticated"))
        slot = str(r.get("hub_account") or "").strip()
        slot_ok = bool(slot) and not bool(r.get("slot_mismatch"))
        return IdentityProof(
            user_id=own,
            tenant_id="",
            account_slot=slot,
            session_user_id=own,
            bootstrapped=bool(auth and own and slot_ok),
            display_name=self.me_name or own,
        )

    # ---------------------------------------------------------------- the program

    def _path(self, wait: float) -> str:
        p = self._native_path(wait) if callable(self._native_path) else self._native_path
        if not p or not os.path.isfile(p):
            raise BackendError("没有找到微信组件 matewechat-native", "config")
        return p

    @staticmethod
    def _set_native_persist(n: Any, cb: Callable[[Dict[str, Any], int], bool], epoch: int) -> None:
        if hasattr(n, "adopt_persist"):
            n.adopt_persist(cb, epoch)
        else:
            n.on_persist = cb
            n.epoch = int(epoch)

    def _verify_native_restored_account(self, raw_acct: Any) -> str:
        """Verify that a restored native session's real account matches strict dual-DB locks and active owner."""
        acct = raw_acct if isinstance(raw_acct, dict) else {}
        uid = str(acct.get("id") or "").strip()
        locked_acct = self._strict_locked_account()
        if locked_acct and (not uid or uid != locked_acct):
            raise BackendError(
                "当前共享数据目录已建立严格账号锁（已绑定 %s），原生恢复账号（%s）不一致，已拒绝接管"
                % (locked_acct, uid or "未知"),
                "config",
            )
        expected_acct = str(self.me or self.store.get("account") or self.core_account or "").strip()
        if expected_acct and (not uid or uid != expected_acct):
            raise BackendError(
                "原生恢复出的微信号（%s）与当前已绑定账号（%s）不一致，已拒绝接管" % (uid or "未知", expected_acct),
                "config",
            )
        return uid

    def _link(self, restore: bool = True, wait: float = 30.0) -> Native:
        if self._closed:
            raise BackendError("扩展正在关闭", "unreachable")  # nothing starts a link after close
        if restore and self._foreign_store():
            # nothing read or sent through it; a sign-in's own requests go on (a QR scanned again settles whose
            # store this is, the way a sign-in always does)
            raise BackendError(OTHER_ACCOUNT, "config")
        with self._mu:
            if self._closed:
                raise BackendError("扩展正在关闭", "unreachable")
            n = self._native
            if n is not None and n.alive():
                if restore and self._ready_for is not n and self._state is not None:
                    staged: List[Dict[str, Any]] = []
                    self._set_native_persist(
                        n,
                        lambda st, _ep=0: (staged.append(dict(st)) is None) if isinstance(st, dict) else True,
                        -1,
                    )
                    try:
                        r = self._call(n, "restore", 20, state=self._state)
                        self._verify_native_restored_account(r.get("account"))
                    except Exception:
                        self._destroy_native_candidate(n)
                        if self._native is n:
                            self._native = None
                        if self._ready_for is n:
                            self._ready_for = None
                        raise
                    with self._auth_mu:
                        if self._signed_out:
                            self._destroy_native_candidate(n)
                            if self._native is n:
                                self._native = None
                            raise CredentialsExpired(EXPIRED)
                        cur_ep = self._auth_epoch
                    self._set_native_persist(n, self._persist, cur_ep)
                    self._ready_for = n
                    if staged:
                        self._persist(staged[-1], cur_ep)
                self._hub_ready(n, restore)
                return n
            if self.hub_url and restore:
                # Never spawn or retain an unverified HubLink when restore=True (no confirmed account yet).
                raise BackendError("AgentWechat 的微信号还没确认", "unreachable")
            staged_new: List[Dict[str, Any]] = []
            if self.hub_url:
                n = self._hub_link()
                n.epoch = -1 if self._signed_out else self._auth_epoch
            else:
                def _stage_only(st: Dict[str, Any], _ep: int = 0) -> bool:
                    if isinstance(st, dict) and st:
                        staged_new.append(dict(st))
                    return True

                n = Native(self._path(wait), _stage_only)
                n.epoch = -1
            try:
                n.start()
            except NativeGone as e:
                raise BackendError(e.message, "unreachable")
            except NativeError as e:
                raise BackendError(e.message, "config")
            except OSError as e:
                raise BackendError("微信组件启动不了：%s" % e, "config")
            if not self.hub_url and restore and self._state is not None:  # restarted program: verify identity first!
                try:
                    r = self._call(n, "restore", 20, state=self._state)
                    self._verify_native_restored_account(r.get("account"))
                except Exception:
                    self._destroy_native_candidate(n)
                    raise
                with self._auth_mu:
                    if self._signed_out:
                        self._destroy_native_candidate(n)
                        raise CredentialsExpired(EXPIRED)
                    cur_ep = self._auth_epoch
                self._set_native_persist(n, self._persist, cur_ep)
                self._native = n
                self._ready_for = n
                if staged_new:
                    self._persist(staged_new[-1], cur_ep)
                return n
            self._native = n  # only now: a program that could not take the sign-in is never reused
            self._ready_for = None
            self._hub_ready(n, restore)
            return n

    def _hub_link(self) -> HubLink:
        token = str((self.secrets or {}).get("hub_token") or "").strip()
        if not token:
            raise BackendError("还没填 AgentWechat 访问密钥（扩展设置里的 hub_token）", "config")
        try:
            client = HubClient(self.hub_url, token)
        except BadSetting as e:  # neither the address nor the token goes into the message: it is shown and logged
            raise BackendError({
                "token": "AgentWechat 访问密钥的格式不对（应是 wx tokens create 给出的那一串）",
                "insecure": "AgentWechat 地址用 http 时只能是这台电脑（127.0.0.1 或 localhost）；别的电脑要用 https",
            }.get(e.what, "AgentWechat 地址不对（例如 http://127.0.0.1:6174）"), "config")
        link = HubLink(client, prefer=self.store.get("hub_account"))
        link.expect = self._bound()  # the account served here: another one there is neither read nor sent as
        # sends whose outcome was not known (this account's: another account's are wiped with it): their echo is ours
        for key in self.store.keys("hub_unsure:"):
            try:
                u = json.loads(self.store.get(key) or "{}")
            except ValueError:
                u = {}
            if not isinstance(u, dict) or time.time() - float(u.get("at") or 0) > PENDING_KEEP:
                self.store.drop(key)
                continue
            if u.get("server"):  # a picture of ours known by its WeChat id: its echo is told by that
                if time.time() - float(u.get("at") or 0) > OWN_ID_KEEP:
                    self.store.drop(key)
                else:
                    link.remember_own("", str(u["server"]))
                continue
            link.remember_pending(str(u.get("chat") or ""), float(u.get("at") or 0), key[len("hub_unsure:"):],
                                  kind=str(u.get("kind") or ""))
        link.on_settled = lambda k: self.store.drop("hub_unsure:" + k)
        return link

    def _hub_ready(self, n: Any, restore: bool) -> None:
        """Through AgentWechat only the sign-in's own requests (restore, login_direct) use a link whose account was
        not checked yet (another account there, or signed out here): nothing is read from or sent as it."""
        if self.hub_url and restore and self._ready_for is not n:
            raise BackendError("AgentWechat 的微信号还没确认", "unreachable")

    def _bound(self) -> str:
        """Through AgentWechat: the WeChat account this extension serves (bound once: never switched in place)."""
        return self.store.get("account") or self.core_account or next(iter(self._sealed or self._saved_ids()), "")

    def _known_accounts(self) -> set:
        """Every account this extension is known to serve: its own store's, the core's store's, the saved sign-in's
        (a sign-in, manual or restored, takes the hub's account only when it is the one of them)."""
        return {x for x in [self.store.get("account"), self.core_account] + list(self._sealed) + self._saved_ids() if x}

    def _saved_ids(self) -> List[str]:
        """The accounts the core's saved sign-in names (set by the core as soon as it read it)."""
        c = self.saved_credentials if isinstance(self.saved_credentials, dict) else {}
        st = c.get("state") if isinstance(c.get("state"), dict) else {}
        return [str(x) for x in (c.get("account"), st.get("own_username"), st.get("username")) if x]

    def _cursor_key(self) -> str:
        """The program's sync key and the hub's log cursor are not the same thing: each kept under its own key."""
        return "hub_cursor" if self.hub_url else "cursor"

    def _mark_ready(self, n: Native) -> None:
        """n took the sign-in: only that program counts as signed in (a later one started meanwhile does not)."""
        with self._mu:
            if self._native is n:
                self._ready_for = n

    def _call(self, n: Native, op: str, timeout: float, **params: Any) -> dict:
        try:
            return n.call(op, timeout=timeout, **params)
        except NativeGone as e:
            raise BackendError(e.message, "unreachable")
        except NativeError as e:
            if e.kind in ("expired", "signed_out"):
                raise CredentialsExpired(EXPIRED if e.kind == "expired" else "微信还没登录")
            raise BackendError(
                e.message,
                {"input": "rejected", "unsupported": "unsupported", "config": "config",
                 "hub_signed_out": "hub_signed_out"}.get(e.kind, "unknown"),
            )

    def _persist(self, state: Dict[str, Any], epoch: Optional[int] = None) -> bool:
        """The program renewed the sign-in: seal it before it is used (not one from before a sign-out or a conflicting account)."""
        creds = {"v": 1, "state": state}
        with self._auth_mu:
            if self._signed_out or (epoch is not None and (epoch < 0 or epoch != self._auth_epoch)):
                log.info("a WeChat sign-in renewed before signing out or from unverified candidate is not kept")
                return False
            # Defense-in-depth: never persist rotated credentials whose embedded account conflicts with strict lock.
            if isinstance(state, dict):
                cand_uid = str(state.get("own_username") or state.get("username") or "").strip()
                if cand_uid:
                    try:
                        locked = self._strict_locked_account()
                    except BackendError:
                        log.warning("cannot verify strict lock during persist: refusing credential save fail-closed")
                        return False
                    if locked and cand_uid != locked:
                        log.warning("refused saving rotated WeChat credentials for %s (strict lock: %s)", cand_uid, locked)
                        return False
                    if self.me and cand_uid != self.me:
                        log.warning("refused saving rotated WeChat credentials for %s (active owner: %s)", cand_uid, self.me)
                        return False
            ok = False
            if self.on_credentials_sync is not None:
                ok = bool(self.on_credentials_sync(creds))
            elif self.on_credentials is not None:
                self.on_credentials(creds)
                ok = True
            if ok:
                self._state = state
            return ok

    def _begin_sign_in(self, n: Native, epoch: Optional[int] = None) -> bool:
        """A sign-in starts (the user's QR, or saved credentials restored): renewals from now on are this sign-in's.
        A restore passes the epoch it started in; after a sign-out (meanwhile or before) it opens nothing (False):
        only the user's own QR sign-in ends a sign-out."""
        with self._auth_mu:
            if epoch is not None and (self._signed_out or epoch != self._auth_epoch):
                return False
            self._signed_out = False
            n.epoch = self._auth_epoch
            return True

    def _keep_device(self, device: Any) -> None:
        if isinstance(device, dict) and device:
            self._device = device
            self.store.put("device", json.dumps(device))

    def close(self) -> None:
        self._closed = True
        self._release_qr_candidate(None, reason="close")
        self.fetcher.close()
        n = self._native
        if n is not None:
            n.close()
        self.store.close()

    @staticmethod
    def _destroy_native_candidate(cand: Optional[Native]) -> None:
        """Immediately log out and terminate a rejected native login candidate so its session can never send."""
        if cand is None:
            return
        try:
            if cand.alive():
                try:
                    cand.call("logout", timeout=5)
                except Exception:
                    pass
        finally:
            try:
                cand.close()
            except Exception:
                pass

    def _parse_qr_gen(self, state: str) -> Optional[int]:
        s = str(state or "").strip()
        if s.startswith("qr:"):
            tail = s[3:]
            if tail.isdigit():
                return int(tail)
        return None

    def _arm_qr_timer_locked(self, qr_gen: int) -> None:
        """Schedule/refresh the auto-release timeout for qr_gen (caller holds self._mu)."""
        old_timer = self._login_timer
        self._login_timer = None
        if old_timer is not None:
            try:
                old_timer.cancel()
            except Exception:
                pass
        if self._closed or not self._login_in_progress or self._login_qr_gen != qr_gen:
            return
        remaining_abs = self._login_deadline - time.monotonic()
        if remaining_abs <= 0:
            delay = 0.001
        else:
            idle_t = max(0.01, float(self.QR_POLL_IDLE_TIMEOUT))
            delay = min(remaining_abs, idle_t)
        timer = threading.Timer(delay, self._release_qr_candidate, args=(qr_gen,), kwargs={"reason": "timeout"})
        timer.daemon = True
        self._login_timer = timer
        timer.start()

    def _release_qr_candidate(self, qr_gen: Optional[int] = None, *, reason: str = "") -> bool:
        """Atomically destroy the QR candidate, discard all staged state, and unfreeze sends ONLY if qr_gen matches.

        Stale timers/callbacks from an older qr_gen NEVER unfreeze or tear down a newer QR attempt.
        """
        with self._mu:
            if qr_gen is not None and int(qr_gen) != self._login_qr_gen:
                return False
            cand = self._login_native
            timer = self._login_timer
            had_active = bool(self._login_in_progress or cand is not None or timer is not None)
            self._login_native = None
            self._login_timer = None
            self._login_staged_state = None
            self._login_staged_device = None
            self._login_deadline = 0.0
            self._login_in_progress = False
            destroy_cand = cand is not None and cand is not self._ready_for
            if destroy_cand and self._native is cand:
                self._native = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
        if destroy_cand:
            self._destroy_native_candidate(cand)
        if had_active and reason:
            log.info("WeChat QR login candidate released (gen=%s, reason=%s)", qr_gen, reason)
        return had_active

    def login_cancel(self, state: str = "") -> None:
        """Explicitly cancel an in-progress QR login attempt and immediately unfreeze verified production sends."""
        req_gen = self._parse_qr_gen(state)
        self._release_qr_candidate(req_gen, reason="cancelled")

    # ---------------------------------------------------------------- sign-in

    def login_start(self) -> LoginQR:
        if self.hub_url:
            n = self._link(restore=False, wait=5.0)
            self._begin_sign_in(n)
            device = self._device or (self._state or {}).get("device")
            r = self._call(n, "login_start", 9, device=device)
            self._keep_device(r.get("device"))
            return LoginQR(url=str(r.get("qr") or ""), state="qr")
        if self._closed:
            raise BackendError("扩展正在关闭", "unreachable")
        # ALWAYS isolate native QR candidate credentials via _candidate_persist (in-memory staging only):
        # regardless of whether a live production session exists, candidate renewals NEVER touch core secrets,
        # _state, or saved_credentials until identity & dual-DB locks pass AND take() commits.
        try:
            locked_acct = self._strict_locked_account()
        except BackendError:
            locked_acct = "__strict_lock_error__"  # fail-closed: keep strict candidate isolation
        with self._mu:
            self._login_qr_gen += 1
            qr_gen = self._login_qr_gen
            prev_cand = self._login_native
            prev_timer = self._login_timer
            has_live_prod = bool(self._native is not None and self._native.alive() and self._ready_for is self._native)
            self._login_native = None
            self._login_timer = None
            self._login_staged_state = None
            self._login_staged_device = None
            self._login_deadline = time.monotonic() + max(0.01, float(self.QR_LOGIN_TIMEOUT))
            self._login_in_progress = True
            destroy_prev = prev_cand is not None and prev_cand is not self._ready_for
            if destroy_prev and self._native is prev_cand:
                self._native = None
        if prev_timer is not None:
            try:
                prev_timer.cancel()
            except Exception:
                pass
        if destroy_prev:
            self._destroy_native_candidate(prev_cand)

        cand_ref: List[Optional[Native]] = [None]

        def _candidate_persist(st: Dict[str, Any], _ep: int = 0) -> bool:
            # Strict candidate isolation: ONLY stage in candidate memory; NEVER touch core secrets, _state, or disk!
            with self._mu:
                if self._login_qr_gen != qr_gen or (self._login_native is not None and self._login_native is not cand_ref[0]):
                    return False
                if isinstance(st, dict) and st:
                    self._login_staged_state = dict(st)
            return True

        cand = Native(self._path(5.0), _candidate_persist)
        cand.epoch = -1  # candidate never seals rotated credentials until formally adopted in take()
        cand_ref[0] = cand
        try:
            cand.start()
        except NativeGone as e:
            self._destroy_native_candidate(cand)
            self._release_qr_candidate(qr_gen, reason="start_gone")
            raise BackendError(e.message, "unreachable")
        except NativeError as e:
            self._destroy_native_candidate(cand)
            self._release_qr_candidate(qr_gen, reason="start_error")
            raise BackendError(e.message, "config")
        except OSError as e:
            self._destroy_native_candidate(cand)
            self._release_qr_candidate(qr_gen, reason="start_os_error")
            raise BackendError("微信组件启动不了：%s" % e, "config")
        with self._mu:
            if self._login_qr_gen != qr_gen or self._closed:
                stale_start = True
            else:
                self._login_native = cand
                if not has_live_prod:
                    # Keep unready candidate visible on _native (with _ready_for=None and _candidate_persist active)
                    # so no live production session is disturbed while legacy test hooks still see the process.
                    self._native = cand
                    self._ready_for = None
                stale_start = False
        if stale_start:
            self._destroy_native_candidate(cand)
            raise BackendError("扫码登录已被取消或替换", "unreachable")
        if not has_live_prod and not locked_acct:
            # Unlocked legacy flow with no active production session: user's QR sign-in ends prior sign-out flag,
            # while cand.on_persist remains _candidate_persist so early daemon persist events stay strictly isolated!
            self._begin_sign_in(cand)
        try:
            device = self._device or (self._state or {}).get("device")
            r = self._call(cand, "login_start", 9, device=device)
        except Exception:
            self._release_qr_candidate(qr_gen, reason="login_start_failed")
            raise
        raw_dev = r.get("device")
        if not locked_acct:
            self._keep_device(raw_dev)
        with self._mu:
            if self._login_qr_gen != qr_gen or self._login_native is not cand:
                stale_after = True
            else:
                if isinstance(raw_dev, dict) and raw_dev:
                    self._login_staged_device = dict(raw_dev)
                self._arm_qr_timer_locked(qr_gen)
                stale_after = False
        if stale_after:
            self._destroy_native_candidate(cand)
            raise BackendError("扫码登录已被取消或替换", "unreachable")
        return LoginQR(url=str(r.get("qr") or ""), state="qr:%d" % qr_gen)

    def login_poll(self, state: str) -> str:
        if self.hub_url:
            n = self._link(restore=False, wait=1.0)
            cur_gen: Optional[int] = None
        else:
            req_gen = self._parse_qr_gen(state)
            with self._mu:
                cur_gen = self._login_qr_gen
                if req_gen is not None and req_gen != cur_gen:
                    return "expired"  # stale poll from an older QR attempt: never touch current QR
                n = self._login_native
                expired_deadline = bool(self._login_deadline > 0 and time.monotonic() >= self._login_deadline)
            if expired_deadline or n is None or not n.alive():
                self._release_qr_candidate(cur_gen, reason="poll_expired_or_gone")
                return "expired"
        try:
            r = n.call("login_poll", timeout=9)
        except NativeGone as e:
            if not self.hub_url:
                self._release_qr_candidate(cur_gen, reason="poll_gone")
            raise BackendError(e.message, "unreachable")
        except NativeError as e:
            if e.kind == "input":  # the program lost this attempt (restarted): a new QR
                if not self.hub_url:
                    self._release_qr_candidate(cur_gen, reason="poll_input_lost")
                return "expired"
            if e.kind == "login":  # this attempt failed for a reason the user can act on (the same LAN): say it
                if not self.hub_url:
                    self._release_qr_candidate(cur_gen, reason="poll_login_rejected")
                log.warning("WeChat sign-in attempt failed: %s", e.message)
                raise BackendError(e.message, "login")
            raise BackendError(e.message, "unknown")
        s = str(r.get("status") or "pending")
        mapped = {"pending": "waiting", "cancelled": "expired", "rejected": "expired"}.get(s, s)
        if not self.hub_url:
            if mapped == "expired":
                self._release_qr_candidate(cur_gen, reason="poll_" + s)
            else:
                with self._mu:
                    if self._login_qr_gen == cur_gen and self._login_native is n:
                        if self._login_deadline > 0 and time.monotonic() >= self._login_deadline:
                            expired_now = True
                        else:
                            self._arm_qr_timer_locked(cur_gen)
                            expired_now = False
                    else:
                        expired_now = False
                if expired_now:
                    self._release_qr_candidate(cur_gen, reason="poll_deadline")
                    return "expired"
        return mapped

    def login_finish(self, state: str) -> LoginDone:
        if self.hub_url:
            n = self._link(restore=False, wait=1.0)
            r = self._call(n, "login_finish", 9)
            st = r.get("state")
            if not isinstance(st, dict):
                raise BackendError("登录完成了，但没有拿到登录信息", "unknown")
            acct = self._adopt(r.get("account") or {})
            self._state = st
            self._keep_device(st.get("device"))
            self._mark_ready(n)
            return LoginDone(credentials={"v": 1, "state": st}, account=acct)

        req_gen = self._parse_qr_gen(state)
        with self._mu:
            cur_gen = self._login_qr_gen
            if req_gen is not None and req_gen != cur_gen:
                raise BackendError("该扫码登录已过期或已被新的扫码替换", "unknown")
            cand = self._login_native
        if cand is None or not cand.alive():
            self._release_qr_candidate(cur_gen, reason="finish_missing_candidate")
            raise BackendError("没有进行中的扫码登录", "unknown")

        try:
            locked_acct = self._strict_locked_account()
            call_kw: Dict[str, Any] = {}
            if locked_acct:
                call_kw["expected_account"] = locked_acct
            r = self._call(cand, "login_finish", 9, **call_kw)
        except Exception:
            self._release_qr_candidate(cur_gen, reason="finish_call_error")
            raise

        with self._mu:
            staged_state = dict(self._login_staged_state) if isinstance(self._login_staged_state, dict) else None
            staged_device = dict(self._login_staged_device) if isinstance(self._login_staged_device, dict) else None

        st = r.get("state")
        if not isinstance(st, dict):
            if isinstance(staged_state, dict) and staged_state:
                st = staged_state
            else:
                self._release_qr_candidate(cur_gen, reason="finish_missing_state")
                raise BackendError("登录完成了，但没有拿到登录信息", "unknown")

        raw_acct = r.get("account") or {}
        uid = str(raw_acct.get("id") or "").strip()
        uname = str(raw_acct.get("name") or uid)
        if locked_acct and (not uid or uid != locked_acct):
            # Strict account lock refused conflicting account B: immediately destroy candidate native B session
            # and discard ALL candidate staged credentials/device with zero persistence!
            self._release_qr_candidate(cur_gen, reason="lock_rejected")
            raise BackendError(
                "当前共享数据目录已建立严格账号锁（已绑定 %s），禁止切换到 %s；已终止冲突原生会话"
                % (locked_acct, uid or "未知"),
                "config",
            )

        committed = [False]

        def take() -> Account:
            with self._mu:
                if self._closed or self._login_qr_gen != cur_gen or self._login_native is not cand:
                    stale_take = True
                else:
                    stale_take = False
                    prev_link = self._native
                    prev_ready = self._ready_for
                    prev_state = self._state
                    timer = self._login_timer
                    self._login_timer = None
            if stale_take:
                self._destroy_native_candidate(cand)
                raise BackendError("扫码登录已失效或扩展正在关闭", "unreachable")
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
            with self._auth_mu:
                prev_me, prev_me_name, prev_signed_out = self.me, self.me_name, self._signed_out
            try:
                adopted = self._adopt(raw_acct)
                with self._auth_mu:
                    self._signed_out = False
                    cur_ep = self._auth_epoch
                self._set_native_persist(cand, self._persist, cur_ep)
                dev_to_save = st.get("device") or staged_device
                self._keep_device(dev_to_save)
                with self._mu:
                    self._state = st
                    self._native = cand
                    self._ready_for = cand
                    if self._login_native is cand:
                        self._login_native = None
                    self._login_staged_state = None
                    self._login_staged_device = None
                    self._login_deadline = 0.0
                    self._login_in_progress = False
                committed[0] = True
            except Exception:
                with self._mu:
                    if self._native is cand:
                        self._native = prev_link
                    if self._ready_for is cand:
                        self._ready_for = prev_ready
                    self._state = prev_state
                with self._auth_mu:
                    self.me, self.me_name, self._signed_out = prev_me, prev_me_name, prev_signed_out
                self._release_qr_candidate(cur_gen, reason="take_failed")
                raise
            if prev_link is not None and prev_link is not cand:
                try:
                    prev_link.close()
                except Exception:
                    pass
            return adopted

        def drop() -> None:
            if committed[0]:
                return
            released = self._release_qr_candidate(cur_gen, reason="dropped")
            if not released:
                self._destroy_native_candidate(cand)

        return LoginDone(
            credentials={"v": 1, "state": st},
            account=Account(id=uid, name=uname),
            take=take,
            drop=drop,
        )

    @property
    def signs_in_elsewhere(self) -> bool:  # type: ignore[override]
        return bool(self.hub_url)

    def _verify_hub_identity_and_slot(
        self,
        cand: Any,
        raw_acct: dict,
        known: set,
    ) -> Tuple[str, str, str]:
        """Shared dual-DB account & slot lock verification used by BOTH manual login and automatic restore.

        Always trusts ONLY the authoritative slot returned by the account detail endpoint (never falls back to list slot).
        Closes cand and raises BackendError('config') on any mismatch or missing slot.
        """
        uid = str(raw_acct.get("id") or "").strip()
        uname = str(raw_acct.get("name") or uid)
        hub_slot = str(raw_acct.get("hub_account") or "").strip()
        list_slot = str(getattr(cand, "account", "") or "").strip()
        locked_acct = self._strict_locked_account()
        locked_slots = self._strict_locked_slots()
        if not hub_slot:
            cand.close()
            raise BackendError("AgentWechat 账号详情缺少槽位标识，已拒绝接管", "config")
        if list_slot and hub_slot != list_slot:
            cand.close()
            raise BackendError(
                "AgentWechat 账号详情槽位与预选槽位不一致（列表 %s，详情 %s），已拒绝接管" % (list_slot, hub_slot),
                "config",
            )
        if (known and known != {uid}) or (locked_acct and uid != locked_acct):
            cand.close()
            raise BackendError(OTHER_ACCOUNT, "config")
        if len(locked_slots) > 1 or (locked_slots and hub_slot not in locked_slots):
            cand.close()
            raise BackendError(
                "AgentWechat 账号槽位与已锁定槽位不一致（已锁定 %s，当前 %s），已拒绝接管"
                % (",".join(sorted(locked_slots)), hub_slot),
                "config",
            )
        return uid, uname, hub_slot

    def prepare_login_direct(self) -> Optional[LoginDone]:
        """Two-phase direct login for Hub mode: probes a fresh candidate link without marking ready,
        taking over slots, or enabling writes until core verifies identity/slot locks and calls take().
        Refusal invokes drop() to immediately close/destroy the candidate link and roll back completely."""
        if not self.hub_url:
            return None
        if self._closed:
            raise BackendError("扩展正在关闭", "unreachable")
        known = self._known_accounts()
        locked_acct = self._strict_locked_account()
        if locked_acct:
            known.add(locked_acct)
        if len(known) > 1:
            raise BackendError(OTHER_ACCOUNT, "config")
        cand = self._hub_link()
        cand.epoch = -1 if self._signed_out else self._auth_epoch
        try:
            cand.start()
        except NativeGone as e:
            raise BackendError(e.message, "unreachable")
        except NativeError as e:
            raise BackendError(e.message, "config")
        except OSError as e:
            raise BackendError("微信组件启动不了：%s" % e, "config")
        cand.expect = next(iter(known), "") or cand.expect
        try:
            r = self._call(cand, "restore", 15)
        except Exception:
            cand.close()
            raise
        raw_acct = r.get("account") or {}
        uid, uname, hub_slot = self._verify_hub_identity_and_slot(cand, raw_acct, known)
        acct_preview = Account(id=uid, name=uname)
        proof = IdentityProof(
            user_id=uid,
            tenant_id="",
            account_slot=hub_slot,
            session_user_id=uid,
            bootstrapped=bool(uid and hub_slot),
            display_name=uname,
        )
        committed = [False]

        def take() -> Account:
            prev_link: Optional[Any] = None
            prev_ready: Optional[Any] = None
            with self._mu:
                if self._closed:
                    cand.close()
                    raise BackendError("扩展正在关闭", "unreachable")
                prev_link = self._native
                prev_ready = self._ready_for
                self._native = cand
                self._ready_for = None
            with self._auth_mu:
                prev_signed_out = self._signed_out
                prev_me = self.me
                prev_me_name = self.me_name
            try:
                self._begin_sign_in(cand)
                adopted = self._adopt(raw_acct, hub_slot=hub_slot)
                self._mark_ready(cand)
                self.store.put("hub_account", hub_slot)
                committed[0] = True
            except Exception:
                with self._mu:
                    if self._native is cand:
                        self._native = prev_link
                    self._ready_for = prev_ready
                with self._auth_mu:
                    self._signed_out = prev_signed_out
                    self.me = prev_me
                    self.me_name = prev_me_name
                cand.close()
                raise
            if prev_link is not None and prev_link is not cand:
                try:
                    prev_link.close()
                except Exception:
                    pass
            return adopted

        def drop() -> None:
            with self._mu:
                if self._native is cand:
                    self._native = None
                if self._ready_for is cand:
                    self._ready_for = None
            try:
                cand.close()
            except Exception:
                pass

        return LoginDone(
            credentials={"v": 1, "hub": True, "account": uid},
            account=acct_preview,
            proof=proof,
            take=take,
            drop=drop,
        )

    def login_direct(self) -> Optional[LoginDone]:
        """Through AgentWechat the account is signed in there (in its desktop app): two-phase check & commit.
        None without a hub: the QR."""
        done = self.prepare_login_direct()
        if done is None:
            return None
        try:
            if callable(done.take):
                done.account = done.take()
            return done
        except Exception:
            if callable(done.drop):
                done.drop()
            raise

    def prepare_restore(self, credentials: Dict) -> RestoreReady:
        """Two-step restore for BOTH Hub and Native modes: probes an isolated candidate and enforces full dual-DB
        account & slot lock checks BEFORE adopting, marking ready, or persisting any credentials/device/slot."""
        if not self.hub_url:
            st = credentials.get("state") if isinstance(credentials, dict) else None
            if not isinstance(st, dict):
                raise CredentialsExpired(EXPIRED)
            with self._auth_mu:
                if self._signed_out:
                    raise CredentialsExpired(EXPIRED)
                epoch = self._auth_epoch
            staged_rest: List[Dict[str, Any]] = []

            def _cand_restore_persist(s: Dict[str, Any], _ep: int = 0) -> bool:
                if isinstance(s, dict) and s:
                    staged_rest.append(dict(s))
                return True

            with self._mu:
                has_live_prod = bool(self._native is not None and self._native.alive() and self._ready_for is self._native)
            if has_live_prod:
                cand = Native(self._path(30.0), _cand_restore_persist)
                cand.epoch = -1
                try:
                    cand.start()
                except NativeGone as e:
                    raise BackendError(e.message, "unreachable")
                except NativeError as e:
                    raise BackendError(e.message, "config")
                except OSError as e:
                    raise BackendError("微信组件启动不了：%s" % e, "config")
            else:
                cand = self._link(restore=False)
                self._set_native_persist(cand, _cand_restore_persist, -1)
            with self._auth_mu:
                if self._signed_out or self._auth_epoch != epoch:
                    raise CredentialsExpired(EXPIRED)
            try:
                r = self._call(cand, "restore", 20, state=st)
                raw_acct = r.get("account") or {}
                uid = str(raw_acct.get("id") or "").strip()
                uname = str(raw_acct.get("name") or uid)
                locked_acct = self._strict_locked_account()
                if locked_acct and (not uid or uid != locked_acct):
                    raise BackendError(
                        "当前共享数据目录已建立严格账号锁（已绑定 %s），禁止恢复为 %s" % (locked_acct, uid or "未知"),
                        "config",
                    )
            except Exception:
                with self._mu:
                    if self._native is cand and self._ready_for is not cand:
                        self._native = None
                self._destroy_native_candidate(cand)
                raise

            committed_n = [False]

            def take_native() -> Account:
                with self._auth_mu:
                    if self._signed_out or self._auth_epoch != epoch:
                        self._destroy_native_candidate(cand)
                        raise CredentialsExpired(EXPIRED)
                with self._mu:
                    if self._closed:
                        self._destroy_native_candidate(cand)
                        raise BackendError("扩展正在关闭", "unreachable")
                    prev_link = self._native
                    prev_ready = self._ready_for
                    prev_state = self._state
                try:
                    adopted = self._adopt(raw_acct)
                    with self._auth_mu:
                        if self._signed_out or self._auth_epoch != epoch:
                            raise CredentialsExpired(EXPIRED)
                        cur_ep = self._auth_epoch
                    self._set_native_persist(cand, self._persist, cur_ep)
                    self._keep_device(st.get("device"))
                    with self._mu:
                        self._state = st
                        self._native = cand
                        self._ready_for = cand
                    committed_n[0] = True
                    if staged_rest:
                        self._persist(staged_rest[-1], cur_ep)
                    self._after_restore()
                except Exception:
                    with self._mu:
                        if self._native is cand:
                            self._native = prev_link
                        if self._ready_for is cand:
                            self._ready_for = prev_ready
                        self._state = prev_state
                    self._destroy_native_candidate(cand)
                    raise
                if prev_link is not None and prev_link is not cand:
                    try:
                        prev_link.close()
                    except Exception:
                        pass
                return adopted

            def drop_native() -> None:
                if committed_n[0]:
                    return
                self._destroy_native_candidate(cand)

            return RestoreReady(Account(id=uid, name=uname), take=take_native, drop=drop_native)

        if self._closed:
            raise BackendError("扩展正在关闭", "unreachable")
        c = credentials if isinstance(credentials, dict) else {}
        st = c.get("state") if isinstance(c.get("state"), dict) else {}
        sealed = [str(x) for x in (c.get("account"), st.get("own_username"), st.get("username")) if x]
        with self._auth_mu:
            if self._signed_out:
                raise CredentialsExpired("已在这里退出登录，请重新登录")
            epoch = self._auth_epoch
        self._sealed = [x for x in sealed if x]
        known = self._known_accounts()
        locked_acct = self._strict_locked_account()
        if locked_acct:
            known.add(locked_acct)
        if len(known) > 1:
            raise BackendError(OTHER_ACCOUNT, "config")
        cand = self._hub_link()
        cand.epoch = -1 if self._signed_out else epoch
        try:
            cand.start()
        except NativeGone as e:
            raise BackendError(e.message, "unreachable")
        except NativeError as e:
            raise BackendError(e.message, "config")
        except OSError as e:
            raise BackendError("微信组件启动不了：%s" % e, "config")
        if len(known) == 1:
            cand.expect = next(iter(known))
        try:
            r = self._call(cand, "restore", 15, lookup_name=False)
        except Exception:
            cand.close()
            raise
        raw_acct = r.get("account") or {}
        uid, uname, hub_slot = self._verify_hub_identity_and_slot(cand, raw_acct, known)
        cached = self.store.name(self._name_key(uid, ""))
        if cached and cached[1]:
            raw_acct["name"] = uname = cached[1]
        acct_preview = Account(id=uid, name=uname)
        proof = IdentityProof(
            user_id=uid,
            tenant_id="",
            account_slot=hub_slot,
            session_user_id=uid,
            bootstrapped=bool(uid and hub_slot),
            display_name=uname,
        )
        committed_h = [False]

        def take() -> Account:
            with self._auth_mu:
                if self._signed_out or self._auth_epoch != epoch:
                    cand.close()
                    raise CredentialsExpired("已在这里退出登录，请重新登录")
            with self._mu:
                if self._closed:
                    cand.close()
                    raise BackendError("扩展正在关闭", "unreachable")
                prev_link = self._native
                prev_ready = self._ready_for
                self._native = cand
                self._ready_for = None
            with self._auth_mu:
                prev_me, prev_me_name, prev_signed_out = self.me, self.me_name, self._signed_out
            try:
                adopted = self._adopt(raw_acct, hub_slot=hub_slot)
                with self._auth_mu:
                    if self._signed_out or self._auth_epoch != epoch:
                        raise CredentialsExpired("已在这里退出登录，请重新登录")
                    self._mark_ready(cand)
                self.store.put("hub_account", hub_slot)
                committed_h[0] = True
                self._after_restore()
            except Exception:
                with self._mu:
                    if self._native is cand:
                        self._native = prev_link
                    self._ready_for = prev_ready
                with self._auth_mu:
                    self.me, self.me_name, self._signed_out = prev_me, prev_me_name, prev_signed_out
                cand.close()
                raise
            if prev_link is not None and prev_link is not cand:
                try:
                    prev_link.close()
                except Exception:
                    pass
            # A nickname is presentation only. The verified account and its listener are ready without it.
            def refresh_nickname() -> None:
                name = cand._own_nickname(uid)
                with self._auth_mu, self._mu:
                    if (name and not self._closed and not self._signed_out and self._auth_epoch == epoch
                            and self.me == uid and self._native is cand and self._ready_for is cand
                            and cand.alive() and not cand.foreign):
                        self.me_name = adopted.name = name

            try:
                threading.Thread(target=refresh_nickname, name="matewechat-own-nickname", daemon=True).start()
            except RuntimeError:
                log.info("the restored account's nickname lookup could not be started")
            return adopted

        def drop() -> None:
            if committed_h[0]:
                return
            with self._mu:
                if self._native is cand:
                    self._native = None
                if self._ready_for is cand:
                    self._ready_for = None
            try:
                cand.close()
            except Exception:
                pass

        return RestoreReady(acct_preview, take=take, drop=drop, proof=proof)

    def restore(self, credentials: Dict) -> Account:
        ready = self.prepare_restore(credentials)
        try:
            return ready.take()
        except Exception:
            try:
                ready.drop()
            except Exception:
                pass
            raise

    def _after_restore(self) -> None:
        # official accounts learnt before (perhaps after the core was told "user" for them)
        self._tell_kinds({b: "bot" for b in BUSINESS})
        cb = self.on_chat_gone
        for key in self.store.keys("gone:") if cb is not None else []:
            try:
                cb(key[5:])  # groups left before: the core may not have heard (it keeps the first time it did)
            except Exception:
                log.exception("a group gone could not be handed to the core")

    def _restore_hub(self, sealed: Optional[List[str]] = None) -> Account:
        """Backward-compatible helper delegating to the unified two-phase prepare_restore()."""
        creds = {"v": 1, "hub": True, "account": sealed[0] if sealed else ""} if sealed else {}
        ready = self.prepare_restore(creds)
        try:
            return ready.take()
        except Exception:
            try:
                ready.drop()
            except Exception:
                pass
            raise

    def _adopt(self, account: dict, *, hub_slot: str = "") -> Account:
        me = str(account.get("id") or "")
        slot_val = str(hub_slot or "").strip()
        with self._auth_mu:  # strict one-way lock order: _auth_mu -> cross_db_lock -> _clean_mu -> fetcher._cv -> store._mu
            locked_acct = self._strict_locked_account()
            locked_slots = self._strict_locked_slots()
            stored_acct = self.store.get("account")
            if locked_acct and me and me != locked_acct:
                raise BackendError(
                    "当前共享数据目录已建立严格账号锁（已绑定 %s），禁止跨模式或原生模式隐式换号清库；"
                    "请换用独立数据目录或执行显式迁移" % locked_acct,
                    "config",
                )
            if slot_val and locked_slots and slot_val not in locked_slots:
                raise BackendError(
                    "当前共享数据目录已锁定槽位（%s），禁止切换到不同槽位（%s）"
                    % (",".join(sorted(locked_slots)), slot_val),
                    "config",
                )
            if self.hub_url and me and stored_acct not in ("", me):
                raise BackendError(OTHER_ACCOUNT, "config")  # never switched in place through the hub
            if me and stored_acct not in ("", me):
                # Pure native legacy directory with NO strict lock anywhere: Store.wipe() holds cross_db_lock AND
                # openmate.db BEGIN IMMEDIATE until wechat.db COMMIT completes.
                self.store.wipe()  # fail-closed before mutating owner/fetcher!
                self._auth_generation += 1
                self.store.set_active_owner(me, self._auth_generation)
                self.fetcher.set_owner(me, self._auth_generation, signed_out=False, reset=True)
                self.fetcher.clear_files()
            else:
                self._auth_generation += 1
                eff_owner = me or stored_acct
                self.store.set_active_owner(eff_owner, self._auth_generation)
                self.fetcher.set_owner(eff_owner, self._auth_generation, signed_out=False, reset=False)
            if me:
                if self.hub_url:
                    self.store.set_strict_lock(me, hub_slot=slot_val or self.store.get("hub_account"))
                self.store.put("account", me)
            self.me, self.me_name = me, str(account.get("name") or me)
        return Account(id=me, name=self.me_name)

    def logout(self) -> None:
        n = self._native
        with self._auth_mu:  # waits for a renewal being sealed now; none is sealed after this
            self._auth_epoch += 1
            self._auth_generation += 1
            self._signed_out = True
            self._state = None
            self.store.set_active_owner("", self._auth_generation)
            self.fetcher.set_owner("", self._auth_generation, signed_out=True, reset=True)
            if n is not None:
                n.epoch = -1
        self._release_qr_candidate(None, reason="logout")
        with self._mu:
            self._ready_for = None  # nothing in flight sends or reads as the account after this
            if self.hub_url and self._native is n:
                self._native = None  # the hub link closes below: a send waiting in it never goes
        if n is not None and n.alive():
            try:
                n.call("logout", timeout=12)
            except NativeError:
                pass
        if self.hub_url and n is not None:
            n.close()
        self.store.put(self._cursor_key(), "")
        self.store.put(STUCK_KEY, "")

    # ---------------------------------------------------------------- the live link

    @property
    def reports_recalls(self) -> bool:  # type: ignore[override]
        return bool(self.hub_url)

    def listen(self, on_message: OnMessage, on_link: OnLink, stop: threading.Event) -> None:
        self.listen_with_recall(on_message, on_link, stop, None)

    def listen_with_recall(self, on_message: OnMessage, on_link: OnLink, stop: threading.Event,
                           on_recalled: Optional[OnRecalled]) -> None:
        n = self._link()
        with self._mu:
            self._gen += 1
            gen = self._gen
        with self._auth_mu:
            me = self.me  # this listen's account: what it hands over is said to be its
            auth_gen = self._auth_generation
        events = n.subscribe(gen)  # this listen's own queue: an older listen never takes its events
        try:
            # through AgentWechat, with the event kept as stuck after the cursor (if any): never passed, whatever
            # listen reads the log next
            extra = {"stuck": self.store.get(STUCK_KEY) or ""} if self.hub_url else {}
            self._call(n, "listen", 10, cursor=self.store.get(self._cursor_key()), gen=gen, **extra)
        except BackendError:
            n.unsubscribe(gen)
            raise
        held = False  # a live message the core did not take: the cursor stays where it was, so it comes again
        self._media_upkeep()
        try:
            while not stop.is_set():
                if time.time() >= self._groups_check_at:  # while online too, quiet or not: every 6 hours
                    self._groups_check_at = time.time() + GROUPS_CHECK_EVERY
                    if self.me and self._groups_stale():
                        self._refresh_groups(full=True)
                    self._media_prune_due()  # local copies past their days go while online too (once a day)
                try:
                    ev = events.get(timeout=1.0)
                except Exception:
                    if self.hub_url and hasattr(n, "check_wake_idle"):
                        try:
                            n.check_wake_idle()
                        except Exception:
                            log.debug("wake idle check failed", exc_info=True)
                    continue
                if ev is None:
                    raise BackendError("微信组件退出了，正在重新连接", "unreachable")
                if ev.get("gen") != gen:
                    continue  # an older listen's last words (another account's, maybe): never ours to act on
                with self._auth_mu:
                    if auth_gen != self._auth_generation or (me and self.me and self.me != me):
                        continue  # account switched or logged out: silently drop stale events
                kind = ev.get("event")
                if kind == "message":
                    recalled_target = self._native_recall_target(ev)
                    if not self._on_event(ev, on_message, me, auth_gen=auth_gen):
                        held = True
                        if self.hub_url:
                            # the hub's stream goes on in memory: listening again from the kept cursor brings it back
                            # (kept, not handed over: it is handed over then; what came after it is caught up)
                            raise BackendError("一条微信消息没交给 Persona，正在重新连接再交一次", "unreachable")
                    elif on_recalled is not None and (ev.get("recalled") or recalled_target) and gen == self._gen and (
                            auth_gen == self._auth_generation and (not me or self.store.get("account") in ("", me))):
                        chat = str(ev.get("chat") or "")
                        mid = recalled_target or str(ev.get("id") or "")
                        if chat and mid:
                            ev_aliases = (
                                _event_alias_ids(ev)
                                if (not recalled_target or recalled_target == str(ev.get("id") or ""))
                                else []
                            )
                            raw_aliases = self.store.alias_ids_for(chat, mid, account_id=me, alias_ids=ev_aliases)
                            existing_aliases = self.store.existing_message_ids(chat, raw_aliases)
                            notify_ids: List[str] = [mid]
                            for ak in existing_aliases:
                                if ak and ak not in notify_ids:
                                    notify_ids.append(ak)
                            for nid in notify_ids:
                                try:
                                    on_recalled(chat, nid)
                                except Exception as e:
                                    log.warning("a pushed recall was not taken (%s)", type(e).__name__)
                elif kind == "recalled":
                    chat = str(ev.get("chat") or "")
                    target_mid = str(ev.get("recalled_id") or ev.get("message_id") or ev.get("target_id") or ev.get("id") or "")
                    if chat and target_mid and auth_gen == self._auth_generation and (
                            not me or self.store.get("account") in ("", me)):
                        self._handle_native_recall(chat, target_mid, ev, me, auth_gen=auth_gen)
                        if on_recalled is not None and gen == self._gen:
                            raw_aliases = self.store.alias_ids_for(chat, target_mid, account_id=me)
                            existing_aliases = self.store.existing_message_ids(chat, raw_aliases)
                            notify_ids = [target_mid]
                            for ak in existing_aliases:
                                if ak and ak not in notify_ids:
                                    notify_ids.append(ak)
                            for nid in notify_ids:
                                try:
                                    on_recalled(chat, nid)
                                except Exception as e:
                                    log.warning("a native recall was not taken (%s)", type(e).__name__)
                elif kind == "cursor":
                    if not held and auth_gen == self._auth_generation:
                        cur_val = str(ev.get("cursor") or "")
                        saved_ok = self.store.put_if_owner(
                            self._cursor_key(),
                            cur_val,
                            expected_account=me or None,
                            expected_gen=auth_gen,
                            check_db_account=False,
                        )
                        if saved_ok:
                            self._last_sync_at = time.time()
                            if self.hub_url and hasattr(n, "ack_cursor"):
                                n.ack_cursor(cur_val)
                elif kind == "stuck":  # the event that keeps failing after the cursor (or none any more)
                    self.store.put(STUCK_KEY, str(ev.get("stuck") or ""))
                elif kind == "link":
                    on_link("up" if ev.get("up") else "down",
                            "" if ev.get("up") else str(ev.get("why") or "连接断开，正在重连"))
                    if ev.get("up"):
                        self._refresh_groups(full=self._groups_stale())
                elif kind == "read":  # read on the phone or another device: handled up to then
                    self._on_read(str(ev.get("chat") or ""), int(ev.get("at") or 0))
                elif kind == "contacts":  # a contact change: a group made, joined or renamed among them
                    self._refresh_groups(full=True)
                elif kind == "removed":  # a contact or group gone from the account (a group quit on the phone)
                    rid = str(ev.get("id") or "")
                    if is_group(rid) and (ev.get("origin") == "live" or not rid.endswith("@chatroom")):
                        # live, or a WeCom group whose member list WeChat does not give: taken as it comes
                        self._group_gone(rid, "removed in WeChat")
                    elif is_group(rid):
                        # caught up after a gap: it may have been joined again since; its member list says now
                        self.store.put("member_at:" + rid, "0")
                        self._refresh_groups(full=False)
                elif kind == "auth_lost":
                    raise CredentialsExpired(EXPIRED)
        finally:
            n.unsubscribe(gen)
            if n.alive():
                try:
                    n.call("stop", timeout=5, gen=gen)
                except NativeError:
                    pass

    @staticmethod
    def _native_recall_target(ev: dict) -> str:
        if ev.get("recalled") and not ev.get("update"):
            return _extract_native_recalled_id(ev)
        if ev.get("wire_type") == 10002 or ev.get("recalled_id") or ev.get("target_id"):
            return _extract_native_recalled_id(ev)
        return ""

    def _archive_recalled_original(
        self,
        old: dict,
        pos: int,
        recalled_at: int = 0,
        *,
        me: str = "",
        auth_gen: Optional[int] = None,
    ) -> None:
        """Persist a sanitized copy of the original message into the isolated recalled_archive table."""
        if self._retention_days <= 0:
            return  # explicit 0-day retention disables recalled_archive persistence
        cid = str(old.get("chat") or "")
        mid = str(old.get("id") or "")
        if not cid or not mid or old.get("recalled"):
            return
        if old.get("type") == "SYSTEM" and str(old.get("text") or "").strip() in (
                "[撤回了一条消息]", "[Message recalled]", "[这条消息已撤回]"):
            return
        sender = str(old.get("sender") or "")
        mine = bool(old.get("mine"))
        sname = self.me_name if mine else ""
        if not mine and sender:
            cached = self.store.name(self._name_key(sender, cid))
            sname = cached[0] if cached else ""
        orig_text = str(old.get("text") or "")
        if isinstance(old.get("media"), dict):
            try:
                orig_text = wm.render(old, self.fetcher.state(mid)) or orig_text
            except Exception:
                pass
        owner = me or self.me or self.store.get("account")
        self.store.add_recalled(
            cid,
            mid,
            account_id=owner,
            sender_id=sender,
            sender_name=sname or sender,
            original_text=orig_text,
            original_type=str(old.get("type") or "TEXT"),
            original_at=int(old.get("at") or 0),
            recalled_at=int(recalled_at or time.time()),
            expected_account=me or None,
            expected_gen=auth_gen,
        )

    def _sync_tombstones_to_core(
        self,
        chat: str,
        sanitized_rows: List[Tuple[dict, int, bool]],
        fallback_mid: str,
        notice: str,
        rec_at: int,
        owner: str,
        *,
        fallback_ev: Optional[dict] = None,
    ) -> None:
        """Push EVERY sanitized alias row (synthetic + official server ID) to core, or an early tombstone if none existed."""
        to_push = [
            self._message(t_ev, t_pos, in_place_projection=True)
            for t_ev, t_pos, was_del in sanitized_rows
            if was_del
        ]
        if to_push:
            try:
                self._to_history(to_push, owner)
            except Exception:
                log.exception("the core did not take recalled WeChat message notice(s)")
            return
        if not sanitized_rows:
            base = (
                dict(fallback_ev)
                if isinstance(fallback_ev, dict)
                else {"id": fallback_mid, "chat": chat, "at": rec_at, "sender": "", "mine": False}
            )
            base["id"] = fallback_mid
            base["chat"] = chat
            tomb_ev = _tombstone_event(base, notice=notice, recalled_at=rec_at)
            tpos = int(base.get("at") or rec_at) * 1000
            try:
                self._to_history([self._message(tomb_ev, tpos, in_place_projection=True)], owner)
            except Exception:
                log.debug("could not push early recall tombstone to core", exc_info=True)

    def _handle_native_recall(
        self,
        chat: str,
        target_mid: str,
        ev: dict,
        me: str = "",
        *,
        auth_gen: Optional[int] = None,
    ) -> None:
        """Archive the original (if already present) and ALWAYS persist irreversible tombstones across ALL aliases,
        forgetting local media ONLY after (account, auth_gen) ownership is atomically verified."""
        rec_at = int(ev.get("recalled_at") or ev.get("at") or time.time())
        notice = str(ev.get("replacement_text") or ev.get("text") or "[撤回了一条消息]")
        if "撤回" not in notice:
            notice = "[撤回了一条消息]"
        owner = me or self.me or self.store.get("account")
        # Only attach event aliases when the event itself IS the target message (same-id recall);
        # never mix a separate 10002 notification's own server id into the recalled target's aliases.
        ev_id = str(ev.get("id") or "").strip()
        extra_aliases = _event_alias_ids(ev) if (ev_id == target_mid) else []
        for old, pos in self.store.messages_by_aliases(chat, target_mid, account_id=owner, alias_ids=extra_aliases):
            if str(old.get("chat") or "") == chat:
                self._archive_recalled_original(old, pos, recalled_at=rec_at, me=owner, auth_gen=auth_gen)
        accepted, sanitized_rows, all_keys = self.store.tombstone_all_messages(
            chat,
            target_mid,
            account_id=owner,
            notice=notice,
            recalled_at=rec_at,
            alias_ids=extra_aliases,
            expected_account=me or None,
            expected_gen=auth_gen,
        )
        if not accepted:
            return
        # Forget local media ONLY after (account_id, auth_gen) ownership verification succeeded.
        for ak in all_keys or [target_mid]:
            self.fetcher.forget(ak, owner=owner, auth_gen=auth_gen)
        self._sync_tombstones_to_core(chat, sanitized_rows, target_mid, notice, rec_at, owner)

    def _on_event(
        self,
        ev: dict,
        on_message: OnMessage,
        me: str = "",
        *,
        auth_gen: Optional[int] = None,
    ) -> bool:
        """Keep the message; give a live one to the core first (so a history read can't take it before /agent and
        自动代答 see it). False when the core could not take it."""
        mid, chat = str(ev.get("id") or ""), str(ev.get("chat") or "")
        raw_frame = ev.pop("_raw_frame", None)
        inline = ev.pop("inline", None)  # a voice note's SILK or a picture's thumbnail: a file, never in the database
        if not chat:
            return True
        if not isinstance(ev.get("media"), dict):
            ev.pop("media", None)
        if auth_gen is not None and auth_gen != self._auth_generation:
            return True  # stale batch from a previous account/session: silently discard
        if me and self.store.get("account") not in ("", me):
            return True  # read for another account than this store's now (signed in again meanwhile): not kept
        owner = me or self.me or self.store.get("account")
        # Native recall notification (wire_type=10002 / recalled_id) MUST ALWAYS sanitize the recalled target —
        # whether the notification's own id is empty, different from recalled_id, OR equal to recalled_id (same-id).
        native_target = self._native_recall_target(ev)
        if native_target:
            if self._retention_days > 0 and (not mid or native_target == mid):
                try:
                    frame_mid = mid or ("recall:" + native_target)
                    if isinstance(raw_frame, dict) and raw_frame.get("source"):
                        self.store.append_raw_frame(
                            str(raw_frame["source"]), chat, frame_mid, raw_frame,
                            account_id=owner, expected_account=me or None, expected_gen=auth_gen,
                        )
                    else:
                        self.store.append_raw_frame(
                            "native", chat, frame_mid, ev,
                            account_id=owner, expected_account=me or None, expected_gen=auth_gen,
                        )
                except Exception:
                    log.debug("failed to append native recall frame", exc_info=True)
            self._last_sync_at = time.time()
            self._handle_native_recall(chat, native_target, ev, me, auth_gen=auth_gen)
            if not mid or native_target == mid:
                return True
        if not mid:
            return True
        # Cold-archive whitelist-sanitized raw frame (append-only, transactional owner check + hard cap) when retention > 0.
        if self._retention_days > 0:
            try:
                if isinstance(raw_frame, dict) and raw_frame.get("source"):
                    self.store.append_raw_frame(
                        str(raw_frame["source"]), chat, mid, raw_frame,
                        account_id=owner, expected_account=me or None, expected_gen=auth_gen,
                    )
                else:
                    self.store.append_raw_frame(
                        "native", chat, mid, ev,
                        account_id=owner, expected_account=me or None, expected_gen=auth_gen,
                    )
            except Exception:
                log.debug("failed to append WeChat raw frame", exc_info=True)
        self._last_sync_at = time.time()
        aliases = _event_alias_ids(ev)
        seen = self.store.seen(mid)
        is_recall_ev = bool(ev.get("recalled")) or (
            bool(ev.get("update")) and str(ev.get("type") or "") == "SYSTEM" and "撤回" in str(ev.get("text") or "")
        )
        if is_recall_ev:
            notice = str(ev.get("text") or "[撤回了一条消息]")
            rec_at = int(ev.get("recalled_at") or ev.get("at") or time.time())
            if seen is None:
                # Early recall or alias-only recall (e.g. stored under synthetic hub-* id, recalled under server_id):
                # archive any alias-matched originals, atomically tombstone ALL alias rows, and ONLY then forget media.
                for old_a, pos_a in self.store.messages_by_aliases(chat, mid, account_id=owner, alias_ids=aliases):
                    if str(old_a.get("chat") or "") == chat:
                        self._archive_recalled_original(old_a, pos_a, recalled_at=rec_at, me=owner, auth_gen=auth_gen)
                accepted, sanitized_rows, all_keys = self.store.tombstone_all_messages(
                    chat, mid, account_id=owner, notice=notice, recalled_at=rec_at,
                    alias_ids=aliases, expected_account=me or None, expected_gen=auth_gen,
                )
                if accepted:
                    for ak in all_keys or aliases or [mid]:
                        self.fetcher.forget(ak, owner=owner, auth_gen=auth_gen)
                    self._sync_tombstones_to_core(
                        chat, sanitized_rows, mid, notice, rec_at, owner, fallback_ev=ev,
                    )
                return True
        # Check whether an early tombstone already exists under ANY equivalent ID (server_id, hub_id, hub-<hash>).
        existing_tomb = self.store.get_tombstone(chat, mid, account_id=owner, alias_ids=aliases)
        if existing_tomb is not None:
            if not is_recall_ev:
                self._archive_recalled_original(ev, int(ev.get("at") or 0) * 1000,
                                                recalled_at=existing_tomb["recalled_at"],
                                                me=owner, auth_gen=auth_gen)
            ev = _tombstone_event(ev, notice=existing_tomb["notice"], recalled_at=existing_tomb["recalled_at"])
            inline = None
            if seen is not None or ev.get("update"):
                # Complete dual-key tombstones for ALL aliases atomically when add_message() won't insert a new row.
                added_tomb = self.store.add_tombstone(
                    chat, mid, account_id=owner, notice=existing_tomb["notice"],
                    recalled_at=existing_tomb["recalled_at"], alias_ids=aliases,
                    expected_account=me or None, expected_gen=auth_gen,
                )
                if not added_tomb:
                    return True  # stale owner/generation rejected: never touch active account's media
                for ak in aliases or [mid]:
                    self.fetcher.forget(ak, owner=owner, auth_gen=auth_gen)
        if inline and isinstance(ev.get("media"), dict) and seen is None and existing_tomb is None:
            self.fetcher.keep_inline(mid, ev["media"], str(inline), owner=owner, auth_gen=auth_gen)
        if ev.get("update") and seen is None:
            return True  # a non-recall update of a message never kept here
        if seen is not None and (ev.get("hub_id") or ev.get("update")):
            self._renew(mid, ev, me, auth_gen=auth_gen)
        if seen is not None and seen[1]:
            return True  # kept already, and handed over when it was live
        if is_group(chat) and ev.get("type") != "SYSTEM":
            gone = self.store.get("gone:" + chat)
            if gone and float(ev.get("at") or 0) > float(gone or 0):
                self.store.drop("gone:" + chat)  # joined again: listed again (the core does the same)
                log.info("WeChat group %s is back (a new message)", chat)
        new_group = is_group(chat) and self.store.chat(chat) is None
        try:
            taken = self._keep_and_hand_over(ev, seen, on_message, me, auth_gen=auth_gen)
            if existing_tomb is not None and seen is None:
                # add_message() already committed both the tombstoned message row and all alias tombstones atomically;
                # now forget any local media and invalidate any spills under the newly revealed aliases.
                if self._is_active_owner(owner, auth_gen):
                    for ak in aliases or [mid]:
                        self.fetcher.forget(ak, owner=owner, auth_gen=auth_gen)
                    try:
                        from openmate_core import spill as _spill
                        for ak in aliases or [mid]:
                            _spill.invalidate_chat_spills(owner, chat, message_id=ak)
                    except Exception:
                        pass
            if taken and isinstance(ev.get("media"), dict) and not ev.get("recalled") and existing_tomb is None:
                self.fetcher.want(mid, ev["media"], owner=owner, auth_gen=auth_gen)
            return taken
        finally:
            if new_group:  # made or joined just now: kept by now, its name is read in the background
                self._refresh_groups(full=False)

    def _renew(self, mid: str, ev: dict, me: str = "", *, auth_gen: Optional[int] = None) -> None:
        """A message kept already, seen again through AgentWechat: the hub's own id it was kept without, or recall."""
        got = self.store.message(mid)
        if got is None:
            return
        old, pos = got
        owner = me or self.me or self.store.get("account")
        chat = str(old.get("chat") or ev.get("chat") or "")
        aliases = list(dict.fromkeys([*_event_alias_ids(old), *_event_alias_ids(ev)]))
        if ev.get("update"):
            is_recall = bool(ev.get("recalled")) or (
                str(ev.get("type") or "") == "SYSTEM" and "撤回" in str(ev.get("text") or "")
            )
            if is_recall:
                rec_at = int(ev.get("recalled_at") or ev.get("at") or time.time())
                notice = str(ev.get("text") or "[撤回了一条消息]")
                for old_a, pos_a in self.store.messages_by_aliases(chat, mid, account_id=owner, alias_ids=aliases):
                    if str(old_a.get("chat") or "") == chat:
                        self._archive_recalled_original(old_a, pos_a, recalled_at=rec_at, me=owner, auth_gen=auth_gen)
                accepted, sanitized_rows, all_keys = self.store.tombstone_all_messages(
                    chat, mid, account_id=owner, notice=notice, recalled_at=rec_at,
                    alias_ids=aliases, expected_account=me or None, expected_gen=auth_gen,
                )
                if not accepted:
                    return
                for ak in all_keys or aliases or [mid]:
                    self.fetcher.forget(ak, owner=owner, auth_gen=auth_gen)
                self._sync_tombstones_to_core(chat, sanitized_rows, mid, notice, rec_at, owner)
                return
        # Non-recall update or hub_id enrichment: NEVER overwrite an already-tombstoned message.
        if old.get("recalled") or self.store.get_tombstone(chat, mid, account_id=owner, alias_ids=aliases) is not None:
            return
        new = dict(old)
        if ev.get("hub_id") and not old.get("hub_id"):
            new["hub_id"] = str(ev["hub_id"])
            om = old.get("media")
            if isinstance(ev.get("media"), dict) and isinstance(om, dict) and not om.get("hub"):
                new["media"] = ev["media"]  # kept from the program: fetched through the hub from now on
                new["native_media"] = om  # and through the program again if the hub is left
        removed_media = False
        if ev.get("update"):
            new.update(type=ev.get("type") or old.get("type"), text=str(ev.get("text") or ""), quotable=False)
            if new.pop("media", None) is not None:
                removed_media = True
        if new == old:
            return
        if not self.store.replace(mid, new, expected_account=me or None, expected_gen=auth_gen):
            return
        if removed_media:
            self.fetcher.forget(mid, owner=owner, auth_gen=auth_gen)
        if ev.get("update") and (self.store.seen(mid) or (0, False))[1]:
            got_v = self.store.message_with_version(mid)
            new_ver = got_v[2] if got_v is not None else 0
            try:
                self._to_history(
                    [self._message(new, pos, in_place_projection=True, projection_version=new_ver)],
                    owner,
                )  # the core renews the text it keeps
            except Exception:
                log.exception("the core did not take a WeChat message's new text")

    def _keep_and_hand_over(
        self,
        ev: dict,
        seen,
        on_message: OnMessage,
        me: str = "",
        *,
        auth_gen: Optional[int] = None,
    ) -> bool:
        mid, chat = str(ev.get("id") or ""), str(ev.get("chat") or "")
        if seen is None and ev.get("origin") != "live":
            # caught up after a reconnect, or our own send's echo: history only, to the core too (a chat new while
            # the link was down reaches the inbox), never acted on
            new, pos = self.store.add_message(ev, expected_account=me or None, expected_gen=auth_gen)
            if new and (self.on_history is not None or self.on_history_for is not None):
                try:
                    self._to_history([self._message(ev, pos, projection_version=1)], me)
                except Exception:
                    log.exception("the core did not keep a caught-up WeChat message")
            return True
        # live now, or live once and the core did not take it then (the core's freshness rule still applies)
        # kept first (not yet handed over: history() leaves it out), so a reply right away finds what it quotes
        if seen:
            pos = seen[0]
            got_v = self.store.message_with_version(mid)
            row_ver = got_v[2] if got_v is not None else 1
        else:
            inserted, pos = self.store.add_message(ev, delivered=False, expected_account=me or None, expected_gen=auth_gen)
            if not inserted and pos == 0:
                return True  # stale owner/generation rejected atomically inside SQLite transaction
            row_ver = 1
        try:
            on_message(self._message(ev, pos, projection_version=row_ver))
        except Exception:
            log.exception("a WeChat message could not be handled; it will come again")
            return False
        self.store.mark_delivered(mid, expected_account=me or None, expected_gen=auth_gen)
        return True

    def _message(
        self,
        ev: dict,
        pos: int,
        *,
        in_place_projection: bool = False,
        projection_version: int = 0,
    ) -> Message:
        chat = str(ev.get("chat") or "")
        sender = str(ev.get("sender") or "")
        mine = bool(ev.get("mine"))
        recalled = bool(ev.get("recalled"))
        name = self.me_name if mine else ""
        if not mine and sender:
            cached = self.store.name(self._name_key(sender, chat))
            name = cached[0] if cached else ""
        text = str(ev.get("text") or "")  # as written: a command or a mark is read from the message itself
        media: List[Media] = []
        if not recalled and isinstance(ev.get("media"), dict):
            text = wm.render(ev, self.fetcher.state(str(ev.get("id") or "")))
            media = self._media_list(ev)
        return Message(
            id=str(ev.get("id")), chat_id=chat, position=pos, sender_id=sender, sender_name=name, mine=mine,
            type="SYSTEM" if recalled else str(ev.get("type") or "TEXT"),
            text=text, at=float(ev.get("at") or 0),
            parent_id="" if recalled else str(ev.get("parent") or ""),
            at_all=False if recalled else bool(ev.get("at_all")),
            at_me=False if recalled else (bool(ev.get("at_me")) and not bool(ev.get("at_all"))),
            media=media,
            blocked=recalled,
            security_state="recalled" if recalled else "normal",
            client_id="" if recalled else str(ev.get("client_id") or ""),
            in_place_projection=in_place_projection,
            tombstone_notice=text if recalled else "",
            projection_version=int(projection_version or 0),
        )

    # ---------------------------------------------------------------- reads

    def _foreign_store(self) -> bool:
        """This store holds another account than the core's (its own store's, or the one its saved sign-in names: a
        switch cut half-way, data restored in part): nothing is read from it, by any entry (history, chats, search,
        names, kinds, groups, done states, media), and nothing but a sign-in's own requests goes through a link."""
        own = self.store.get("account")
        theirs = {x for x in [self.core_account] + self._saved_ids() if x}
        if own and theirs and theirs != {own}:
            return True
        try:
            locked = self._strict_locked_account()
        except BackendError:
            return True  # fail-closed when core lock cannot be inspected
        if locked:
            if own and own != locked:
                return True
            if self.me and self.me != locked:
                return True
            if theirs and theirs != {locked}:
                return True
        return False

    def message_gone(self, chat_id: str, message_id: str) -> Optional[bool]:
        # Use the signed-in link without waiting for a link to start or holding its lock during the request.
        n = self._ready_for
        if not self.hub_url or n is None or self._closed or self._foreign_store():
            return None
        got = self.store.message(message_id)
        if got is None or got[0].get("chat") != chat_id or not got[0].get("hub_id"):
            return None
        try:
            result = n.call("message_gone", timeout=1.0, hub_id=got[0]["hub_id"], chat=chat_id)
        except NativeError:
            return None
        return result.get("gone") if n is self._ready_for and not self._closed else None

    def history(self, chat_id: str, before_position: Optional[int] = None, limit: int = 50) -> List[Message]:
        if self._foreign_store():
            return []
        # History backfill carries each row's monotonic source row_version and updates strictly in place so late
        # older history snapshots can NEVER revert newer projected text in core or alter archive seq.
        return [
            self._message(ev, pos, in_place_projection=True, projection_version=row_ver)
            for ev, pos, row_ver in self.store.messages_with_version(chat_id, before_position, limit)
        ]

    def recent_chats(self, limit: int) -> List[Chat]:
        if self._foreign_store():
            return []
        out = []
        for cid, name, members in self.store.chats(limit):
            out.append(Chat(id=cid, kind="group" if is_group(cid) else "dm", name=name,
                            peer_id="" if is_group(cid) else cid, members=members))
        return out

    def search(self, query: str, limit: int = 20) -> List[Person]:
        if self._foreign_store():
            return []
        out = []
        for cid, name in self.store.search(query.strip(), limit):
            out.append(Person(kind="group" if is_group(cid) else "user", id=cid, name=name or cid))
        return out

    def chat_info(self, chat_id: str) -> Chat:
        if self._foreign_store():
            group = is_group(chat_id)
            return Chat(id=chat_id, kind="group" if group else "dm", name="", peer_id="" if group else chat_id)
        row = self.store.chat(chat_id)
        age = time.time() - row[1] if row is not None else 0.0
        # no name yet: asked again after NAME_RETRY (not on every message); a name: renewed after NAME_TTL
        if row is None or (not row[0] and age > NAME_RETRY) or age > NAME_TTL:
            self._read_chat_name(chat_id)
            row = self.store.chat(chat_id) or ("", 0.0, 0)
        name, _, members = row
        group = is_group(chat_id)
        if not name and group:
            name = "群聊"
        # a person WeChat would not name stays nameless (shown by id): the core asks again with the next message
        return Chat(id=chat_id, kind="group" if group else "dm", name=name, peer_id="" if group else chat_id,
                    members=members)

    def _read_chat_name(self, chat_id: str) -> None:
        names = self._lookup_names([chat_id])
        name = names.get(chat_id, ("", ""))[0]
        members = 0
        if is_group(chat_id):
            members = self._roster(chat_id)[1]  # the full count, or 0 (unknown) when WeChat gave none
        if name or members:
            self.store.name_chat(chat_id, name, members)
        else:
            self.store.set_chat_name(chat_id, "")  # asked now: not again before NAME_RETRY

    def _lookup_names(self, ids: List[str], strict: bool = False) -> Dict[str, Tuple[str, str]]:
        """id → (shown name: remark or nickname, mention name: nickname) from WeChat. strict: a request that failed
        (the program not there, the network) raises instead of answering nothing (an id WeChat cannot show does not)."""
        ids = [i for i in ids if i]  # never ask WeChat about nobody (a system line has no sender)
        if not ids:
            return {}
        try:
            r = self._call(self._link(), "contacts", 20, ids=ids[:40])
        except BackendError:
            if strict:
                raise
            return {}
        if strict and any(i in ids for i in r.get("failed") or []):
            raise BackendError("没能向微信查到这个联系人，稍后再试", "unreachable")
        out = {}
        learnt: Dict[str, str] = {}
        for c in r.get("contacts") or []:
            cid = str(c.get("id") or "")
            nick = str(c.get("nickname") or "")
            out[cid] = (str(c.get("remark") or "") or nick, nick)
            if cid and not is_group(cid):
                self.store.set_name(self._name_key(cid, ""), out[cid][0], nick)
                if c.get("verify_flag") is None:
                    pass  # WeChat said nothing about what it is: whatever was known stays (still undecided)
                elif c.get("business"):
                    if cid not in BUSINESS:
                        learnt[cid] = "bot"
                    BUSINESS.add(cid)
                    PERSONS.discard(cid)
                    self.store.put("biz:" + cid, "1")
                else:
                    PERSONS.add(cid)
                    self.store.put("person:" + cid, "1")
        if learnt:
            self._tell_kinds(learnt)
        return out

    def _tell_kinds(self, kinds: Dict[str, str]) -> None:
        """What someone turned out to be, for the core (it keeps an earlier answer for good otherwise)."""
        cb = self.on_people_kinds
        if cb is None or not kinds:
            return
        try:
            cb(dict(kinds))
        except Exception:
            log.exception("kinds could not be handed to the core")

    def _group_gone(self, gid: str, why: str) -> None:
        """The account left or deleted this group: out of the lists here and in the core."""
        if self.store.get("gone:" + gid):
            return
        self.store.put("gone:" + gid, str(time.time()))
        log.info("WeChat group %s is gone (%s)", gid, why)
        cb = self.on_chat_gone
        if cb is not None:
            try:
                cb(gid)
            except Exception:
                log.exception("a group gone could not be handed to the core")

    def _check_members(self, me: str) -> None:
        """Each group's full member list, every MEMBER_EVERY: a group the account is no longer in is gone (one left
        while this was not listening, or whose removal never came). Only a full list without the account counts."""
        now = time.time()
        due = []
        for gid, _, _ in self.store.groups(5000):
            if not gid.endswith("@chatroom"):
                continue  # WeChat reads member lists of ordinary groups only
            try:
                at = float(self.store.get("member_at:" + gid) or 0)
            except ValueError:
                at = 0.0
            if now - at > MEMBER_EVERY:
                due.append((at, gid))
        due.sort()  # never read first, then the longest ago: every group's turn comes
        for _, gid in due[:MEMBER_MOST]:
            if self._closed or self.me != me:
                return
            self.store.put("member_at:" + gid, str(time.time()))
            try:
                r = self._call(self._link(), "room", 20, room_id=gid)
            except BackendError as e:
                log.info("the member list of WeChat group %s was not read: %s", gid, e.message)
            else:
                if r.get("me_in") is False:
                    self._group_gone(gid, "not in its member list")
            time.sleep(GROUP_NAME_PAUSE)

    def _roster(self, chat_id: str) -> Tuple[List[dict], int]:
        if not chat_id.endswith("@chatroom"):
            return [], 0  # a WeCom group: WeChat gives no member list for it (not asked)
        try:
            r = self._call(self._link(), "room", 20, room_id=chat_id)
        except BackendError:
            return [], 0
        members = r.get("members") or []
        for m in members:
            uid = str(m.get("id") or "")
            if not uid:
                continue
            shown = str(m.get("display") or "") or str(m.get("nickname") or "")
            if shown:
                self.store.set_name(self._name_key(uid, chat_id), shown, shown)
        return members, int(r.get("member_count") or 0)

    def group_notice(self, chat_id: str) -> Dict[str, Any]:
        """A group's announcement (群公告), read now: {"text", "editor" (id), "editor_name", "published_at" (Unix
        seconds, 0 unknown), "name" (the group's, as known here), "saved" (through AgentWechat: the copy it keeps, with
        no editor or time)}. Read only; the text is never logged."""
        if not is_group(chat_id):
            raise BackendError("这不是群的会话 id（群的以 @chatroom 结尾）", "rejected")
        r = self._call(self._link(), "group_notice", 25, room_id=chat_id)
        editor = str(r.get("editor") or "")
        try:
            at = int(r.get("published_at") or 0)
        except (TypeError, ValueError):
            at = 0
        row = self.store.chat(chat_id)
        return {"text": str(r.get("announcement") or ""), "editor": editor,
                "editor_name": self.user_name(editor, chat_id) if editor else "", "published_at": max(0, at),
                "name": (row[0] if row else "") or "", "saved": bool(r.get("saved"))}

    @staticmethod
    def _name_key(user_id: str, chat_id: Optional[str]) -> str:
        return "%s|%s" % (chat_id if chat_id and is_group(chat_id) else "", user_id)

    def user_name(self, user_id: str, chat_id: Optional[str] = None) -> str:
        if self._foreign_store():
            return ""
        if not user_id:
            return ""
        if user_id == self.me and self.me_name:
            return self.me_name
        key = self._name_key(user_id, chat_id)
        cached = self.store.name(key)
        if cached and time.time() - cached[2] < NAME_TTL:
            return cached[0]
        if chat_id and is_group(chat_id):
            self._roster(chat_id)
            cached = self.store.name(key)
            if cached:
                return cached[0]
        found = self._lookup_names([user_id]).get(user_id)
        return found[0] if found else ""

    def _mention_name(self, user_id: str, chat_id: str) -> str:
        """The name put after @ on the wire: the group nickname, else the WeChat nickname, never a private remark."""
        cached = self.store.name(self._name_key(user_id, chat_id))
        if cached is None:
            self._roster(chat_id)
            cached = self.store.name(self._name_key(user_id, chat_id))
        if cached and cached[1]:
            return cached[1]
        found = self._lookup_names([user_id]).get(user_id)
        return (found[1] if found else "") or user_id

    def people_kinds(self, user_ids: List[str]) -> Dict[str, str]:
        if self._foreign_store():
            return {}
        """Kinds as known now, asking WeChat about direct chats' undescribed accounts; a failed request answers as
        the id looks (自动代答's check never fails on one)."""
        return self._kinds(user_ids, strict=False)

    def ask_kinds(self, user_ids: List[str]) -> Dict[str, str]:
        if self._foreign_store():
            raise BackendError(OTHER_ACCOUNT, "unreachable")
        """For the archive rule: the same, but a request that failed raises (the core then waits, it does not take
        the account as asked about)."""
        return self._kinds(user_ids, strict=True)

    def _kinds(self, user_ids: List[str], strict: bool) -> Dict[str, str]:
        # a person-like id WeChat has not described yet may be an official account with an id of its own choosing
        # (腾讯科技 is qqtech): ask WeChat first, a few at a time; the rest are told later through on_people_kinds
        # only the ones with a direct chat here: an official account never joins a group, so a group member is
        # answered as its id looks, with no request (自动代答 never waits on one, nor fails with it)
        ask = [u for u in dict.fromkeys(user_ids) if u and kind_of(u) == "user" and u not in PERSONS
               and u not in BUSINESS and not u.endswith(SURE_PEOPLE) and self.store.chat(u) is not None
               ][:KINDS_LOOKUP_MOST]
        for i in range(0, len(ask), 2):
            if self._closed:
                break
            self._lookup_names(ask[i:i + 2], strict=strict)
        out = {}
        for uid in user_ids:
            k = kind_of(uid)
            if k:
                out[uid] = k
        return out

    def _on_read(self, chat: str, at: int) -> None:
        if not chat or at <= 0:
            return
        key = "read:" + chat
        try:
            before = int(self.store.get(key) or 0)
        except ValueError:
            before = 0
        if at <= before:
            return
        self.store.put(key, str(at))
        if self.on_chats_done is not None:
            try:
                self.on_chats_done({chat: float(at)})  # a hint: the core asks chat_done_states
            except Exception:
                log.exception("the core did not take a WeChat read")

    def chat_done_states(self, chat_ids: List[str]) -> Dict[str, Optional[float]]:
        if self._foreign_store():
            return {}
        """Done (its time) when the chat was read on the phone after the last message from someone else; None only
        when a read is known and a message came after it. A chat with no read seen here is left out: not knowing is
        not "not done" (a None would undo the user's own 恢复 on the WeChat page)."""
        out: Dict[str, Optional[float]] = {}
        for cid in chat_ids:
            try:
                read = int(self.store.get("read:" + cid) or 0)
            except ValueError:
                read = 0
            if not read:
                continue
            # what needs the user: in a group the last @me (a later plain line does not undo a read that covered it),
            # in a direct chat the last message from them
            last = self.store.last_incoming(cid, at_me=is_group(cid))
            if not last:
                continue
            # the same second cannot tell which came first: then it still needs the user. AgentWechat's read names
            # the last message it covered (its time, inclusive)
            covered = read > last or (bool(self.hub_url) and read == last)
            out[cid] = float(read) if covered else None
        return out

    def group_candidates(self, limit: int) -> List[Chat]:
        if self._foreign_store():
            return []
        """Every group known here: the contacts' groups and every group with a message, from the local cache."""
        out = []
        for gid, name, members in self.store.groups(limit):
            out.append(Chat(id=gid, kind="group", name=name, members=members))  # "" for an unnamed group
        return out

    def _groups_stale(self) -> bool:
        try:
            at = float(self.store.get("groups_at") or 0)
        except ValueError:
            at = 0.0
        return time.time() - at > GROUPS_EVERY

    def _refresh_groups(self, full: bool) -> None:
        """In the background, one worker at a time: read the contacts' groups (full, at most once a minute), then the
        names of the groups that have none yet. A request while it works is kept and done right after, never lost."""
        with self._groups_mu:
            if self._closed:
                return
            if self._groups_busy:
                self._groups_pending = self._groups_pending or ("full" if full else "names")
                if full:
                    self._groups_pending = "full"
                return
            self._groups_busy = True
        threading.Thread(target=self._groups_work, args=(full,), name="matewechat-groups", daemon=True).start()

    def _groups_work(self, full: bool) -> None:
        while True:
            me = self.me
            try:
                if full and time.time() - self._groups_full_at < GROUPS_SPACING:
                    time.sleep(max(0.0, GROUPS_SPACING - (time.time() - self._groups_full_at)))
                if self._closed:
                    return
                if full:
                    self._groups_full_at = time.time()
                    # the catalog goes on from where its last read stopped (not before the pause the server asked)
                    # while the server's pause is not over the catalog is left out (its stopping point kept)
                    paused = time.time() < float(self.store.get("catalog_after") or 0)
                    params: Dict[str, Any] = {"catalog": not paused}
                    if not paused:
                        params["catalog_cursor"] = self.store.get("catalog_cursor")
                    r = self._call(self._link(), "groups", 180, **params)
                    ids = [str(g) for g in r.get("groups") or [] if is_group(str(g))]
                    if self.me != me or self._closed:
                        return  # another account signed in meanwhile: these groups are not its
                    new = self.store.add_groups(ids)
                    # the group catalog names its groups: kept at once (no lookup needed for those)
                    names = r.get("names") if isinstance(r.get("names"), dict) else {}
                    for gid, name in names.items():
                        if is_group(str(gid)) and isinstance(name, str) and name.strip():
                            self.store.set_chat_name(str(gid), name.strip()[:200])
                    if not paused and r.get("catalog_read", True) and self.me == me:
                        cursor = str(r.get("catalog_cursor") or "")
                        stuck = int(self.store.get("catalog_stuck") or 0) + 1 if r.get("catalog_stuck") else 0
                        if stuck >= CATALOG_STUCK_MOST:
                            cursor, stuck = "", 0  # the same stopping point failed reads in a row: start over
                        # after a failed resume the next try waits (scheduled and event refreshes alike)
                        wait = max(float(r.get("catalog_wait") or 0), CATALOG_BACKOFF * stuck)
                        self.store.put("catalog_stuck", str(stuck))
                        self.store.put("catalog_cursor", cursor)
                        self.store.put("catalog_after", str(time.time() + wait))
                    if r.get("complete") and r.get("catalog_complete", True) and not paused:
                        self.store.put("groups_at", str(time.time()))  # both read to the end: good for GROUPS_EVERY
                    log.info("WeChat groups: %d in all (%s in the group catalog%s; contacts %s, %s), %d new here",
                             len(ids), r.get("catalog", "?"), "" if r.get("catalog_complete") else ", not all yet",
                             r.get("contacts", "?"), "all" if r.get("complete") else "not all yet", new)
                # unnamed groups, then named ones read long ago (a group renamed shows its new name in time)
                pending = self.store.unnamed_groups(time.time() - NAME_TTL, 400)
                pending += self.store.stale_named_groups(time.time() - NAME_TTL, 100)
                for i in range(0, len(pending), 2):  # two per request, as WeChat takes them
                    if self._closed or self.me != me:
                        return
                    pair = pending[i:i + 2]
                    found = self._lookup_names(pair)
                    for gid in pair:  # one WeChat would not name is tried again after NAME_TTL, the rest go on
                        self.store.set_chat_name(gid, found.get(gid, ("", ""))[0])
                    time.sleep(GROUP_NAME_PAUSE)  # gently: a person's account reading its own groups
                # direct chats kept before kinds were read: learn person / official account (once per run each)
                self._check_members(me)
                todo = self.store.unclassified_people(PERSONS | BUSINESS | self._kind_tried, 200)
                for i in range(0, len(todo), 2):
                    if self._closed or self.me != me:
                        return
                    pair = todo[i:i + 2]
                    # the ones WeChat answered for are asked; one it left out (or a failed request) next round
                    self._kind_tried.update(c for c in self._lookup_names(pair) if c in pair)
                    time.sleep(GROUP_NAME_PAUSE)
            except BackendError as e:
                log.info("WeChat groups were not read now: %s", e.message)
            except Exception:
                if not self._closed:
                    log.exception("reading the WeChat groups failed")
            with self._groups_mu:
                nxt, self._groups_pending = self._groups_pending, ""
                if not nxt or self._closed:
                    self._groups_busy = False
                    return
            full = nxt == "full"

    # ---------------------------------------------------------------- media (see media.py)

    @staticmethod
    def _media_list(ev: dict) -> List[Media]:
        """What the conversation page and the knowledge base may fetch (media(ref)): one per media message."""
        m = ev["media"]
        kind = m.get("kind")
        if kind not in wm.KINDS:
            return []
        mid = str(ev.get("id") or "")
        name = str(m.get("name") or "") if kind == "file" else ""
        out = [Media(kind=kind, ref="wx:" + mid, name=name, size=int(m.get("size") or 0) if kind == "file" else 0,
                     width=int(m.get("width") or 0), height=int(m.get("height") or 0))]
        if kind == "video" and m.get("thumb"):
            # the cover has a ref of its own: the hub keeps what a ref gave the first time, so a video's ref only
            # ever gives the video
            out.append(Media(kind="image", ref="wx:%s:cover" % mid, width=int(m.get("width") or 0),
                             height=int(m.get("height") or 0)))
        return out

    def _media_call(self, op: str, timeout: float, **params: Any) -> dict:
        n = self._link(wait=5.0)
        try:
            return n.call(op, timeout=timeout, **params)
        except NativeError as e:
            # Keep the download error kind for Fetcher. In hub mode, "expired" refers to the media.
            if e.kind == "expired" and not self.hub_url:
                raise CredentialsExpired(EXPIRED) from e
            raise

    def _media_fetched(
        self,
        mid: str,
        *,
        owner: str = "",
        auth_gen: Optional[int] = None,
    ) -> None:
        """A message's media was fetched (or could not be): snapshot (owner, auth_gen) BEFORE reading the message,
        bump monotonic local row_version atomically, and push strictly in-place so archive seq, handled marks,
        tombstones, and newer projections are NEVER disturbed or attributed to another account."""
        if self.on_projection_update is None and self.on_history is None and self.on_history_for is None:
            return
        with self._auth_mu:
            if self._signed_out:
                return
            snap_gen = self._auth_generation if auth_gen is None else int(auth_gen)
            snap_owner = str(owner or self.me or self.store.get("account") or "").strip()
            if snap_gen != self._auth_generation:
                return
            if owner and self.me and self.me != owner:
                return
        got = self.store.message_with_version(
            mid,
            expected_account=snap_owner or None,
            expected_gen=snap_gen,
        )
        if got is None:
            return
        ev, pos, row_ver = got
        chat = str(ev.get("chat") or "")
        if ev.get("recalled") or self.store.is_recalled(chat, mid, account_id=snap_owner):
            return
        if not (self.store.seen(mid) or (0, False))[1]:
            return  # not handed over yet: the hand-over reads the new text itself
        new_ver = self.store.bump_message_version(
            mid,
            row_ver,
            expected_account=snap_owner or None,
            expected_gen=snap_gen,
        )
        if new_ver is None:
            return  # concurrent account switch, recall, or newer version won the race
        if not self._is_active_owner(snap_owner, snap_gen):
            return
        msg = self._message(ev, pos, in_place_projection=True, projection_version=new_ver)
        try:
            self._to_projection([msg], snap_owner, auth_gen=snap_gen)
        except Exception:
            log.exception("the core did not take a WeChat message's new text")

    def _to_projection(
        self,
        msgs: List[Message],
        owner: str = "",
        *,
        auth_gen: Optional[int] = None,
        expected_versions: Optional[Dict[Tuple[str, str], int]] = None,
    ) -> None:
        """Deliver in-place projection / media-enrichment updates with strict (owner, auth_gen) & version guards."""
        if not self._is_active_owner(owner, auth_gen):
            return
        cb = getattr(self, "on_projection_update", None)
        if cb is not None:
            try:
                cb(msgs, owner, auth_gen=auth_gen, expected_versions=expected_versions)
            except TypeError:
                cb(msgs, owner)
        else:
            self._to_history(msgs, owner)

    def _media_of(self, ev: dict) -> Any:
        """The media description to fetch with: the hub's through the hub, the program's without it."""
        m = ev.get("media")
        if not self.hub_url and isinstance(m, dict) and m.get("hub") and isinstance(ev.get("native_media"), dict):
            return ev["native_media"]
        return m

    def _media_upkeep(self) -> None:
        """At each connect: fetches left half-done by a restart go on; local copies past their days go (once a day)."""
        with self._auth_mu:
            owner = self.me or self.store.get("account")
            auth_gen = self._auth_generation
        for mid in self.fetcher.pending():
            got = self.store.message(mid)
            if got is not None and isinstance(self._media_of(got[0]), dict):
                self.fetcher.want(mid, self._media_of(got[0]), force=True, owner=owner, auth_gen=auth_gen)
        self._media_prune_due()

    def _effective_retention_days(self, retention_days: Optional[int] = None) -> int:
        """Unified WeChat retention days: None uses configured value (default 30); explicit 0 means disabled (0 days)."""
        if retention_days is not None:
            return max(0, min(3650, int(retention_days)))
        return max(0, int(self._retention_days))

    def retention_cutoff(self, retention_days: Optional[int] = None, now: Optional[float] = None) -> float:
        """Unified cutoff timestamp enforced across pruning, list_recalled(), and reproject_messages()."""
        ts = time.time() if now is None else float(now)
        days = self._effective_retention_days(retention_days)
        if days <= 0:
            return ts + 1.0  # 0-day retention: everything is expired
        return ts - days * 86400.0

    def prune_retention(self, retention_days: Optional[int] = None, now: Optional[float] = None) -> int:
        """Prune recalled_archive and raw_frames according to unified retention days and hard caps."""
        days = self._effective_retention_days(retention_days)
        gone_rec = self.store.prune_recalled(days, now=now)
        gone_raw = self.store.prune_raw_frames(retention_days=days, now=now)
        return gone_rec + gone_raw

    def list_recalled(
        self,
        chat_id: str,
        *,
        account_id: str = "",
        caller: str = "",
        since: Optional[float] = None,
        until: Optional[float] = None,
        query: str = "",
        limit: int = 20,
        offset: int = 0,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Controlled internal read-only lookup of locally retained recalled messages.

        Security invariants:
        - NEVER exposed via generic agent_tools / matewechat_messages.
        - Requires explicit caller == 'owner_manual' (refuses 'agent', 'auto_reply', 'tool', '').
        - Enforces account binding (rejects foreign store or mismatched account_id).
        - Enforces the exact same retention cutoff as prune_retention() (0-day retention returns []).
        - Strictly bounded in-memory pagination; NEVER writes any temporary/spill file.
        """
        if str(caller or "").strip() != "owner_manual":
            raise BackendError("仅允许本人手动受控只读查看已撤回消息留底，禁止模型/Agent/自动代答调用", "forbidden")
        if self._foreign_store():
            raise BackendError(OTHER_ACCOUNT, "forbidden")
        bound = self.me or self.store.get("account") or self._strict_locked_account()
        req_acct = str(account_id or "").strip()
        if not bound:
            raise BackendError("当前未绑定微信账号，无法读取撤回留底", "forbidden")
        if req_acct and req_acct != bound:
            raise BackendError("请求账号与当前绑定微信账号不一致，已拒绝读取撤回留底", "forbidden")
        if self._retention_days <= 0:
            return []
        cutoff = self.retention_cutoff(now=now)
        return self.store.recalled_messages(
            chat_id,
            account_id=bound,
            since=since,
            until=until,
            min_recalled_at=cutoff,
            query=query,
            limit=limit,
            offset=offset,
        )

    def recalled_messages(
        self,
        chat_id: str,
        *,
        account_id: str = "",
        caller: str = "",
        since: Optional[float] = None,
        until: Optional[float] = None,
        query: str = "",
        limit: int = 20,
        offset: int = 0,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Controlled alias forwarding to list_recalled (requires explicit caller='owner_manual')."""
        return self.list_recalled(
            chat_id,
            account_id=account_id,
            caller=caller,
            since=since,
            until=until,
            query=query,
            limit=limit,
            offset=offset,
            now=now,
        )

    def reproject_messages(
        self,
        chat_id: Optional[str] = None,
        since: Optional[float] = None,
        *,
        parser: Optional[Callable[[str, dict, dict], Optional[dict]]] = None,
        push_to_core: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, int]:
        """Re-run the latest WeChat display parser over non-expired raw_frames with in-place seq preservation,
        completeness protection, per-frame error isolation, and atomic tombstone/version concurrency checks."""
        empty_stats = {
            "scanned": 0, "updated": 0, "skipped_tombstone": 0, "skipped_missing": 0,
            "skipped_lossy": 0, "skipped_race": 0, "unchanged": 0, "errors": 0,
        }
        if self._foreign_store() or self._retention_days <= 0:
            return empty_stats
        with self._auth_mu:
            owner = self.me or self.store.get("account")
            auth_gen = self._auth_generation
        cutoff = self.retention_cutoff(now=now)
        eff_since = max(float(since), cutoff) if since is not None else cutoff

        def _push(updated_ev: dict, pos: int, new_ver: int = 0) -> None:
            if not push_to_core:
                return
            if not self._is_active_owner(owner, auth_gen):
                return
            mid = str(updated_ev.get("id") or "")
            if not (self.store.seen(mid) or (0, False))[1]:
                return
            try:
                self._to_projection(
                    [self._message(updated_ev, pos, in_place_projection=True, projection_version=new_ver)],
                    owner,
                    auth_gen=auth_gen,
                )
            except Exception:
                log.exception("the core did not take a reprojected WeChat message")

        return reproject_messages(
            self.store,
            chat_id=chat_id,
            since=eff_since,
            account_id=owner,
            expected_gen=auth_gen,
            me=self.me,
            fetcher=self.fetcher,
            parser=parser,
            on_updated=_push,
        )

    def health_snapshot(self, *, probe: bool = False) -> Dict[str, Any]:
        """Return structured three-segment link health metrics + sleep/wake self-check state."""
        n = self._native
        if self.hub_url:
            if isinstance(n, HubLink):
                snap = n.health_snapshot(probe=probe)
            else:
                bound = self._bound()
                saved_cur = self.store.get("hub_cursor")
                cur_num = int(saved_cur.rpartition(":")[2]) if saved_cur.rpartition(":")[2].isdigit() else -1
                snap = {
                    "openmate_to_hub": {
                        "state": "disconnected",
                        "stream_open": False,
                        "last_event_at": 0.0,
                        "last_data_event_at": 0.0,
                        "sse_reconnects": 0,
                        "last_health_ok_at": 0.0,
                        "last_health_error": "",
                    },
                    "hub_to_wechat": {
                        "upstream_state": "unknown",
                        "cursor_current": cur_num,
                        "cursor_head": -1,
                        "cursor_lag": 0,
                        "cursor_expired": False,
                        "cursor_expired_count": 0,
                        "stuck_cursor": "",
                    },
                    "account_sync": {
                        "bound_account": bound,
                        "active_account": self.me,
                        "hub_account": self.store.get("hub_account"),
                        "consistent": bool(bound and (not self.me or self.me == bound) and not self._foreign_store()),
                        "foreign": self._foreign_store(),
                        "last_sync_at": self._last_sync_at,
                    },
                    "wake": {
                        "wake_events": 0,
                        "last_wake_at": 0.0,
                        "wake_pending": False,
                        "last_wake_check_at": 0.0,
                        "last_wake_check_ok": None,
                        "last_jump_s": 0.0,
                        "last_gap_s": 0.0,
                    },
                }
            if self._last_sync_at > float(snap["account_sync"].get("last_sync_at") or 0.0):
                snap["account_sync"]["last_sync_at"] = self._last_sync_at
            snap["mode"] = "hub"
            return snap
        alive = bool(n is not None and n.alive())
        bound = self.store.get("account") or self.me
        return {
            "mode": "native",
            "openmate_to_hub": {"state": "connected" if alive else "disconnected"},
            "hub_to_wechat": {"upstream_state": "online" if (alive and self._ready_for is n) else "unknown"},
            "account_sync": {
                "bound_account": bound,
                "active_account": self.me,
                "hub_account": "",
                "consistent": bool(bound and not self._foreign_store()),
                "foreign": self._foreign_store(),
                "last_sync_at": self._last_sync_at,
            },
            "wake": {"wake_events": 0, "wake_pending": False},
        }

    def status_lines(self, tz=None) -> List[str]:
        """Human-readable three-segment link health lines rendered inside matewechat_status."""
        if not self.hub_url:
            return []
        snap = self.health_snapshot(probe=False)
        s1 = snap["openmate_to_hub"]
        s2 = snap["hub_to_wechat"]
        s3 = snap["account_sync"]
        wk = snap["wake"]
        state_zh = {
            "connected": "已连接",
            "reconnecting": "重连中",
            "disconnected": "已断开",
            "closed": "已关闭",
        }
        up_zh = {
            "online": "在线",
            "connected": "在线",
            "reconnecting": "重连中",
            "connection_unavailable": "暂时不可用",
            "disconnected": "已断开",
            "signed_out": "未登录",
            "unknown": "未知",
        }
        ev_at = local_stamp(s1["last_event_at"], tz) if s1.get("last_event_at") else "无"
        line1 = "链路健康 [1/3 OpenMate ↔ AgentWechat]：%s，最近事件 %s，SSE 重连 %d 次" % (
            state_zh.get(s1["state"], s1["state"]),
            ev_at,
            int(s1.get("sse_reconnects") or 0),
        )
        cur_s = str(s2["cursor_current"]) if int(s2.get("cursor_current", -1)) >= 0 else "无"
        head_s = str(s2["cursor_head"]) if int(s2.get("cursor_head", -1)) >= 0 else "未知"
        cur_status = "已过期需补拉" if s2.get("cursor_expired") else "正常"
        if s2.get("stuck_cursor"):
            cur_status += "（卡在游标 %s）" % s2["stuck_cursor"]
        line2 = "链路健康 [2/3 AgentWechat ↔ 微信上游]：%s，游标积压 %d 条（当前 %s / 最新 %s），游标状态：%s" % (
            up_zh.get(s2["upstream_state"], s2["upstream_state"]),
            int(s2.get("cursor_lag") or 0),
            cur_s,
            head_s,
            cur_status,
        )
        bound = s3.get("bound_account") or "未绑定"
        slot = s3.get("hub_account") or "未知"
        bind_status = "冲突（异号锁定保护）" if s3.get("foreign") else ("已锁定一致" if s3.get("consistent") else "待确认")
        sync_at = local_stamp(s3["last_sync_at"], tz) if s3.get("last_sync_at") else "无"
        line3 = "链路健康 [3/3 账号绑定与同步]：账号 %s（槽位 %s，%s），最后同步 %s" % (
            bound, slot, bind_status, sync_at,
        )
        out = [line1, line2, line3]
        if wk.get("wake_events") or wk.get("wake_pending"):
            w_at = local_stamp(wk["last_wake_at"], tz) if wk.get("last_wake_at") else "未知"
            w_state = "待自检" if wk.get("wake_pending") else (
                "探活通过" if wk.get("last_wake_check_ok") is True else (
                    "探活失败" if wk.get("last_wake_check_ok") is False else "未执行"
                )
            )
            out.append("休眠唤醒自检：检测 %d 次，最近唤醒 %s，状态：%s" % (
                int(wk.get("wake_events") or 0), w_at, w_state,
            ))
        return out

    def _retention_prune_due(self) -> None:
        now = time.time()
        if now - self._retention_pruned_at >= RETENTION_PRUNE_EVERY:
            self._retention_pruned_at = now
            try:
                self.prune_retention(now=now)
            except Exception:
                log.debug("WeChat periodic retention prune deferred", exc_info=True)

    def _media_prune_due(self) -> None:
        self._retention_prune_due()
        if time.time() - self._pruned_at > 86400:
            self._pruned_at = time.time()
            for mid in self.fetcher.prune():
                self._media_fetched(mid)

    def fetch_media(self, mid: str, again: bool = False, wait: float = 200.0) -> Tuple[dict, Optional[dict], str]:
        """(the kept event, the fetch state, the message's text) of a message, fetching its media first when that has
        not been done (or again). BackendError(not_found) for a message not kept here."""
        if self._foreign_store():
            raise BackendError(OTHER_ACCOUNT, "not_found")
        with self._auth_mu:
            snap_owner = self.me or self.store.get("account")
            snap_gen = self._auth_generation
        got = self.store.message_with_version(mid, expected_account=snap_owner or None, expected_gen=snap_gen)
        if got is None:
            raise BackendError("这里没有这条微信消息：%s" % mid, "not_found")
        ev, pos, _ = got
        chat = str(ev.get("chat") or "")
        if ev.get("recalled") or self.store.is_recalled(chat, mid, account_id=snap_owner):
            return ev, None, self._message(ev, pos).text
        m = self._media_of(ev)
        if isinstance(m, dict) and m.get("kind") in wm.KINDS:
            st = self.fetcher.state(mid)
            if st is None or again or st["state"] == "pending" or st.get("missing_files"):
                self.fetcher.want(mid, m, force=again, owner=snap_owner, auth_gen=snap_gen)
                self.fetcher.wait(mid, wait)
        return ev, self.fetcher.state(mid), self._message(ev, pos).text

    def media(self, ref: str, max_bytes: int) -> Tuple[str, bytes]:
        """The fetched file of a media message ("wx:<message id>"): the picture (or the video's cover), the voice note
        as WAV, the file."""
        if not ref.startswith("wx:"):
            raise BackendError("没有这个附件", "not_found")
        mid, _, part = ref[3:].partition(":")
        ev, st, _ = self.fetch_media(mid, wait=120.0)
        files = (st or {}).get("files") or {}
        kind = str(((ev or {}).get("media") or {}).get("kind") or "")
        # each ref always gives the same thing: a video's the video, its cover ref the cover
        keys = ("cover",) if part == "cover" else {"video": ("video",), "voice": ("audio",), "file": ("file",),
                                                   "image": ("image",)}.get(kind, ("image", "audio", "file"))
        path = next((files[k] for k in keys if isinstance(files.get(k), str)), "")
        if not path or not os.path.isfile(path):
            raise BackendError((st or {}).get("note") or "这条消息的附件没有下载到", "not_found")
        size = os.path.getsize(path)
        if size > max_bytes:
            raise BackendError("附件超过 %d MB" % (max_bytes >> 20), "too_large")
        with open(path, "rb") as f:
            return wm.mime_of(path), f.read()

    # ---------------------------------------------------------------- writes

    def react(self, chat_id: str, message_id: str, reaction: str) -> Optional[str]:
        """The request was taken: the ack line, quoting the request, as the account (no @: the answer will @ them);
        its message id. Only the configured line, once per request; any other "reaction" (a Feishu code such as DONE,
        or a done reaction set to the same words) is not a WeChat message."""
        if not self.ack_text or reaction.strip() != self.ack_text:
            return None
        key = "acked:%s:%s" % (chat_id, message_id)
        if self.store.get(key):
            return None
        self.store.put(key, "1")
        return self.send(chat_id, self.ack_text, reply_to=message_id, mention=False, notice=True)

    def unreact(self, chat_id: str, message_id: str, reaction: str) -> None:
        """There is no reaction to remove. The core calls recall on the ack message if the request was recalled."""

    def recall(self, chat_id: str, message_id: str) -> None:
        if not self.hub_url:
            raise BackendError("原生模式不支持撤回微信消息", "unsupported")
        with self._auth_mu:
            if self._closed or self._signed_out:
                raise BackendError("AgentWechat 的微信号还没确认", "unreachable")
            got = self.store.message(message_id)
            ev = got[0] if got else {}
            hub_id, server_id = ev.get("hub_id"), ev.get("id", "")
            # Messages without a WeChat server ID are kept under a synthetic ID.
            if (not self.me or self._foreign_store() or ev.get("chat") != chat_id or not ev.get("mine")
                    or ev.get("sender") != self.me
                    or not re.fullmatch(r"[1-9][0-9]{0,19}", server_id) or int(server_id) > 2**64 - 1):
                raise BackendError("找不到这条自己发出的微信消息", "not_found")
            if time.time() - int(ev.get("at") or 0) > 120:
                raise BackendError("消息已超过微信的两分钟撤回时限", "too_old")
            n = self._ready_for
        # Use the signed-in link so a recall never waits for a reconnect.
        if n is None or n is not self._ready_for:
            raise BackendError("AgentWechat 的微信号还没确认", "unreachable")
        try:
            # The hub's id can still be missing right after the send (its echo brings it): the hub finds it then.
            n.call("recall", timeout=3.0, chat=chat_id, hub_id=str(hub_id or ""), server_id=server_id)
        except NativeGone as e:
            raise BackendError(e.message, "unreachable") from e
        except NativeError as e:
            kind = {"input": "rejected", "error": "failed", "hub_signed_out": "expired"}.get(e.kind, e.kind)
            raise BackendError(e.message, kind) from e

    def _check_expected_user(self, expected_user: str) -> None:
        exp = str(expected_user or "").strip()
        if not exp:
            return
        cur = self.me or self._bound()
        if cur and cur != exp:
            raise SendRejected("目标账号与当前已锁定微信号不一致，没有发送", status=409, code="ACCOUNT_MISMATCH")

    def send(self, chat_id: str, text: str, reply_to: Optional[str] = None, root: Optional[str] = None,
             to_chat: bool = False, mention: bool = True, notice: bool = False, *,
             client_id: str = "", expected_user: str = "", expected_tenant: str = "",
             before_send: Optional[Callable[[], None]] = None) -> str:
        """Text as the account into chat_id (root names no other chat on WeChat). reply_to is quoted; in a group, its
        sender is @-ed too when it is someone else (unless mention is False). Only a send that surely did not go out
        raises SendRejected."""
        if not text.strip():
            raise SendRejected("消息内容是空的")
        if self._login_in_progress:
            raise SendRejected("正在进行微信扫码登录，暂禁发送消息", status=409, code="LOGIN_IN_PROGRESS")
        with self._auth_mu:
            epoch, me = self._auth_epoch, self.me  # the sign-in this send belongs to
            self._check_expected_user(expected_user)
        idem_key = ("om-" + str(client_id).strip()) if str(client_id or "").strip() else ("om-" + uuid.uuid4().hex)
        params: Dict[str, Any] = {"chat": chat_id, "text": text, "key": idem_key}
        if self.hub_url:
            if before_send is not None:
                params["before_send"] = before_send
        else:
            eff_exp = str(expected_user or me or "").strip()
            if eff_exp:
                params["expected_user"] = eff_exp
        got = self.store.message(reply_to) if reply_to else None
        if got is not None and got[0].get("chat") == chat_id:
            ev = got[0]
            sender = str(ev.get("sender") or "")
            mine = bool(ev.get("mine")) or sender == self.me
            name = ""
            if is_group(chat_id) and sender and not mine:
                name = self._mention_name(sender, chat_id)  # their group nickname, shown in the quote too
                if mention and (chat_id.endswith("@chatroom") or (not ev.get("quotable") and not self.hub_url)):
                    params["mentions"] = [{"id": sender, "name": name}]  # answering someone in a group: @ them
            wecom_hub = bool(self.hub_url) and is_group(chat_id) and not chat_id.endswith("@chatroom")
            if ev.get("quotable") and not wecom_hub:  # a text message: quoted (anything else gets the plain answer)
                params["quote"] = {"server_id": str(ev.get("id")), "sender": sender, "outgoing": mine,
                                   "display_name": name or (self.me_name if mine else sender),
                                   "content": str(ev.get("content") or ""), "created_at": int(ev.get("at") or 0),
                                   "msgsource": str(ev.get("msgsource") or "")}
                if ev.get("hub_id"):
                    params["quote"]["hub_id"] = str(ev["hub_id"])  # AgentWechat quotes by its own id too
                if ev.get("envelope"):
                    params["quote"]["envelope"] = True
        try:
            n = self._link()
        except BackendError as e:
            log.info("a send was refused before it went out (link_not_ready %s)", e.kind)
            raise SendRejected("微信组件没准备好，没有发送：%s" % e.message)
        if self._login_in_progress:
            raise SendRejected("正在进行微信扫码登录，暂禁发送消息", status=409, code="LOGIN_IN_PROGRESS")
        if self._ready_for is not n:
            # Both Hub and Native sessions MUST be formally verified and adopted before any message may go out.
            log.info("a send was refused before it went out (account_not_confirmed)")
            raise SendRejected(
                "AgentWechat 的微信号还没确认，没有发送" if self.hub_url else "微信原生登录会话未就绪或已失效，没有发送"
            )
        unsure = ""
        with self._auth_mu:
            if self._signed_out or self._auth_epoch != epoch or self.me != me:
                log.info("a send was refused before it went out (sign_in_changed)")
                raise SendRejected("登录状态变了（退出或换了账号），没有发送")
            if self.hub_url:  # kept before it goes, in this account's store: an echo after a crash is still ours
                unsure = "hub_unsure:" + params["key"]
                self.store.put(unsure, json.dumps({"chat": chat_id, "at": time.time(), "kind": "text"},
                                                  ensure_ascii=False))
        try:
            if not self.hub_url and before_send is not None:
                before_send()  # the Python callback cannot cross the native process's JSON protocol
            r = n.call("send", timeout=SEND_WAIT, **params)
        except SendRejected:
            if unsure:
                self.store.drop(unsure)
            raise
        except NativeGone as e:
            raise UncertainWriteError("发送结果不确定（%s），不会自动重发" % e.message, code="HUB_GONE")
        except NativeError as e:
            if e.kind in ("config", "input", "unsupported", "hub_signed_out", "expired", "signed_out"):
                if unsure:
                    self.store.drop(unsure)
                log.info("a send was refused before it went out (%s)", e.kind)
                raise SendRejected("没有发送：%s" % e.message)  # refused before anything was transmitted
            raise UncertainWriteError("发送结果不确定（%s），不会自动重发" % e.message, code=str(e.kind or "NATIVE_ERR").upper())
        status = r.get("status")
        http_st = int(r.get("http_status") or 0)
        definite_http = http_st in (0, 400, 401, 403, 404, 405, 409, 410, 413, 415, 422)
        if unsure and status in ("rejected", "not_sent") and definite_http:
            self.store.drop(unsure)  # surely not sent
        if status == "sent":
            mid = str(r.get("message_id") or "")
            with self._auth_mu:  # checked and kept in one go: a sign-out or account switch waits for it
                if self._signed_out or self._auth_epoch != epoch or self.me != me:
                    log.info("a WeChat send went out as the account signed in before: not kept under this one")
                    return mid
                cur_gen = self._auth_generation
                try:
                    self._keep_own_send(chat_id, mid, text, params, int(r.get("created_at") or 0), notice,
                                        str(r.get("hub_id") or ""), quoted=r.get("quoted", True) is not False,
                                        mentioned=r.get("mentioned", True) is not False, me=me, auth_gen=cur_gen)
                    if unsure and mid:
                        self.store.drop(unsure)  # kept by its id now: its echo is told by that
                except Exception:
                    log.exception("a sent WeChat message could not be kept here (it went out)")
            return mid
        if status in ("rejected", "not_sent") and definite_http:
            raise SendRejected(str(r.get("message") or "微信没有接受这条消息"), status=http_st)
        raise UncertainWriteError(
            "发送结果不确定：%s；不会自动重发" % (r.get("message") or "微信没有确认"),
            status=http_st,
            code=str(r.get("code") or ("HTTP_%d" % http_st if http_st else "UNCERTAIN")),
        )

    @property
    def can_send_images(self) -> bool:
        """Through AgentWechat only, for now (it stages and sends pictures itself; the program has no picture send)."""
        return bool(self.hub_url)

    def send_image(self, chat_id: str, path: str, *,
                   client_id: str = "", expected_user: str = "", expected_tenant: str = "") -> str:
        """The picture at path (checked by the core) into chat_id as the account, through AgentWechat. Its echo comes
        back from the hub as a send of ours (history). Only a send that surely did not go out raises SendRejected."""
        if not self.hub_url:
            raise SendRejected("微信现在不能发图片（只有通过 AgentWechat 时可以）")
        with self._auth_mu:
            epoch, me = self._auth_epoch, self.me  # the sign-in this send belongs to
            self._check_expected_user(expected_user)
        key = ("om-" + str(client_id).strip()) if str(client_id or "").strip() else ("om-" + uuid.uuid4().hex)
        try:
            n = self._link()
        except BackendError as e:
            raise SendRejected("微信组件没准备好，没有发送：%s" % e.message)
        if self._ready_for is not n:
            raise SendRejected("AgentWechat 的微信号还没确认，没有发送")
        unsure = "hub_unsure:" + key
        with self._auth_mu:
            if self._signed_out or self._auth_epoch != epoch or self.me != me:
                raise SendRejected("登录状态变了（退出或换了账号），没有发送")
            # kept before it goes, in this account's store: an echo after a crash is still ours
            self.store.put(unsure, json.dumps({"chat": chat_id, "at": time.time(), "kind": "image"},
                                              ensure_ascii=False))
        try:
            r = n.call("send_image", timeout=IMAGE_SEND_WAIT, chat=chat_id, path=path, key=key)
        except NativeGone as e:
            raise UncertainWriteError("图片发送结果不确定（%s），不会自动重发" % e.message, code="HUB_GONE")
        except NativeError as e:
            if e.kind in ("config", "input", "unsupported", "hub_signed_out", "expired", "signed_out"):
                self.store.drop(unsure)
                raise SendRejected("没有发送：%s" % e.message)
            raise UncertainWriteError("图片发送结果不确定（%s），不会自动重发" % e.message, code=str(e.kind or "NATIVE_ERR").upper())
        status = r.get("status")
        http_st = int(r.get("http_status") or 0)
        definite_http = http_st in (0, 400, 401, 403, 404, 405, 409, 410, 413, 415, 422)
        if status in ("rejected", "not_sent") and definite_http:
            self.store.drop(unsure)
            raise SendRejected(str(r.get("message") or "微信没有接受这张图片"), status=http_st)
        if status == "sent":
            mid = str(r.get("message_id") or "")
            if mid:
                # known by its id from now on, on disk too (its echo may come after a reconnect or a restart): the
                # record names the id instead of a key to ask about, and goes after a while
                self.store.put(unsure, json.dumps({"chat": chat_id, "at": time.time(), "server": mid},
                                                  ensure_ascii=False))
            return mid
        raise UncertainWriteError(
            "图片发送结果不确定：%s；不会自动重发" % (r.get("message") or "微信没有确认"),
            status=http_st,
            code=str(r.get("code") or ("HTTP_%d" % http_st if http_st else "UNCERTAIN")),
        )

    def _keep_own_send(self, chat_id: str, mid: str, text: str, params: Dict[str, Any], sent_at: int = 0,
                       notice: bool = False, hub_id: str = "", quoted: bool = True, mentioned: bool = True,
                       me: Optional[str] = None, auth_gen: Optional[int] = None) -> None:
        """WeChat does not echo this device's sends back: keep the sent message, and give it to the core as history
        (the inbox sees the reply, the conversation page and the knowledge base have it). Never acted on."""
        if not mid:
            return
        names = [m.get("name") for m in params.get("mentions") or [] if m.get("name")] if mentioned else []
        shown = "".join("@%s\u2005" % n for n in names) + text
        owner = self.me if me is None else me
        ev = {"event": "message", "origin": "local_send", "id": mid, "chat": chat_id, "group": is_group(chat_id),
              # the ack line ("处理中") is a notice: shown in the chat, never an answer (the 需要我 it was for stays
              # until a real one) and never archived
              "sender": owner, "mine": True, "type": "SYSTEM" if notice else "TEXT",
              "text": shown,
              "at": sent_at or int(time.time()),
              "parent": str((params.get("quote") or {}).get("server_id") or "") if quoted else "",
              # plain text can be quoted as such; a quote reply went out as WeChat's quote message, not as text
              "quotable": not (params.get("quote") and quoted), "content": shown, "msgsource": ""}
        if notice:
            ev["local_notice"] = True
        if hub_id:
            ev["hub_id"] = hub_id
        new, pos = self.store.add_message(ev, expected_account=owner or None, expected_gen=auth_gen)
        if not new and notice:
            # its echo came first (through AgentWechat) and was kept as text: the notice it is
            got = self.store.message(mid)
            if got is not None and (got[0].get("type") != "SYSTEM" or not got[0].get("local_notice")):
                self.store.replace(
                    mid, dict(got[0], type="SYSTEM", local_notice=True),
                    expected_account=owner or None, expected_gen=auth_gen,
                )
        if new and self.on_history is not None:
            msg = self._message(ev, pos)
            threading.Thread(target=self._history_to_core, args=([msg], owner), name="matewechat-own-send",
                             daemon=True).start()

    def _history_to_core(self, msgs: List[Message], owner: str = "") -> None:
        try:
            self._to_history(msgs, owner)
        except Exception:
            log.exception("the core did not keep a sent WeChat message")

    def _to_history(self, msgs: List[Message], owner: str = "") -> None:
        """History for the core, said whose (the core drops it when another account is signed in by then)."""
        cb = self.on_history_for
        if cb is not None and owner:
            cb(msgs, owner)
        elif self.on_history is not None:
            self.on_history(msgs)

    def create_chat(self, user_id: str, *, client_id: str = "", expected_user: str = "",
                    expected_tenant: str = "") -> str:
        self._check_expected_user(expected_user)
        if not user_id or is_group(user_id):
            raise BackendError("不是一个微信用户", "not_found")
        return user_id  # a direct chat's id is the person's id
