"""matefeishu_edit: change the text of a message the user sent, as the user (larkx 0.6.0's larkx_edit,
nwverse/persona-extensions PR #2129, written here anew on this program's confirmed actions and Backend.edit).

Every call is a confirm card (actions.describe; the manifest's confirm_always covers every matefeishu_* write): the
chat, the message's whole text now and its whole text after. actions.do runs once per request id (send_once), checks
the target again (a text message of the user's own in that very chat, this program knows, sent less than a day ago:
Feishu edits those), edits it, then reads the message back from Feishu: only the new text read back is done; anything
else, a refusal included, is an outcome not known, never tried again by itself.
"""

from __future__ import annotations

import logging
import time
from typing import Dict, Optional, Tuple

log = logging.getLogger("openmate.feishu.edit")

EDIT_TOOL = "matefeishu_edit"
TEXT_MOST = 4000  # the new text, at most this many characters
WINDOW = 24 * 3600.0  # Feishu edits a message sent this recently


def _error(words: str):
    from openmate_core.wire import RPCError

    return RPCError(words)


def write_tools(app) -> Dict:
    schema = {
        "name": EDIT_TOOL,
        "description": "以我的身份修改我自己在飞书里发过的一条文字消息，改成给出的全文（对方会看到「已编辑」）。只在我明确要求改某条消息时用，"
                       "不要自己决定去改。每次都要我在确认卡片上确认，卡片上有原文和改后的全文。只能改本地已知的、我自己发的、"
                       "24 小时内的文字消息；@ 写成文字不会变成真的 @。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "会话 id"},
            "message_id": {"type": "string", "description": "这个会话里我自己发的那条消息的 id"},
            "text": {"type": "string", "description": "改后的完整文字（整条替换，不是追加）"}},
            "required": ["chat", "message_id", "text"]},
    }
    return {EDIT_TOOL: (schema, lambda a: _card(app, a), lambda a, key, as_asked: _do(app, a, key, as_asked))}


def _effective_limits(app) -> Tuple[int, float]:
    max_len, window = TEXT_MOST, WINDOW
    get_cfg = getattr(getattr(app, "backend", None), "operation_config", None)
    if callable(get_cfg):
        try:
            cfg = get_cfg() or {}
            if cfg.get("max_text_length") is not None:
                max_len = min(max_len, max(0, int(cfg["max_text_length"])))
            if cfg.get("edit_window_seconds") is not None:
                window = min(window, max(0.0, float(cfg["edit_window_seconds"])))
        except Exception:
            pass
    return max_len, window


def _target(app, a: Dict) -> Tuple[dict, str]:
    if app.store is None:
        raise _error("扩展还在启动，请稍后再试")
    if not app.signed_in:
        raise _error("还没有登录飞书")
    chat_id = str(a.get("chat") or "").strip()
    mid = str(a.get("message_id") or "").strip()
    text = a.get("text")
    max_len, window = _effective_limits(app)
    if not chat_id or not mid:
        raise _error("缺少会话 id 或消息 id")
    if not isinstance(text, str) or not text.strip():
        raise _error("改后的内容是空的")
    if len(text) > max_len:
        raise _error("改后的内容太长（最多 %d 个字）" % max_len)
    row = app.store.message(chat_id, mid)  # this chat's own: a message of another chat is not known here
    if row is None:
        raise _error("这个会话里没有这条消息（只能改本地已知的消息）")
    if not row.get("mine"):
        raise _error("这不是你自己发的消息，改不了")
    if (row.get("type") or "TEXT").upper() != "TEXT" or row.get("blocked"):
        raise _error("只能改文字消息（这条是 %s）" % (row.get("type") or "").upper())
    clock_fn = getattr(getattr(app, "backend", None), "_clock", None)
    now_ts = float(clock_fn()) if callable(clock_fn) else time.time()
    if window <= 0 or float(row.get("at") or 0) < now_ts - window:
        if window >= WINDOW:
            raise _error("这条消息发出已超过 24 小时，飞书不让再改")
        raise _error("这条消息发出已超过当前允许的编辑时限（%d 秒），飞书不让再改" % int(window))
    if text.strip() == (row.get("text") or "").strip():  # (the read-back compares without the ends' blanks too)
        raise _error("改后的内容和原文一样，不用改")
    return row, text


