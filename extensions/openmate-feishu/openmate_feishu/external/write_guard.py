"""Phase 2C pre-flight write validation matrix for OpenMate neutral external backend.

Pure Python 3.9+ standard library, MIT-compatible.

Enforces strict fail-closed validation across all Phase 2B/2C controlled writes under confirm_only + hub_write_token:
- create_dm: POST /v1/conversations/dm (non-empty chat_id & peer_id == target_user_id)
- send_text / send_reply / send_thread_reply:
  - Ordinary group main-stream quote (reply_mode="direct"), opening a thread, thread replies, and topic group sends/replies
  - Hard-rejects to_chat=True (zero silent drop or downgrade to main stream)
  - Hard-rejects DM in_thread=True without a valid DM thread root
  - Unambiguous real @ mentions (exact offset slice, single occurrence of "@"+name in text, no duplicate name across
    different user_ids, no prefix ambiguity, never dropped: a formatted text's stay in its words, rich.rich_text)
- send_image: PNG/JPEG only, raw size <= 7.5 MiB, pre-upload POST /v1/uploads/images -> messages/replies with
  images[] and \\uFFFC<id>\\uFFFC placeholder; hard-rejects to_chat=True
- send_file: raw size <= 30 MiB, POST /v1/conversations/:id/files; missing or local:* message_id -> UncertainWriteError
- edit: dynamic min(local 24h, server edit_window_seconds) & min(local 4000, server max_text_length), own TEXT message
  not recalled/blocked, PATCH /v1/messages/:id + read-back verification (mismatch -> UncertainWriteError)
- recall: dynamic min(local 24h, server recall_window_seconds), own message not already recalled, POST /v1/messages/:id/recall
  only (NEVER DELETE /v1/messages/:id)
- react / unreact: emoji key regex, mandatory GET /v1/messages/:id/reactions read-back matching target mine state
- mark_read: forbids single thread replies, requires HTTP 200 and remote_confirmed == True (else UncertainWriteError)
"""

from __future__ import annotations

import math
import os
import re
import stat
from typing import Any, Dict, List, Optional, Sequence, Tuple

from openmate_core.backend import Message, SendRejected, UncertainWriteError

from .rich import rich_text

PHASE_2B_ALLOWED_OPS = frozenset(("create_dm", "send_text", "send_reply"))
PHASE_2C_ALLOWED_OPS = frozenset((
    "create_dm",
    "send_text",
    "send_reply",
    "send_thread_reply",
    "send_image",
    "send_file",
    "edit",
    "recall",
    "react",
    "unreact",
    "mark_read",
))

TEXT_MAX_LEN = 8000
IMAGE_MAX_BYTES = 7_864_320          # strictly 7.5 MiB (7.5 * 1024 * 1024)
FILE_MAX_BYTES = 30 << 20            # strictly 30 MiB
EDIT_DEFAULT_WINDOW_S = 24 * 3600.0  # 24h conservative local cap
RECALL_DEFAULT_WINDOW_S = 24 * 3600.0
EDIT_DEFAULT_MAX_LEN = 4000

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

_SAFE_ID_RE = re.compile(r"^[^\x00-\x20\x7f/\\]{1,128}$")
REACTION_KEY_RE = re.compile(r"^[A-Za-z0-9_+-]{1,64}$")
_NAME_BAD_RE = re.compile(r"[/\\\x00-\x1f\x7f]")


def _check_safe_id(value: Any, label: str, *, code: str = "INVALID_ID") -> str:
    s = str(value or "").strip()
    if not s or not _SAFE_ID_RE.fullmatch(s):
        raise SendRejected("%s无效，未发出" % label, status=400, code=code)
    return s


def validate_identity_binding(
    *,
    bound_user_id: str,
    bound_tenant_id: str = "",
    account_slot: str = "",
    expected_user: str = "",
    expected_tenant: str = "",
    account: str = "",
) -> Tuple[str, str, str]:
    """Verify local identity binding before any remote write leaves the client."""
    uid = str(bound_user_id or "").strip()
    tid = str(bound_tenant_id or "").strip()
    slot = str(account_slot or "").strip()
    if not uid:
        raise SendRejected("外部后端尚未绑定当前飞书账号，无法核验发送身份，未发出", status=409, code="IDENTITY_MISMATCH")
    req_user = str(account or expected_user or "").strip()
    if req_user and req_user != uid:
        raise SendRejected("发送请求的账号与当前绑定账号不一致，已拒绝发送", status=409, code="IDENTITY_MISMATCH")
    req_tenant = str(expected_tenant or "").strip()
    if req_tenant and tid and req_tenant != tid:
        raise SendRejected("发送请求的租户与当前绑定租户不一致，已拒绝发送", status=409, code="IDENTITY_MISMATCH")
    return uid, tid, slot


def validate_unsupported_op(op_kind: str) -> None:
    """Explicitly reject any unsupported write operation without silent fallback."""
    raise SendRejected(
        "当前外部飞书后端暂未开放「%s」写入能力，未发出" % str(op_kind or "unknown"),
        status=403,
        code="UNSUPPORTED_WRITE_OP",
    )


def validate_create_dm_request(user_id: str, *, expected_sender_id: str) -> str:
    """Validate create_dm request arguments before issuing POST /v1/conversations/dm."""
    _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")
    return _check_safe_id(user_id, "目标用户 ID", code="INVALID_USER_ID")


