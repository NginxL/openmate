"""Read-only lookups in Feishu for the assistant (larkx 0.5.0 and 0.6.0: nwverse/persona-extensions PR #2126 and
#2129, its larkx_search_messages / larkx_context / larkx_read_state / larkx_search_docs, written here anew on this
program's store and backend):

- matefeishu_search_messages: Feishu's own search over every chat's messages (keyword, one chat, one sender, only the
  lines that @ the user, all of history, page by page); the store's lines when the service cannot be asked;
- matefeishu_context: the lines before and after one message (by id or position) of a chat, the positions the store
  does not have read from Feishu first;
- matefeishu_read_state: how many have read one message and who (and who not);
- matefeishu_search_docs: Feishu's own search over cloud documents and wiki pages, as the user, without lark-cli
  (matefeishu_docs, through the hub's lark-cli, stays as it was).
"""

from __future__ import annotations

import base64
import json
import logging
from typing import Any, Dict, List

log = logging.getLogger("openmate.feishu.lookup")

SEARCH_TOOL = "matefeishu_search_messages"
CONTEXT_TOOL = "matefeishu_context"
READ_STATE_TOOL = "matefeishu_read_state"
DOCS_TOOL = "matefeishu_search_docs"
PAGE_MOST = 50
AROUND_MOST = 25
USERS_MOST = 200  # people a read state lists by name at most, each way


def _error(words: str):
    from openmate_core.wire import RPCError

    return RPCError(words)


def _store(app) -> None:
    if app.store is None:
        raise _error("扩展还在启动，请稍后再试")


def _signed_in(app) -> None:
    _store(app)
    if not app.signed_in:
        raise _error("还没有登录飞书")


def _limit(a: Dict, default: int, most: int) -> int:
    v = a.get("limit")
    if v is None:
        return default
    if type(v) is not int or v < 1:
        raise _error("limit 要是 1 到 %d 的整数" % most)
    return min(v, most)


def _count(a: Dict, key: str, default: int, most: int) -> int:
    v = a.get(key)
    if v is None:
        return default
    if type(v) is not int or not 0 <= v <= most:
        raise _error("%s 要是 0 到 %d 的整数" % (key, most))
    return v


def _text(a: Dict, key: str) -> str:
    v = a.get(key)
    if v is None:
        return ""
    if not isinstance(v, str):
        raise _error("%s 要是字符串" % key)
    return v.strip()


def _stamp(app, at: Any) -> str:
    from openmate_core.textutil import rfc3339

    try:
        return rfc3339(float(at)) if at and float(at) > 0 else ""
    except (TypeError, ValueError):
        return ""