def _card(app, a: Dict) -> Tuple[str, str]:
    from openmate_core import views

    row, text = _target(app, a)
    title = views.chat_name(app.store.get_chat(row["chat_id"]), row["chat_id"])
    summary = ("以你本人的身份修改你在『%s』发过的一条消息（对方会看到「已编辑」）\n原文（全文）：\n%s\n\n改后（全文）：\n%s"
               % (title, row.get("text") or "", text))
    return title, summary


def _read_back(app, chat_id: str, row: dict):
    """The message as Feishu has it now (by its id, else its position), None when it could not be read."""
    backend = app.backend
    again = backend.quoted_message(chat_id, row["id"])
    if again is not None and again.id == row["id"] and again.chat_id == chat_id:
        return again
    pos = int(row.get("position") or 0)
    if pos > 0 and not row.get("root_id"):
        for m in backend.history(chat_id, pos + 1, 3) or []:
            if m.id == row["id"] and m.chat_id == chat_id:
                return m
    return None


def _do(app, a: Dict, key: str, as_asked) -> dict:
    from openmate_core import write_gate
    from openmate_core.backend import BackendError, SendRejected, UncertainWriteError

    row, text = _target(app, a)
    chat_id, mid = row["chat_id"], row["id"]

    if getattr(app.backend, "supports_client_id", False) and hasattr(app, "journaled_write"):
        def run_ext(client_id: str) -> dict:
            as_asked()
            if not app.signed_in:
                raise _error("还没有登录飞书，没有修改")
            epoch = app.account_epoch()
            sc = write_gate.current_scope(app)
            app.backend.edit(
                chat_id, mid, text,
                client_id=client_id, expected_user=sc.account_id, expected_tenant=sc.tenant_id,
            )
            try:
                now = _read_back(app, chat_id, row)
            except BackendError as e:
                raise UncertainWriteError("改完没能读回这条消息（%s），结果不确定" % e.message, code="EDIT_READBACK_FAILED")
            if now is None or (now.text or "").strip() != text.strip():
                raise UncertainWriteError("读回的内容不是改后的，结果不确定", code="EDIT_READBACK_MISMATCH")
            try:
                app.ingest([now], live=False, epoch=epoch)
            except Exception as e:
                log.info("the edited message was not stored again (%s)", type(e).__name__)
            return {"text": "已修改这条消息", "message_ref": mid}

        return app.journaled_write(
            key, 0, "edit", "tool", run_ext,
            chat_id=chat_id, target_id=mid,
            request_digest=write_gate.args_digest(EDIT_TOOL, a),
            mirror_legacy_key=key, legacy_kind=EDIT_TOOL,
            tool_name=EDIT_TOOL, tool_args=a,
            has_user_confirmation=True, gate_checked=True,
        )

    def run():
        as_asked()
        if not app.signed_in:
            raise _error("还没有登录飞书，没有修改")
        epoch = app.account_epoch()
        failed: Optional[BackendError] = None
        try:
            app.backend.edit(chat_id, mid, text)
        except SendRejected:
            raise
        except BackendError as e:
            failed = e  # a refusal, or no answer: what Feishu holds now decides
        try:
            now = _read_back(app, chat_id, row)
        except BackendError as e:
            raise BackendError("改完没能读回这条消息（%s），结果不确定" % e.message, "uncertain")
        if now is None or (now.text or "").strip() != text.strip():
            why = "飞书没有接受这次修改：%s" % failed.message if failed is not None else "读回的内容不是改后的"
            raise BackendError("%s，结果不确定" % why, "uncertain")
        try:  # the stored line says what Feishu holds now (the edit's push may come late, or never)
            app.ingest([now], live=False, epoch=epoch)
        except Exception as e:
            log.info("the edited message was not stored again (%s)", type(e).__name__)
        return {"text": "已修改这条消息", "message_ref": mid}

    return app.send_once(key, EDIT_TOOL, run)