def validate_create_dm_response(doc: Any, *, target_user_id: str) -> str:
    """Verify POST /v1/conversations/dm response: chat_id non-empty & peer_id == target_user_id.

    On mismatch or empty chat_id, raises SendRejected so caller NEVER continues to send text to the wrong chat.
    """
    if not isinstance(doc, dict):
        raise SendRejected("外部服务创建私聊返回格式异常，已中止发送", status=409, code="DM_TARGET_MISMATCH")
    chat_id = str(doc.get("chat_id") or "").strip()
    peer_id = str(doc.get("peer_id") or "").strip()
    if not chat_id or chat_id.startswith("local:") or not _SAFE_ID_RE.fullmatch(chat_id):
        raise SendRejected("外部服务返回的私聊会话 ID 为空或无效，已拒绝继续发送正文", status=409, code="DM_TARGET_MISMATCH")
    if not peer_id or peer_id != str(target_user_id or "").strip():
        raise SendRejected(
            "外部服务返回的私聊对象（%s）与目标用户（%s）不一致，已拒绝继续发送正文" % (peer_id or "空", target_user_id),
            status=409,
            code="DM_TARGET_MISMATCH",
        )
    return chat_id


def _msg_attr(target_msg: Any, key: str, default: Any = None) -> Any:
    if isinstance(target_msg, dict):
        return target_msg.get(key, default)
    if isinstance(target_msg, Message):
        return getattr(target_msg, key, default)
    return default


def _is_tombstoned_or_blocked(msg: Any) -> bool:
    if msg is None:
        return False
    sec = str(_msg_attr(msg, "security_state", "normal") or "normal").strip().lower()
    t_type = str(_msg_attr(msg, "type", "") or "").strip().upper()
    return bool(
        sec != "normal"
        or _msg_attr(msg, "blocked", False)
        or _msg_attr(msg, "recalled", False)
        or _msg_attr(msg, "deleted", False)
        or _msg_attr(msg, "dlp_blocked", False)
        or _msg_attr(msg, "restricted", False)
        or t_type == "SYSTEM"
    )


def _is_thread_reply(msg: Any, fallback_id: str = "") -> bool:
    """True when msg is a reply inside a thread (not a plain main-stream message)."""
    if msg is None:
        return False
    t_id = str(_msg_attr(msg, "id", "") or fallback_id).strip()
    t_root = str(_msg_attr(msg, "root_id", "") or "").strip()
    t_thread = str(_msg_attr(msg, "thread_id", "") or "").strip()
    t_tpos = _msg_attr(msg, "thread_position", None)
    t_placement = str(_msg_attr(msg, "placement", "") or "").strip().lower()
    return bool(
        (t_root and t_root != t_id)
        or (t_thread and t_thread != t_id)
        or (isinstance(t_tpos, int) and t_tpos > 0)
        or t_placement in ("thread", "thread_chat")
    )


def _has_thread_root_evidence(msg: Any, fallback_id: str = "") -> bool:
    """True when msg is either a thread reply or an existing thread root (valid DM thread anchor)."""
    if msg is None:
        return False
    if _is_thread_reply(msg, fallback_id):
        return True
    t_id = str(_msg_attr(msg, "id", "") or fallback_id).strip()
    t_root = str(_msg_attr(msg, "root_id", "") or "").strip()
    t_thread = str(_msg_attr(msg, "thread_id", "") or "").strip()
    t_tpos = _msg_attr(msg, "thread_position", None)
    t_tmt = str(_msg_attr(msg, "thread_message_type", "") or "").strip().lower()
    return bool(
        t_tmt == "root"
        or (t_root and t_root == t_id)
        or (t_thread and t_thread == t_id and t_tpos is not None)
    )


def _check_target_message(
    *,
    chat_id: str,
    target_id: str,
    target_msg: Any,
    target_tombstoned: bool,
    target_missing: bool,
    label: str = "回复的目标消息",
) -> None:
    if target_tombstoned:
        raise SendRejected("%s已撤回、删除或受限，未发出" % label, status=409, code="REPLY_TARGET_RECALLED")
    if target_missing:
        raise SendRejected("找不到%s或不属于当前会话，未发出" % label, status=404, code="REPLY_TARGET_NOT_FOUND")
    if target_msg is not None:
        t_chat = str(_msg_attr(target_msg, "chat_id", "") or "").strip()
        if t_chat and t_chat != chat_id:
            raise SendRejected("%s不属于当前会话，未发出" % label, status=409, code="REPLY_TARGET_WRONG_CHAT")
        if _is_tombstoned_or_blocked(target_msg):
            raise SendRejected("%s已撤回、受限或为系统消息，未发出" % label, status=409, code="REPLY_TARGET_RECALLED")


def _find_all_occurrences(text: str, needle: str) -> List[int]:
    positions: List[int] = []
    start = 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            break
        positions.append(idx)
        start = idx + 1
    return positions


