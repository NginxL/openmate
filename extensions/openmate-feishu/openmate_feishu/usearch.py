"""Feishu's own search (usearch.UniversalSearchRequest, gateway command 11021) over messages and cloud documents,
and the read-state answers: pure request builders and answer readers, no network.

The request and answer shapes are Feishu's private ones, which a reading of the protocol cannot rebuild exactly, so
this module takes them from the larkx extension (nwverse/persona-extensions extensions/larkx/src/larkx_persona/feed.py
at e28576d41a, PR #2129; the message search came with 6e6fcc725e, PR #2126): build_message_search_request,
parse_message_search_response, build_doc_search_request, parse_doc_search_response, parse_read_state_response and the
cursor helpers below are that code, renamed and trimmed (no feed-card parsing, no recall errors). Every request is
checked against LarkAgentX's own descriptors in tests/test_smoke_larkx.py."""

from __future__ import annotations

import base64
import json
import re
import secrets
import string
from typing import Any, Dict, Optional

_HIGHLIGHT_TAG = re.compile(r"</?(?:em|h|b|mark|span)\b[^>]*>", re.IGNORECASE)
_SESSION_CHARS = string.ascii_lowercase + string.digits
_CURSOR_PREFIX = "us1."
ENTITY_MESSAGE = 5
ENTITY_DOC = 7
ENTITY_WIKI = 8
_DOC_TYPES = [1, 2, 5, 8, 4, 3, 11, 12, 9]
_WIKI_TYPES = [1, 2, 5, 8, 4, 3, 11, 12]
_DOC_TYPE_NAMES = {1: "doc", 2: "sheet", 3: "bitable", 4: "mindnote", 5: "file", 8: "docx", 9: "folder",
                   11: "slides", 12: "wiki", 22: "docx"}
_DOC_URL_RE = re.compile(r"https?://[A-Za-z0-9.-]+/(docx|docs|wiki|sheets|base|slides|mindnotes|file)/"
                         r"([A-Za-z0-9_-]{6,64})", re.IGNORECASE)
_TIME_UNIT_MAP = {"DAY": 1, "WEEK": 2, "MONTH": 3, "YEAR": 4}
_HAS_MORE_MAP = {"UNKNOWN": 0, "NO_MORE": 1, "HAS_MORE": 2, "NEED_COLD_DATA": 3, "COLD_DATA_HAS_MORE": 4}
PAGE_MOST = 50


def _int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if s and (s.isdecimal() or (s[0] == "-" and s[1:].isdecimal())):
            return int(s)
    return default


def _seconds(value: Any) -> float:
    """A time the answer gives in seconds or milliseconds, as Unix seconds (0.0 when none)."""
    n = _int(value)
    if n <= 0:
        return 0.0
    return n / 1000.0 if n > 1e12 else float(n)


def _enum_int(value: Any, names: Optional[Dict[str, int]] = None) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        s = value.strip()
        if s.isdecimal():
            return int(s)
        if names and s.upper() in names:
            return names[s.upper()]
    return 0


def strip_highlight(value: Any) -> str:
    return _HIGHLIGHT_TAG.sub("", str(value or "")).strip()


def _new_session() -> str:
    return "".join(secrets.choice(_SESSION_CHARS) for _ in range(10))


def _encode_cursor(session: str, seq: int, token: str, storage: Any = None) -> str:
    state: list = [session, int(seq)]
    if isinstance(storage, dict) and storage:
        cleaned: Dict[str, Any] = {}
        if "isNeedColdData" in storage:
            cleaned["isNeedColdData"] = bool(storage["isNeedColdData"])
        if "timeSize" in storage:
            cleaned["timeSize"] = _int(storage["timeSize"])
        if "timeUnit" in storage:
            unit = _enum_int(storage["timeUnit"], _TIME_UNIT_MAP)
            if unit > 0:
                cleaned["timeUnit"] = unit
        if storage.get("timeText"):
            cleaned["timeText"] = str(storage["timeText"])
        if "hasMoreInfo" in storage:
            cleaned["hasMoreInfo"] = _enum_int(storage["hasMoreInfo"], _HAS_MORE_MAP)
        if cleaned:
            state.append(cleaned)
    head = base64.urlsafe_b64encode(json.dumps(state, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    return "%s%s.%s" % (_CURSOR_PREFIX, head, token)


def _decode_cursor(cursor: str) -> Dict[str, Any]:
    if isinstance(cursor, str) and cursor.startswith(_CURSOR_PREFIX):
        dot = cursor.find(".", len(_CURSOR_PREFIX))
        if len(_CURSOR_PREFIX) < dot < len(cursor) - 1:
            head = cursor[len(_CURSOR_PREFIX):dot]
            try:
                state = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)).decode("utf-8"))
            except Exception:
                state = None
            if (isinstance(state, list) and len(state) >= 2 and isinstance(state[0], str)
                    and type(state[1]) is int):
                out: Dict[str, Any] = {"searchSession": state[0], "sessionSeqId": state[1] + 1,
                                       "paginationToken": cursor[dot + 1:]}
                if len(state) >= 3 and isinstance(state[2], dict):
                    out["storageInfo"] = state[2]
                return out
    out = {"searchSession": _new_session(), "sessionSeqId": 10}
    if cursor:
        out["paginationToken"] = str(cursor)
    return out