def tools(app) -> Dict:
    search = {
        "name": SEARCH_TOOL,
        "description": "在飞书服务端按关键词搜我的全部聊天记录（不限于本地已存的），可只看一个会话、一个发送人、只看 @我 的消息，"
                       "all_history=true 时连很早的历史也搜。翻页用返回的 next。飞书搜不了时退回本地已存的消息（source=local）。只读。",
        "input_schema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "关键词，可选"},
            "chat": {"type": "string", "description": "只搜这个会话（会话 id），可选"},
            "sender": {"type": "string", "description": "只搜这个人发的（用户 id），可选"},
            "at_me": {"type": "boolean", "description": "true：只看 @我 的消息"},
            "all_history": {"type": "boolean", "description": "true：搜全部历史（含很早的）"},
            "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_MOST, "description": "每页条数，默认 20"},
            "cursor": {"type": "string", "description": "上一页返回的 next：只给它就接着同一个搜索往下翻"}}},
    }
    context = {
        "name": CONTEXT_TOOL,
        "description": "看飞书某个会话里一条消息前后的消息（按 message_id 或在会话里的 position 定位），本地缺的从飞书读来显示（不存进本机）。"
                       "话题里的回复给出这个话题的消息。只读。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "会话 id"},
            "message_id": {"type": "string", "description": "消息 id（matefeishu_messages、matefeishu_search_messages 给出）"},
            "position": {"type": "integer", "minimum": 1, "description": "消息在会话里的位置，没有 message_id 时用"},
            "before": {"type": "integer", "minimum": 0, "maximum": AROUND_MOST, "description": "往前几条，默认 10"},
            "after": {"type": "integer", "minimum": 0, "maximum": AROUND_MOST, "description": "往后几条，默认 10"}},
            "required": ["chat"]},
    }
    read_state = {
        "name": READ_STATE_TOOL,
        "description": "查飞书里一条消息的已读回执：几个人已读、几个人未读，分别是谁。只读，不会把消息标成已读。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "会话 id"},
            "message_id": {"type": "string", "description": "这个会话里的消息 id"}},
            "required": ["chat", "message_id"]},
    }
    docs = {
        "name": DOCS_TOOL,
        "description": "以我的身份在飞书服务端搜云文档和知识库（Wiki）页面：标题、链接、所有者、最近更新时间和摘要。不需要管理端开 lark-cli。"
                       "翻页用返回的 next。只读。",
        "input_schema": {"type": "object", "properties": {
            "query": {"type": "string", "description": "关键词（第一页必填；翻页时只给 cursor）"},
            "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_MOST, "description": "每页条数，默认 20"},
            "cursor": {"type": "string", "description": "上一页返回的 next：只给它就接着同一个搜索往下翻"}}},
    }
    return {
        SEARCH_TOOL: (search, lambda a: json.dumps(search_messages(app, a), ensure_ascii=False)),
        CONTEXT_TOOL: (context, lambda a: context_lines(app, a)),
        READ_STATE_TOOL: (read_state, lambda a: json.dumps(message_read_state(app, a), ensure_ascii=False)),
        DOCS_TOOL: (docs, lambda a: json.dumps(search_docs(app, a), ensure_ascii=False)),
    }


# ---------------------------------------------------------------- matefeishu_search_messages