def validate_mentions(
    text: str,
    mentions: Any,
    *,
    expected_sender_id: str,
    members: Optional[Sequence[Dict[str, Any]]] = None,
    require_members: bool = False,
    editor_type: str = "",
) -> List[Dict[str, Any]]:
    """Strictly validate unambiguous real @ mentions before sending.

    Rules:
    - Forbidden in the raw markdown branch (never silently drop mentions); a formatted text's (rich) are placed by
      rich.rich_text, which refuses one that cannot be a real @.
    - Every (user_id, name, offset) must satisfy text[offset:offset+1+len(name)] == "@" + name.
    - Every "@" + name must occur EXACTLY ONCE in text (at that exact offset); >= 2 occurrences -> SendRejected.
    - No two different user_ids may share the same name (in mentions or in the group member roster).
    - No two distinct mentioned names may be prefixes of each other, and no mentioned name may match a prefix
      of another group member's name occurring in text or an ASCII identifier continuation.
    - When require_members=True (group writes), a complete (partial=False), non-empty group member roster is
      mandatory (fail-closed: empty, unavailable, or partial rosters reject mentions).
    - Never @ self or "all".
    """
    if mentions is None:
        return []
    if not isinstance(mentions, (list, tuple)):
        raise SendRejected("mentions 参数格式不对，未发出", status=400, code="INVALID_MENTIONS")
    if not mentions:
        return []
    if str(editor_type or "").strip().lower() == "markdown":
        raise SendRejected(
            "禁止在 markdown 编码分支携带 @ 提及（避免静默丢失 mentions），未发出",
            status=400,
            code="RICH_MENTIONS_UNSUPPORTED",
        )

    parsed: List[Tuple[str, str, int]] = []
    name_to_uid: Dict[str, str] = {}
    uid_to_name: Dict[str, str] = {}
    spans: List[Tuple[int, int]] = []

    for item in mentions:
        if isinstance(item, dict):
            raw_uid = item.get("user_id")
            raw_name = item.get("name")
            raw_off = item.get("offset")
        elif isinstance(item, (list, tuple)) and len(item) == 3:
            raw_uid, raw_name, raw_off = item
        else:
            raise SendRejected("mentions 条目必须为 (user_id, name, offset)，未发出", status=400, code="INVALID_MENTIONS")

        uid = _check_safe_id(raw_uid, "被 @ 用户 ID", code="INVALID_MENTION_USER")
        if uid.lower() == "all":
            raise SendRejected("不支持通过 mentions 发送 @所有人，未发出", status=400, code="MENTION_ALL_FORBIDDEN")
        if expected_sender_id and uid == expected_sender_id:
            raise SendRejected("不能通过 mentions @ 你自己，未发出", status=400, code="MENTION_SELF_FORBIDDEN")

        if not isinstance(raw_name, str) or not raw_name.strip() or any(c in raw_name for c in ("\x00", "\r", "\n")):
            raise SendRejected("被 @ 用户显示名无效，未发出", status=400, code="INVALID_MENTION_NAME")
        name = raw_name

        if type(raw_off) is not int or raw_off < 0:
            raise SendRejected("被 @ 用户「%s」的 offset 无效，未发出" % name, status=400, code="MENTION_OFFSET_MISMATCH")
        end = raw_off + 1 + len(name)
        needle = "@" + name
        if end > len(text) or text[raw_off:end] != needle:
            raise SendRejected(
                "正文 offset=%d 处不是「@%s」，@ 位置核验失败，未发出" % (raw_off, name),
                status=400,
                code="MENTION_OFFSET_MISMATCH",
            )
        # Reject ASCII identifier continuation (e.g. "@Alice" inside "@AliceBob").
        if (name[-1].isascii() and name[-1].isalnum() and end < len(text)
                and text[end].isascii() and (text[end].isalnum() or text[end] == "_")):
            raise SendRejected(
                "正文里的「@%s」紧接连续字符，存在前缀匹配歧义，未发出" % name,
                status=400,
                code="MENTION_PREFIX_AMBIGUOUS",
            )

        prev_uid = name_to_uid.get(name)
        if prev_uid is not None:
            if prev_uid != uid:
                raise SendRejected(
                    "不同用户（%s 与 %s）同名「%s」，@ 存在歧义，未发出" % (prev_uid, uid, name),
                    status=400,
                    code="MENTION_DUPLICATE_NAME",
                )
            raise SendRejected(
                "「@%s」在 mentions 中重复出现，位置存在歧义，未发出" % name,
                status=400,
                code="MENTION_AMBIGUOUS_OCCURRENCE",
            )
        prev_name = uid_to_name.get(uid)
        if prev_name is not None and prev_name != name:
            raise SendRejected(
                "同一用户（%s）在 mentions 中使用了不同名字，未发出" % uid,
                status=400,
                code="INVALID_MENTIONS",
            )
        name_to_uid[name] = uid
        uid_to_name[uid] = name
        spans.append((raw_off, end))
        parsed.append((uid, name, raw_off))

    # Reject overlapping spans.
    ordered_spans = sorted(spans)
    for i in range(1, len(ordered_spans)):
        if ordered_spans[i][0] < ordered_spans[i - 1][1]:
            raise SendRejected("正文里的 @ 范围存在重叠，未发出", status=400, code="MENTION_OVERLAP")

    # Reject mutual prefixes between distinct mentioned names (prevents greedy indexOf mismatch).
    names_list = list(name_to_uid.keys())
    for i in range(len(names_list)):
        for j in range(i + 1, len(names_list)):
            n1, n2 = names_list[i], names_list[j]
            if n1.startswith(n2) or n2.startswith(n1):
                raise SendRejected(
                    "要 @ 的显示名「%s」与「%s」互为前缀，存在匹配歧义，未发出" % (n1, n2),
                    status=400,
                    code="MENTION_PREFIX_AMBIGUOUS",
                )

    # Every "@" + name MUST appear strictly once in text, at the exact declared offset.
    for uid, name, offset in parsed:
        needle = "@" + name
        positions = _find_all_occurrences(text, needle)
        if len(positions) != 1 or positions[0] != offset:
            raise SendRejected(
                "正文里的「@%s」出现了 %d 次，当前后端无法无歧义定位提及，未发出" % (name, len(positions)),
                status=400,
                code="MENTION_AMBIGUOUS_OCCURRENCE",
            )

    # Group member roster verification: fail-closed when require_members=True or roster is partial.
    roster = [m for m in (members or ()) if isinstance(m, dict) and str(m.get("id") or "").strip()]
    if require_members and not roster:
        raise SendRejected(
            "无法获取完整的群成员列表以核验 @ 身份，已拒绝发送",
            status=409,
            code="MENTION_MEMBERS_UNVERIFIED",
        )
    if roster:
        is_partial = any(bool(m.get("partial", False)) for m in roster)
        if is_partial:
            raise SendRejected(
                "群成员列表不完整（partial=true），无法保证 @ 无重名或身份歧义，未发出",
                status=409,
                code="MENTION_MEMBERS_PARTIAL",
            )
        by_id = {str(m["id"]).strip(): m for m in roster}
        name_owners: Dict[str, set] = {}
        all_member_names: List[Tuple[str, str]] = []
        for m in roster:
            mid = str(m["id"]).strip()
            for field in ("name", "real_name"):
                val = str(m.get(field) or "").strip()
                if val:
                    name_owners.setdefault(val, set()).add(mid)
                    all_member_names.append((mid, val))
        for uid, name, offset in parsed:
            owners = name_owners.get(name)
            if owners and len(owners) > 1:
                raise SendRejected(
                    "群里有多名成员同名「%s」，@ 存在歧义，未发出" % name,
                    status=400,
                    code="MENTION_DUPLICATE_NAME",
                )
            member = by_id.get(uid)
            if member is None:
                raise SendRejected(
                    "用户 %s 不在当前群成员列表中，无法 @，未发出" % uid,
                    status=400,
                    code="MENTION_UNKNOWN_MEMBER",
                )
            allowed_names = {
                str(member.get("name") or "").strip(),
                str(member.get("real_name") or "").strip(),
            } - {""}
            if allowed_names and name not in allowed_names:
                raise SendRejected(
                    "被 @ 用户 %s 的名字与群成员记录不一致，未发出" % uid,
                    status=400,
                    code="MENTION_NAME_MISMATCH",
                )
            # Check prefix ambiguity against every other group member's name appearing in text.
            for other_id, other_name in all_member_names:
                if other_id == uid or other_name == name:
                    continue
                if len(other_name) > len(name) and other_name.startswith(name):
                    longer = "@" + other_name
                    if text.startswith(longer, offset) or longer in text:
                        raise SendRejected(
                            "正文出现更长成员名「@%s」，与「@%s」存在前缀匹配歧义，未发出" % (other_name, name),
                            status=400,
                            code="MENTION_PREFIX_AMBIGUOUS",
                        )

    parsed.sort(key=lambda item: item[2])
    return [{"user_id": uid, "name": name, "offset": off} for uid, name, off in parsed]