def _next_cursor(header: dict, req_header: Optional[dict]) -> str:
    token = str(header.get("paginationToken") or "").strip()
    if not (header.get("hasMore") and token):
        return ""
    session = str((req_header or {}).get("searchSession") or header.get("searchSession") or _new_session())
    seq = _int((req_header or {}).get("sessionSeqId") or header.get("sessionSeqId") or 10)
    return _encode_cursor(session, seq, token, header.get("storageInfo"))


def _header(query: str, limit: int, cursor: str, context: dict, extra: dict, locale: str) -> dict:
    paging = _decode_cursor(cursor)
    header = {"searchSession": paging["searchSession"], "sessionSeqId": paging["sessionSeqId"],
              "query": str(query or ""), "locale": locale, "pageSize": max(1, min(int(limit or 20), PAGE_MOST)),
              "searchContext": context, "extraParam": extra}
    if paging.get("paginationToken"):
        header["paginationToken"] = paging["paginationToken"]
    if paging.get("storageInfo"):
        header["storageInfo"] = paging["storageInfo"]
    return header


def build_message_search_request(query: str = "", *, limit: int = 20, locale: str = "zh_CN", chat: str = "",
                                 sender: str = "", at_user: str = "", since: float = 0, until: float = 0,
                                 cursor: str = "", all_history: bool = False) -> dict:
    """usearch.UniversalSearchRequest for SEARCH_MESSAGES (keyword, one chat, one sender, the lines that @ a user,
    a time range; all_history: from the very start, cold storage included)."""
    common: Dict[str, Any] = {"enableExtendedSearch": True, "includeOuterTenant": True, "useExtendedSearchV2": True}
    if chat:
        common["chatId"] = str(chat)
    flt: Dict[str, Any] = {}
    start, end = _int(since), _int(until)
    if start <= 0 and all_history:
        start = 1
    if start > 0 or end > 0:
        flt["timeRange"] = dict(({"startTime": start} if start > 0 else {}), **({"endTime": end} if end > 0 else {}))
    if chat:
        flt["chatIds"] = [str(chat)]
    if sender:
        flt["creatorIds"] = [str(sender)]
    if at_user:
        flt["includeAtUserIds"] = [str(at_user)]
    context = {"tagName": "SEARCH_MESSAGES", "commonFilter": common,
               "entityItems": [{"type": ENTITY_MESSAGE, "filter": {"messageFilter": flt},
                                "selector": {"messageSelector": {"isAggregated": False, "needColdHotMode": True}}}]}
    return {"header": _header(query, limit, cursor, context, {"enableMessageAttachment": True}, locale)}


def parse_message_search_response(resp: Any, req_header: Optional[dict] = None, *, chat: str = "") -> dict:
    """{"hits": [{id, chat, chat_name, sender, sender_name, position, at, text}], "next", "more"}. In one chat the
    answer's title is the sender's name, across chats the chat's."""
    if not isinstance(resp, dict):
        return {"hits": [], "next": "", "more": False}
    header = resp.get("header") if isinstance(resp.get("header"), dict) else {}
    hits = []
    for item in resp.get("results") or []:
        if not isinstance(item, dict) or _enum_int(item.get("type"), {"MESSAGE": 5}) != ENTITY_MESSAGE:
            continue
        rm = item.get("resultMeta") if isinstance(item.get("resultMeta"), dict) else {}
        meta = rm.get("messageMeta") if isinstance(rm.get("messageMeta"), dict) else {}
        chat_id = str(meta.get("chatId") or "").strip()
        mid = str(meta.get("id") or item.get("id") or "").strip()
        if not mid or not chat_id or (chat and chat_id != str(chat)):
            continue
        title = strip_highlight(item.get("titleHighlighted"))
        hits.append({"id": mid, "chat": chat_id, "chat_name": "" if chat else title,
                     "sender": str(meta.get("fromId") or "").strip(), "sender_name": title if chat else "",
                     "position": _int(meta.get("position")), "at": _seconds(meta.get("createTime")),
                     "text": strip_highlight(item.get("summaryHighlighted")), "dm": bool(meta.get("isP2pChat"))})
    nxt = _next_cursor(header, req_header)
    return {"hits": hits, "next": nxt, "more": bool(nxt)}


