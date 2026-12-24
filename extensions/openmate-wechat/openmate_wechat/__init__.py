"""OpenMate for WeChat: the platform half of the openmate-wechat extension.

Phase one: /agent (the user's own WeChat message starting with the prefix) and 自动代答 in the groups the user marks on
the 微信 page (someone else's real @ of the user). The link to WeChat is the matewechat-native program (this
repository's native/matewechat-native, over thisnick/agent-wechat's MIT protocol library), fetched once and pinned by
SHA-256 (install.py). OPENMATE_BACKEND=fixture selects the core's deterministic fixture instead (tests, conformance).
"""

from __future__ import annotations

import os
import re
import threading
from typing import Dict, Optional

from openmate_core.backend import Backend, BackendError
from openmate_core.main import run
from openmate_core.platform import Platform

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXTENSION_ID = "openmate-wechat"
CONNECTOR_ID = "matewechat"
CHATS_PAGE = "wechat-chats"
CHATS_CARD = "wechat-chats-today"
# One of WeChat's real @s: "@name" ended by U+2005. A name with an "@" in it cannot be told from a typed "@x …" before a
# real @, so it is never taken off: a missed /agent is safe, a sentence turned into a command is not.
AT_ONE = re.compile("^\\s*@([^\u2005\\n]{1,1024}?)\u2005")
TYPED_AT = re.compile("@")  # any "@" inside means a typed "@x …" came first: then nothing is taken off


def mark_view(text: str) -> str:
    """The text without the real @s it starts with: where a reply's AI mark is found and a request is read (the
    message keeps them)."""
    t = text or ""
    while True:
        m = AT_ONE.match(t)
        if m is None or TYPED_AT.search(m.group(1)):
            return t
        t = t[m.end():]


def make_backend(config: Dict, data_dir: str) -> Backend:
    which = (os.environ.get("OPENMATE_BACKEND") or "native").strip().lower()
    if which == "fixture":
        from openmate_core.fixture import FixtureBackend

        b = FixtureBackend()
        b.can_mention = b.topic_groups = False  # standing in for WeChat: no @s by id, no topic groups
        return b
    if which != "native":
        raise BackendError("OPENMATE_BACKEND=%s 不认识：只有 native 和 fixture" % which, "config")
    from .backend import WeChatBackend
    from .install import Installer, prune_versions

    hub_url = str(config.get("hub_url") or "")
    raw_ret = config.get("archive_retention_days") if "archive_retention_days" in config else None
    if raw_ret is None or raw_ret == "":
        ret_days: Optional[int] = None  # use unified default (30 days)
    else:
        try:
            ret_days = max(0, min(3650, int(raw_ret)))
        except (TypeError, ValueError):
            ret_days = None
    if hub_url.strip():  # through AgentWechat (hub.py): the program is not fetched nor run (the address as written)
        threading.Thread(target=prune_versions, args=(os.path.join(data_dir, "native"),),
                         name="matewechat-prune", daemon=True).start()
        return WeChatBackend(None, data_dir, ack_text=str(config.get("agent_ack_reaction") or ""),
                             voice_cmd=str(config.get("voice_to_text") or ""), hub_url=hub_url,
                             retention_days=ret_days)

    inst = Installer(data_dir, str(config.get("native_path") or ""))
    inst.start()  # in the background: the extension answers the hub meanwhile
    # path(wait): waits that long for a download in progress
    return WeChatBackend(inst.path, data_dir, ack_text=str(config.get("agent_ack_reaction") or ""),
                         voice_cmd=str(config.get("voice_to_text") or ""), retention_days=ret_days)


def archive_chat(chat_id: str, chat, config: Dict) -> Optional[bool]:
    """What goes to the knowledge base: direct chats and the user's own notes (文件传输助手); groups only with the setting
    群聊进知识库 (the others in them did not agree to be recorded); never official accounts or WeChat's own. A chat
    with an account of its own choosing (腾讯科技 is qqtech) that WeChat has not described yet: None, so the core
    holds the archive back until WeChat says (an official account's must never reach the archive first)."""
    from .backend import PERSONS, SURE_PEOPLE, is_group, kind_of

    if is_group(chat_id) or (chat or {}).get("kind") == "group":
        return bool(config.get("archive_groups"))
    if chat_id == "filehelper":
        return True
    if kind_of(chat_id) != "user":
        return False  # an official account (known as one), WeChat's own, or not a person's id at all
    if chat_id.startswith("wxid_") or chat_id.endswith(SURE_PEOPLE) or chat_id in PERSONS:
        return True  # wxid_… ids are given to people only; the others once WeChat said so
    return None  # WeChat has not said (or gave no flags): the core asks, and holds the archive back meanwhile