def validate_send_request(
    *,
    chat_id: str,
    text: str,
    expected_sender_id: str,
    reply_to: Optional[str] = None,
    root: Optional[str] = None,
    to_chat: bool = False,
    mentions: Any = None,
    rich: bool = False,
    editor_type: str = "",
    in_thread: bool = False,
    attachments: Any = None,
    images: Any = None,
    has_image: bool = False,
    topic_mode: bool = False,
    chat_kind: str = "",
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
    root_msg: Any = None,
    root_tombstoned: bool = False,
    root_missing: bool = False,
    members: Optional[Sequence[Dict[str, Any]]] = None,
    require_members: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """Run the Phase 2C pre-flight validation matrix for text, thread, mention, and pre-uploaded image sends.

    Returns (op_kind, validated_fields) where op_kind is 'send_text', 'send_reply', or 'send_thread_reply'.
    NEVER silently drops to_chat, mentions, or thread placement, and NEVER downgrades to main stream.
    """
    # 1. Permanent hard prohibitions (0 silent downgrade).
    if to_chat:
        raise SendRejected(
            "当前外部后端不支持将话题回复同时同步到群主流（to_chat=True），未发出",
            status=403,
            code="UNSUPPORTED_TO_CHAT",
        )
    if mentions and str(editor_type or "").strip().lower() == "markdown":
        raise SendRejected(
            "禁止在 markdown 编码分支携带 @ 提及（避免静默丢失 mentions），未发出",
            status=400,
            code="RICH_MENTIONS_UNSUPPORTED",
        )
    if str(editor_type or "").strip().lower() == "markdown":
        raise SendRejected(
            "当前外部后端不支持直接发送 markdown 原文，未发出",
            status=403,
            code="UNSUPPORTED_RICH_TEXT",
        )
    if attachments:
        raise SendRejected(
            "请通过专用发图或发文件接口发送附件，send() 不直接接受 attachments，未发出",
            status=403,
            code="UNSUPPORTED_ATTACHMENT",
        )

    # 2. Base fields & unambiguous mentions.
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")
    if not isinstance(text, str) or "\x00" in text or (not text.strip() and not images):
        raise SendRejected("消息正文不能为空或包含非法字符，未发出", status=400, code="INVALID_TEXT")
    if len(text) > TEXT_MAX_LEN:
        raise SendRejected("消息正文超过长度上限（最多 %d 字），未发出" % TEXT_MAX_LEN, status=400, code="TEXT_TOO_LONG")

    norm_mentions = validate_mentions(
        text,
        mentions,
        expected_sender_id=sender,
        members=members,
        require_members=require_members,
        editor_type=editor_type,
    )
    formatted = rich_text(text, norm_mentions) if rich else None

    rep = str(reply_to or "").strip()
    rt = str(root or "").strip()
    if rep:
        rep = _check_safe_id(rep, "回复目标消息 ID", code="INVALID_REPLY_TARGET")
    if rt:
        rt = _check_safe_id(rt, "话题根消息 ID", code="INVALID_THREAD_ROOT")

    ckind = str(chat_kind or "").strip().lower()

    # 3. Top-level new message (ordinary group, DM, or topic group opening a new topic).
    if not rep and not rt:
        if in_thread:
            raise SendRejected(
                "缺少合法的话题根消息，无法按话题内回复发送，未发出",
                status=400,
                code="DM_NO_THREAD_ROOT" if ckind == "dm" else "MISSING_THREAD_ROOT",
            )
        out: Dict[str, Any] = {
            "chat_id": cid,
            "text": text,
            "expected_sender_id": sender,
        }
        if norm_mentions:
            out["mentions"] = norm_mentions
        if images:
            out["images"] = list(images)
        if formatted is not None:
            out["rich"] = formatted
        return "send_text", out

    # 4. Reply or thread reply: target_id is reply_to if present, else root.
    target_id = rep or rt
    _check_target_message(
        chat_id=cid,
        target_id=target_id,
        target_msg=target_msg,
        target_tombstoned=target_tombstoned,
        target_missing=target_missing,
        label="要回复的目标消息",
    )
    if rt and rt != target_id:
        # Replying to a message that says it is in this very thread needs nothing of the thread's first message: one
        # recalled, or not kept by the service, still leaves the thread open to replies. Anything less is no proof of
        # which thread it is in, and only the message is sent: it would go into that one, whatever thread was named.
        root_chat = str(_msg_attr(root_msg, "chat_id", "") or "").strip()
        in_this_thread = str(_msg_attr(target_msg, "root_id", "") or "").strip() == rt
        if not in_this_thread or (root_chat and root_chat != cid):
            _check_target_message(
                chat_id=cid,
                target_id=rt,
                target_msg=root_msg,
                target_tombstoned=root_tombstoned,
                target_missing=root_missing,
                label="话题根消息",
            )
        t_root_existing = str(_msg_attr(target_msg, "root_id", "") or "").strip()
        if not t_root_existing and _is_thread_reply(target_msg, target_id):
            t_root_existing = str(_msg_attr(target_msg, "thread_id", "") or "").strip()  # the next best word for it
        if t_root_existing and t_root_existing != rt:
            raise SendRejected(
                "回复目标消息不属于指定话题（root=%s），未发出" % rt,
                status=409,
                code="THREAD_ROOT_MISMATCH",
            )

    target_in_thread = _is_thread_reply(target_msg, target_id)
    if ckind == "dm":
        # DM cannot open an arbitrary thread on an ordinary DM message without an existing thread root.
        # A root that is the very message replied to names no thread by itself (a caller that does not know the chat is
        # direct anchors the reply on its request): it is a plain quote unless that message really is a thread root.
        names_thread = bool(rt) and (rt != target_id or _has_thread_root_evidence(target_msg, target_id))
        want_thread = bool(in_thread or names_thread or target_in_thread)
        if want_thread:
            root_evidence = _has_thread_root_evidence(root_msg if (rt and rt != target_id) else target_msg, rt or target_id)
            if not (target_in_thread or root_evidence):
                raise SendRejected(
                    "私聊没有合法的话题根，不能按话题内回复发送，未发出",
                    status=400,
                    code="DM_NO_THREAD_ROOT",
                )
            reply_mode = "thread"
            op_kind = "send_thread_reply"
        else:
            rt = ""
            reply_mode = "direct"
            op_kind = "send_reply"
    elif topic_mode or rt or in_thread or target_in_thread:
        reply_mode = "thread"
        op_kind = "send_thread_reply"
    else:
        reply_mode = "direct"
        op_kind = "send_reply"

    out = {
        "chat_id": cid,
        "reply_to": target_id,
        "root_id": rt,
        "text": text,
        "reply_mode": reply_mode,
        "expected_sender_id": sender,
    }
    if norm_mentions:
        out["mentions"] = norm_mentions
    if images:
        out["images"] = list(images)
    if formatted is not None:
        out["rich"] = formatted
    return op_kind, out


def validate_image_bytes(data: bytes, name: str = "") -> Dict[str, Any]:
    """Validate raw image bytes: strictly PNG or JPEG and raw size <= 7.5 MiB."""
    if not isinstance(data, (bytes, bytearray)):
        raise SendRejected("图片数据格式无效，未发出", status=400, code="INVALID_IMAGE")
    raw = bytes(data)
    if not raw:
        raise SendRejected("图片文件是空的，未发出", status=400, code="EMPTY_IMAGE")
    if len(raw) > IMAGE_MAX_BYTES:
        raise SendRejected(
            "图片原始体积超过 7.5 MiB 上限（当前 %.2f MiB），未发出" % (len(raw) / 1048576.0),
            status=413,
            code="IMAGE_TOO_LARGE",
        )
    if raw.startswith(PNG_MAGIC):
        mime_type, ext = "image/png", ".png"
    elif raw.startswith(JPEG_MAGIC):
        mime_type, ext = "image/jpeg", ".jpg"
    else:
        raise SendRejected("当前外部后端仅支持 PNG 或 JPEG 格式图片，未发出", status=400, code="UNSUPPORTED_IMAGE_FORMAT")

    clean_name = os.path.basename(str(name or "").strip())
    if not clean_name or clean_name in (".", "..") or _NAME_BAD_RE.search(clean_name) or len(clean_name.encode("utf-8")) > 255:
        clean_name = "image" + ext
    return {
        "data": raw,
        "mime_type": mime_type,
        "name": clean_name,
        "size": len(raw),
    }


def validate_image_file(path: str) -> Dict[str, Any]:
    """Read and validate an image file from disk (PNG/JPEG, <= 7.5 MiB, never buffers huge files)."""
    p = str(path or "").strip()
    if not p:
        raise SendRejected("缺少图片路径，未发出", status=400, code="INVALID_IMAGE")
    try:
        st = os.stat(p)
    except OSError:
        raise SendRejected("找不到或无法读取图片文件，未发出", status=400, code="INVALID_IMAGE")
    if not stat.S_ISREG(st.st_mode):
        raise SendRejected("图片路径不是普通文件，未发出", status=400, code="INVALID_IMAGE")
    if st.st_size <= 0:
        raise SendRejected("图片文件是空的，未发出", status=400, code="EMPTY_IMAGE")
    if st.st_size > IMAGE_MAX_BYTES:
        raise SendRejected(
            "图片原始体积超过 7.5 MiB 上限（当前 %.2f MiB），未发出" % (st.st_size / 1048576.0),
            status=413,
            code="IMAGE_TOO_LARGE",
        )
    try:
        with open(p, "rb") as f:
            raw = f.read(IMAGE_MAX_BYTES + 1)
    except OSError:
        raise SendRejected("读取图片文件失败，未发出", status=400, code="INVALID_IMAGE")
    return validate_image_bytes(raw, name=os.path.basename(p))


def validate_image_upload_response(doc: Any, *, http_status: int = 200) -> str:
    """Validate POST /v1/uploads/images response and return the non-empty remote image key.

    A malformed 2xx response after the server already accepted the upload bytes has an uncertain outcome,
    so it MUST raise UncertainWriteError (never failed_definite) to prevent blind re-uploads.
    """
    if not isinstance(doc, dict):
        raise UncertainWriteError(
            "图片预上传返回格式异常，结果不确定，不会自动重传",
            status=http_status,
            code="IMAGE_UPLOAD_INVALID",
        )
    raw_key = doc.get("key")
    if (not isinstance(raw_key, str) or not raw_key or len(raw_key) > 256
            or any(ord(c) < 0x21 or ord(c) == 0x7F for c in raw_key)
            or raw_key.startswith("local:")):
        raise UncertainWriteError(
            "图片预上传未返回有效的图片 key，结果不确定，不会自动重传",
            status=http_status,
            code="IMAGE_UPLOAD_INVALID",
        )
    return raw_key


def validate_file_request(
    *,
    chat_id: str,
    data: bytes,
    name: str,
    mime: str = "",
    expected_sender_id: str,
    reply_to: Optional[str] = None,
    root: Optional[str] = None,
    to_chat: bool = False,
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
) -> Dict[str, Any]:
    """Validate file upload parameters: raw size strictly <= 30 MiB, safe filename, valid target."""
    if to_chat:
        raise SendRejected(
            "当前外部后端不支持将文件同时同步到群主流（to_chat=True），未发出",
            status=403,
            code="UNSUPPORTED_TO_CHAT",
        )
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")
    if not isinstance(data, (bytes, bytearray)) or len(data) <= 0:
        raise SendRejected("文件内容为空或格式无效，未发出", status=400, code="EMPTY_FILE")
    if len(data) > FILE_MAX_BYTES:
        raise SendRejected(
            "文件原始体积超过 30 MiB 上限（当前 %.2f MiB），未发出" % (len(data) / 1048576.0),
            status=413,
            code="FILE_TOO_LARGE",
        )
    fname = str(name or "").strip()
    if not fname or fname in (".", "..") or _NAME_BAD_RE.search(fname) or len(fname.encode("utf-8")) > 255:
        raise SendRejected("文件名无效，未发出", status=400, code="INVALID_FILE_NAME")
    clean_mime = re.sub(r"[\x00-\x1f\x7f]", "", str(mime or "").strip())[:128] or "application/octet-stream"

    rep = str(reply_to or "").strip()
    rt = str(root or "").strip()
    if rep:
        rep = _check_safe_id(rep, "回复目标消息 ID", code="INVALID_REPLY_TARGET")
    if rt:
        rt = _check_safe_id(rt, "话题根消息 ID", code="INVALID_THREAD_ROOT")
    if rep or rt:
        _check_target_message(
            chat_id=cid,
            target_id=rep or rt,
            target_msg=target_msg,
            target_tombstoned=target_tombstoned,
            target_missing=target_missing,
            label="回复目标消息",
        )
    return {
        "chat_id": cid,
        "data": bytes(data),
        "name": fname,
        "mime_type": clean_mime,
        "expected_sender_id": sender,
        "reply_to": rep,
        "root_id": rt,
    }


def _cap_window(val: Any, default: float) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    if isinstance(val, int):
        if val <= 0:
            return 0.0
        if val >= int(default):
            return default
        return float(val)
    if not math.isfinite(val):
        return default
    return max(0.0, min(default, float(val)))


def _cap_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return default
    if isinstance(val, int):
        if val <= 0:
            return 0
        return min(default, val)
    if not math.isfinite(val):
        return default
    return max(0, min(default, int(val)))


def effective_operation_config(raw: Any) -> Dict[str, Any]:
    """Merge server GET /v1/messages/operation-config with conservative local caps using strict min().

    Safely handles arbitrarily large JSON integers (no OverflowError) and non-finite floats.
    """
    edit_win = EDIT_DEFAULT_WINDOW_S
    recall_win = RECALL_DEFAULT_WINDOW_S
    max_len = EDIT_DEFAULT_MAX_LEN
    if isinstance(raw, dict):
        edit_win = _cap_window(raw.get("edit_window_seconds"), EDIT_DEFAULT_WINDOW_S)
        recall_win = _cap_window(raw.get("recall_window_seconds"), RECALL_DEFAULT_WINDOW_S)
        max_len = _cap_int(raw.get("max_text_length"), EDIT_DEFAULT_MAX_LEN)
    return {
        "edit_window_seconds": edit_win,
        "recall_window_seconds": recall_win,
        "max_text_length": max_len,
    }


def validate_edit_request(
    *,
    chat_id: str,
    message_id: str,
    text: str,
    expected_sender_id: str,
    op_config: Dict[str, Any],
    now: float,
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
) -> Dict[str, Any]:
    """Validate message edit against dynamic min(local, server) window/length and own TEXT constraints."""
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    mid = _check_safe_id(message_id, "消息 ID", code="INVALID_MESSAGE_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")

    eff = effective_operation_config(op_config)
    max_len = int(eff["max_text_length"])
    edit_win = float(eff["edit_window_seconds"])

    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise SendRejected("编辑后的消息正文不能为空或包含非法字符，未发出", status=400, code="INVALID_TEXT")
    if max_len <= 0 or len(text) > max_len:
        raise SendRejected("编辑后的内容超过允许长度上限（最多 %d 字），未发出" % max_len, status=400, code="EDIT_TEXT_TOO_LONG")

    if target_tombstoned:
        raise SendRejected("目标消息已撤回、删除或受限，不能编辑，未发出", status=409, code="EDIT_TARGET_RECALLED")
    if target_missing:
        raise SendRejected("找不到要编辑的目标消息或不属于当前会话，未发出", status=404, code="EDIT_TARGET_NOT_FOUND")
    if target_msg is not None:
        t_chat = str(_msg_attr(target_msg, "chat_id", "") or "").strip()
        if t_chat and t_chat != cid:
            raise SendRejected("要编辑的目标消息不属于当前会话，未发出", status=409, code="EDIT_TARGET_WRONG_CHAT")
        if _is_tombstoned_or_blocked(target_msg):
            raise SendRejected("目标消息已撤回、受限或为系统消息，不能编辑，未发出", status=409, code="EDIT_TARGET_RECALLED")
        t_sender = str(_msg_attr(target_msg, "sender_id", "") or "").strip()
        t_mine = bool(_msg_attr(target_msg, "mine", False))
        if not t_mine or (t_sender and t_sender != sender):
            raise SendRejected("只能编辑你自己发出的消息，未发出", status=403, code="EDIT_NOT_OWN_MESSAGE")
        t_type = str(_msg_attr(target_msg, "type", "TEXT") or "TEXT").strip().upper()
        if t_type != "TEXT":
            raise SendRejected("只能编辑纯文字消息（当前类型为 %s），未发出" % t_type, status=400, code="EDIT_INVALID_TYPE")
        msg_at = float(_msg_attr(target_msg, "at", 0) or 0)
        if edit_win <= 0 or msg_at <= 0 or (float(now) - msg_at) > edit_win:
            raise SendRejected(
                "这条消息已超过当前允许的编辑时限（%.0f 秒），不能再改，未发出" % edit_win,
                status=400,
                code="EDIT_WINDOW_EXCEEDED",
            )
    return {
        "chat_id": cid,
        "message_id": mid,
        "text": text,
        "expected_sender_id": sender,
    }


def validate_recall_request(
    *,
    chat_id: str,
    message_id: str,
    expected_sender_id: str,
    op_config: Dict[str, Any],
    now: float,
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
) -> Dict[str, Any]:
    """Validate message recall against dynamic recall_window_seconds and own-message constraints."""
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    mid = _check_safe_id(message_id, "消息 ID", code="INVALID_MESSAGE_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")

    eff = effective_operation_config(op_config)
    recall_win = float(eff["recall_window_seconds"])

    if target_tombstoned:
        raise SendRejected("目标消息已经撤回或删除，未重复撤回", status=409, code="RECALL_ALREADY_GONE")
    if target_missing:
        raise SendRejected("找不到要撤回的目标消息或不属于当前会话，未发出", status=404, code="RECALL_TARGET_NOT_FOUND")
    if target_msg is not None:
        t_chat = str(_msg_attr(target_msg, "chat_id", "") or "").strip()
        if t_chat and t_chat != cid:
            raise SendRejected("要撤回的目标消息不属于当前会话，未发出", status=409, code="RECALL_TARGET_WRONG_CHAT")
        if _is_tombstoned_or_blocked(target_msg):
            raise SendRejected("目标消息已撤回、受限或为系统消息，不能撤回，未发出", status=409, code="RECALL_ALREADY_GONE")
        t_sender = str(_msg_attr(target_msg, "sender_id", "") or "").strip()
        t_mine = bool(_msg_attr(target_msg, "mine", False))
        if not t_mine or (t_sender and t_sender != sender):
            raise SendRejected("只能撤回你自己发出的消息，未发出", status=403, code="RECALL_NOT_OWN_MESSAGE")
        msg_at = float(_msg_attr(target_msg, "at", 0) or 0)
        if recall_win <= 0 or msg_at <= 0 or (float(now) - msg_at) > recall_win:
            raise SendRejected(
                "这条消息已超过当前允许的撤回时限（%.0f 秒），不能撤回，未发出" % recall_win,
                status=400,
                code="RECALL_WINDOW_EXCEEDED",
            )
    return {
        "chat_id": cid,
        "message_id": mid,
        "expected_sender_id": sender,
    }


def validate_reaction_request(
    *,
    chat_id: str,
    message_id: str,
    key: str,
    expected_sender_id: str,
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
) -> Dict[str, Any]:
    """Validate reaction add/remove parameters."""
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    mid = _check_safe_id(message_id, "消息 ID", code="INVALID_MESSAGE_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")
    if not isinstance(key, str) or not REACTION_KEY_RE.fullmatch(key):
        raise SendRejected("表情回应 key 格式不对（需匹配 [A-Za-z0-9_+-]{1,64}），未发出", status=400, code="INVALID_REACTION_KEY")
    _check_target_message(
        chat_id=cid,
        target_id=mid,
        target_msg=target_msg,
        target_tombstoned=target_tombstoned,
        target_missing=target_missing,
        label="表情回应的目标消息",
    )
    return {
        "chat_id": cid,
        "message_id": mid,
        "key": key,
        "expected_sender_id": sender,
    }


def validate_reaction_readback(items: Any, *, key: str, want_mine: bool) -> None:
    """Verify GET /v1/messages/:id/reactions matches expected mine state; malformed or mismatch -> UncertainWriteError."""
    if not isinstance(items, list):
        raise UncertainWriteError("表情回应回读结果格式异常，结果不确定，请去飞书核对，不会重发", code="REACTION_READBACK_INVALID")
    found_mine = False
    for r in items:
        if not isinstance(r, dict):
            raise UncertainWriteError("表情回应回读条目格式异常，结果不确定，请去飞书核对，不会重发", code="REACTION_READBACK_INVALID")
        raw_key = r.get("key")
        if (not isinstance(raw_key, str) or not raw_key or raw_key != raw_key.strip()
                or any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw_key)):
            raise UncertainWriteError("表情回应回读条目缺少有效 key，结果不确定，请去飞书核对，不会重发", code="REACTION_READBACK_INVALID")
        if "mine" not in r or type(r.get("mine")) is not bool:
            raise UncertainWriteError("表情回应回读条目 mine 字段缺失或格式异常，结果不确定，请去飞书核对，不会重发", code="REACTION_READBACK_INVALID")
        if "count" not in r or type(r.get("count")) is not int or r["count"] < 0:
            raise UncertainWriteError("表情回应回读条目 count 字段缺失或格式异常，结果不确定，请去飞书核对，不会重发", code="REACTION_READBACK_INVALID")
        raw_mine = r["mine"]
        raw_cnt = r["count"]
        if raw_mine and raw_cnt == 0:
            raise UncertainWriteError("表情回应回读条目状态矛盾（mine=true 但 count=0），结果不确定，请去飞书核对，不会重发", code="REACTION_READBACK_INVALID")
        if raw_key == key and raw_mine:
            found_mine = True
    if found_mine != bool(want_mine):
        action = "添加" if want_mine else "撤回"
        raise UncertainWriteError(
            "%s表情回应 %s 后回读状态不一致（mine=%s），结果不确定，请去飞书核对，不会重发" % (action, key, found_mine),
            code="REACTION_READBACK_MISMATCH",
        )