def doc_token(url: str) -> str:
    m = _DOC_URL_RE.search(str(url or ""))
    return m.group(2) if m else ""


def build_doc_search_request(query: str = "", *, limit: int = 20, locale: str = "zh_CN", cursor: str = "") -> dict:
    """usearch.UniversalSearchRequest for SEARCH_DOC: cloud documents and wiki pages."""
    shared = {"crossLanguage": False, "onlyTitle": False, "sortType": 1}
    context = {"tagName": "SEARCH_DOC",
               "commonFilter": {"enableExtendedSearch": True, "includeOuterTenant": True, "useExtendedSearchV2": True},
               "entityItems": [
                   {"type": ENTITY_DOC, "filter": {"docFilter": dict(shared, type=list(_DOC_TYPES), onlyComment=False)}},
                   {"type": ENTITY_WIKI, "filter": {"wikiFilter": dict(shared, type=list(_WIKI_TYPES),
                                                                       onlyComment=False)}}]}
    return {"header": _header(query, limit, cursor, context, {"enableFolder": True, "needShowPath": True}, locale)}


def parse_doc_search_response(resp: Any, req_header: Optional[dict] = None) -> dict:
    """{"hits": [{token, kind, doc_type, title, url, owner_id, owner_name, edit_user_name, space_name, update_at,
    last_open_at, snippet}], "next", "more"}, each document once."""
    if not isinstance(resp, dict):
        return {"hits": [], "next": "", "more": False}
    header = resp.get("header") if isinstance(resp.get("header"), dict) else {}
    hits, seen = [], set()
    for item in resp.get("results") or []:
        if not isinstance(item, dict):
            continue
        etype = _enum_int(item.get("type"), {"DOC": ENTITY_DOC, "WIKI": ENTITY_WIKI})
        if etype not in (ENTITY_DOC, ENTITY_WIKI):
            continue
        rm = item.get("resultMeta") if isinstance(item.get("resultMeta"), dict) else {}
        meta = (rm.get("wikiMeta") if etype == ENTITY_WIKI else rm.get("docMeta")) or {}
        meta = meta if isinstance(meta, dict) else {}
        url = str(meta.get("url") or meta.get("docUrl") or "").strip()
        token = str(meta.get("wikiToken") or meta.get("token") or meta.get("id") or item.get("id") or "").strip()
        token = token or doc_token(url)
        if not token or token in seen:
            continue
        seen.add(token)
        hits.append({
            "token": token, "kind": "wiki" if etype == ENTITY_WIKI else "doc",
            "doc_type": _DOC_TYPE_NAMES.get(_enum_int(meta.get("type")), "wiki" if etype == ENTITY_WIKI else "doc"),
            "title": strip_highlight(item.get("titleHighlighted")) or token, "url": url,
            "owner_id": str(meta.get("ownerId") or "").strip(), "owner_name": str(meta.get("ownerName") or "").strip(),
            "edit_user_name": str(meta.get("editUserName") or "").strip(),
            "space_name": str(meta.get("spaceName") or "").strip(),
            "update_at": _seconds(meta.get("updateTime") or meta.get("editTime") or meta.get("createTime")),
            "last_open_at": _seconds(meta.get("lastOpenTime")),
            "snippet": strip_highlight(item.get("summaryHighlighted")),
        })
    nxt = _next_cursor(header, req_header)
    return {"hits": hits, "next": nxt, "more": bool(nxt)}


def parse_read_state_response(resp: Any, message_id: str) -> Optional[dict]:
    """messages.PullMessageReadStateResponse for one message: {read_count, unread_count, read_user_ids,
    unread_user_ids}; None when the answer says nothing of it."""
    states = resp.get("readStates") if isinstance(resp, dict) and isinstance(resp.get("readStates"), dict) else {}
    st = states.get(str(message_id))
    if not isinstance(st, dict):
        return None
    return {"read_count": max(0, _int(st.get("readCount"))), "unread_count": max(0, _int(st.get("unreadCount"))),
            "read_user_ids": [str(u) for u in (st.get("readUserIds") or []) if u],
            "unread_user_ids": [str(u) for u in (st.get("unreadUserIds") or []) if u]}