MEDIA_TOOL = CONNECTOR_ID + "_media"


def media_tools(app) -> Dict:
    """matewechat_media: a picture, voice note, video or file of one message, as local files (fetched when not yet)."""
    schema = {
        "name": MEDIA_TOOL,
        "description": "看一条微信消息里的图片、语音、视频或文件：下载到本机（还没下载时），返回本地文件路径（图片可以直接读），"
                       "语音的转写文字（设置了语音转文字时），视频的封面和截图，下载不了时说明原因。消息 id 来自 matewechat_messages。"
                       "合并转发的聊天记录在 matewechat_messages 里已经展开成文字。只读，不会发任何消息。",
        "input_schema": {"type": "object", "properties": {
            "message": {"type": "string", "description": "消息 id（matewechat_messages 每行的 id=…）"},
            "again": {"type": "boolean", "description": "重新下载（上次失败了，或本地副本被清理了），默认 false"}},
            "required": ["message"]},
    }

    def run(a: Dict) -> str:
        from openmate_core.wire import RPCError

        mid = str(a.get("message") or "").strip()
        if not mid:
            raise RPCError("缺少消息 id")
        backend = app.backend
        if backend is None or not app.signed_in or not hasattr(backend, "fetch_media"):
            raise RPCError("微信还没登录")

        def _cur_acct() -> str:
            acct = getattr(app, "account", None)
            return str(
                (getattr(acct, "id", "") if acct is not None else "")
                or getattr(app, "_owner", "")
                or (app.store.meta_get("account_id") if getattr(app, "store", None) is not None else "")
                or ""
            ).strip()

        def _cur_epoch():
            fn = getattr(app, "account_epoch", None)
            return fn() if callable(fn) else None

        # Snapshot initial (account_id, epoch, auth_gen) BEFORE fetching media to prevent cross-account spill leakage.
        snap_epoch = _cur_epoch()
        snap_acct = _cur_acct()
        snap_gen = int(getattr(backend, "_auth_generation")) if hasattr(backend, "_auth_generation") else None
        try:
            ev, st, text = backend.fetch_media(mid, again=bool(a.get("again")))
        except BackendError as e:
            raise RPCError(e.message)
        if ((snap_epoch is not None and _cur_epoch() != snap_epoch)
                or (snap_acct and _cur_acct() != snap_acct)
                or (snap_gen is not None and int(getattr(backend, "_auth_generation", -1)) != snap_gen)):
            raise RPCError("刚换了微信账号，请重新读取这条消息")
        m = ev.get("media")
        if not isinstance(m, dict):
            kind = str(ev.get("type") or "")
            if kind in ("IMAGE", "AUDIO", "VIDEO", "FILE"):
                return "%s\n这条消息是在能下载媒体之前收到的，没有留下下载信息，取不到内容。" % text
            return "%s\n这条消息没有图片、语音、视频或文件。" % text
        lines = [text]
        if st is not None and st.get("state") == "pending":
            lines.append("还在下载，稍后再查一次。")
        from openmate_core import spill

        chat_id = str(ev.get("chat") or "").strip()
        store = getattr(app, "store", None)
        rec_epoch = (
            store.chat_recall_epoch(snap_acct, chat_id)
            if (store is not None and chat_id and hasattr(store, "chat_recall_epoch"))
            else 0
        )

        def _verify_after_spill(_path: str) -> None:
            if ((snap_epoch is not None and _cur_epoch() != snap_epoch)
                    or (snap_acct and _cur_acct() != snap_acct)
                    or (snap_gen is not None and int(getattr(backend, "_auth_generation", -1)) != snap_gen)):
                raise RPCError("刚换了微信账号，已销毁临时文件，请重新读取")
            if store is not None and chat_id:
                if hasattr(store, "chat_recall_epoch") and store.chat_recall_epoch(snap_acct, chat_id) != rec_epoch:
                    raise RPCError("读取期间会话内有消息被撤回，已销毁临时文件", "forbidden")
                if hasattr(store, "any_tombstoned") and store.any_tombstoned(snap_acct, chat_id, (mid,)):
                    raise RPCError("这条消息已被撤回，已销毁临时文件", "forbidden")
            bstore = getattr(backend, "store", None)
            if bstore is not None and chat_id and hasattr(bstore, "is_recalled") and bstore.is_recalled(
                    chat_id, mid, account_id=snap_acct):
                raise RPCError("这条消息已被撤回，已销毁临时文件", "forbidden")

        return spill.spill_if_large(
            "\n".join(lines),
            header="微信媒体消息（id=%s）" % mid,
            tz=getattr(app, "tz", None),
            account_id=snap_acct,
            chat_id=chat_id,
            message_ids=(mid,),
            recall_epoch=rec_epoch,
            tool_name=CONNECTOR_ID + "_messages",
            on_spilled=_verify_after_spill,
        )

    return {MEDIA_TOOL: (schema, run)}