def _search_cursor(source: str, sub: str, scope: Dict[str, Any]) -> str:
    """next: "s1." and where the search is (Feishu's own cursor, or the store's offset) with the first call's query and
    filters, so the cursor alone goes on with the same search."""
    raw = json.dumps([source, sub, scope], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "s1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _search_cursor_read(cursor: str):
    state = None
    if cursor.startswith("s1.") and len(cursor) <= 8192:
        body = cursor[3:]
        try:
            state = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            state = None
    if (isinstance(state, list) and len(state) == 3 and state[0] in ("feishu", "local", "docs")
            and isinstance(state[1], str)
            and (state[0] != "local" or state[1].isdigit()) and isinstance(state[2], dict)):
        scope = state[2]
        if (all(isinstance(scope.get(k, ""), str) for k in ("query", "chat", "sender"))
                and all(isinstance(scope.get(k, False), bool) for k in ("at_me", "all_history"))):
            return state[0], state[1], scope
    raise _error("cursor 不是上一页给出的 next")


def search_messages(app, a: Dict) -> Dict:
    from openmate_core import views
    from openmate_core.backend import Backend, BackendError, CredentialsExpired

    _store(app)
    cursor = _text(a, "cursor")
    limit = _limit(a, 20, PAGE_MOST)
    if cursor:  # the next page of the same search: its query and filters are the cursor's
        source, sub, scope = _search_cursor_read(cursor)
        if source not in ("feishu", "local"):
            raise _error("cursor 不是上一页给出的 next")
        query, chat, sender = scope.get("query", ""), scope.get("chat", ""), scope.get("sender", "")
        at_me, all_history = scope.get("at_me", False), scope.get("all_history", False)
    else:
        source, sub = "", ""
        query, chat, sender = _text(a, "query"), _text(a, "chat"), _text(a, "sender")
        for key in ("at_me", "all_history"):
            if a.get(key) is not None and type(a.get(key)) is not bool:
                raise _error("%s 要写 true 或 false" % key)
        at_me, all_history = a.get("at_me") is True, a.get("all_history") is True
    scope = {"query": query, "chat": chat, "sender": sender, "at_me": at_me, "all_history": all_history}
    if not (query or chat or sender or at_me):
        raise _error("query、chat、sender、at_me 至少给一个")
    epoch = app.account_epoch()
    me_id = app.store.meta_get("account_id")
    backend = app.backend
    if (source != "local" and app.signed_in and backend is not None
            and type(backend).search_messages is not Backend.search_messages and (me_id or not at_me)):
        try:
            res = backend.search_messages(query, chat=chat, sender=sender, at_user=me_id if at_me else "",
                                          cursor=sub, limit=limit, all_history=all_history)
        except CredentialsExpired:
            raise _error("飞书登录已失效，需要重新扫码登录")
        except BackendError as e:
            if e.kind == "rate_limited":
                raise _error("飞书搜索接口限流中，请稍后再试")
            log.info("the message search was not answered (%s): the stored lines instead", e.kind)
            res = None
        if res is not None:
            hits = []
            for h in res.get("hits") or []:
                item = {"id": str(h.get("id") or ""), "chat": str(h.get("chat") or ""),
                        "position": int(h.get("position") or 0), "sender": str(h.get("sender") or ""),
                        "text": str(h.get("text") or "")}
                name = h.get("chat_name") or views.chat_name(app.store.get_chat(item["chat"]), item["chat"])
                if name and name != item["chat"]:
                    item["chat_name"] = name
                who = h.get("sender_name") or (app.store.name(item["sender"], item["chat"]) if item["sender"] else "")
                if who:
                    item["sender_name"] = who
                when = _stamp(app, h.get("at"))
                if when:
                    item["at"] = when
                hits.append(item)
            out: Dict[str, Any] = {"source": "feishu", "hits": hits, "more": bool(res.get("more"))}
            if res.get("more") and res.get("next"):
                out["next"] = _search_cursor("feishu", str(res["next"]), scope)
            if epoch != app.account_epoch():
                raise _error("刚换了飞书账号，请重新搜")
            return out
    offset = int(sub) if source == "local" else 0  # (Feishu's search could not go on: the store's, from the start)
    rows = app.store.search_rows(query.split(), chat=chat, sender=sender, at_me=at_me, offset=offset, limit=limit + 1)
    more = len(rows) > limit
    me = app.me_name()
    hits = []
    for r in rows[:limit]:
        item = {"id": r["id"], "chat": r["chat_id"], "position": int(r["position"] or 0),
                "sender": r.get("sender_id") or "", "text": views.text_of(r)}
        name = views.chat_name(app.store.get_chat(r["chat_id"]), r["chat_id"])
        if name and name != r["chat_id"]:
            item["chat_name"] = name
        who = views.sender_of(r, me)
        if who:
            item["sender_name"] = who
        when = _stamp(app, r.get("_when") or r.get("at"))
        if when:
            item["at"] = when
        hits.append(item)
    out = {"source": "local", "hits": hits, "more": more}
    if more:
        out["next"] = _search_cursor("local", str(offset + limit), scope)
    if epoch != app.account_epoch():
        raise _error("刚换了飞书账号，请重新搜")
    return out


# ---------------------------------------------------------------- matefeishu_context

def _shown_row(m) -> Dict:
    """A message read from Feishu as the store's row would be, to show it only (never stored: a run of old lines put
    into the store apart from the rest would let a page that walks back from the newer ones skip what lies between)."""
    return {"id": m.id, "chat_id": m.chat_id, "position": int(m.position or 0), "sender_id": m.sender_id,
            "sender_name": m.sender_name, "mine": bool(m.mine), "type": m.type or "TEXT", "text": m.text or "",
            "at": float(m.at or 0), "root_id": m.root_id or "", "thread_id": m.thread_id or "",
            "parent_id": m.parent_id or "", "at_me": bool(m.at_me), "at_all": bool(m.at_all),
            # the pictures' and files' names, without the ref: matefeishu_media fetches a stored message's only, so a
            # line shown here names no way to fetch them
            "media": [{k: v for k, v in x.to_dict().items() if k != "ref"} for x in (m.media or [])],
            "blocked": bool(m.blocked)}


def _read_by_id(app, chat_id: str, mid: str, epoch: int):
    """One message of this chat this store does not have, read from Feishu by its id (app.read_quoted_message: never
    stored); None when Feishu has none such in this chat."""
    from openmate_core.backend import BackendError, CredentialsExpired

    if not app.signed_in or app.backend is None:
        return None
    try:
        return app.read_quoted_message(chat_id, mid, epoch)
    except CredentialsExpired:
        raise _error("飞书登录已失效，需要重新扫码登录")
    except BackendError as e:
        raise _error("没能从飞书读到这条消息：%s" % e.message)


def context_lines(app, a: Dict) -> str:
    from openmate_core import tools as core_tools
    from openmate_core import views
    from openmate_core.backend import BackendError

    _store(app)
    chat_id = _text(a, "chat")
    mid = _text(a, "message_id")
    pos_arg = a.get("position")
    if not chat_id:
        raise _error("缺少会话 id（chat）")
    if not mid and pos_arg is None:
        raise _error("message_id 和 position 至少给一个")
    if pos_arg is not None and (type(pos_arg) is not int or pos_arg < 1):
        raise _error("position 要是正整数")
    before, after = _count(a, "before", 10, AROUND_MOST), _count(a, "after", 10, AROUND_MOST)
    epoch = app.account_epoch()
    chat = app.store.get_chat(chat_id)
    if chat is None:
        raise _error("没有这个飞书会话：%s" % chat_id)
    me = app.me_name()
    target = app.store.message(chat_id, mid) if mid else None
    if mid and target is None and pos_arg is None:
        found = _read_by_id(app, chat_id, mid, epoch)
        if found is None:
            raise _error("这个会话里没有这条消息（本地和飞书都没找到，可以给 position）")
        target = _shown_row(found)
    head = "%s（%s，chat=%s）" % (views.chat_name(chat, chat_id), "私聊" if chat.get("kind") == "dm" else "群", chat_id)
    if target is not None and target.get("root_id") and target["root_id"] != target["id"]:
        rows = app.store.thread_messages(chat_id, target["root_id"], 200)
        if not any(r["id"] == target["id"] for r in rows):  # read from Feishu: shown in its place by time
            rows = sorted(rows + [target], key=lambda r: (float(r.get("at") or 0), str(r["id"])))
        at = next((i for i, r in enumerate(rows) if r["id"] == target["id"]), len(rows) - 1)
        rows = rows[max(0, at - before):at + after + 1]
        app.mark_senders(rows)
        lines = [head + " 话题（根消息 id=%s）里这条前后的消息，从旧到新：" % target["root_id"]]
        lines += [(">>> " if r["id"] == target["id"] else "    ") + core_tools._row_line(app, r, me) for r in rows]
        return "\n".join(lines)
    pos = int(target["position"]) if target is not None and int(target.get("position") or 0) > 0 else (pos_arg or 0)
    if pos <= 0:
        raise _error("这条消息没有在会话里的位置，看不了前后")
    lo, hi = max(1, pos - before), pos + after
    rows = app.store.position_window(chat_id, lo, hi)
    have = {int(r["position"]) for r in rows}
    missing = [p for p in range(lo, hi + 1) if p not in have]
    filled = ""
    if missing and app.signed_in and app.backend is not None:
        top = max(missing)
        try:
            got = app.backend.history(chat_id, top + 1, top - min(missing) + 1)
        except BackendError as e:
            filled = "（缺的位置没能从飞书读到：%s）" % e.message
        else:  # shown, not stored (_shown_row)
            extra = [_shown_row(m) for m in got if m.chat_id == chat_id and int(m.position or 0) in missing
                     and not (m.root_id and m.root_id != m.id) and not m.blocked]
            rows = sorted(rows + extra, key=lambda r: (int(r["position"]), float(r.get("at") or 0), str(r["id"])))
    if target is not None and not any(r["id"] == target["id"] for r in rows):  # (read by its id, the rest not)
        rows = sorted(rows + [target], key=lambda r: (int(r["position"]), float(r.get("at") or 0), str(r["id"])))
    if epoch != app.account_epoch():
        raise _error("刚换了飞书账号，请重新读这个会话")
    if not rows:
        return head + "：位置 %d 附近没有能读的消息%s" % (pos, filled)
    app.mark_senders(rows)
    lines = [head + "：位置 %d 前后的消息，从旧到新%s：" % (pos, filled)]
    for r in rows:
        mark = (target is not None and r["id"] == target["id"]) or (target is None and int(r["position"]) == pos)
        lines.append((">>> " if mark else "    ") + core_tools._row_line(app, r, me))
    return "\n".join(lines)


# ---------------------------------------------------------------- matefeishu_read_state

def message_read_state(app, a: Dict) -> Dict:
    from openmate_core.backend import BackendError, CredentialsExpired

    _signed_in(app)
    chat_id, mid = _text(a, "chat"), _text(a, "message_id")
    if not chat_id or not mid:
        raise _error("缺少会话 id 或消息 id")
    # this chat's own: a message of another chat is not asked about (one the store does not have: Feishu says)
    if app.store.message(chat_id, mid) is None and _read_by_id(app, chat_id, mid, app.account_epoch()) is None:
        raise _error("这个会话里没有这条消息")
    try:
        st = app.backend.message_read_state(chat_id, mid)
    except CredentialsExpired:
        raise _error("飞书登录已失效，需要重新扫码登录")
    except BackendError as e:
        raise _error("没能读到已读情况：%s" % e.message)
    if st is None:
        raise _error("飞书没有给出这条消息的已读情况")

    def named(ids: List[str]) -> List[Dict[str, str]]:
        out = []
        for u in list(dict.fromkeys(ids))[:USERS_MOST]:
            name = app.store.name(u, chat_id) or ""
            out.append({"id": u, "name": name} if name else {"id": u})
        return out

    read_ids, unread_ids = list(st.get("read_user_ids") or []), list(st.get("unread_user_ids") or [])
    return {"chat": chat_id, "message_id": mid,
            "read_count": int(st.get("read_count") or len(read_ids)),
            "unread_count": int(st.get("unread_count") or len(unread_ids)),
            "read_users": named(read_ids), "unread_users": named(unread_ids)}


# ---------------------------------------------------------------- matefeishu_search_docs

def search_docs(app, a: Dict) -> Dict:
    from openmate_core.backend import BackendError, CredentialsExpired

    _signed_in(app)
    cursor, sub = _text(a, "cursor"), ""
    if cursor:  # the next page of the same search: its query is the cursor's
        source, sub, scope = _search_cursor_read(cursor)
        if source != "docs":
            raise _error("cursor 不是上一页给出的 next")
        query = scope.get("query", "")
    else:
        query = _text(a, "query")
    if not query:
        raise _error("缺少关键词（query）")
    limit = _limit(a, 20, PAGE_MOST)
    try:
        res = app.backend.search_docs(query, cursor=sub, limit=limit)
    except CredentialsExpired:
        raise _error("飞书登录已失效，需要重新扫码登录")
    except BackendError as e:
        raise _error("没能搜云文档：%s" % e.message)
    if res is None:
        raise _error("这个飞书连接搜不了云文档")
    hits = []
    for h in res.get("hits") or []:
        entry = {"title": str(h.get("title") or ""), "url": str(h.get("url") or ""), "kind": str(h.get("kind") or "doc"),
                 "doc_type": str(h.get("doc_type") or "doc"), "token": str(h.get("token") or "")}
        for src, dst in (("owner_name", "owner"), ("edit_user_name", "last_editor"), ("space_name", "space"),
                         ("snippet", "snippet")):
            if h.get(src):
                entry[dst] = str(h[src])
        when = _stamp(app, h.get("update_at"))
        if when:
            entry["updated_at"] = when
        hits.append(entry)
    out: Dict[str, Any] = {"hits": hits, "more": bool(res.get("more"))}
    if res.get("more") and res.get("next"):
        out["next"] = _search_cursor("docs", str(res["next"]), {"query": query})
    return out