def validate_mark_read_request(
    *,
    chat_id: str,
    message_id: str,
    position: int,
    expected_sender_id: str,
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
) -> Dict[str, Any]:
    """Validate explicit main-stream mark_read: strictly forbids single thread replies."""
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    mid = _check_safe_id(message_id, "消息 ID", code="INVALID_MESSAGE_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")
    if type(position) is not int or position <= 0:
        raise SendRejected("标已读需要大于 0 的主流消息 position，未发出", status=400, code="INVALID_READ_POSITION")
    _check_target_message(
        chat_id=cid,
        target_id=mid,
        target_msg=target_msg,
        target_tombstoned=target_tombstoned,
        target_missing=target_missing,
        label="标已读的目标消息",
    )
    if target_msg is not None:
        if _is_thread_reply(target_msg, mid):
            raise SendRejected(
                "严禁对单条话题内回复调用主流标已读，未发出",
                status=400,
                code="MARK_READ_THREAD_REPLY_FORBIDDEN",
            )
        t_pos = _msg_attr(target_msg, "position", None)
        if isinstance(t_pos, int) and t_pos <= 0:
            raise SendRejected(
                "目标消息没有有效的主流 position（可能位于话题内），禁止标已读，未发出",
                status=400,
                code="MARK_READ_THREAD_REPLY_FORBIDDEN",
            )
    return {
        "chat_id": cid,
        "message_id": mid,
        "position": int(position),
        "expected_sender_id": sender,
    }


