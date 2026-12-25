"""Normalize neutral external protocol v1 JSON payloads into openmate_core models (pure stdlib)."""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, List, Optional, Tuple

from openmate_core.backend import Chat, Media, Message, Person

from ..rich_text import render_parts
from .media_ref import VALID_KINDS, encode_ref

DLP_BLOCKED_TEXT = "[飞书的安全策略拦下了这条消息，内容看不到]"
RECALLED_TEXT = "[这条消息已撤回]"
DELETED_TEXT = "[这条消息已删除]"
RESTRICTED_TEXT = "[受限消息，内容不可查看]"

_KNOWN_TYPES = frozenset((
    "TEXT", "POST", "IMAGE", "FILE", "CARD", "AUDIO", "VIDEO", "STICKER",
    "MERGE_FORWARD", "SYSTEM", "UNKNOWN", "VOICE", "SHARE_CHAT", "SHARE_USER",
))
_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$"
)


def parse_timestamp(value: Any) -> float:
    """Convert Unix seconds, Unix milliseconds, or ISO-8601 string (0-9 fractional digits) to UTC Unix seconds."""
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        v = float(value)
        if v <= 0:
            return 0.0
        return v / 1000.0 if v >= 1e12 else v
    s = str(value).strip()
    if not s:
        return 0.0
    try:
        v = float(s)
        return (v / 1000.0 if v >= 1e12 else v) if v > 0 else 0.0
    except ValueError:
        pass
    m = _ISO_RE.match(s)
    if not m:
        return 0.0
    year, month, day, hour, minute, sec = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7) or ""
    micro = int((frac + "000000")[:6])
    tz_raw = m.group(8) or "Z"
    if tz_raw == "Z":
        tz = datetime.timezone.utc
    else:
        sign = 1 if tz_raw[0] == "+" else -1
        digits = tz_raw[1:].replace(":", "")
        tz = datetime.timezone(datetime.timedelta(hours=sign * int(digits[:2]), minutes=sign * int(digits[2:4])))
    try:
        dt = datetime.datetime(year, month, day, hour, minute, sec, micro, tzinfo=tz)
    except ValueError:
        return 0.0
    return dt.timestamp()


def _parse_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _parse_optional_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def normalize_conversation(obj: Dict[str, Any]) -> Tuple[Chat, Dict[str, Any]]:
    """Normalize a protocol v1 Conversation object into (Chat, extra_meta)."""
    d = obj if isinstance(obj, dict) else {}
    cid = str(d.get("id") or "").strip()
    kind_raw = str(d.get("kind") or "group").strip().lower()
    kind = "dm" if kind_raw in ("dm", "p2p", "direct") else "group"
    name = str(d.get("name") or "").strip()
    peer_id = str(d.get("peer_id") or "").strip() if kind == "dm" else ""
    topic_mode = bool(d.get("topic_mode", False))
    muted_known = bool(d.get("muted_known", False))
    muted = bool(d.get("muted", False)) if muted_known else False
    member_count = max(0, _parse_int(d.get("member_count"), 0))
    updated_ms = _parse_int(d.get("updated_at_ms"), 0)
    last_active = (updated_ms / 1000.0) if updated_ms > 0 else None
    last_mid = str(d.get("last_message_id") or "").strip()
    open_id = str(d.get("open_id") or "").strip()
    chat = Chat(
        id=cid,
        kind=kind,
        name=name,
        peer_id=peer_id,
        topic=topic_mode,
        members=member_count,
        muted=muted,
        muted_known=muted_known,
        last_message_id=last_mid,
        open_id=open_id if open_id.startswith("oc_") else "",
        last_active_at=last_active,
    )
    is_marked_unread = bool(d.get("is_marked_unread") or d.get("marked_unread"))
    local_read_polluted = (
        bool(d.get("local_read_polluted"))
        or str(d.get("read_position_source") or "").strip().lower() == "local"
    )
    remote_read_verified = (
        d.get("remote_read_verified") is True
        and not local_read_polluted
        and not is_marked_unread
    )
    raw_read_pos = _parse_optional_int(
        d.get("server_read_position") if d.get("server_read_position") is not None else d.get("read_position")
    )
    verified_read_pos = (
        raw_read_pos if (remote_read_verified and raw_read_pos is not None and raw_read_pos > 0) else None
    )
    last_pos = _parse_optional_int(d.get("last_position"))
    done_verified = (d.get("done_verified") is True) and not is_marked_unread
    done_at = parse_timestamp(d.get("done_at") if d.get("done_at") is not None else d.get("done_at_ms"))
    meta = {
        "kind": kind,
        "name": name,
        "pinned": bool(d.get("pinned", False)),
        "pinned_rank_ms": _parse_int(d.get("pinned_rank_ms"), 0),
        "done": bool(d.get("done", False)),
        "done_verified": done_verified,
        "done_at": done_at,
        "is_marked_unread": is_marked_unread,
        "local_read_polluted": local_read_polluted,
        "remote_read_verified": remote_read_verified,
        "verified_read_position": verified_read_pos,
        "last_position": last_pos if (last_pos is not None and last_pos > 0) else None,
        "unreadable": bool(d.get("unreadable", False)),
        "muted_known": muted_known,
        "muted": muted,
        "topic_mode": topic_mode,
        "member_count": member_count,
    }
    return chat, meta


