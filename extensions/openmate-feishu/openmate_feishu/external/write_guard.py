"""Phase 2B pre-flight write validation matrix for OpenMate neutral external backend.

Pure Python 3.9+ standard library, MIT-compatible.

Allowed Phase 2B operations ONLY (strictly under confirm_only + hub_write_token):
1. create_dm: POST /v1/conversations/dm (validates returned chat_id non-empty & peer_id == target_user_id)
2. send_text: POST /v1/conversations/:id/messages (plain text only, non-empty, length cap, expected_sender_id)
3. send_reply (direct): POST /v1/messages/:id/replies with reply_mode="direct" (ordinary group/dm main-stream quote,
   target belongs to chat, not recalled/tombstoned, not in a topic group, no root / to_chat=False)

Every Phase 2C/2D capability (opening threads, thread replies, to_chat=True, real @ mentions, rich formatting,
images, files, edits, recalls, reactions, mark_read, doc comments) MUST raise SendRejected and NEVER silently
downgrade to a plain main-stream message.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

from openmate_core.backend import Message, SendRejected, UncertainWriteError

PHASE_2B_ALLOWED_OPS = frozenset(("create_dm", "send_text", "send_reply"))
TEXT_MAX_LEN = 8000
_SAFE_ID_RE = re.compile(r"^[^\x00-\x20\x7f/\\]{1,128}$")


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
    """Explicitly reject any Phase 2C/2D write operation without silent fallback."""
    raise SendRejected(
        "当前外部飞书后端（Phase 2B）暂未开放「%s」写入能力，未发出" % str(op_kind or "unknown"),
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
    in_thread: bool = False,
    attachments: Any = None,
    has_image: bool = False,
    topic_mode: bool = False,
    target_msg: Any = None,
    target_tombstoned: bool = False,
    target_missing: bool = False,
) -> Tuple[str, Dict[str, Any]]:
    """Run the full Phase 2B pre-flight matrix for send_text and send_reply(direct).

    Returns (op_kind, validated_fields) where op_kind is 'send_text' or 'send_reply'.
    Any unsupported Phase 2C feature raises SendRejected and never downgrades.
    """
    # 1. Hard-reject all Phase 2C features first (zero silent downgrade to plain main-stream message).
    if to_chat:
        raise SendRejected(
            "当前外部后端不支持将话题回复同时同步到群主流（to_chat=True），未发出",
            status=403,
            code="UNSUPPORTED_TO_CHAT",
        )
    if str(root or "").strip() or in_thread:
        raise SendRejected(
            "当前外部后端（Phase 2B）暂不支持开话题或话题内回复，未发出",
            status=403,
            code="UNSUPPORTED_THREAD_WRITE",
        )
    if mentions:
        raise SendRejected(
            "当前外部后端（Phase 2B）暂不支持发送真 @ 提及（mentions），未发出",
            status=403,
            code="UNSUPPORTED_MENTIONS",
        )
    if rich:
        raise SendRejected(
            "当前外部后端（Phase 2B）暂不支持富文本格式发送，未发出",
            status=403,
            code="UNSUPPORTED_RICH_TEXT",
        )
    if attachments or has_image:
        raise SendRejected(
            "当前外部后端（Phase 2B）暂不支持发送图片或文件附件，未发出",
            status=403,
            code="UNSUPPORTED_ATTACHMENT",
        )
    if topic_mode:
        raise SendRejected(
            "当前外部后端（Phase 2B）暂不支持在话题群发送或回复消息，未发出",
            status=403,
            code="UNSUPPORTED_TOPIC_GROUP",
        )

    # 2. Required base fields.
    cid = _check_safe_id(chat_id, "会话 ID", code="INVALID_CHAT_ID")
    sender = _check_safe_id(expected_sender_id, "发送者账号 ID", code="IDENTITY_MISMATCH")
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise SendRejected("消息正文不能为空或包含非法字符，未发出", status=400, code="INVALID_TEXT")
    if len(text) > TEXT_MAX_LEN:
        raise SendRejected("消息正文超过长度上限（最多 %d 字），未发出" % TEXT_MAX_LEN, status=400, code="TEXT_TOO_LONG")

    # 3. Direct plain text send.
    rep = str(reply_to or "").strip()
    if not rep:
        return "send_text", {
            "chat_id": cid,
            "text": text,
            "expected_sender_id": sender,
        }

    # 4. Ordinary main-stream direct quote reply (reply_mode="direct").
    rep = _check_safe_id(rep, "引用消息 ID", code="INVALID_REPLY_TARGET")
    if target_tombstoned:
        raise SendRejected("要引用的目标消息已撤回、删除或受限，未发出", status=409, code="REPLY_TARGET_RECALLED")
    if target_missing:
        raise SendRejected("找不到要引用的目标消息或不属于该会话，未发出", status=404, code="REPLY_TARGET_NOT_FOUND")
    if target_msg is not None:
        t_chat = str(_msg_attr(target_msg, "chat_id", "") or "").strip()
        if t_chat and t_chat != cid:
            raise SendRejected("要引用的目标消息不属于当前会话，未发出", status=409, code="REPLY_TARGET_WRONG_CHAT")
        sec = str(_msg_attr(target_msg, "security_state", "normal") or "normal").strip().lower()
        t_type = str(_msg_attr(target_msg, "type", "") or "").strip().upper()
        if (sec != "normal" or bool(_msg_attr(target_msg, "blocked", False))
                or bool(_msg_attr(target_msg, "recalled", False))
                or bool(_msg_attr(target_msg, "deleted", False))
                or t_type == "SYSTEM"):
            raise SendRejected("要引用的目标消息已撤回、受限或为系统消息，未发出", status=409, code="REPLY_TARGET_RECALLED")
        t_id = str(_msg_attr(target_msg, "id", "") or rep).strip()
        t_root = str(_msg_attr(target_msg, "root_id", "") or "").strip()
        t_thread = str(_msg_attr(target_msg, "thread_id", "") or "").strip()
        t_tpos = _msg_attr(target_msg, "thread_position", None)
        t_placement = str(_msg_attr(target_msg, "placement", "") or "").strip().lower()
        if (t_root
                or (t_thread and t_thread != t_id)
                or (isinstance(t_tpos, int) and t_tpos > 0)
                or t_placement in ("thread", "thread_chat")):
            raise SendRejected(
                "当前外部后端（Phase 2B）仅支持普通群主流引用回复，不支持回复话题内消息，未发出",
                status=403,
                code="UNSUPPORTED_THREAD_WRITE",
            )
    return "send_reply", {
        "chat_id": cid,
        "reply_to": rep,
        "text": text,
        "reply_mode": "direct",
        "expected_sender_id": sender,
    }


def validate_write_response(
    doc: Any,
    *,
    op_kind: str,
    http_status: int = 200,
    expected_chat_id: str = "",
) -> str:
    """Validate POST message/reply responses.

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
