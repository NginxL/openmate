"""The connector's read tools and actions (writes after confirmation through the hub).

Names are <connector id>_<what>, so another platform's connector reuses this module with its own prefix.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import os

import hashlib
import threading

from . import cards, images, modelimages, paging, spill, views, write_gate
from .backend import BackendError, SendRejected, UncertainWriteError
from . import markup
from .store import deterministic_client_id
from .textutil import clip, local_stamp, mention_spans, one_line
from .wire import RPCError

log = logging.getLogger("openmate.tools")

TEXT_MOST = 8000  # characters in one message the actions send


def _obj(props: Dict[str, Any], required: Optional[List[str]] = None) -> dict:
    s: Dict[str, Any] = {"type": "object", "properties": props}
    if required:
        s["required"] = required
    return s


def _messages_tool(app, c: str, p: str) -> dict:
    props: Dict[str, Any] = {
        "chat": {"type": "string", "description": "会话 id（%s_chats 或 %s_search 给出）" % (c, c)},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "条数，默认 20"},
        "before": {"type": "string", "description": "上一页返回的 before，往前翻时用"},
        "thread": {"type": "string", "description": "话题根消息 id，可选"},
        "since": {"type": "string", "description": "从这个时间起，如 2026-11-12 15:49 或 2026-11-12（我的时区），可选"},
        "until": {"type": "string", "description": "到这个时间为止，格式同 since，只写日期时含这一整天，可选"},
        "query": {"type": "string", "description": "关键词，可选；多个词用空格隔开，要全部出现"},
        "spill_id": {"type": "string", "description": "可选：超长结果落盘后返回的 spill_id（仅限当前账号和当前 chat），用于跨机按行分段读取"},
        "start_line": {"type": "integer", "minimum": 1, "description": "可选：配合 spill_id 使用，从第几物理行开始读（从 1 开始）"},
        "line_count": {"type": "integer", "minimum": 1, "maximum": 200, "description": "可选：配合 spill_id 使用，一次最多读多少行（默认 80，上限 200）"},
        "line_offset": {"type": "integer", "minimum": 0, "default": 0, "description": "可选：配合 spill_id 使用，超长单行按字符偏移续读（从 0 开始，默认 0）"},
    }
    desc = ("读一个%s会话的消息，从旧到新，每页最多 50 条；用返回的 before 往前翻。给 thread 只看一个话题。"
            "给 since / until 只看一段时间，给 query 只看含这个词的消息（内容或发送人），不够时会去%s补读更早的历史。"
            "结果超长落盘后，可传 spill_id + start_line + line_count（超长单行可配合 line_offset 按字符偏移续读）按物理行分段读取（仅限同一账号与同一会话，跨机通用）。" % (p, p))
    return {"name": c + "_messages", "description": desc, "input_schema": _obj(props, ["chat"])}


def read_tools(app) -> List[dict]:
    c, p = app.cid, app.platform.name
    tools = [
        {"name": c + "_status", "description": "%s连接器的状态：是否登录、实时连接是否正常、最近收到消息的时间、本地记录了多少会话。" % p,
         "input_schema": _obj({})},
        _chats_tool(app, c, p),
        _messages_tool(app, c, p),
        {"name": c + "_search", "description": "在%s里搜人和群，返回用户 id（给 %s_send_dm）或群的会话 id（给 %s_send、%s_messages）。" % (p, c, c, c),
         "input_schema": _obj({"query": {"type": "string", "description": "名字或关键词"},
                               "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "最多几个，默认 20"}}, ["query"])},
        _agent_reply_tool(app, c, p),
    ]
    if _has_docs(app):  # Feishu's place for it: before the /agent reply
        tools.insert(4, _DOCS_TOOL(c, p))
    return tools + [schema for schema, _ in _page_tools(app).values()]


def _chats_tool(app, c: str, p: str) -> dict:
    props = {"query": {"type": "string", "description": "按会话名过滤，可选"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "最多几个，默认 30"}}
    what = "最近活跃的%s会话（私聊和群），按最近消息排序，带会话 id、类型和还没回的消息数。可以按名字过滤。" % p
    if getattr(app.platform, "read_states", False):  # Feishu: its read positions say what is unread (larkx 0.5.0)
        props["unread_only"] = {"type": "boolean", "description": "true：只列%s里还有未读消息的会话" % p}
        what = what[:-len("可以按名字过滤。")] + "以及%s里的未读数。可以按名字过滤，或只看有未读的。" % p
    return {"name": c + "_chats", "description": what, "input_schema": _obj(props)}


def _agent_reply_tool(app, c: str, p: str) -> dict:
    """The /agent reply tool; progress (edited in place) only where the service can edit a message."""
    words = (cards.REPLY_WORDS if cards.enabled(app) else
             _text_words(app) if getattr(app.backend, "can_format", False) else "要回复的内容（纯文本）")
    props = {"request": {"type": "string", "description": "这次 /agent 请求的 id（请求说明里给出）"},
             "text": {"type": "string", "description": words}}
    if getattr(app.platform, "can_edit", True):
        props["progress"] = {"type": "boolean", "description": "true 表示这是中途进度：原地更新同一条进度消息，不另发新消息。最终结果不要带它"}
        what = "可以多次调用发进度，不要编造没做到的事。"
    else:
        what = "只回复一次最终结果（%s不能编辑消息，进度不发），不要编造没做到的事。" % p
    if getattr(app.platform, "verify_at", None) is not None and getattr(app.backend, "can_mention", False):
        props["at"] = {"type": "array", "maxItems": 20, "description": "可选：要真正 @ 的人或机器人，[{\"id\": 用户 id, \"name\": 准确显示名}]，"
                       "用 %s_members 查到的；text 里要原样写「@显示名」。只给最终回复用，进度消息不能带" % c,
                       "items": {"type": "object", "required": ["id", "name"],
                                 "properties": {"id": {"type": "string"}, "name": {"type": "string"}}}}
        what += "回复默认就是答给提问的人，不要另外称呼或 @ 谁；正文里打的「@名字」只是普通文字，要真 @ 就用 at。"
    if getattr(app.backend, "can_send_images", False):
        props["image"] = {"type": "string", "description": "可选：随最终回复一起发的一张图片的绝对路径（PNG 或 JPG，放在 /tmp 下，最多 10 MB），比如流程图、表格。文字先发，图片紧跟着单独发出；进度消息、自动代答不能带图"}
        what += "要发图片就在同一次调用里带上 image（之后不能再单独补发）。"
    return {"name": c + "_agent_reply",
            "description": "只给 /agent 用：把处理结果以我的身份回复到发出 /agent 的那个%s话题。request 必须是这次请求给出的 id；" % p + what,
            "input_schema": _obj(props, ["request", "text"])}


def _has_docs(app) -> bool:
    """Only a platform with documents (doc_hosts: Feishu's) offers the lark-cli document search."""
    return bool(getattr(app.platform, "doc_hosts", ()))


def _DOCS_TOOL(c: str, p: str) -> dict:  # noqa: N802
    return {"name": c + "_docs", "description": "通过管理端的 lark-cli 只读集成搜%s文档（标题、链接、摘要）。管理端没开启这个集成时会说明。" % p,
            "input_schema": _obj({"query": {"type": "string", "description": "关键词"},
                                  "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "最多几个，默认 10"}}, ["query"])}


def _page_tools(app) -> dict:
    """The read tools the platform's pages add (UI.tools: the StarkMesh quota, say; none from an app without pages),
    and the platform's own (Platform.tools: WeChat's matewechat_media)."""
    ui = getattr(app, "_ui", None)
    out = dict(ui().tools()) if ui is not None else {}
    extra = getattr(getattr(app, "platform", None), "tools", None)
    if extra is not None:
        out.update(extra(app))
    return out


MENTIONS_MOST = 20  # people one message @-s at most
_USER_ID = re.compile(r"[A-Za-z0-9_.:@-]{1,64}")  # what a user id looks like on any platform (the backend checks its own)


# what the send tools say of the Markdown subset (markup) where the backend can_format
FORMAT_WORDS = ("完整内容。可以用 Markdown 的这几种写法排版，发出去按%s的格式显示：**粗体**；[文字](https://链接)（只认 http/https，"
                "裸链接照原样发）；以「- 」开头的行是无序列表，「1. 」开头的是有序列表，下一级缩进三格；`行内代码`；```围栏代码块```"
                "（开头的 ``` 后可写语言）；「# 」开头的行显示成加粗的一行；「> 」开头的是引用；空一行另起一段。"
                "别的写法（单个 *、表格、图片等）照原样发。一种都不用就按纯文本发")


def _text_words(app) -> str:
    """The text field's description: the Markdown subset where the backend can_format, plain text else."""
    if getattr(app.backend, "can_format", False):
        return FORMAT_WORDS % app.platform.name
    return "完整内容（纯文本）"


def _rich(app, text: str, names=()) -> bool:
    """Whether the text goes as formatted text: it uses the subset (markup.formatted; the names to @ are no markup)
    and the backend can_format."""
    return bool(getattr(app.backend, "can_format", False)) and markup.formatted(text, names)


def _platform_writes(app) -> dict:
    extra = getattr(app.platform, "write_tools", None)
    return extra(app) if extra is not None else {}


def write_tools(app) -> List[dict]:
    c, p = app.cid, app.platform.name
    send = {"chat": {"type": "string", "description": "会话 id"},
            "text": {"type": "string", "description": _text_words(app)},
            "reply_to": {"type": "string", "description": "要回复的消息 id，可选"}}
    what = "以我的身份在%s会话（私聊或群）里发一条消息，可以回复某条消息。每次都要我在确认卡片上确认全文和发给谁。" % p
    if getattr(app.backend, "can_mention", False):
        send["at"] = {"type": "array", "items": {"type": "string"}, "maxItems": MENTIONS_MOST,
                      "description": "要 @ 的人的用户 id（%s_search 或消息里给出），可选。正文里写到的「@名字」会变成真正的 @，"
                                     "没写到的放在最前面；只在正文里手写 @名字 不会提醒到人" % c}
        what += "要提醒谁就把他放进 at。"
    if getattr(app.backend, "topic_groups", False):
        what += "话题群和开了话题模式的群里，不给 reply_to 会开一个新话题，给 reply_to 就回复到那条所在的话题。"
    dm = {"user": {"type": "string", "description": "对方的用户 id（%s_search 给出）" % c},
          "text": {"type": "string", "description": _text_words(app)}}
    dm_what = "以我的身份私聊一个%s用户（没有私聊会话时先建一个）。每次都要我在确认卡片上确认全文和发给谁。" % p
    if _tool_images(app):
        send["image"] = dm["image"] = {"type": "string", "description": IMAGE_WORDS}
        what += "要发图片就带上 image：文字先发，图片紧跟着单独发出。"
        dm_what += "要发图片就带上 image：文字先发，图片紧跟着单独发出。"
    return [
        {"name": c + "_send", "description": what, "input_schema": _obj(send, ["chat", "text"])},
        {"name": c + "_send_dm", "description": dm_what, "input_schema": _obj(dm, ["user", "text"])},
    ] + [schema for schema, _, _ in _platform_writes(app).values()]


def _args(params: dict) -> dict:
    a = params.get("args")
    if a is None:
        return {}
    if isinstance(a, str):
        try:
            a = json.loads(a)
        except ValueError:
            raise RPCError("参数不是 JSON 对象")
    if not isinstance(a, dict):
        raise RPCError("参数不是 JSON 对象")
    return a


def _need(a: dict, key: str, what: str) -> str:
    v = a.get(key)
    if not isinstance(v, str) or not v.strip():
        raise RPCError("缺少%s（%s）" % (what, key))
    return v.strip() if key != "text" else v


def _limit(a: dict, default: int, most: int) -> int:
    try:
        n = int(a.get("limit") or default)
    except (TypeError, ValueError):
        n = default
    return max(1, min(most, n))


def _require_store(app) -> None:
    if app.store is None:
        raise RPCError("扩展还在启动，请稍后再试")


# ---------------------------------------------------------------- reads


def call_tool(app, params: dict) -> dict:
    name = str(params.get("name") or "")
    a = _args(params)
    c = app.cid
    fn = {
        c + "_status": _status,
        c + "_chats": _chats,
        c + "_messages": _messages,
        c + "_search": _search,
        c + "_docs": _docs if _has_docs(app) else None,
        c + "_agent_reply": _agent_reply,
    }.get(name)
    if fn is not None:
        return {"text": fn(app, a)}
    page_tool = _page_tools(app).get(name)
    if page_tool is None:
        raise RPCError("没有这个工具：%s" % name)
    out = page_tool[1](a)
    if not isinstance(out, dict):
        return {"text": out}
    # a platform tool's pictures for the model (modelimages): only to a hub that takes them, else the text alone
    answer = {"text": str(out.get("text") or "")}
    if out.get("images") and modelimages.CAPABILITY in getattr(app, "hub_capabilities", ()):
        answer["images"] = list(out["images"])
    return answer


def _status(app, a: dict) -> str:
    st = app.m_status({})
    p = app.platform.name
    words = {"ok": "已连接", "not_signed_in": "没有登录", "not_configured": "还没设置好", "error": "有问题",
             "starting": "正在启动"}
    lines = ["%s：%s%s" % (app.manifest.get("name", p), words.get(st["state"], st["state"]),
                           "，账号 " + st["account"] if st.get("account") else "")]
    if st.get("error"):
        lines.append("原因：" + st["error"])
    if app.manifest.get("version"):  # what runs now, as this process says it (a check after an upgrade)
        lines.append("运行版本：%s %s" % (app.manifest.get("id", ""), app.manifest["version"]))
    if app.last_event:
        lines.append("最近收到消息：" + local_stamp(app.last_event, app.tz))
    if app.last_sync:
        lines.append("最近补收历史：" + local_stamp(app.last_sync, app.tz))
    if app.store is not None:
        lines.append("本地记录：%d 个会话，%d 条消息" % (len(app.store.chats_recent(100000)), app.store.message_count()))
    if app.agent is not None:
        also = "、".join([app.agent.prefix] + list(getattr(app.agent, "aliases", None) or ()))
        lines.append("「！」请求：" + ("已开启（以 ！ 或 ! 开头，也认 %s）" % also if app.agent.enabled else "没有开启"))
    extra_status = getattr(app.backend, "status_lines", None)
    if callable(extra_status):
        try:
            for extra_line in extra_status(app.tz) or ():
                if extra_line:
                    lines.append(str(extra_line))
        except Exception:
            log.debug("backend status_lines failed", exc_info=True)
    return "\n".join(lines)


def _read_states_enabled_for_tools(app) -> bool:
    if not getattr(app.platform, "read_states", False):
        return False
    if hasattr(app, "_settle_remote_read_active") and hasattr(app, "_settle_done_mark_active"):
        return bool(app._settle_remote_read_active() or app._settle_done_mark_active())
    return True


def _unread(app, chats: List[dict]) -> Dict[str, int]:
    """{chat id: lines not read in the service's own client} by the read positions it said (Platform.read_states
    and active remote-read / done-mark settle dimensions; empty when both are disabled): ConnectorApp.unread_lines."""
    if not _read_states_enabled_for_tools(app):
        return {}
    store = app.store
    reads = store.read_states([c["id"] for c in chats], store.meta_get("account_id"))
    return {cid: len(app.unread_lines(cid, st)) for cid, st in reads.items()}


def _chats(app, a: dict) -> str:
    _require_store(app)
    epoch = app.account_epoch()  # one account's store and read states: another's sign-in while it reads ends it
    out = _chats_read(app, a)
    if epoch != app.account_epoch():
        raise RPCError("刚换了%s账号，请重新列会话" % app.platform.name)
    return out


def _chats_read(app, a: dict) -> str:
    query = str(a.get("query") or "").strip()
    platform_reads = bool(getattr(app.platform, "read_states", False))
    read_states_active = _read_states_enabled_for_tools(app)
    only = platform_reads and a.get("unread_only") is True
    if a.get("unread_only") is not None and platform_reads and type(a.get("unread_only")) is not bool:
        raise RPCError("unread_only 要写 true 或 false")
    limit = _limit(a, 30, 100)
    chats = app.store.chats_recent(max(limit, 300) if only else limit, query)
    unread = _unread(app, chats) if read_states_active else {}
    if only:
        chats = [ch for ch in chats if unread.get(ch["id"])][:limit]
    if not chats:
        return ("没有找到%s会话" % ("有未读消息的" if only else "")) + ("（过滤：%s）" % query if query else "")
    me = app.me_name()
    lines = ["最近的%s会话（按最近消息排序）：" % app.platform.name]
    for ch in chats:
        rows = [r for r in app.store.messages_before(ch["id"], None, 40) if not views.is_system(r) and views.has_content(r)]
        run = views.unanswered_run(rows)
        bits = [ch.get("name") or ch["id"], "私聊" if ch.get("kind") == "dm" else "群", "chat=" + ch["id"]]
        if ch.get("last_at"):
            bits.append("最近 " + local_stamp(ch["last_at"], app.tz))
        if run:
            bits.append("有 %d 条没回%s" % (len(run), "（@我）" if any(r.get("at_me") for r in run) else ""))
        elif rows:
            bits.append("最后一条是我发的")
        if unread.get(ch["id"]):
            bits.append("%s里未读 %d 条" % (app.platform.name, unread[ch["id"]]))
        lines.append("- " + " · ".join(bits))
    return "\n".join(lines)


def _current_auth_gen(app) -> Optional[int]:
    backend = getattr(app, "backend", None)
    if backend is None or not hasattr(backend, "_auth_generation"):
        return None
    try:
        return int(getattr(backend, "_auth_generation"))
    except (TypeError, ValueError):
        return None


def _messages(app, a: dict) -> str:
    # Snapshot account identity, epoch, and backend auth_generation BEFORE reading any messages
    # so an account switch mid-read or mid-spill never attributes/leaks account A's data under B.
    epoch = app.account_epoch()
    snap_acct = _current_account_id(app)
    snap_gen = _current_auth_gen(app)
    out = _messages_read(app, a, epoch, snap_acct=snap_acct, snap_gen=snap_gen)
    if (epoch != app.account_epoch()
            or (snap_acct and _current_account_id(app) != snap_acct)
            or (snap_gen is not None and _current_auth_gen(app) != snap_gen)):
        raise RPCError("刚换了%s账号，请重新读这个会话" % app.platform.name)
    return out


def _current_account_id(app) -> str:
    acct = getattr(app, "account", None)
    store = getattr(app, "store", None)
    return str(
        (getattr(acct, "id", "") if acct is not None else "")
        or getattr(app, "_owner", "")
        or (store.meta_get("account_id") if store is not None else "")
        or ""
    ).strip()


def _is_sanitized_tombstone_row(r: dict) -> bool:
    """True when a fetched row was already sanitized as a safe recalled/blocked notice with no body/media/quote."""
    return bool(r.get("blocked")) and not (r.get("media") or []) and not str(r.get("parent_id") or "").strip()


def _format_messages_output(
    app,
    title_line: str,
    rows: List[dict],
    me: str,
    *,
    head: str,
    chat_id: str = "",
    footer: str = "",
    account_id: Optional[str] = None,
    epoch: Optional[int] = None,
    auth_gen: Optional[int] = None,
    recall_epoch: Optional[int] = None,
) -> str:
    """Format rows and automatically spill oversized listings to an account-isolated 0600 file with a <=40-line outline."""
    snap_acct = _current_account_id(app) if account_id is None else str(account_id).strip()
    snap_epoch = app.account_epoch() if epoch is None else int(epoch)
    snap_gen = _current_auth_gen(app) if auth_gen is None else auth_gen
    safe_title = spill._one_line_strict(title_line, 240)
    safe_head = spill._one_line_strict(head, 120)
    safe_footer = spill._one_line_strict(footer, 200) if footer else ""
    store = getattr(app, "store", None)
    rec_epoch = (
        int(recall_epoch)
        if recall_epoch is not None
        else (
            store.chat_recall_epoch(snap_acct, chat_id)
            if (store is not None and chat_id and hasattr(store, "chat_recall_epoch"))
            else 0
        )
    )
    lines: List[str] = [safe_title]
    entries: List[Dict[str, Any]] = []
    tracked_mids: List[str] = []
    sanitized_mids: List[str] = []
    cur_line = 2  # safe_title is strictly 1 physical LF line
    for r in rows:
        mid = str(r.get("id") or "").strip()
        if mid:
            if _is_sanitized_tombstone_row(r):
                sanitized_mids.append(mid)
            else:
                tracked_mids.append(mid)
        block = _row_line(app, r, me)
        span = block.count("\n") + 1
        lines.append(block)
        who = "我" if r.get("mine") else views.sender_of(r, me)
        entries.append({
            "start_line": cur_line,
            "end_line": cur_line + span - 1,
            "at": float(r.get("at") or 0.0),
            "sender": who,
            "topic": str(r.get("root_id") or ""),
            "text": views.text_of(r),
            "is_forward": "[聊天记录]" in (r.get("text") or ""),
        })
        cur_line += span
    if safe_footer:
        lines.append(safe_footer)
    full = "\n".join(lines)

    def _verify_after_spill(_path: str) -> None:
        # Re-verify owner/generation BEFORE returning the spill reference; on switch, spill_if_large deletes the file.
        if (app.account_epoch() != snap_epoch
                or (snap_acct and _current_account_id(app) != snap_acct)
                or (snap_gen is not None and _current_auth_gen(app) != snap_gen)):
            raise RPCError("刚换了%s账号，已销毁临时文件，请重新读这个会话" % app.platform.name)
        if store is not None and chat_id:
            if hasattr(store, "chat_recall_epoch") and store.chat_recall_epoch(snap_acct, chat_id) != rec_epoch:
                raise RPCError("读取期间会话内有消息被撤回，已销毁临时文件，请重新读取", "forbidden")
            if tracked_mids and hasattr(store, "any_tombstoned") and store.any_tombstoned(snap_acct, chat_id, tracked_mids):
                raise RPCError("读取期间有消息被撤回，已销毁临时文件，请重新读取", "forbidden")
        backend = getattr(app, "backend", None)
        bstore = getattr(backend, "store", None) if backend is not None else None
        if bstore is not None and chat_id and tracked_mids and hasattr(bstore, "is_recalled"):
            for mid in tracked_mids:
                if bstore.is_recalled(chat_id, mid, account_id=snap_acct):
                    raise RPCError("读取期间有消息被撤回，已销毁临时文件，请重新读取", "forbidden")

    return spill.spill_if_large(
        full,
        header=safe_head,
        entries=entries,
        item_count=len(rows),
        footer=safe_footer,
        tz=app.tz,
        account_id=snap_acct,
        chat_id=chat_id,
        message_ids=tracked_mids,
        sanitized_message_ids=sanitized_mids,
        tracked_only=True,
        recall_epoch=rec_epoch,
        tool_name=app.cid + "_messages",
        on_spilled=_verify_after_spill,
    )


def _read_spill_page(app, chat_id: str, a: dict, *, account_id: Optional[str] = None) -> str:
    """Controlled remote/local line-range reader bound strictly to current account, chat_id, TTL, and recall state."""
    sid = str(a.get("spill_id") or "").strip()
    try:
        start_line = int(a.get("start_line") or 1)
    except (TypeError, ValueError):
        raise RPCError("start_line 必须是正整数")
    if start_line < 1:
        raise RPCError("start_line 必须 >= 1")
    try:
        line_count = int(a.get("line_count") or spill.SPILL_PAGE_DEFAULT_LINES)
    except (TypeError, ValueError):
        raise RPCError("line_count 必须是正整数")
    if line_count < 1:
        raise RPCError("line_count 必须 >= 1")
    raw_off = a.get("line_offset") if a.get("line_offset") is not None else a.get("char_offset")
    if isinstance(raw_off, bool):
        raise RPCError("line_offset 必须是非负整数")
    try:
        line_offset = int(raw_off or 0)
    except (TypeError, ValueError):
        raise RPCError("line_offset 必须是非负整数")
    if line_offset < 0:
        raise RPCError("line_offset 必须 >= 0")
    acct_id = _current_account_id(app) if account_id is None else str(account_id).strip()

    def _check_not_recalled(meta: Dict[str, Any]) -> Optional[str]:
        store = getattr(app, "store", None)
        backend = getattr(app, "backend", None)
        sanitized_set = {
            str(x).strip() for x in (meta.get("sanitized_message_ids") or []) if str(x or "").strip()
        }
        tracked_only = bool(meta.get("tracked_only"))
        mids = [
            str(x).strip()
            for x in (meta.get("message_ids") or [])
            if str(x or "").strip() and str(x).strip() not in sanitized_set
        ]
        meta_epoch = int(meta.get("recall_epoch") or 0)
        if store is not None:
            if hasattr(store, "chat_recall_epoch"):
                cur_epoch = store.chat_recall_epoch(acct_id, chat_id)
                if cur_epoch > meta_epoch:
                    if (not tracked_only) or bool(mids) or (not sanitized_set):
                        return "该落盘副本生成后会话内已有消息被撤回，副本已自动失效并销毁"
            if mids and hasattr(store, "any_tombstoned") and store.any_tombstoned(acct_id, chat_id, mids):
                return "该落盘副本包含已撤回消息，副本已自动失效并销毁"
        bstore = getattr(backend, "store", None) if backend is not None else None
        if bstore is not None and mids and hasattr(bstore, "is_recalled"):
            for mid in mids:
                if bstore.is_recalled(chat_id, mid, account_id=acct_id):
                    return "该落盘副本包含已撤回消息，副本已自动失效并销毁"
        return None

    try:
        page = spill.read_spill_lines(
            sid,
            account_id=acct_id,
            chat_id=chat_id,
            start_line=start_line,
            line_count=line_count,
            line_offset=line_offset,
            check_valid=_check_not_recalled,
        )
    except ValueError as e:
        raise RPCError(str(e), "invalid_params")
    except PermissionError as e:
        raise RPCError(str(e), "forbidden")
    except FileNotFoundError as e:
        raise RPCError(str(e), "not_found")
    except OSError as e:
        raise RPCError("读取落盘分段失败：%s" % (e.strerror or type(e).__name__))

    off_note = "，行内偏移 +%d" % page["line_offset"] if page.get("line_offset") else ""
    header = "落盘分段读取（chat=%s，spill_id=%s，第 L%d-L%d 行%s / 共 %d 行）：" % (
        chat_id, page["spill_id"], page["start_line"], page["end_line"], off_note, page["total_lines"]
    )
    if not page["text"]:
        return header + "\n（已超过文件末尾，没有更多行）"
    out = [header, page["text"]]
    if page.get("next_line_offset") is not None and page["next_start_line"] is not None:
        out.append(
            "单行较长，请续读同一行：%s_messages(chat=%r, spill_id=%r, start_line=%d, line_offset=%d, line_count=%d)"
            % (app.cid, chat_id, page["spill_id"], page["next_start_line"], page["next_line_offset"],
               min(line_count, spill.SPILL_PAGE_MAX_LINES))
        )
    elif page["next_start_line"] is not None:
        out.append(
            "下一段：%s_messages(chat=%r, spill_id=%r, start_line=%d, line_count=%d)"
            % (app.cid, chat_id, page["spill_id"], page["next_start_line"], min(line_count, spill.SPILL_PAGE_MAX_LINES))
        )
    return "\n".join(out)


def _messages_read(app, a: dict, epoch: int, *, snap_acct: Optional[str] = None, snap_gen: Optional[int] = None) -> str:
    _require_store(app)
    # Hard server-side isolation: generic agent tools NEVER read recalled_archive.
    if "recalled_only" in a or "include_recalled" in a or "recalled_archive" in a:
        raise RPCError("通用消息工具不提供已撤回消息原文查询", "forbidden")
    chat_id = _need(a, "chat", "会话 id")
    acct_id = _current_account_id(app) if snap_acct is None else str(snap_acct).strip()
    if str(a.get("spill_id") or "").strip():
        return _read_spill_page(app, chat_id, a, account_id=acct_id)
    limit = _limit(a, 20, 50)
    before = str(a.get("before") or "").strip()
    try:
        place = paging.parse(before)
    except ValueError:
        raise RPCError("before 不对：用上一页返回的 before")
    chat = app.store.get_chat(chat_id)
    if chat is None and app.signed_in:
        try:
            chat = app.chat_from_service(chat_id, epoch)
        except BackendError:
            chat = None
    if chat is None:
        if epoch != app.account_epoch():
            raise RPCError("刚换了%s账号，请重新读这个会话" % app.platform.name)
        raise RPCError("没有这个%s会话：%s" % (app.platform.name, chat_id))
    since, until = _when(app, a.get("since"), False), _when(app, a.get("until"), True)
    thread = str(a.get("thread") or "").strip()
    if thread and not before:  # its replies no push brought (a thread of an ordinary group): read back first
        app.fill_thread(chat_id, thread, epoch)
    words = [w.casefold() for w in str(a.get("query") or "").split()]
    filtered = since is not None or until is not None or bool(words)
    snap_rec_epoch = (
        app.store.chat_recall_epoch(acct_id, chat_id)
        if hasattr(app.store, "chat_recall_epoch")
        else 0
    )
    more = older = ""
    if filtered:
        rows, more, scanned = _scan(app, chat_id, thread, place, since, until, words, limit, epoch)
    elif thread:
        till = _thread_place(app, chat_id, thread, place)
        rows = app.store.thread_messages(chat_id, thread, limit + 1, by_time=True, before=till)
        if till is not None and len(rows) <= limit and app.fill_thread_back(chat_id, thread, till[0], limit, epoch):
            rows = app.store.thread_messages(chat_id, thread, limit + 1, by_time=True, before=till)
        if len(rows) > limit:
            rows = rows[-limit:]
            older = _thread_before(rows[0])
    else:
        page = app.read_history_page(chat_id, place, limit, epoch)
        rows = page.rows
        if len(rows) >= limit or page.at_start is False:
            older = page.older
    me = app.me_name()
    app.mark_senders(rows)  # sender_kinds: a program's line says so
    head = "%s（%s，chat=%s）" % (views.chat_name(chat, chat_id), "私聊" if chat.get("kind") == "dm" else "群", chat_id)
    if filtered:
        head += "，" + _filter_words(app, since, until, a.get("query"))
        if not rows:
            return head + "：看了 %d 条，没有符合的消息%s" % (scanned, "；" + more if more else "")
        return _format_messages_output(
            app, head + "：%d 条，从旧到新：" % len(rows), rows, me,
            head=head, chat_id=chat_id, footer=more,
            account_id=acct_id, epoch=epoch, auth_gen=snap_gen, recall_epoch=snap_rec_epoch,
        )
    footer = "更早的消息：before=%s" % older if older else ""
    if not rows:
        return head + ("：这一段没有消息；" + footer if footer else "：没有更多消息")
    return _format_messages_output(
        app, head + "，%d 条，从旧到新：" % len(rows), rows, me,
        head=head, chat_id=chat_id, footer=footer,
        account_id=acct_id, epoch=epoch, auth_gen=snap_gen, recall_epoch=snap_rec_epoch,
    )


def _row_line(app, r: dict, me: str) -> str:
    extra = ""
    if r.get("parent_id"):
        extra += " 回复=" + r["parent_id"]
    if r.get("root_id"):
        extra += " 话题=" + r["root_id"]
    line = views.log_line(r, app.tz, me, media_tool=getattr(app.platform, "media_tool", "") or "")
    return "[%s] %s (id=%s%s)" % (r["position"], line, r["id"], extra)


SCAN_PAGE = 200  # messages read from the store (and asked of the service) at a time by a filtered read
SCAN_PAGES, SCAN_SECONDS = 40, 20.0  # …or asks for so many pages (some may show nothing), or takes so long
SCAN_MOST = 3000  # messages one filtered read looks through before it hands back a before= to go on from


def _when(app, value: Any, end: bool) -> Optional[float]:
    """since / until as a timestamp: "2026-11-12 15:49", ISO 8601 with or without an offset, or a date (until: that whole
    day; to the minute: that whole minute). Without an offset it is the user's time zone."""
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if len(s) == 10:
            d = _dt.datetime.combine(_dt.date.fromisoformat(s.replace("/", "-")), _dt.time())
            if end:
                d += _dt.timedelta(days=1)
        else:
            d = _dt.datetime.fromisoformat(s.replace("/", "-").replace("Z", "+00:00"))
    except ValueError:
        raise RPCError("时间看不懂：%s（写成 2026-11-12 15:49 或 2026-11-12）" % s)
    if d.tzinfo is None and app.tz is not None:
        d = d.replace(tzinfo=app.tz)
    t = d.timestamp()  # naive: the machine's local time
    if end and len(s) == 10:
        return t - 0.001
    if end and re.search(r"[ T]\d{1,2}:\d{2}$", s):
        return t + 59.999  # "until 16:15" keeps what was said during 16:15
    return t


def _filter_words(app, since: Optional[float], until: Optional[float], query: Any) -> str:
    bits = []
    if since is not None or until is not None:
        bits.append("%s 到 %s" % (local_stamp(since, app.tz) if since is not None else "最早",
                                 local_stamp(until, app.tz) if until is not None else "现在"))
    q = " ".join(str(query or "").split())
    if q:
        bits.append("含“%s”" % q)
    return "，".join(bits)


def _thread_before(r: dict) -> str:
    """The `before` of what a thread holds before this message: by when it was said (many share a place in the chat)."""
    return paging.Place(0, 0, float(r.get("at") or 0) or float(r.get("received") or 0), int(r["seq"])).text()


def _thread_place(app, chat_id: str, thread: str, place: Optional[paging.Place]) -> Optional[Tuple[float, int]]:
    """(at, seq) of the message a thread's `before` names; one handed out before they went by time names a place."""
    if place is None:
        return None
    if place.at is not None:
        return place.at, place.at_seq
    older = [r for r in app.store.thread_messages(chat_id, thread, SCAN_MOST)
             if (r["position"], r["seq"]) < (place.position, place.seq)]
    return max(((float(r.get("at") or 0), int(r["seq"]) + 1) for r in older), default=(0.0, 0))


def _scan(app, chat_id: str, thread: str, place: Optional[paging.Place], since: Optional[float], until: Optional[float],
          words: List[str], limit: int, epoch: Optional[int] = None):
    """The newest limit messages that fit, oldest first, looking back from place (the store first, then older
    history from the service), at most SCAN_MOST of them. Returns (rows, how to go on or "", how many were looked at)."""

    def fits(r: dict) -> bool:
        if until is not None and r["at"] > until:
            return False
        if since is not None and r["at"] < since:
            return False
        hay = ((r.get("text") or "") + " " + (r.get("sender_name") or "")).casefold()
        return all(w in hay for w in words)

    if thread:
        rows = app.store.thread_messages(chat_id, thread, SCAN_MOST, by_time=True,
                                         before=_thread_place(app, chat_id, thread, place))
        hits = [r for r in rows if fits(r)]
        more = ""
        if len(hits) > limit:
            more = "更早的符合消息：before=%s" % _thread_before(hits[-limit])
        return hits[-limit:], more, len(rows)
    topic = bool((app.store.get_chat(chat_id) or {}).get("topic"))
    # a thread's reply may stand at another message's position (or at none): its time says nothing of what comes next
    own = lambda r: r["position"] > 0 and (topic or not r.get("root_id"))  # noqa: E731
    hits: List[dict] = []  # newest first
    rest = ""
    scanned, done, on = 0, False, ""  # on: the before= of what comes before the last one looked at
    last: Optional[dict] = None
    until_then = time.monotonic() + SCAN_SECONDS
    for _ in range(SCAN_PAGES):
        page = app.read_history_page(chat_id, place, SCAN_PAGE, epoch)
        for r, before in zip(reversed(page.rows), reversed(page.befores)):
            if since is not None and r["at"] < since and own(r):
                done = True  # older than the window: what is left is older still, but replies given an older place
                if not topic:
                    late = app.store.replies_below(chat_id, r["position"], r["seq"], since)
                    scanned += len(late)
                    late = [m for m in late if fits(m)]
                    room = limit - len(hits)
                    if len(late) > room:
                        rest = "还有 %d 条符合的话题回复没有列出：把时间范围缩小再查" % (len(late) - room)
                    hits = sorted(hits + late[:room], key=lambda m: m["at"], reverse=True)
                break
            scanned += 1
            last, on = r, before
            if fits(r):
                hits.append(r)
                if len(hits) >= limit:
                    break
        if done or len(hits) >= limit:
            break
        on = page.older
        if not on or page.at_start is None:
            done = True  # reached the start or could not read farther
            break
        if scanned >= SCAN_MOST or time.monotonic() > until_then:
            break
        place = paging.parse(on)
    hits.reverse()
    if len(hits) >= limit and not done:
        return hits, "更早的符合消息：before=%s" % on, scanned
    if not done and on:
        seen = "看到 %s 还没看完" % local_stamp(last["at"], app.tz) if last is not None else "还没看完"
        return hits, "%s，接着往前：before=%s" % (seen, on), scanned
    return hits, rest, scanned


def _search(app, a: dict) -> str:
    query = _need(a, "query", "关键词")
    if not app.signed_in:
        raise RPCError("还没有登录%s" % app.platform.name)
    try:
        hits = app.backend.search(query, _limit(a, 20, 50))
    except BackendError as e:
        raise RPCError("搜索失败：" + e.message)
    if not hits:
        return "没有找到“%s”" % query
    lines = ["搜到 %d 个：" % len(hits)]
    for h in hits:
        if h.kind == "group":
            lines.append("- 群：%s（chat=%s）%s" % (h.name, h.id, " " + h.detail if h.detail else ""))
        else:
            lines.append("- 人：%s（user=%s）%s" % (h.name, h.id, " " + h.detail if h.detail else ""))
    return "\n".join(lines)


_CLI_REASONS = {
    "permission_denied": "管理端没有开启 lark-cli 只读集成（manager 的 lark.cli.extensions），或者没有授权给这个扩展",
    "unsupported": "管理端的 lark-cli 版本不符合要求",
    "unavailable": "lark-cli 暂时不可用（可能没有登录）",
    "rate_limited": "lark-cli 被限流了，请稍后再试",
    "timeout": "lark-cli 超时了",
    "unknown_method": "这个 hub 不支持 lark-cli 集成",
}


def cli_search_docs(app, query: str, limit: int) -> List[dict]:
    """Documents found through the host lark-cli integration: [{title, url, summary}]. Raises RPCError with a reason."""
    try:
        res = app.hub_call("cli.call", {"operation": "search", "kind": "docs", "query": query, "limit": limit}, timeout=30)
    except RPCError as e:
        raise RPCError("文档搜索不可用：" + _CLI_REASONS.get(e.code, e.message or "lark-cli 集成出错"))
    data = ((res or {}).get("result") or {}).get("data") if isinstance(res, dict) else None
    return _docs_in(data)[:limit]


def _docs_in(data: Any) -> List[dict]:
    """Pick documents out of lark-cli's search answer, whatever its exact shape: objects with a link and a title.
    lark-cli 1.0.100's drive +search splits each result in two: the title (title_highlighted, with <h>…</h> marks) and
    the summary on the result itself, the link one level down in its result_meta. A result with a title and no link of
    its own takes the link from its result_meta, unless that has a title of its own (then it is a document itself); an
    object with both a link and a title of its own still comes first: it takes the place of a result stitched together
    that way for the same link."""
    out: List[dict] = []
    at: Dict[str, int] = {}  # link → its document's place in out
    stitched = set()  # links whose document took them from a result_meta

    def text(v: Any) -> str:
        if isinstance(v, str):
            return re.sub(r"</?[a-zA-Z][^>]*>", "", v).strip()
        return ""

    def link(v: dict) -> str:
        return text(v.get("url") or v.get("link") or v.get("doc_url") or v.get("obj_url") or "")

    def title_of(v: dict) -> str:
        return text(v.get("title") or v.get("name") or v.get("title_highlighted") or v.get("doc_title") or "")

    def walk(v: Any, depth: int) -> None:
        if depth > 8 or len(out) >= 50:
            return
        if isinstance(v, dict):
            url = link(v)
            title = title_of(v)
            meta = v.get("result_meta")
            borrowed = bool(title and not url and isinstance(meta, dict) and not title_of(meta))
            if borrowed:
                url = link(meta)
            if url and title and (url not in at or (url in stitched and not borrowed)):
                summary = text(v.get("summary") or v.get("summary_highlighted") or v.get("preview") or v.get("description") or "")
                doc = {"title": title, "url": url, "summary": summary}
                if url in at:  # a whole one for a stitched one
                    out[at[url]] = doc
                    stitched.discard(url)
                else:
                    at[url] = len(out)
                    out.append(doc)
                    if borrowed:
                        stitched.add(url)
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v:
                walk(x, depth + 1)

    walk(data, 0)
    return out


def _docs(app, a: dict) -> str:
    query = _need(a, "query", "关键词")
    docs = cli_search_docs(app, query, _limit(a, 10, 20))
    if not docs:
        return "没有搜到和“%s”有关的文档" % query
    lines = ["搜到 %d 篇文档：" % len(docs)]
    for d in docs:
        lines.append("- %s %s%s" % (d["title"], d["url"], ("\n  " + one_line(d["summary"], 200)) if d.get("summary") else ""))
    return "\n".join(lines)


def _agent_reply(app, a: dict) -> str:
    if app.agent is None:
        raise RPCError("扩展还在启动，请稍后再试")
    image = a.get("image")
    if image is not None and not isinstance(image, str):
        raise RPCError("image 要填图片的绝对路径（字符串）")
    return app.agent.reply_tool(_need(a, "request", "请求 id"), _need(a, "text", "回复内容"), progress=a.get("progress") is True,
                                image=(image or "").strip(), at=a.get("at"))


# ---------------------------------------------------------------- writes


def _check_text(text: str) -> str:
    if not text.strip():
        raise RPCError("消息内容是空的")
    if len(text) > TEXT_MOST:
        raise RPCError("消息太长了（%d 字），最多 %d 字" % (len(text), TEXT_MOST))
    return text


def at_ids(raw) -> List[str]:
    """The ids an "at" names, as the send reads them (_mentions: a string is one, each id without its spaces); what is
    not an id is left out here (the send refuses it)."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [str(v or "").strip() for v in raw if isinstance(v, (str, int)) and str(v or "").strip()]


def _mentions(app, a: dict, chat_id: str) -> List[tuple]:
    """The send's at: [(user id, name)], each person once, named as the store or the service knows them (RPCError when
    one is not a user id, is not known, or there are too many, or this platform cannot @)."""
    raw = a.get("at")
    if raw in (None, "", []):
        return []
    if not getattr(app.backend, "can_mention", False):
        raise RPCError("%s这里不能 @人" % app.platform.name)
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise RPCError("at 要写成用户 id 的列表")
    ids: List[str] = []
    for v in raw:
        uid = str(v or "").strip() if isinstance(v, (str, int)) else ""
        if not _USER_ID.fullmatch(uid) or (uid.isdigit() and str(int(uid)) != uid):  # "07001" is no other id
            raise RPCError("at 里的 %r 不是用户 id（先用 %s_search 查）" % (str(v)[:40], app.cid))
        if uid not in ids:
            ids.append(uid)
    if len(ids) > MENTIONS_MOST:  # before any name is looked up
        raise RPCError("一条消息最多 @ %d 个人" % MENTIONS_MOST)
    me = getattr(app, "account", None)
    if me is not None and me.id in ids:  # sent as you, an @ of you reads as an @自己 request
        raise RPCError("at 里不能有你自己：以你的身份 @ 你自己，会被当成 @自己 的请求")
    out: List[tuple] = []
    for uid in ids:
        name = app.store.name(uid) if app.store is not None else ""
        if not name:
            try:
                name = app.backend.user_name(uid, chat_id) or ""
            except BackendError:
                name = ""
        if (not name or name == uid) and callable(getattr(app.backend, "chat_members", None)):
            try:  # a bot, or someone the service names only in this chat's list (Feishu: matefeishu_members)
                name = next((m["name"] for m in app.backend.chat_members(chat_id) if m.get("id") == uid), "")
            except BackendError:
                name = ""
        if not name or name == uid:
            raise RPCError("不认识用户 %s，没法 @ 他（先用 %s_search 查到他）" % (uid, app.cid))
        out.append((uid, name))
    same = sorted({n for _, n in out if [m for _, m in out].count(n) > 1})
    if same:  # "@name" in the text could not say which of them
        raise RPCError("要 @ 的人里有重名（%s），分不清谁是谁，没有发" % "、".join(same))
    return out


def _topic_mode(app, chat_id: str) -> bool:
    """Whether the backend knows the group shows its messages as topics though its record does not say so (a group
    switched to topic mode: a new message there opens a topic too)."""
    check = getattr(app.backend, "topic_mode", None)
    try:
        return bool(check(chat_id)) if callable(check) else False
    except Exception:
        return False


def _opens_topic(app, chat_id: str) -> bool:
    """Whether a new message (no reply) opens a topic there: a thread-first group, as the service says now (the store
    keeps what a chat was when first seen). Asked only of a backend that has such groups (topic_groups)."""
    if not getattr(app.backend, "topic_groups", False):
        return False
    if _topic_mode(app, chat_id):
        return True
    try:
        return bool(app.backend.chat_info(chat_id).topic)
    except Exception:
        return False


def _topic_of(app, a: dict) -> Tuple[str, str]:
    """(chat id, topic root) the send's chat names: an Inbox topic's thread ("<chat>:<root>", inbox_topics: its page's
    reply) is that chat, into that topic; any other chat id is itself ("" root)."""
    chat_id = _need(a, "chat", "会话 id")
    if getattr(app.platform, "inbox_topics", False) and ":" in chat_id:
        cid, _, root = chat_id.partition(":")
        if cid and root:
            return cid, root
    return chat_id, ""


def _into_thread(app, a: dict) -> bool:
    """Whether the send goes into a thread or not at all: asked for (in_thread), or, behind a backend that checks it, the
    thread its chat names ("<chat>:<root>"). The card said that thread; a plain quote in its place is never sent."""
    if a.get("in_thread", False):
        return True
    return bool(getattr(app.backend, "strict_origin", False) and _topic_of(app, a)[1])


def _send_card(app, a: dict) -> tuple:
    """(chat id, text, reply_to, root, visible, the card's words, @ spans, rich) of a send to a chat: root is the thread
    it goes into (None: none), an Inbox topic's, the quoted message's, or one an automatic reply's draft opens on its
    request (auto_draft_root: the card says so, and its approval goes there)."""
    chat_id, topic = _topic_of(app, a)
    text = _check_text(_need(a, "text", "消息内容"))
    reply_to = str(a.get("reply_to") or "").strip() or topic
    if topic and reply_to != topic and app.store is not None:  # into that topic: what it quotes is one of its lines
        quoted = app.store.message(chat_id, reply_to)
        if quoted is not None and (quoted.get("root_id") or quoted["id"]) != topic:  # (one not kept yet: as asked)
            raise RPCError("reply_to 不是这个话题里的消息：要回复别的话题，chat 只填会话 id")
    mentions = _mentions(app, a, chat_id)
    names = [n for _, n in mentions]
    text, spans, rich = shaped(app, text, mentions)
    p = app.platform.name
    chat = app.store.get_chat(chat_id) if app.store is not None else None
    me = getattr(app, "account", None)
    ref = "会话 id %s" % chat_id  # beside the name, to check it by
    if chat is None:
        target = "%s会话 %s（本地没有记录，名字未知）" % (p, chat_id)
        visible = "会话 %s 里的人" % chat_id
    elif chat.get("kind") == "dm":
        name = chat.get("name") or ""
        if me is not None and me.id and chat.get("peer_id") == me.id:
            target = "%s里你和自己的私聊「%s」（%s）" % (p, name or app.me_name(), ref)
            visible = "只有你自己"
        elif name:
            target = "%s私聊「%s」（%s）" % (p, name, ref)
            visible = name
        else:
            target = "%s私聊（对方名字未知，%s）" % (p, ref)
            visible = "这个私聊里的对方（名字未知）"
    else:
        members = chat.get("members") or 0
        name = views.chat_name(chat, chat_id)
        target = "%s群「%s」（%s%s）" % (p, name, "%d 人，" % members if members else "", ref)
        visible = "%s群「%s」的所有成员" % (p, name)
    lines = ["以你的身份发到" + target]
    send_root = topic
    if reply_to:
        quoted = app.store.message(chat_id, reply_to) if app.store is not None else None
        root = str((quoted or {}).get("root_id") or "")
        send_root = send_root or root
        agent = getattr(app, "agent", None)
        opened = ""  # an automatic reply's draft (auto_reply_in_thread): in a thread opened on its main-stream request
        if not send_root and agent is not None and app.store is not None and (chat or {}).get("kind") != "dm":
            opened = send_root = agent.auto_draft_root(chat_id, reply_to)
        if opened:
            lines.append(("在这条消息下开话题回复 %s：“%s”" % (views.sender_of(quoted, app.me_name()),
                                                       one_line(views.text_of(quoted), 80)))
                         if quoted is not None else "在消息 %s 下开话题回复" % reply_to)
        elif (quoted is not None and root and root != reply_to and (chat or {}).get("kind") != "dm"
                and getattr(app.backend, "thread_reply_quotes_root", False)):
            # what the message will really quote: the thread's first message, not the one picked
            head = app.store.message(chat_id, root)
            first = ("%s：“%s”" % (views.sender_of(head, app.me_name()), one_line(views.text_of(head), 80))
                     if head is not None else "消息 %s" % root)
            lines.append("回复到 %s 那条所在的话题里，引用的是话题第一条 %s（%s不能引用话题里的某一条）"
                         % (views.sender_of(quoted, app.me_name()), first, p))
        elif quoted is not None:
            lines.append("回复 %s：“%s”" % (views.sender_of(quoted, app.me_name()), one_line(views.text_of(quoted), 80)))
        else:
            lines.append("回复消息 %s" % reply_to)
    elif (chat or {}).get("kind") != "dm" and _opens_topic(app, chat_id):
        lines.append("在这个话题群里开一个新话题")
    if mentions:
        lines.append("会 @ 并提醒：" + "、".join("%s（%s）" % (n, u) for u, n in mentions))
    if rich:
        lines.append(_rich_line(app, text, [at for _, _, at in spans], names))
    lines += ["——", text]
    return chat_id, text, reply_to, send_root or None, visible, "\n".join(lines), spans, rich


def shaped(app, text: str, mentions: List[tuple]) -> tuple:
    """(text, spans, rich) of a send as the user with these @s [(user id, name)]: whether it goes formatted (_rich),
    the text as it will read (an @ not written goes in front; formatted: never in code or a link's words, those in
    front on a line of their own) and each @'s (user id, name, offset) for send_as_user."""
    names = [n for _, n in mentions]
    rich = _rich(app, text, names)
    spans: List[tuple] = []
    if mentions:  # the text as it will read: one not written goes in front (the card, the send and its echo agree)
        if rich:
            text, spans = mention_spans(text, mentions, markup.no_mentions(markup.without_names(text, names)),
                                        markup.FRONT_END)
        else:
            text, spans = mention_spans(text, mentions)
        text = _check_text(text)
    return text, spans, rich


def _rich_line(app, text: str, ats=(), names=()) -> str:
    """The card's word on a formatted text: what shows formatted (the text below it is as written), and where code
    stays as written (a block with an @: markup.code_as_written). names: those @-ed, never markup."""
    plain = markup.without_names(text, names)
    line = "按%s富文本发送：下面的%s会按格式显示（这里是写的原文，链接的地址就是括号里的）" % (
        app.platform.name, "、".join(markup.features(plain)))
    if not getattr(app.backend, "formats_code_beside_at", False) and markup.code_as_written(plain, list(ats)):
        line += "；有 @ 的那一段里的行内代码按原样显示（带反引号）"
    return line


def _dm_card(app, a: dict) -> tuple:
    user = _need(a, "user", "用户 id")
    text = _check_text(_need(a, "text", "消息内容"))
    rich = _rich(app, text)
    name = ""
    if app.store is not None:
        name = app.store.name(user)
    who = "%s（%s）" % (name, user) if name else "用户 %s" % user
    head = "以你的身份私聊 %s（%s）" % (who, app.platform.name)
    if rich:
        head += "\n" + _rich_line(app, text)
    summary = "%s\n——\n%s" % (head, text)
    return user, text, name or user, summary, rich


IMAGE_WORDS = ("可选：随消息一起发的一张图片的绝对路径（PNG 或 JPG，放在 /tmp 下，最多 10 MB）。确认卡上会写明图片的名字、大小和"
               " SHA-256；确认后图片变了就不发")


_CARD_LOCK = threading.Lock()
CARD_KEEP = 25 * 3600.0  # a picture a card showed is remembered this long (a card is answered within 24 hours)


def _tool_images(app) -> bool:
    return bool(getattr(app.platform, "send_tool_images", False) and getattr(app.backend, "can_send_images", False))


def _card_image(app, name: str, a: dict, confirmed: bool) -> Optional[tuple]:
    """The send's picture (images.take: (the checked copy, its SHA-256, its file name)), None without one. On the card
    (confirmed False) its SHA-256 is kept for the do; at the do it must be the very picture the card showed."""
    path = str(a.get("image") or "").strip()
    if not path or not getattr(app.platform, "send_tool_images", False):
        return None  # (a platform whose tools take no picture ignores one, as before)
    if not _tool_images(app):
        raise RPCError("%s这里现在不能随消息发图片" % app.platform.name)
    pic = images.take(path, app.data_dir)
    # every picture a card of this account showed at this path in the last CARD_KEEP: kept in the store (a restart
    # forgets none), all in one record pruned on each write, read and written under one lock (two cards at once)
    me = getattr(app, "account", None)
    key = hashlib.sha256(("%s\x00%s\x00%s" % (me.id if me is not None else "", name, os.path.normpath(path)))
                         .encode("utf-8")).hexdigest()
    now = time.time()
    with _CARD_LOCK:
        try:
            table = json.loads(app.store.meta_get("card_images") or "{}")
            table = {k: {str(s): float(at) for s, at in v.items() if float(at) >= now - CARD_KEEP}
                     for k, v in table.items() if isinstance(v, dict)}
        except (ValueError, AttributeError, TypeError):
            table = {}
        table = {k: v for k, v in table.items() if v}
        shown = set(table.get(key, {}))
        if not confirmed:
            table.setdefault(key, {})[pic[1]] = now
            app.store.meta_set("card_images", json.dumps(table, sort_keys=True))
    if confirmed:
        if not shown:
            raise RPCError("没找到这张图片的确认记录（换过账号，或已超过 25 小时），没有发出：请重新发起")
        if pic[1] not in shown:
            raise RPCError("图片在确认之后变了（SHA-256 不一致），没有发出：请重新发起，在确认卡上看新的图片")
        if len(shown) > 1:
            # two cards showed two pictures at one path: which one this card showed is not known here
            raise RPCError("这个路径上先后确认过不同的图片，分不清这次确认的是哪一张，没有发出：请换一个文件名重新发起")
    return pic


def _image_line(pic: tuple) -> str:
    size = os.path.getsize(pic[0])
    return "文字发出后紧跟着单独发一张图片：%s（%s，SHA-256 %s…）" % (
        pic[2], "%.1f MB" % (size / 1048576.0) if size >= 1048576 else "%d KB" % max(1, size // 1024), pic[1][:16])


def _send_scope_payload(
    raw_args: Dict[str, Any],
    *,
    chat_id: str,
    text: str,
    reply_to: str,
    root: Optional[str],
    to_chat: bool,
    in_thread: bool,
    mentions: Any,
    rich: bool,
    image_sha256: str,
) -> Dict[str, Any]:
    """Bind both raw tool args and resolved placement/text/mentions/image SHA to confirm_scopes & write_journal."""
    return {
        "raw": dict(raw_args),
        "resolved": {
            "chat_id": chat_id,
            "text": text,
            "reply_to": reply_to or "",
            "root": root or "",
            "to_chat": bool(to_chat),
            "in_thread": bool(in_thread),
            "mentions": [list(m) for m in (mentions or ())],
            "rich": bool(rich),
            "image_sha256": image_sha256 or "",
        },
    }


def _dm_scope_payload(
    raw_args: Dict[str, Any],
    *,
    user_id: str,
    text: str,
    rich: bool,
    image_sha256: str,
) -> Dict[str, Any]:
    return {
        "raw": dict(raw_args),
        "resolved": {
            "user_id": user_id,
            "text": text,
            "rich": bool(rich),
            "image_sha256": image_sha256 or "",
        },
    }


def _send_picture(app, chat_id: str, pic: Optional[tuple], as_asked, reply_to: str = "", root: str = "",
                  to_chat: bool = False, in_thread: bool = False, *, op_key: str = "", part_index: int = 1,
                  gate_checked: bool = False) -> str:
    """The send's picture after its text, as the account the text went as (as_asked) and where it went: what to add
    to the answer (a failure says so; the text has gone)."""
    if pic is None:
        return ""
    det_client_id = ""
    if op_key and app.store is not None and hasattr(app.store, "write_journal_claim"):
        sc = write_gate.current_scope(app)
        det_client_id = deterministic_client_id(sc.account_id, op_key, part_index)
        dig = write_gate.canonical_digest({"op": "send_image", "chat": chat_id, "sha256": pic[1],
                                           "reply_to": reply_to or "", "root": root or "",
                                           "to_chat": bool(to_chat), "in_thread": bool(in_thread)})
        outcome, _ = app.store.write_journal_claim(
            op_key, part_index,
            account_id=sc.account_id, tenant_id=sc.tenant_id,
            backend_id=sc.backend_id, backend_gen=sc.backend_gen,
            op_kind="send_image", source="tool", chat_id=chat_id,
            target_id=reply_to or root or "", client_id=det_client_id, request_digest=dig,
            allow_retry_definite=True,
        )
        if outcome == "confirmed":
            return "，图片也发出了"
        if outcome != "claimed":
            return "；图片的结果不确定（可能已经发出），请先在%s里看一下，不要直接重发" % app.platform.name
    try:
        as_asked()
        mid = app.send_image_as_user(
            chat_id, pic[0], reply_to=reply_to or "", root=root or "", to_chat=bool(to_chat),
            source="tool", gate_checked=gate_checked, client_id=det_client_id, in_thread=bool(in_thread),
        )
        mid_s = str(mid or "").strip()
        strict_mid = bool(getattr(app.backend, "forbids_account_switch", False) or getattr(app.backend, "strict_origin", False))
        if mid_s.startswith(("local:", "hub-", "tmp:", "pending:")) or (strict_mid and not mid_s):
            raise UncertainWriteError("外部服务未返回正式图片消息 ID，结果不确定，请去%s核对，不会重发" % app.platform.name)
        if op_key and app.store is not None and hasattr(app.store, "write_journal_finish"):
            app.store.write_journal_finish(op_key, part_index, "confirmed", result_message_id=mid_s,
                                           chat_id=chat_id, http_status=200, result={"message_ref": mid_s})
        return "，图片也发出了"
    except (SendRejected, RPCError) as e:
        if op_key and app.store is not None and hasattr(app.store, "write_journal_finish"):
            app.store.write_journal_finish(op_key, part_index, "rejected",
                                           http_status=int(getattr(e, "status", 0) or 0),
                                           error_code=str(getattr(e, "code", "") or "SEND_REJECTED"),
                                           result={"error": getattr(e, "message", "") or str(e)})
        log.info("a send tool's picture did not go: %s", type(e).__name__)
        return "；但图片没有发出（%s），文字已经发出" % (getattr(e, "message", "") or type(e).__name__)
    except Exception as e:
        if op_key and app.store is not None and hasattr(app.store, "write_journal_finish"):
            app.store.write_journal_finish(op_key, part_index, "uncertain",
                                           http_status=int(getattr(e, "status", 0) or 0),
                                           error_code=str(getattr(e, "code", "") or type(e).__name__),
                                           result={"error": getattr(e, "message", "") or type(e).__name__})
        log.info("a send tool's picture may or may not have gone: %s", type(e).__name__)
        return "；图片的结果不确定（可能已经发出），请先在%s里看一下，不要直接重发" % app.platform.name


def _card_id_from_params(params: dict) -> str:
    """Extract explicit confirmation card identifier from Persona host RPC params when present."""
    for key in ("confirm_id", "card_id", "card_key"):
        val = str(params.get(key) or "").strip()
        if val:
            return val
    act = params.get("action")
    if isinstance(act, dict):
        for key in ("confirm_id", "card_id", "card_key"):
            val = str(act.get(key) or "").strip()
            if val:
                return val
    return ""


def _describe_answer(name: str, visible: str, summary: str, rec: Optional[dict]) -> dict:
    ans: Dict[str, Any] = {"action": {"name": name, "visible": visible}, "summary": summary}
    if isinstance(rec, dict) and rec.get("card_key"):
        ans["confirm_id"] = str(rec["card_key"])
    return ans


def describe(app, params: dict) -> dict:
    name = str(params.get("name") or "")
    a = _args(params)
    c = app.cid
    host_cid = _card_id_from_params(params) or str(params.get("request_id") or "").strip()
    if name == c + "_send":
        is_thread_hint = bool(a.get("in_thread")) or (":" in str(a.get("chat") or ""))
        pre_ops = ["send_thread_reply" if is_thread_hint else ("send_reply" if a.get("reply_to") else "send_text")]
        if str(a.get("image") or "").strip():
            pre_ops.append("send_image")
        # Fast gate denial before touching store/card state when read-only or write mode forbids this op.
        write_gate.WriteGate.check_describe(app, tool_name=name, op_kinds=pre_ops, args=a, run_backend_check=False)
        epoch = app.account_epoch()
        chat_id, text, reply_to, root, visible, summary, mentions, rich = _send_card(app, a)
        pic = _card_image(app, name, a, confirmed=False)
        in_thread = _into_thread(app, a)
        op_kinds = ["send_thread_reply" if (root or in_thread) else ("send_reply" if reply_to else "send_text")]
        if pic is not None:
            op_kinds.append("send_image")
        sc = write_gate.WriteGate.check_describe(
            app,
            tool_name=name,
            op_kinds=op_kinds,
            args=a,
            describe_params={
                "chat_id": chat_id,
                "text": text,
                "reply_to": reply_to or None,
                "root": root or None,
                "to_chat": bool(a.get("to_chat", False)),
                "in_thread": in_thread,
                "mentions": mentions,
                "rich": bool(rich),
                "has_image": pic is not None,
                "image_path": pic[0] if pic is not None else "",
            },
        )
        if pic is not None:
            summary += "\n——\n" + _image_line(pic)
        if app.agent is not None:
            # an automatic reply's draft quotes its request (auto_card_check), and its run replies no more itself
            app.agent.auto_card_check(chat_id, reply_to, _conversation(params), at_ids(a.get("at")))
            app.agent.check_auto_draft(chat_id, reply_to, epoch, lookup=True)
            app.agent.auto_answer_card(chat_id, reply_to)
            # shown, every check passed: a thread it opens on an automatic reply's request is remembered for its approval
            app.agent.auto_draft_shown(chat_id, reply_to, root or "", epoch)
        scope_args = _send_scope_payload(
            a, chat_id=chat_id, text=text, reply_to=reply_to, root=root,
            to_chat=bool(a.get("to_chat", False)), in_thread=in_thread,
            mentions=mentions, rich=bool(rich), image_sha256=(pic[1] if pic is not None else ""),
        )
        rec = write_gate.WriteGate.record_confirm_scope(
            app, tool_name=name, args=scope_args, scope=sc, host_card_id=host_cid,
        )
        return _describe_answer(name, visible, summary, rec)
    if name == c + "_send_dm":
        pre_ops = ["create_dm", "send_text"]
        if str(a.get("image") or "").strip():
            pre_ops.append("send_image")
        write_gate.WriteGate.check_describe(app, tool_name=name, op_kinds=pre_ops, args=a, run_backend_check=False)
        user, text, visible, summary, rich = _dm_card(app, a)
        pic = _card_image(app, name, a, confirmed=False)
        op_kinds = ["create_dm", "send_text"] + (["send_image"] if pic is not None else [])
        sc = write_gate.WriteGate.check_describe(
            app,
            tool_name=name,
            op_kinds=op_kinds,
            args=a,
            describe_params={
                "user_id": user,
                "text": text,
                "rich": bool(rich),
                "has_image": pic is not None,
                "image_path": pic[0] if pic is not None else "",
            },
        )
        if pic is not None:
            summary += "\n——\n" + _image_line(pic)
        dm_scope_args = _dm_scope_payload(
            a, user_id=user, text=text, rich=bool(rich), image_sha256=(pic[1] if pic is not None else ""),
        )
        rec_dm = write_gate.WriteGate.record_confirm_scope(
            app, tool_name=name, args=dm_scope_args, scope=sc, host_card_id=host_cid,
        )
        return _describe_answer(name, visible, summary, rec_dm)
    extra = _platform_writes(app).get(name)
    if extra is not None:
        ext_op = write_gate.im_tool_op_kind(app, name, a)
        sc = write_gate.WriteGate.check_describe(app, tool_name=name, op_kinds=ext_op, args=a)
        visible, summary = extra[1](a)
        rec_ext = write_gate.WriteGate.record_confirm_scope(
            app, tool_name=name, args=a, scope=sc, host_card_id=host_cid,
        )
        return _describe_answer(name, visible, summary, rec_ext)
    raise RPCError("没有这个写操作：%s" % name)


def _conversation(params: dict) -> str:
    """The calling conversation, as the hub's call context says it (conversation_id; "" when it does not)."""
    return str(params.get("conversation_id") or "").strip()


def do(app, params: dict) -> dict:
    name = str(params.get("name") or "")
    request_id = str(params.get("request_id") or "").strip()
    if not request_id:
        raise RPCError("缺少 request_id，不执行")
    card_id = _card_id_from_params(params)
    a = _args(params)
    c = app.cid
    _require_store(app)
    key = "action:" + request_id
    p = app.platform.name
    epoch = app.account_epoch()  # the account the user agreed to send as: nothing goes out as another

    def as_asked() -> None:
        if not app.owns(epoch):  # (a sign-in being taken in is waited for first)
            raise RPCError("刚换了%s账号，没有发出：请在新账号下重新操作" % p)

    if name == c + "_send":
        # Always consult the unified journal first: uncertain/confirmed entries NEVER resend across restarts/backends.
        known = app.send_known(key)
        if known is not None:
            return _result(known)
        try:
            # root: an Inbox topic's page into that topic, a reply into the quoted message's thread, an automatic
            # reply's draft into the thread its card said it opens on the request
            chat_id, text, reply_to, root, visible, _, mentions, rich = _send_card(app, a)
        except Exception as e:
            known = app.send_known(key)  # a request seen before: the journal answers, never taken (RPCError: going
            if known is not None:  # or may have gone), whatever the card reads now (its names may be gone)
                return _result(known)
            if isinstance(e, RPCError):
                raise
            # (a store busy for a moment): nothing sent, the same request may try again
            raise RPCError("没能读出这条消息的发送信息（%s），没有发出，请再试一次" % type(e).__name__)

        in_thread = _into_thread(app, a)
        to_chat = bool(a.get("to_chat", False))
        op_kind = "send_thread_reply" if (root or in_thread) else ("send_reply" if reply_to else "send_text")
        op_kinds = [op_kind] + (["send_image"] if str(a.get("image") or "").strip() else [])
        try:
            sc = write_gate.WriteGate.check_execute(
                app,
                op_kinds=op_kinds,
                source="tool",
                tool_name=name,
                args=a,
                request_id=request_id,
                has_user_confirmation=True,
                verify_scope=False,
            )
        except SendRejected as e:
            raise RPCError("没有发出去：%s" % e.message, e.code or "rejected")

        pic = _card_image(app, name, a, confirmed=True)  # before scope verify & text: a changed picture sends nothing
        scope_args = _send_scope_payload(
            a, chat_id=chat_id, text=text, reply_to=reply_to, root=root,
            to_chat=to_chat, in_thread=in_thread,
            mentions=mentions, rich=bool(rich), image_sha256=(pic[1] if pic is not None else ""),
        )
        write_gate.WriteGate.verify_confirm_scope(
            app, tool_name=name, args=scope_args, request_id=request_id, card_id=card_id, scope=sc,
        )
        req_digest = write_gate.args_digest(name, scope_args)

        def send(client_id: str):
            as_asked()
            taken, before = False, None
            if app.agent is not None:
                app.agent.auto_card_check(chat_id, reply_to, _conversation(params), at_ids(a.get("at")))
                app.agent.check_auto_draft(chat_id, reply_to, epoch, lookup=False)
                # an automatic reply's request is answered once, whichever way (its run's reply, or one card)
                taken, before = app.agent.auto_answer_send(chat_id, reply_to, "sent:" + key)
            try:
                mid = app.send_as_user(
                    chat_id, text, reply_to or None, root,
                    to_chat=to_chat,
                    mentions=mentions or None, rich=rich, in_thread=in_thread,
                    client_id=client_id, source="tool", gate_checked=True,
                )
            except (SendRejected, RPCError):
                if taken:  # surely not sent: back as it was (the draft may be approved again)
                    app.agent.auto_answer_unsent(chat_id, reply_to, "sent:" + key, before)
                raise
            # the picture where the text went: a new message of a topic group opened a topic, the picture goes in it;
            # when in_thread=True opened a thread on reply_to, pass root=reply_to and in_thread=True so the picture
            # NEVER downgrades to a direct main-stream reply. Legacy non-external backends without image_threads keep
            # their historical chat-level placement.
            new_topic = bool(pic is not None and mid and not reply_to and not root and _opens_topic(app, chat_id))
            if new_topic:
                pic_reply, pic_root, pic_in_thread = str(mid), str(mid), False
            else:
                pic_reply = reply_to or ""
                pic_root = root or (reply_to if in_thread else "")
                pic_in_thread = in_thread
            if ((pic_reply or pic_root or pic_in_thread)
                    and not getattr(app.backend, "image_threads", False)
                    and not (getattr(app.backend, "strict_origin", False)
                             or getattr(app.backend, "backend_id", "") == "external")):
                pic_reply, pic_root, pic_in_thread, pic_to_chat = "", "", False, False
            else:
                pic_to_chat = to_chat
            pic_note = _send_picture(
                app, chat_id, pic, as_asked, pic_reply, pic_root,
                to_chat=pic_to_chat, in_thread=pic_in_thread,
                op_key=key, part_index=1, gate_checked=True,
            )
            return {"text": "已发送到%s%s" % (visible, pic_note), "message_ref": mid}

        return _result(app.journaled_write(
            key, 0, op_kind, "tool", send,
            chat_id=chat_id, target_id=reply_to or root or "",
            request_digest=req_digest, body_text=app.words_read_back(text, mentions, rich),
            mirror_legacy_key=key, legacy_kind=name,
            tool_name=name, tool_args=scope_args, has_user_confirmation=True, gate_checked=True,
        ))
    if name == c + "_send_dm":
        known = app.send_known(key)
        if known is not None:
            return _result(known)
        user, text, who, _, rich = _dm_card(app, a)
        op_kinds = ["create_dm", "send_text"] + (["send_image"] if str(a.get("image") or "").strip() else [])
        try:
            sc_dm = write_gate.WriteGate.check_execute(
                app,
                op_kinds=op_kinds,
                source="tool",
                tool_name=name,
                args=a,
                request_id=request_id,
                has_user_confirmation=True,
                verify_scope=False,
            )
        except SendRejected as e:
            raise RPCError("没有发出去：%s" % e.message, e.code or "rejected")

        dm_pic = _card_image(app, name, a, confirmed=True)
        dm_scope_args = _dm_scope_payload(
            a, user_id=user, text=text, rich=bool(rich), image_sha256=(dm_pic[1] if dm_pic is not None else ""),
        )
        write_gate.WriteGate.verify_confirm_scope(
            app, tool_name=name, args=dm_scope_args, request_id=request_id, card_id=card_id, scope=sc_dm,
        )

        # Part 0: create_dm (sharded so a confirmed DM is never re-created, and a rejected/uncertain DM never sends text).
        dm_digest = write_gate.canonical_digest({"op": "create_dm", "user": user})

        def open_dm(client_id: str) -> dict:
            if not app.signed_in:
                raise RPCError("还没有登录%s" % p)
            as_asked()
            try:
                cid = app.create_chat_as_user(user, client_id=client_id, source="tool", gate_checked=True)
            except SendRejected as e:
                raise SendRejected("没能打开和 %s 的私聊：%s" % (who, e.message), status=e.status, code=e.code)
            except BackendError as e:
                if e.kind == "uncertain":
                    raise
                raise RPCError("没能打开和 %s 的私聊：%s" % (who, e.message))
            if not cid:
                raise SendRejected("没能打开和 %s 的私聊：返回会话 ID 为空" % who, status=409, code="DM_TARGET_MISMATCH")
            return {"chat_id": cid}

        dm_res = app.journaled_write(
            key, 0, "create_dm", "tool", open_dm,
            target_id=user, request_digest=dm_digest,
            tool_name=name, tool_args=dm_scope_args, has_user_confirmation=True, gate_checked=True,
        )
        chat_id = str(dm_res.get("chat_id") or "")
        if not chat_id:
            raise RPCError("没能打开和 %s 的私聊：会话 ID 为空，未发送正文" % who)

        # Part 1: send_text (mirrored to legacy sends key for backwards compatibility).
        req_digest = write_gate.args_digest(name, dm_scope_args)

        def send_dm_text(client_id: str) -> dict:
            as_asked()  # again: opening the chat asked the service, and the account may have changed meanwhile
            mid = app.send_as_user(
                chat_id, text, rich=rich, client_id=client_id, source="tool", gate_checked=True,
            )
            pic_note = _send_picture(app, chat_id, dm_pic, as_asked, op_key=key, part_index=2, gate_checked=True)
            return {"text": "已私聊 %s%s" % (who, pic_note), "message_ref": mid, "chat_id": chat_id}

        return _result(app.journaled_write(
            key, 1, "send_text", "tool", send_dm_text,
            chat_id=chat_id, target_id=user, request_digest=req_digest, body_text=app.words_read_back(text, None, rich),
            mirror_legacy_key=key, legacy_kind=name,
            tool_name=name, tool_args=dm_scope_args, has_user_confirmation=True, gate_checked=True,
        ))
    extra = _platform_writes(app).get(name)
    if extra is not None:
        known = app.send_known(key)
        if known is not None:
            return _result(known)
        ext_op = write_gate.im_tool_op_kind(app, name, a)
        try:
            write_gate.WriteGate.check_execute(
                app,
                op_kinds=ext_op,
                source="tool",
                tool_name=name,
                args=a,
                request_id=request_id,
                card_id=card_id,
                has_user_confirmation=True,
            )
        except SendRejected as e:
            raise RPCError("没有执行：%s" % e.message, e.code or "rejected")
        return _result(extra[2](a, key, as_asked))
    raise RPCError("没有这个写操作：%s" % name)


def _result(r: dict) -> dict:
    out = {"text": str(r.get("text") or "已发送")}
    ref = str(r.get("message_ref") or "")
    if ref and len(ref) <= 200:
        out["message_ref"] = ref
    return out