def normalize_message(
    obj: Dict[str, Any],
    *,
    bound_user_id: str = "",
    chat_topic_mode: bool = False,
    allow_placeholder: bool = False,
) -> Optional[Message]:
    """Normalize a protocol v1 Message dict into openmate_core.Message.

    Key normalization & safety rules:
    - Local placeholder messages (id starts with 'local:' or is_local_placeholder=True) are filtered out by default.
    - Non-topic ordinary main-stream messages where thread_id == id and thread_position is None are normalized to
      root_id='', thread_id='', placement=''.
    - Recalled, deleted, DLP-blocked, and restricted messages strip all original text, markdown, and media immediately.
    """
    if not isinstance(obj, dict):
        return None
    msg_id = str(obj.get("id") or "").strip()
    chat_id = str(obj.get("chat_id") or "").strip()
    if not msg_id or not chat_id:
        return None

    is_placeholder = bool(obj.get("is_local_placeholder")) or msg_id.startswith("local:")
    if is_placeholder and not allow_placeholder:
        return None

    sender_id = str(obj.get("sender_id") or "").strip()
    sender_name = str(obj.get("sender_name") or "").strip()
    mine = (sender_id == bound_user_id) if (bound_user_id and sender_id) else bool(obj.get("mine", False))
    position = _parse_int(obj.get("position"), 0)

    # Thread / reply fields (handle both protocol v1 snake_case and camelCase gracefully)
    thread_id = str(obj.get("thread_id") if "thread_id" in obj else (obj.get("threadId") or "")).strip()
    thread_pos = _parse_optional_int(
        obj.get("thread_position") if "thread_position" in obj else obj.get("threadPosition")
    )
    root_id = str(obj.get("root_id") if "root_id" in obj else (obj.get("rootId") or "")).strip()
    parent_id = str(obj.get("parent_id") if "parent_id" in obj else (obj.get("parentId") or "")).strip()
    placement = str(obj.get("placement") or "").strip()
    thread_msg_type = str(obj.get("thread_message_type") or obj.get("threadMessageType") or "").strip().lower()

    # Phase 1 real-world rule: ordinary main-stream messages carry threadId == id and threadPosition == None.
    if (not chat_topic_mode and thread_msg_type != "reply"
            and thread_id == msg_id and thread_pos is None):
        root_id = ""
        thread_id = ""
        placement = ""
    elif root_id == msg_id and thread_pos is None and thread_msg_type != "reply":
        root_id = ""

    raw_type = str(obj.get("type") or "TEXT").strip().upper()
    msg_type = raw_type if raw_type in _KNOWN_TYPES else "UNKNOWN"
    at = parse_timestamp(obj.get("at") if obj.get("at") is not None else obj.get("created_at"))
    edited_raw = obj.get("edited")
    edited: Optional[bool] = bool(edited_raw) if isinstance(edited_raw, bool) else None
    client_id = str(obj.get("client_id") or obj.get("clientId") or "").strip()

    # Independent security states: strip text/markdown/media immediately so recalled/blocked content never persists.
    recalled = bool(obj.get("recalled"))
    deleted = bool(obj.get("deleted"))
    dlp_blocked = bool(obj.get("dlp_blocked"))
    restricted = bool(obj.get("restricted"))
    unreadable = bool(obj.get("unreadable")) or (msg_type == "UNKNOWN")

    if recalled:
        return Message(
            id=msg_id, chat_id=chat_id, position=position, sender_id=sender_id, sender_name=sender_name,
            mine=mine, type="SYSTEM", text=RECALLED_TEXT, at=at, root_id=root_id, thread_id=thread_id,
            parent_id=parent_id, at_me=False, at_all=False, media=[], blocked=True, placement="",
            markdown="", edited=edited, thread_position=thread_pos, security_state="recalled",
            client_id=client_id, is_local_placeholder=is_placeholder,
            origin_hint="local_placeholder" if is_placeholder else "",
        )
    if deleted:
        return Message(
            id=msg_id, chat_id=chat_id, position=position, sender_id=sender_id, sender_name=sender_name,
            mine=mine, type="SYSTEM", text=DELETED_TEXT, at=at, root_id=root_id, thread_id=thread_id,
            parent_id=parent_id, at_me=False, at_all=False, media=[], blocked=True, placement="",
            markdown="", edited=edited, thread_position=thread_pos, security_state="deleted",
            client_id=client_id, is_local_placeholder=is_placeholder,
            origin_hint="local_placeholder" if is_placeholder else "",
        )
    if dlp_blocked:
        return Message(
            id=msg_id, chat_id=chat_id, position=position, sender_id=sender_id, sender_name=sender_name,
            mine=mine, type=msg_type, text=DLP_BLOCKED_TEXT, at=at, root_id=root_id, thread_id=thread_id,
            parent_id=parent_id, at_me=False, at_all=False, media=[], blocked=True, placement="",
            markdown="", edited=edited, thread_position=thread_pos, security_state="dlp_blocked",
            client_id=client_id, is_local_placeholder=is_placeholder,
            origin_hint="local_placeholder" if is_placeholder else "",
        )
    if restricted:
        return Message(
            id=msg_id, chat_id=chat_id, position=position, sender_id=sender_id, sender_name=sender_name,
            mine=mine, type=msg_type, text=RESTRICTED_TEXT, at=at, root_id=root_id, thread_id=thread_id,
            parent_id=parent_id, at_me=False, at_all=False, media=[], blocked=True, placement="",
            markdown="", edited=edited, unreadable=True, thread_position=thread_pos, security_state="restricted",
            client_id=client_id, is_local_placeholder=is_placeholder,
            origin_hint="local_placeholder" if is_placeholder else "",
        )

    title = str(obj.get("title") or "").strip()
    parts = obj.get("parts") if isinstance(obj.get("parts"), list) else []
    rendered = render_parts(parts, bound_user_id=bound_user_id, title=title) if parts else None

    text = str(obj.get("text") or "")
    if not text.strip() and rendered is not None and rendered.text:
        text = title + "\n" + rendered.text if title else rendered.text
    # Never trust unsanitized raw markdown from an external service: only emit safe Markdown produced by render_parts().
    markdown = rendered.markdown if (rendered is not None and rendered.markdown) else ""

    # Mentions: verify against bound_user_id rather than trusting arbitrary booleans.
    mention_ids: List[str] = list(rendered.mention_ids) if rendered is not None else []
    at_me = bool(rendered.at_me) if rendered is not None else False
    at_all = bool(rendered.at_all) if rendered is not None else False
    raw_mentions = obj.get("mentions") if isinstance(obj.get("mentions"), list) else []
    for item in raw_mentions:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("user_id") or "").strip()
        if bool(item.get("is_all")) or uid.lower() == "all":
            at_all = True
            continue
        if uid:
            if uid not in mention_ids:
                mention_ids.append(uid)
            if bound_user_id:
                if uid == bound_user_id:
                    at_me = True
            elif bool(item.get("is_me")):
                at_me = True
        elif not mine and not bound_user_id and bool(item.get("is_me")):
            at_me = True

    # Media attachments encoded with neutral 'ext1:' ref
    media_list: List[Media] = []
    for raw_m in (obj.get("media") if isinstance(obj.get("media"), list) else []):
        if not isinstance(raw_m, dict):
            continue
        mkind = str(raw_m.get("kind") or "").strip().lower()
        if mkind not in VALID_KINDS:
            continue
        rkey = str(raw_m.get("resource_key") or "").strip()
        ref = str(raw_m.get("ref") or "").strip()
        if not ref and rkey:
            ref = encode_ref(mkind, chat_id, msg_id, rkey)
        media_list.append(Media(
            kind=mkind,
            ref=ref,
            mime=str(raw_m.get("mime") or "").strip(),
            name=str(raw_m.get("name") or "").strip(),
            size=max(0, _parse_int(raw_m.get("size"), 0)),
            width=max(0, _parse_int(raw_m.get("width"), 0)),
            height=max(0, _parse_int(raw_m.get("height"), 0)),
        ))

    keep_text = False
    if msg_type == "CARD" and not text.strip():
        unreadable = True
        keep_text = True

    return Message(
        id=msg_id,
        chat_id=chat_id,
        position=position,
        sender_id=sender_id,
        sender_name=sender_name,
        mine=mine,
        type=msg_type,
        text=text,
        at=at,
        root_id=root_id,
        thread_id=thread_id,
        parent_id=parent_id,
        at_me=at_me,
        at_all=at_all,
        media=media_list,
        blocked=False,
        placement=placement,
        same_as=str(obj.get("same_as") or "").strip(),
        text_after_mentions=(rendered.text_after_mentions if rendered is not None else None),
        edited=edited,
        markdown=markdown,
        title=title,
        starts_quoted=bool(rendered.starts_quoted) if rendered is not None else False,
        starts_code=bool(rendered.starts_code) if rendered is not None else False,
        has_code=bool(rendered.has_code) if rendered is not None else False,
        mention_ids=mention_ids,
        quote_part=str(obj.get("quote_part") or "").strip(),
        keep_text=keep_text,
        unreadable=unreadable,
        thread_position=thread_pos,
        security_state="normal",
        origin_hint="local_placeholder" if is_placeholder else "",
        client_id=client_id,
        is_local_placeholder=is_placeholder,
    )