def validate_mark_read_response(
    doc: Any,
    *,
    http_status: int,
    expected_chat_id: str,
    target_position: int,
) -> bool:
    """Only HTTP 200 with remote_confirmed == True and read_position >= target_position returns True.

    Any other status or remote_confirmed != True raises UncertainWriteError (NEVER treated as success).
    """
    if int(http_status) != 200 or not isinstance(doc, dict):
        raise UncertainWriteError(
            "外部服务未返回 200 确认已读响应，结果不确定，请去飞书核对，不会重发",
            status=int(http_status),
            code="MARK_READ_UNCONFIRMED",
        )
    if doc.get("remote_confirmed") is not True:
        raise UncertainWriteError(
            "外部服务未确认远端已读回执（remote_confirmed != true），结果不确定，请去飞书核对，不会重发",
            status=int(http_status),
            code="MARK_READ_NOT_REMOTE_CONFIRMED",
        )
    ret_chat = str(doc.get("chat_id") or "").strip()
    if expected_chat_id and ret_chat and ret_chat != expected_chat_id:
        raise UncertainWriteError(
            "外部服务返回的标已读会话 ID 与请求不一致，结果不确定，不会重发",
            status=int(http_status),
            code="MARK_READ_CHAT_MISMATCH",
        )
    rpos = doc.get("read_position")
    if rpos is not None:
        try:
            rpos_i = int(rpos)
        except (TypeError, ValueError):
            raise UncertainWriteError("外部服务返回的 read_position 格式异常，结果不确定", status=int(http_status),
                                      code="MARK_READ_INVALID_POSITION")
        if rpos_i < int(target_position):
            raise UncertainWriteError(
                "外部服务确认的已读位置（%d）小于目标位置（%d），结果不确定，不会重发" % (rpos_i, int(target_position)),
                status=int(http_status),
                code="MARK_READ_POSITION_SHORT",
            )
    return True