NOTICE_TOOL = CONNECTOR_ID + "_group_notice"


def notice_tools(app) -> Dict:
    """matewechat_group_notice: a group's announcement (群公告), read from WeChat when asked. Read only."""
    schema = {
        "name": NOTICE_TOOL,
        "description": "读一个微信群现在的群公告：公告正文、发布人、发布时间（当场从微信读）。chat 给群的会话 id（…@chatroom，"
                       "matewechat_chats 或 matewechat_search 查到的）。不是群、群里没有公告时会说明。只读，不会改公告，也不会发任何消息。",
        "input_schema": {"type": "object", "properties": {
            "chat": {"type": "string", "description": "群的会话 id（…@chatroom）"}},
            "required": ["chat"]},
    }

    def run(a: Dict) -> str:
        import datetime

        from openmate_core.wire import RPCError

        from .backend import is_group

        chat = str(a.get("chat") or "").strip()
        if not chat:
            raise RPCError("缺少群的会话 id（chat）")
        if not is_group(chat):
            return "%s 不是群（群的会话 id 以 @chatroom 结尾），没有群公告。" % chat
        backend = app.backend
        if backend is None or not app.signed_in:
            raise RPCError("微信还没登录")
        if not hasattr(backend, "group_notice"):
            raise RPCError("这个微信连接读不了群公告")
        try:
            n = backend.group_notice(chat)
        except BackendError as e:
            raise RPCError(e.message)
        where = "群「%s」（chat=%s）" % (n["name"], chat) if n.get("name") else "群（chat=%s）" % chat
        text = str(n.get("text") or "").strip()
        if not text:
            return "%s现在没有群公告。" % where
        lines = ["%s的群公告：" % where]
        if n.get("editor"):
            name = n.get("editor_name") or ""
            lines.append("发布人：%s" % ("%s（%s）" % (name, n["editor"]) if name and name != n["editor"] else n["editor"]))
        if n.get("published_at"):
            tz = getattr(app, "tz", None)
            when = datetime.datetime.fromtimestamp(n["published_at"], tz) if tz is not None else \
                datetime.datetime.fromtimestamp(n["published_at"])
            lines.append("发布时间：%s" % when.strftime("%Y-%m-%d %H:%M"))
        if n.get("saved"):
            lines.append("（这是 AgentWechat 保存的公告，读不到发布人和发布时间）")
        lines += ["", text]
        return "\n".join(lines)

    return {NOTICE_TOOL: (schema, run)}


def wechat_tools(app) -> Dict:
    """The platform's own read tools: matewechat_media and matewechat_group_notice."""
    out = media_tools(app)
    out.update(notice_tools(app))
    return out


def platform(manifest_path: str = "") -> Platform:
    from .hub import OTHER_ACCOUNT, SIGNED_OUT, STUCK

    return Platform(
        extension_id=EXTENSION_ID,
        connector_id=CONNECTOR_ID,
        name="微信",
        manifest_path=manifest_path or os.path.join(ROOT, "persona-extension.json"),
        make_backend=make_backend,
        agent_purpose="lark.agent",  # the hub's /agent model setting (Settings › Model configuration › Lark /agent)
        login_hint="用微信扫码，并在手机上确认登录。会作为一台新电脑登录：你已登录的电脑版微信可能会下线；"
                   "这是非官方协议，不能排除账号被限制的可能。",
        login_hint_scanned="已扫码，请在手机微信上点“登录”",
        login_hint_expired="二维码过期了，已换一张新的，请重新扫码",
        chats_page=CHATS_PAGE,
        chats_card=CHATS_CARD,
        can_edit=False,
        render_cards=True,
        ack_auto=False,  # someone's @ of the user is answered straight away; /agent keeps its 接单提示
        mark_view=mark_view,
        archive_chat=archive_chat,
        handle_kind="",  # no sender handles in archive batches (WeChat ids are not a kind the knowledge base knows)
        today_api_callers=("extension:openmate-feishu",),  # Feishu's 今天 shows these chats (its own HTTP)
        tools=wechat_tools,
        # a link down for these is mended in AgentWechat by the user (signing in there, the right account, a message
        # it cannot read): the alert is urgent (P0); not reaching AgentWechat, or it not reaching WeChat, mends itself
        link_needs_user=(SIGNED_OUT, OTHER_ACCOUNT, STUCK),
    )


def main() -> int:
    return run(platform())