def normalize_member(obj: Dict[str, Any], *, partial: bool = False) -> Optional[Dict[str, Any]]:
    """Normalize a protocol v1 Member into openmate_feishu.members roster dict."""
    if not isinstance(obj, dict):
        return None
    uid = str(obj.get("id") or "").strip()
    if not uid:
        return None
    real_name = str(obj.get("name") or "").strip()
    nick = str(obj.get("group_nickname") or "").strip()
    kind_raw = str(obj.get("kind") or "human").strip().lower()
    kind = "bot" if kind_raw in ("bot", "agent", "app") else "user"
    return {
        "id": uid,
        "name": nick or real_name or uid,
        "real_name": real_name or nick or uid,
        "kind": kind,
        "partial": bool(partial),
    }


def normalize_person(obj: Dict[str, Any]) -> Optional[Person]:
    if not isinstance(obj, dict):
        return None
    pid = str(obj.get("id") or "").strip()
    if not pid:
        return None
    kind_raw = str(obj.get("kind") or "person").strip().lower()
    kind = "group" if kind_raw == "group" else "user"
    name = str(obj.get("name") or pid).strip()
    detail = str(obj.get("chat_id") or "").strip()
    return Person(kind=kind, id=pid, name=name, detail=detail)


def normalize_search_hit(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    mid = str(obj.get("id") or obj.get("message_id") or "").strip()
    cid = str(obj.get("chat") or obj.get("chat_id") or "").strip()
    if not mid or not cid:
        return None
    if bool(obj.get("is_local_placeholder")) or mid.startswith("local:"):
        return None
    if any(bool(obj.get(k)) for k in ("recalled", "deleted", "dlp_blocked", "restricted")):
        return None
    return {
        "id": mid,
        "chat": cid,
        "chat_name": str(obj.get("chat_name") or "").strip(),
        "sender": str(obj.get("sender") or obj.get("sender_id") or "").strip(),
        "sender_name": str(obj.get("sender_name") or "").strip(),
        "position": _parse_int(obj.get("position"), 0),
        "at": parse_timestamp(obj.get("at") if obj.get("at") is not None else obj.get("created_at")),
        "text": str(obj.get("text") or ""),
    }


def normalize_doc_hit(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    doc_id = str(obj.get("id") or obj.get("token") or "").strip()
    title = str(obj.get("title") or "").strip()
    url = str(obj.get("url") or "").strip()
    if not (doc_id or title or url):
        return None
    return {
        "token": doc_id,
        "kind": str(obj.get("kind") or "doc").strip(),
        "doc_type": str(obj.get("doc_type") or "doc").strip(),
        "title": title,
        "url": url,
        "owner_id": str(obj.get("owner_id") or "").strip(),
        "owner_name": str(obj.get("owner") or obj.get("owner_name") or "").strip(),
        "edit_user_name": str(obj.get("edit_user_name") or "").strip(),
        "space_name": str(obj.get("space_name") or "").strip(),
        "update_at": parse_timestamp(obj.get("update_at") or obj.get("updated_at")),
        "last_open_at": parse_timestamp(obj.get("last_open_at")),
        "snippet": str(obj.get("snippet") or "").strip(),
    }