def validate_write_response(
    doc: Any,
    *,
    op_kind: str,
    http_status: int = 200,
    expected_chat_id: str = "",
) -> str:
    """Validate POST message/reply/file responses.

    Missing message_id, local:* placeholder IDs, or confirmed=False MUST raise UncertainWriteError
    so the caller records 'uncertain' and NEVER retries.
    """
    if not isinstance(doc, dict):
        raise UncertainWriteError(
            "外部服务返回了无法解析的写入响应，结果不确定，请去飞书核对，不会重发",
            status=http_status,
            code="INVALID_WRITE_RESPONSE",
        )
    mid = str(doc.get("message_id") or "").strip()
    if not mid:
        raise UncertainWriteError(
            "外部服务未返回正式消息 ID，结果不确定，请去飞书核对，不会重发",
            status=http_status,
            code="MISSING_MESSAGE_ID",
        )
    if mid.startswith("local:"):
        raise UncertainWriteError(
            "外部服务返回了本地占位消息 ID（%s），结果不确定，请去飞书核对，不会重发" % mid[:40],
            status=http_status,
            code="LOCAL_PLACEHOLDER",
        )
    if doc.get("confirmed") is False:
        raise UncertainWriteError(
            "外部服务尚未确认该消息已落盘（confirmed=false），结果不确定，请去飞书核对，不会重发",
            status=http_status,
            code="UNCONFIRMED_WRITE",
        )
    ret_chat = str(doc.get("chat_id") or "").strip()
    if expected_chat_id and ret_chat and ret_chat != expected_chat_id:
        raise UncertainWriteError(
            "外部服务返回的目标会话与请求不一致，结果不确定，请去飞书核对，不会重发",
            status=http_status,
            code="CHAT_MISMATCH_AFTER_WRITE",
        )
    return mid
