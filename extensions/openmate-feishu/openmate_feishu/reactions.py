"""Emoji in Feishu messages, and two writes as the user.

matefeishu_message_emotions (read-only; larkx #2003): for up to 50 messages of one chat this program knows, each one's
inline emoji keys (「[表情:KEY]」 in its text) and how many put each reaction on it. Never who did.

matefeishu_react (larkx #2006's larkx_react) and matefeishu_mark_read (larkx #2057's larkx_mark_read): writes as the
user, through the confirmed actions (actions.describe shows the card, actions.do runs once per request id). Each
target is checked again when it runs: a message of that very chat this program knows, the right kind; the write is
read back before it says done (a reaction's presence, the chat's read position), and one whose outcome is not known is
never tried again by itself. Nothing else ever marks a message read: receiving, history reads and polling do not.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Dict, Tuple

log = logging.getLogger("openmate.feishu.reactions")

EMOTIONS_TOOL = "matefeishu_message_emotions"
REACT_TOOL = "matefeishu_react"
MARK_READ_TOOL = "matefeishu_mark_read"
IDS_MOST = 50
KEY = re.compile(r"[A-Za-z0-9_+-]{1,64}")
INLINE = re.compile(r"\[表情:([A-Za-z0-9_+-]{1,64})\]")
BARE = "[表情]"  # what an older reading kept of an inline emoji


def _error(words: str):
    from openmate_core.wire import RPCError

    return RPCError(words)


def _signed_in(app) -> None:
    if app.store is None:
        raise _error("扩展还在启动，请稍后再试")
    if not app.signed_in:
        raise _error("还没有登录飞书")


# ---------------------------------------------------------------- matefeishu_message_emotions

def emotion_tools(app) -> Dict:
    schema = {
        "name": EMOTIONS_TOOL,
        "description": "读一个飞书会话里几条本地已知消息的表情：每条消息正文里的行内表情 key（正文里写作「[表情:KEY]」），和每种表情回应各有几个人点。"
                       "只给数量，不列谁点的。最多 50 条，按消息 id 返回 JSON。只读。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "会话 id（matefeishu_chats 或 /agent 上下文里的 chat=…）"},
            "message_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": IDS_MOST,
                            "description": "这个会话里的消息 id（matefeishu_messages 给出），1 到 50 个"}},
            "required": ["chat", "message_ids"]},
    }
    return {EMOTIONS_TOOL: (schema, lambda a: json.dumps(message_emotions(app, a), ensure_ascii=False))}


def message_emotions(app, a: Dict) -> Dict[str, dict]:
    """{message id: {"inline": [keys], "reactions": {key: count}}} of the known messages asked about (one with
    neither is left out). An older reading kept a bare 「[表情]」: such a message is read again by its id, and its keys
    are taken only when the rest of its text reads the same."""
    _signed_in(app)
    chat_id = str(a.get("chat") or "").strip()
    ids = a.get("message_ids")
    if not chat_id:
        raise _error("缺少会话 id（chat）")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= IDS_MOST
            or not all(isinstance(i, str) and i.strip() and i.strip() == i for i in ids)):
        raise _error("message_ids 要 1 到 50 个消息 id")
    texts: Dict[str, str] = {}
    for mid in dict.fromkeys(ids):
        row = app.store.message(chat_id, mid)  # this chat's own: an id of another chat is not known here
        if row is not None:
            texts[mid] = row.get("text") or ""
    if not texts:
        return {}
    backend = app.backend
    for mid, text in list(texts.items()):
        if BARE not in text:
            continue
        try:
            again = backend.quoted_message(chat_id, mid)
        except Exception as e:
            log.info("a message was not read again for its emoji (%s)", getattr(e, "kind", "") or type(e).__name__)
            continue
        if again is not None and again.chat_id == chat_id and INLINE.sub(BARE, again.text or "") == text:
            texts[mid] = again.text or ""
    out: Dict[str, dict] = {}
    for mid, text in texts.items():
        keys = INLINE.findall(text)
        if keys:
            out[mid] = {"inline": keys}
    try:
        counts = backend.reaction_counts(list(texts))
    except Exception as e:
        log.info("reactions were not read (%s)", getattr(e, "kind", "") or type(e).__name__)
        counts = {}
    for mid, reactions in counts.items():
        summary = {r["key"]: int(r["count"]) for r in reactions or [] if r.get("key") and int(r.get("count") or 0) > 0}
        if mid in texts and summary:
            out.setdefault(mid, {})["reactions"] = summary
    return out


# ---------------------------------------------------------------- the writes

def write_tools(app) -> Dict:
    react = {
        "name": REACT_TOOL,
        "description": "以我的身份在飞书里给一条消息加上或撤掉一个表情回应。每次都要我在确认卡片上确认。只能对本地已知的消息，"
                       "key 是飞书的表情 key（如 THUMBSUP、OK、DONE），active=true 加上、false 撤掉。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "会话 id"},
            "message_id": {"type": "string", "description": "这个会话里的消息 id"},
            "key": {"type": "string", "pattern": "^[A-Za-z0-9_+-]{1,64}$", "description": "飞书表情 key"},
            "active": {"type": "boolean", "description": "true 加上，false 撤掉"}},
            "required": ["chat", "message_id", "key", "active"]},
    }
    read = {
        "name": MARK_READ_TOOL,
        "description": "以我的身份把一个飞书会话标成已读，读到给出的这条消息为止。对方可能会看到我已读。每次都要我在确认卡片上确认。"
                       "只能是本地已知、别人发的消息；话题里的回复不行。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "会话 id"},
            "message_id": {"type": "string", "description": "这个会话里别人发的一条消息的 id：读到它为止"}},
            "required": ["chat", "message_id"]},
    }
    return {
        REACT_TOOL: (react, lambda a: _react_card(app, a), lambda a, key, as_asked: _react_do(app, a, key, as_asked)),
        MARK_READ_TOOL: (read, lambda a: _read_card(app, a), lambda a, key, as_asked: _read_do(app, a, key, as_asked)),
    }


def _chat_title(app, chat_id: str) -> str:
    from openmate_core import views

    return views.chat_name(app.store.get_chat(chat_id), chat_id)


def _quote(app, row: dict, most: int) -> str:
    from openmate_core import views
    from openmate_core.textutil import clip, one_line

    who = views.sender_of(row, app.me_name()) or "某人"
    return "%s 的「%s」" % (who, clip(one_line(row.get("text") or views.text_of(row)), most))


def _react_target(app, a: Dict) -> Tuple[dict, str, bool]:
    _signed_in(app)
    chat_id = str(a.get("chat") or "").strip()
    mid = str(a.get("message_id") or "").strip()
    key = a.get("key")
    active = a.get("active")
    if not chat_id or not mid:
        raise _error("缺少会话 id 或消息 id")
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise _error("表情 key 不对：要飞书的表情 key，如 THUMBSUP")
    if type(active) is not bool:
        raise _error("active 要写明 true（加上）或 false（撤掉）")
    row = app.store.message(chat_id, mid)
    if row is None:
        raise _error("这个会话里没有这条消息（只能对本地已知的消息）")
    if (row.get("type") or "").upper() == "SYSTEM":
        raise _error("系统消息不能加表情回应")
    return row, key, active


def _react_card(app, a: Dict) -> Tuple[str, str]:
    row, key, active = _react_target(app, a)
    title = _chat_title(app, row["chat_id"])
    summary = "以你本人的身份在『%s』%s表情回应 %s\n消息：%s" % (title, "添加" if active else "撤掉", key, _quote(app, row, 200))
    return title, summary


def _react_do(app, a: Dict, key: str, as_asked) -> dict:
    from openmate_core import write_gate
    from openmate_core.backend import BackendError, UncertainWriteError

    row, emoji, active = _react_target(app, a)
    chat_id, mid = row["chat_id"], row["id"]
    # the account it is done as, taken before as_asked checks it: the archive takes its reactions only for that one
    epoch = app.account_epoch()

    if getattr(app.backend, "supports_client_id", False) and hasattr(app, "journaled_write"):
        op_kind = "react" if active else "unreact"

        def run_ext(client_id: str) -> dict:
            as_asked()
            if not app.signed_in:
                raise _error("还没有登录飞书，没有改表情回应")
            sc = write_gate.current_scope(app)
            (app.backend.react if active else app.backend.unreact)(
                chat_id, mid, emoji,
                client_id=client_id, expected_user=sc.account_id, expected_tenant=sc.tenant_id,
            )
            try:
                now = app.backend.reaction_counts([mid]).get(mid)
            except BackendError as e:
                raise UncertainWriteError("改完没能读回表情回应（%s），结果不确定" % e.message, code="REACTION_READBACK_FAILED")
            if now is None or any(r.get("key") == emoji and r.get("mine") for r in now) != active:
                raise UncertainWriteError("飞书没有确认这次表情回应的改动", code="REACTION_READBACK_MISMATCH")
            if app.platform.archive_reactions:
                with app.owned(epoch) as ok:
                    if ok:
                        app.reaction_archive.note(chat_id, mid, now)
            return {"text": "已%s表情回应 %s" % ("添加" if active else "撤掉", emoji)}

        return app.journaled_write(
            key, 0, op_kind, "tool", run_ext,
            chat_id=chat_id, target_id=mid,
            request_digest=write_gate.args_digest(REACT_TOOL, a),
            mirror_legacy_key=key, legacy_kind=REACT_TOOL,
            tool_name=REACT_TOOL, tool_args=a,
            has_user_confirmation=True, gate_checked=True,
        )

    def run():
        as_asked()
        if not app.signed_in:
            raise _error("还没有登录飞书，没有改表情回应")
        (app.backend.react if active else app.backend.unreact)(chat_id, mid, emoji)
        # an answer alone does not say Feishu applied it: read the message's reactions back
        try:
            now = app.backend.reaction_counts([mid]).get(mid)
        except BackendError as e:
            raise BackendError("改完没能读回表情回应（%s），结果不确定" % e.message, "uncertain")
        if now is None or any(r.get("key") == emoji and r.get("mine") for r in now) != active:
            raise BackendError("飞书没有确认这次表情回应的改动", "uncertain")
        if app.platform.archive_reactions:
            with app.owned(epoch) as ok:  # another account's sign-in meanwhile: none of its archive's
                if ok:
                    app.reaction_archive.note(chat_id, mid, now)
        return {"text": "已%s表情回应 %s" % ("添加" if active else "撤掉", emoji)}

    return app.send_once(key, REACT_TOOL, run)


def _read_target(app, a: Dict) -> dict:
    _signed_in(app)
    chat_id = str(a.get("chat") or "").strip()
    mid = str(a.get("message_id") or "").strip()
    if not chat_id or not mid:
        raise _error("缺少会话 id 或消息 id")
    row = app.store.message(chat_id, mid)  # this chat's own: a message of another chat is not known here
    if row is None:
        raise _error("这个会话里没有这条消息（只能标本地已知的消息）")
    if row.get("mine"):
        raise _error("这是你自己发的消息，不用标已读")
    if (row.get("type") or "").upper() == "SYSTEM":
        raise _error("系统消息不能用来标已读")
    if int(row.get("position") or 0) <= 0:
        raise _error("这条消息没有在会话里的位置，标不了已读")
    if ((row.get("root_id") and row["root_id"] != row["id"])
            or (row.get("thread_id") and row["thread_id"] != row["id"])):
        raise _error("话题里的回复标不了已读（飞书按会话的位置记已读）")
    return row


def _read_card(app, a: Dict) -> Tuple[str, str]:
    row = _read_target(app, a)
    title = _chat_title(app, row["chat_id"])
    return title, "以你本人的身份把『%s』标为已读，读到 %s 为止。\n对方可能会看到你已读。" % (title, _quote(app, row, 100))


def _read_do(app, a: Dict, key: str, as_asked) -> dict:
    from openmate_core import write_gate
    from openmate_core.backend import BackendError, UncertainWriteError

    row = _read_target(app, a)

    if getattr(app.backend, "supports_client_id", False) and hasattr(app, "journaled_write"):
        def run_ext(client_id: str) -> dict:
            as_asked()
            if not app.signed_in:
                raise _error("还没有登录飞书，没有标已读")
            sc = write_gate.current_scope(app)
            if not app.backend.mark_read(
                row["chat_id"], row["id"], int(row["position"]),
                client_id=client_id, expected_user=sc.account_id, expected_tenant=sc.tenant_id,
            ):
                raise UncertainWriteError("飞书没有确认已读", code="MARK_READ_UNCONFIRMED")
            return {"text": "已标为已读"}

        return app.journaled_write(
            key, 0, "mark_read", "tool", run_ext,
            chat_id=row["chat_id"], target_id=row["id"],
            request_digest=write_gate.args_digest(MARK_READ_TOOL, a),
            mirror_legacy_key=key, legacy_kind=MARK_READ_TOOL,
            tool_name=MARK_READ_TOOL, tool_args=a,
            has_user_confirmation=True, gate_checked=True,
        )

    def run():
        as_asked()
        if not app.signed_in:
            raise _error("还没有登录飞书，没有标已读")
        if not app.backend.mark_read(row["chat_id"], row["id"], int(row["position"])):
            raise BackendError("飞书没有确认已读", "uncertain")
        return {"text": "已标为已读"}

    return app.send_once(key, MARK_READ_TOOL, run)
