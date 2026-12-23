"""Persona's outbound sends (the connector capability outbound_send): the user picks, on the hub's approval card or
sender picker, which connector and which identity delivers a message the assistant wrote, and this connector is one
choice there, "as yourself" (identity user), since every message it sends goes out as the signed-in account.

Written from the public protocol: nwverse/persona docs/protocol/connector-protocol.md, "Outbound send
(`outbound_send`)" and the `outbound.prepare` / `outbound.send` rows of its table (the hub's side of it read at
nwverse/persona 8df69242cdf4ed3e32bece85f189d441d260db58: server/internal/extmgr/outbound_calls.go, which names the
Lark family "lark" whether it came as "lark" or "larkcli", and sends an open-platform chat id, "oc_…", as the target;
the sender picker asks with no text at all).

- outbound.prepare is strictly read-only: it never sends, and asks the service nothing that changes anything (its reads
  run in the backend's reads_only where it has one). It answers for the platform's channels only
  (Platform.outbound_channels; any other: supported false), with one option bound to the account signed in now
  (option_key "user:<account id>"), disabled with its reason when this connector cannot deliver that message there:
  not signed in, a chat it does not know, a mention it cannot make a real @ of that very person, a reply it cannot
  place. All its reads share one deadline (PREPARE_BUDGET), inside the hub's 4 seconds.
- outbound.send is called by the hub only after the user approved that very option. It sends strictly as the account
  the option names: the backend checks it where it takes the session that sends (another one signed in by then:
  refused, never sent as someone else). Once per request_key (the send journal, kept for good for these keys): a
  repeat answers already_delivered with the first message's ref, one that comes while the first is on its way waits
  for it. sent / already_delivered only when the service took the message and named it; a send whose outcome is not
  known is unknown, and never sent again by itself.
- A target is a chat this store knows: by its open-platform id (the service says it with the chat, Chat.open_id, and
  the store keeps it), or by its own id. Replies keep the protocol's same-chat rule: a reply_to this store knows in
  another chat, or one in the platform's own form it cannot check, is refused. A reply into a thread (reply_in_thread)
  goes into the thread of a message this store knows in that very chat (the backend refuses where the chat is not
  known to be a group), and is refused otherwise rather than posted as a stray message. A plain quote always goes as
  a new message in the chat, and the option says so: the hub hands no other connector's reply_to to this one (it
  drops it when this one is chosen), so the option tells what really happens.
- A text OpenMate itself would take as the user's command (/agent …, /stop) is refused: sent as the user, its echo
  would read as their own line. One starting with a 「！」 that asks something (the agent's match_bang, "！停" too) only
  where its echo would be taken: /agent switched on in the settings, or the chat set as the 渠道 chat ("!= …" or
  "![图](…)" asks nothing, and goes).
- Mentions are real @s: {ref, name} each, ref this platform's user id (it must be a member of the chat by that id) or
  another's (an open-platform "ou_…": found by that exact name, only in a complete member list, and only when exactly
  one member has it). Each goes where the text writes "@name" as an @ (not in an e-mail address, code or a link).
- source_account names the account of the connector the conversation came from (the hub's own Lark accounts), never
  this one's: it is read past. The option is always bound to the account signed in here, and so is the send.
- A hub that does not know outbound_send drops the capability from the manifest (with a line in its log) and never
  calls these methods; everything else runs as before. A platform whose manifest does not declare it (WeChat) has no
  such methods at all (unknown_method, as before).
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from .agent import STOP_WORDS, is_stop, match_prefix
from .backend import BackendError, SendRejected
from .textutil import strip_leading_mentions
from .wire import RPCError

log = logging.getLogger("openmate.outbound")

CAPABILITY = "outbound_send"
OPTION_PREFIX = "user:"  # option_key: "user:<account id>", the account the user agreed to send as
RECALL_ACTION = "outbound_send"  # the sent row's action (a token, never "METHOD /path")
OPEN_CHAT = re.compile(r"oc_[A-Za-z0-9_-]{1,120}")  # an open-platform chat id (Feishu's openChatId)
NATIVE_ID = re.compile(r"[0-9]{1,40}")  # the platform's own ids of chats, messages and people (Feishu's)
EMAIL_LOCAL = re.compile(r"[A-Za-z0-9._%+-]")  # what goes before an "@" inside an e-mail address
PREPARE_BUDGET = 3.0  # seconds all of prepare's reads share (the hub gives it 4 in all)
SEND_BUDGET = 12.0  # …and send's reads before it sends (the hub gives it 30)
SAME_KEY_WAIT = 29.0  # a repeat of a request_key on its way waits this long for its outcome (the hub gives 30)
REFRESH_EVERY = 60.0  # an open id nobody knows reads the service's recent chats again at most this often
REFRESH_MOST = 100
TEXT_MOST = 8000  # characters in one message (as the actions)
MENTIONS_MOST = 20
REF_MOST = 200  # message_ref: the hub keeps at most 200 characters
LABEL_MOST, DETAIL_MOST, REASON_MOST = 80, 160, 200  # what the hub shows of them
UNAVAILABLE_STATUS = (401, 408, 429, 502, 503, 504)  # a refusal that says "not now", not "never"
# The hub's mention rules (nwverse/persona server/internal/assistant/outbound_mentions.go, read at 8df69242): what is
# no prose (inline code, a Markdown http(s) link, a bare http(s) address, an <at> tag; closed ``` fences are found by
# line), and a CJK character (Han, Hiragana, Katakana, Hangul) ends a name as a space would.
PROTECTED = re.compile(r"`[^`\r\n]+`|\[[^\]\r\n]+\]\((?i:https?)://[^\t\n\f\r <>()]+\)|(?i:https?)://[^\t\n\f\r <>()]+"
                       r"|(?is:<at(?:[\t\n\f\r ][^>]*)?>.*?</at>)")
FENCE_OPEN = re.compile(r"```[a-zA-Z0-9_+#-]*[\t\n\f\r ]*")
FENCE_CLOSE = re.compile(r"```[\t\n\f\r ]*")
CJK = re.compile("[\u1100-\u11ff\u2e80-\u2e99\u2e9b-\u2ef3\u2f00-\u2fd5\u3005\u3007\u3021-\u3029\u3038-\u303b"
                 "\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fd-\u30ff\u3131-\u318e\u31f0-\u31ff\u3400-\u4dbf"
                 "\u4e00-\u9fff\ua960-\ua97c\uac00-\ud7a3\ud7b0-\ud7fb\uf900-\ufaff\uff66-\uff6f\uff71-\uff9d"
                 "\uffa0-\uffdc\U0001aff0-\U0001b16f\U0001f200\U00020000-\U0003134f]")


class Refused(Exception):
    """This connector will not send this message there (now): an option's unavailable_reason, a send's outcome."""

    def __init__(self, reason: str, outcome: str = "refused"):
        super().__init__(reason)
        self.reason = reason
        self.outcome = outcome


class _Late(Exception):
    """A read did not answer before its deadline."""


def _cut(s: str, most: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= most else s[: most - 1] + "…"


class Outbound:
    """The two methods for one ConnectorApp (made only when its manifest declares outbound_send)."""

    def __init__(self, app):
        self.app = app
        self._mu = threading.Lock()
        self._refreshed: Tuple[int, float] = (-1, 0.0)  # (account epoch, monotonic) of the last recent-chats read
        self._refreshing: Optional[threading.Event] = None  # that read while it is on its way (set when it ends)
        self._going: Dict[str, dict] = {}  # request key → {"done": Event, "answer": dict} while its send is on its way

    # ------------------------------------------------------------------ prepare

    def prepare(self, params: dict) -> dict:
        app = self.app
        channel = str(params.get("channel") or "").strip()
        if channel not in tuple(getattr(app.platform, "outbound_channels", ()) or ()):
            return {"supported": False}
        deadline = time.monotonic() + PREPARE_BUDGET
        target = str(params.get("target") or "").strip()
        me = app.account  # one look: the option's key and its words name the same account
        epoch = app.account_epoch()
        option: Dict[str, Any] = {"option_key": OPTION_PREFIX + (me.id if me is not None and me.id else "none"),
                                  "label": self._label(me), "identity": "user", "chat_scope": "unknown"}
        out: Dict[str, Any] = {"supported": True, "options": [option]}
        try:
            self._ready(me)
            chat_id, chat = self._chat(target, deadline, refresh=True)
            option["resolved_target"] = chat_id
            name = self._chat_name(chat, chat_id)
            if name:
                option["resolved_name"] = _cut(name, 120)
            option["chat_scope"] = "owner_dm" if chat.get("kind") == "dm" else "group"
            if not OPEN_CHAT.fullmatch(target):  # the chat by its own id: its shared one, for the other connectors
                open_id = app.store.open_id_of(chat_id)
                if open_id and open_id != target:
                    out["canonical_target"] = open_id
            text = str(params.get("text") or "")
            if text:  # (the sender picker asks with none: which senders there are, before anything is written)
                self._text(text, chat_id)
            mentions = self._mentions(chat_id, text, params.get("mentions"), deadline)
            if text:
                self._placed(text, mentions)
            place = self._place(chat_id, chat, params, deadline, epoch)
            option["detail"] = _cut(self._detail(me, chat, chat_id, mentions), DETAIL_MOST)
            if place["hint"]:
                option["hint"] = _cut(place["hint"], REASON_MOST)
            log.info("outbound.prepare: %s target, the option is enabled",
                     "an open-platform" if OPEN_CHAT.fullmatch(target) else "a native")
        except Refused as e:
            option["disabled"] = True
            option["unavailable_reason"] = _cut(e.reason, REASON_MOST)
            log.info("outbound.prepare: the option is disabled (%s)", e.outcome)
        now = app.account
        if me is not None and (now is None or now.id != me.id or app.handing_off() or app.account_epoch() != epoch):
            # another account meanwhile: nothing it read is this option's (the hub trusts a resolved one's target)
            for k in ("resolved_target", "resolved_name", "detail", "hint"):
                option.pop(k, None)
            out.pop("canonical_target", None)
            option.update(chat_scope="unknown", disabled=True,
                          unavailable_reason="刚换了%s账号，请重新选择发送身份" % app.platform.name)
            log.info("outbound.prepare: the account changed meanwhile, the option is disabled")
        return out

    # ------------------------------------------------------------------ send

    def send(self, params: dict) -> dict:
        request_key = str(params.get("request_key") or "").strip()
        if not request_key:
            return self._refusal(Refused("缺少 request_key，没有发送"))
        key = "outbound:" + request_key
        with self._mu:  # one send per key at a time: a repeat while it is on its way gets that very outcome
            entry = self._going.get(key)
            first = entry is None
            if first:
                entry = self._going[key] = {"done": threading.Event(), "answer": None}
        if not first:
            if not entry["done"].wait(SAME_KEY_WAIT) or entry["answer"] is None:
                return self._refusal(Refused("同一个请求正在发送，结果还不知道，不会重复发送", "unknown"))
            return dict(entry["answer"])
        answer: Optional[dict] = None
        try:
            try:
                answer = self._send(params, key)
            except Refused as e:
                answer = self._refusal(e)
            return answer
        finally:
            with self._mu:
                entry["answer"] = answer
                self._going.pop(key, None)
            entry["done"].set()

    @staticmethod
    def _refusal(e: Refused) -> dict:
        log.info("outbound.send: %s%s", e.outcome, "" if e.outcome == "unknown" else ", nothing was sent")
        return {"outcome": e.outcome, "reason": _cut(e.reason, REASON_MOST)}

    def _send(self, params: dict, key: str) -> dict:
        app = self.app
        channel = str(params.get("channel") or "").strip()
        if channel not in tuple(getattr(app.platform, "outbound_channels", ()) or ()):
            raise Refused("OpenMate 不处理渠道 %s 的消息" % channel[:40])
        if app.store is not None:
            earlier = app.store.send_get(key)
            if earlier is not None:
                return self._earlier(earlier)
        deadline = time.monotonic() + SEND_BUDGET
        me = app.account
        self._ready(me)
        wanted = str(params.get("option_key") or "").strip()
        if wanted != OPTION_PREFIX + me.id:
            # the option names another account than the one signed in now: never sent as someone else
            raise Refused("确认时选的发送身份和现在登录的%s账号不是同一个，为避免以别人的身份发出，没有发送" % app.platform.name)
        epoch = app.account_epoch()
        target = str(params.get("target") or "").strip()
        chat_id, chat = self._chat(target, deadline, refresh=False)
        resolved = str(params.get("resolved_target") or "").strip()
        if resolved and resolved != chat_id:
            raise Refused("确认时的会话和现在认出的会话对不上，没有发送")
        text = self._text(str(params.get("text") or ""), chat_id)
        mentions = self._mentions(chat_id, text, params.get("mentions"), deadline)
        place = self._place(chat_id, chat, params, deadline, epoch)
        spans = self._placed(text, mentions)
        return self._once(key, me.id, epoch, chat_id, text, place, spans)

    def _earlier(self, row: dict) -> dict:
        """What the journal says of a request_key seen before (and not on its way now): its first send's result when it
        went out, else that it may have gone (unknown: never sent again by itself)."""
        if row["state"] == "done":
            return self._answer("already_delivered", row.get("result") or {})
        raise Refused("上一次用同一个请求发送时结果不确定（可能已经发出去了），为避免重复不会再发。请先在%s里确认是否已发出"
                      % self.app.platform.name, "unknown")

    def _once(self, key: str, account: str, epoch: int, chat_id: str, text: str, place: dict, spans: list) -> dict:
        app = self.app
        if not app.store.send_claim(key, "outbound_send"):
            row = app.store.send_get(key)
            if row is not None:
                return self._earlier(row)
            raise Refused("同一个请求正在发送，不会重复发送", "unknown")
        try:
            if not app.owns(epoch):
                raise SendRejected("刚换了%s账号，没有发出" % app.platform.name)
            if app.agent is not None and place["reply_to"]:
                app.agent.check_auto_draft(chat_id, place["reply_to"], epoch, lookup=False)
            answers = place.get("answers") or ""
            # quoting an automatic reply's request: one answer to that @, whichever way it goes (agent.auto_answer_send)
            taken, before = (app.agent.auto_answer_send(chat_id, answers, "sent:" + key)
                             if app.agent is not None and answers else (False, None))
            try:
                mid = app.send_as_user(chat_id, text, place["reply_to"] or None, place["root"] or None,
                                       mentions=spans or None, rich=False, account=account,
                                       in_thread=place["in_thread"], source="outbound")
            except (SendRejected, RPCError):
                if taken:  # surely not sent: back to just what it was (a draft, or nobody)
                    app.agent.auto_answer_unsent(chat_id, answers, "sent:" + key, before)
                raise
        except (SendRejected, RPCError) as e:
            app.store.send_release(key)  # surely not sent: the same request may try again
            status = getattr(e, "status", 0) or 0
            later = getattr(e, "temporary", False) or status in UNAVAILABLE_STATUS  # "not now", not "never"
            raise Refused("没有发出去：%s" % (getattr(e, "message", "") or str(e)), "unavailable" if later else "refused")
        except Exception as e:
            why = e.message if isinstance(e, BackendError) else "发送时出错"
            app.store.send_finish(key, "uncertain", {"error": why})
            log.warning("outbound.send: the outcome is not known (%s)", type(e).__name__)
            raise Refused("发送结果不确定（%s），可能已经发出去了。不会自动重发，请先在%s里确认" % (why, app.platform.name),
                          "unknown")
        mid = str(mid or "").strip()
        if not mid or mid in (place["reply_to"], place["root"]):
            # no id of its own (or the one it answers): it may have gone, but nothing says which message it is
            app.store.send_finish(key, "uncertain", {"error": "no message id"})
            log.warning("outbound.send: the service named no new message")
            raise Refused("%s没有说发出的是哪条消息，不确定是否发出。不会自动重发，请先在%s里确认"
                          % (app.platform.name, app.platform.name), "unknown")
        result = {"message_ref": mid, "chat_id": chat_id, "root": place["root"]}
        app.store.send_finish(key, "done", result)
        log.info("outbound.send: sent")
        return self._answer("sent", result)

    @staticmethod
    def _answer(outcome: str, result: dict) -> dict:
        out: Dict[str, Any] = {"outcome": outcome}
        ref = str(result.get("message_ref") or "").strip()
        if ref and len(ref) <= REF_MOST:
            out["message_ref"] = ref
            out["recall_action"] = RECALL_ACTION
            target = {"chat_id": str(result.get("chat_id") or "")}
            if result.get("root"):
                target["thread_root"] = str(result["root"])
            out["target"] = {k: v for k, v in target.items() if v}
        return out

    # ------------------------------------------------------------------ the parts both check

    def _ready(self, me) -> None:
        app = self.app
        p = app.platform.name
        if app.store is None or app.backend is None:
            raise Refused("%s扩展还没准备好" % p, "unavailable")
        now = app.account
        if not app.signed_in or me is None or not me.id or now is None or now.id != me.id:
            raise Refused("OpenMate 还没有登录%s" % p, "unavailable")
        if app.link == "expired":
            raise Refused("%s登录已失效，请在 OpenMate 里重新扫码登录" % p, "unavailable")
        if app.handing_off():
            raise Refused("正在换%s账号，请稍后再试" % p, "unavailable")

    def _label(self, me) -> str:
        name = me.name if me is not None and me.name else ""
        who = "以%s本人身份发" % name if name else "以你本人的身份发"
        return _cut("%s（%s · OpenMate）" % (who, self.app.platform.name), LABEL_MOST)

    def _read(self, fn, deadline: float):
        """fn() in a thread of its own, in the backend's reads_only (it asks the service nothing that changes
        anything), waited for until deadline (_Late after that; the read goes on and keeps what it learnt)."""
        quiet = getattr(self.app.backend, "reads_only", None)
        box: Dict[str, Any] = {}

        def run() -> None:
            try:
                with (quiet() if callable(quiet) else contextlib.nullcontext()):
                    box["v"] = fn()
            except BaseException as e:  # noqa: B036 (handed to the caller)
                box["e"] = e

        t = threading.Thread(target=run, name="openmate-outbound-read", daemon=True)
        t.start()
        t.join(max(0.0, deadline - time.monotonic()))
        if t.is_alive():
            raise _Late()
        if "e" in box:
            raise box["e"]
        return box.get("v")

    def _chat(self, target: str, deadline: float, refresh: bool) -> Tuple[str, dict]:
        """(chat id, its stored row) the target names; Refused when this store does not know such a chat."""
        app = self.app
        p = app.platform.name
        if not target:
            raise Refused("没有说发到哪个会话")
        chat_id = ""
        if OPEN_CHAT.fullmatch(target):
            chat_id = app.store.chat_of_open_id(target)
            if not chat_id and refresh:
                self._refresh(deadline)
                chat_id = app.store.chat_of_open_id(target)
            if not chat_id:
                log.info("outbound: an open-platform chat id this store does not know (%d known)",
                         app.store.open_ids_known())
                raise Refused("OpenMate 在你的%s里认不出这个会话（它只认得你最近打开过、收到过消息的会话）" % p)
        elif app.store.get_chat(target) is not None:
            chat_id = target
        elif NATIVE_ID.fullmatch(target):  # the platform's own chat id the store has not kept yet: asked of the service
            epoch = app.account_epoch()
            try:
                self._read(lambda: app.chat_from_service(target, epoch), deadline)
            except _Late:
                raise Refused("一时没读到这个%s会话，请稍后再试" % p, "unavailable")
            except BackendError as e:
                if e.kind != "not_found":
                    raise Refused("一时没读到这个%s会话（%s），请稍后再试" % (p, e.message), "unavailable")
            except RPCError as e:
                raise Refused(e.message, "unavailable")
            if app.store.get_chat(target) is not None:
                chat_id = target
        if not chat_id:
            raise Refused("OpenMate 在你的%s里认不出这个会话" % p)
        if app.store.is_gone(chat_id):
            raise Refused("你已经不在这个%s群里了" % p)
        return chat_id, app.store.get_chat(chat_id) or {}

    def _refresh(self, deadline: float) -> None:
        """An open id nobody knows: the service's recent chats read again (each says its open id), at most every
        REFRESH_EVERY seconds per account, waited for until deadline (a late read still keeps what it brings)."""
        app = self.app
        epoch = app.account_epoch()
        with self._mu:
            now = time.monotonic()
            last_epoch, last = self._refreshed
            going = self._refreshing
            if last_epoch == epoch and going is not None:  # one on its way for this account: waited for, not repeated
                mine = False
            elif last_epoch == epoch and now - last < REFRESH_EVERY:
                return
            else:
                going = self._refreshing = threading.Event()
                self._refreshed = (epoch, now)
                mine = True
        if not mine:
            going.wait(max(0.0, deadline - time.monotonic()))
            return

        def read() -> None:
            try:
                listed = app.backend.recent_chats(REFRESH_MOST)
                with app.owned(epoch) as ok:
                    if ok:
                        for c in listed:
                            app.store.upsert_chat(c)
            finally:
                with self._mu:
                    if self._refreshing is going:
                        self._refreshing = None
                going.set()

        try:
            self._read(read, deadline)
        except _Late:
            log.info("outbound: the recent chats were not read in time")
        except Exception as e:
            log.info("outbound: the recent chats could not be read (%s)", getattr(e, "kind", "") or type(e).__name__)

    @staticmethod
    def _chat_name(chat: dict, chat_id: str) -> str:
        name = str(chat.get("name") or "")
        return "" if name == chat_id else name

    def _detail(self, me, chat: dict, chat_id: str, mentions: List[Tuple[str, str]]) -> str:
        name = self._chat_name(chat, chat_id)
        if chat.get("kind") == "dm":
            if me is not None and chat.get("peer_id") == me.id:
                where = "发到你和自己的私聊"
            else:
                where = "私聊「%s」" % name if name else "私聊（对方名字未知）"
        else:
            where = "发到群「%s」" % name if name else "发到群 %s" % chat_id
        line = "以你的%s账号%s" % (self.app.platform.name, where)
        if mentions:
            line += "，会 @ " + "、".join(n for _, n in mentions)
        return line

    def _text(self, text: str, chat_id: str = "") -> str:
        if not text.strip():
            raise Refused("消息内容是空的")
        if len(text) > TEXT_MOST:
            raise Refused("消息太长了（%d 字），最多 %d 字" % (len(text), TEXT_MOST))
        agent = self.app.agent
        if agent is not None:
            # sent as the user, its echo reads as the user's own line: one /agent or /stop would act on
            body = strip_leading_mentions(text).strip()
            bang = self._takes_bang(chat_id)
            trigger = getattr(agent, "trigger", None)  # the prefix, one of its aliases, then (bang) a 「！」
            if trigger is not None:
                found = trigger(body, allow_bang=bang)
            else:
                prefix = getattr(agent, "prefix", "") or "/agent"
                found = (prefix, "") if match_prefix(body, prefix) is not None else None
            if body.lower() in STOP_WORDS or (bang and is_stop(body)) or found is not None:
                raise Refused("这条消息以 OpenMate 的命令开头（%s），以你的身份发出会被当成你自己下的命令，没有这样发"
                              % (found[0] if found is not None else body.split()[0][:20]))
        return text

    def _takes_bang(self, chat_id: str) -> bool:
        """Whether a 「！」 at the start of a text sent as the user into chat_id would be read back as the user's own
        request or stop: /agent switched on in the settings (whichever hub does the work: on a member hub this one's
        AgentRunner is off, and the center's reads the same chat), or chat_id is the one set as the 渠道 chat (it takes
        the user's lines whether /agent is on or not). /agent off and not that chat: nothing takes it, and it goes."""
        if self.app.config.get("agent"):
            return True
        channel = getattr(self.app, "channel", None)
        return bool(chat_id and channel is not None and getattr(channel, "declared", False)
                    and chat_id == getattr(channel, "setting", ""))

    def _placed(self, text: str, mentions: List[Tuple[str, str]]) -> List[Tuple[str, str, int]]:
        """Where each mention is an @ in the approved text, found as the hub found it (nwverse/persona
        server/internal/assistant/inbox_senders_api.go scanInboxProseMentions, read at 8df69242): left to right, an "@"
        not inside an e-mail address and outside code, links and bare addresses, then the longest name written there
        that a boundary ends (the end, a CJK character, or anything but a letter, digit, "_" or "-"). [(user id,
        name, offset)] at each one's first place; Refused when one is not written so (never put in front of the text
        the user approved)."""
        if not mentions:
            return []
        protected = self._protected(text)
        longest = sorted(mentions, key=lambda m: -len(m[1].encode("utf-8")))  # (the hub's: longest in bytes)
        spans: List[Tuple[str, str, int]] = []
        seen = set()
        i = 0
        while i < len(text):
            if (text[i] != "@" or (i and EMAIL_LOCAL.match(text[i - 1]))
                    or any(a <= i < b for a, b in protected)):
                i += 1
                continue
            prose_end = min([a for a, _ in protected if a > i] or [len(text)])  # a name never runs into code or a link
            for uid, name in longest:
                end = i + 1 + len(name)
                if end <= prose_end and text.startswith(name, i + 1) and self._boundary(text[end:end + 1]):
                    if uid not in seen:
                        seen.add(uid)
                        spans.append((uid, name, i))
                    i = end
                    break
            else:
                i += 1
        if len(seen) != len({u for u, _ in mentions}):
            missing = [n for u, n in mentions if u not in seen]
            raise Refused("正文里找不到要 @ 的人写在哪（%s），OpenMate 没法照确认的原文真 @ 到他" % "、".join(missing)[:60])
        return sorted(spans, key=lambda x: x[2])

    @staticmethod
    def _boundary(nxt: str) -> bool:
        """What may follow a name for it to be an @ (the hub's isOutboundMentionBoundary)."""
        if not nxt or CJK.match(nxt):
            return True
        return not (nxt.isalpha() or unicodedata.category(nxt) == "Nd" or nxt in "_-")

    @staticmethod
    def _protected(text: str) -> List[Tuple[int, int]]:
        """Where the text is no prose, as the hub's findProtectedOutboundSpans: closed ``` fences (an unclosed one is
        prose), and outside them inline code, links, bare addresses and <at> tags."""
        lines: List[Tuple[int, int, str]] = []  # (start, end with its line break, the line without it)
        start = 0
        while start < len(text):
            i = start
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            if i >= len(text):
                lines.append((start, len(text), text[start:]))
                break
            nxt = i + 2 if text[i] == "\r" and text[i + 1:i + 2] == "\n" else i + 1
            lines.append((start, nxt, text[start:i]))
            start = nxt
        spans: List[Tuple[int, int]] = []

        def prose(a: int, b: int) -> None:
            spans.extend((a + m.start(), a + m.end()) for m in PROTECTED.finditer(text[a:b]))

        chunk, i = 0, 0
        while i < len(lines):
            if FENCE_OPEN.fullmatch(lines[i][2]):
                j = i + 1
                while j < len(lines) and not FENCE_CLOSE.fullmatch(lines[j][2]):
                    j += 1
                if j < len(lines):
                    prose(chunk, lines[i][0])
                    spans.append((lines[i][0], lines[j][1]))
                    chunk, i = lines[j][1], j + 1
                    continue
            i += 1
        prose(chunk, len(text))
        return spans

    def _mentions(self, chat_id: str, text: str, raw: Any, deadline: float) -> List[Tuple[str, str]]:
        """[(user id, name)]: each mention a real @ of that very member of the chat; Refused when one cannot be."""
        if raw in (None, "", []):
            return []
        app = self.app
        p = app.platform.name
        if not isinstance(raw, list):
            raise Refused("要 @ 的人格式不对")
        if not getattr(app.backend, "can_mention", False):
            raise Refused("%s这里不能 @人" % p)
        wanted: List[Tuple[str, str]] = []
        for m in raw:
            if not isinstance(m, dict):
                raise Refused("要 @ 的人格式不对")
            ref, name = str(m.get("ref") or "").strip(), str(m.get("name") or "").strip()
            if ref == "all":
                raise Refused("以你本人身份发时 OpenMate 不能 @所有人")
            if not ref or not name:
                raise Refused("要 @ 的人缺少名字，OpenMate 没法真 @ 到他")
            if ref in [r for r, _ in wanted]:
                continue  # (the same person named twice: one @)
            wanted.append((ref, name))
        if len(wanted) > MENTIONS_MOST:
            raise Refused("一条消息最多 @ %d 个人" % MENTIONS_MOST)
        lister = getattr(app.backend, "chat_members", None)
        if not callable(lister):
            raise Refused("%s这里读不到会话成员，没法真 @ 人" % p)
        fresh = bool(getattr(app.backend, "members_fresh", False))  # the list as it is now, not a kept one
        try:
            members = self._read(lambda: lister(chat_id, fresh=True) if fresh else lister(chat_id), deadline) or []
        except _Late:
            raise Refused("一时没读到这个会话的成员，没法真 @ 人，请稍后再试", "unavailable")
        except BackendError as e:
            raise Refused("没读到这个会话的成员，没法真 @ 人（%s）" % e.message, "unavailable")
        whole = not any(x.get("partial") for x in members)
        out: List[Tuple[str, str]] = []
        for ref, name in wanted:
            hit = [x for x in members if str(x.get("id") or "") == ref]
            if not hit and NATIVE_ID.fullmatch(ref):
                raise Refused("「%s」不在这个会话里，OpenMate 没法真 @ 到他" % name)
            if hit and name not in (str(hit[0].get("name") or ""), str(hit[0].get("real_name") or "")):
                raise Refused("这个会话里 id 为 %s 的人不叫「%s」，没有这样 @" % (ref[:40], name))
            if not hit:  # another platform's id: by that exact name, in a list known to be whole, one member only
                if not whole:
                    raise Refused("这个会话人太多，OpenMate 只读到一部分成员，没法确认「%s」是谁，不能真 @ 到他" % name)
                hit = [x for x in members if name in (str(x.get("name") or ""), str(x.get("real_name") or ""))]
            if len(hit) != 1 or not str(hit[0].get("id") or ""):
                raise Refused("在这个会话里%s「%s」，OpenMate 没法真 @ 到他" % ("找不到" if not hit else "有不止一个", name))
            uid = str(hit[0]["id"])
            if uid in [u for u, _ in out]:  # two people approved, one found: never one @ for both
                raise Refused("要 @ 的「%s」和另一个要 @ 的人在这个会话里是同一个人，没有这样发" % name)
            out.append((uid, name))
        me = app.account
        if me is not None and me.id in [u for u, _ in out]:
            raise Refused("以你的身份 @ 你自己会被当成 @自己 的请求，没有这样发")
        return out

    def _place(self, chat_id: str, chat: dict, params: dict, deadline: float, epoch: int) -> dict:
        """Where in the chat it goes: {reply_to, root, in_thread, hint}, by the protocol's same-chat rule."""
        app = self.app
        p = app.platform.name
        reply_to = str(params.get("reply_to") or "").strip()
        in_thread = params.get("reply_in_thread") is True
        quoted = app.store.find_message(reply_to) if reply_to else None
        if quoted is not None and str(quoted.get("chat_id") or "") != chat_id:
            raise Refused("要回复的消息不在这个会话里，没有这样发")
        if quoted is None and reply_to and app.platform.message_retention and (in_thread or NATIVE_ID.fullmatch(reply_to)):
            try:
                message = self._read(lambda: app.read_quoted_message(chat_id, reply_to, epoch), deadline)
            except (_Late, BackendError):
                raise Refused("暂时没能确认要回复的消息，请稍后再试", "unavailable")
            if message is not None:
                quoted = {"id": message.id, "root_id": message.root_id}
        if quoted is None and NATIVE_ID.fullmatch(reply_to):
            # the platform's own message this store has not kept: which chat it is in cannot be checked here
            raise Refused("OpenMate 没法确认要回复的那条消息在这个会话里，没有这样发")
        root = str((quoted or {}).get("root_id") or "")
        if in_thread:
            if quoted is None:
                raise Refused("OpenMate 认不出要回复的那条消息，没法回到原来的话题里（为了不在会话里多出一条孤立的新消息，不能选这个身份）")
            if chat.get("kind") == "dm":
                raise Refused("%s私聊里没有话题，没法回到原来的话题里" % p)
            hint = ""
            if root and root != quoted["id"] and getattr(app.backend, "thread_reply_quotes_root", False):
                hint = "会回到那条消息所在的话题里（%s只能引用话题的第一条）" % p
            return {"reply_to": quoted["id"], "root": root or quoted["id"], "in_thread": True, "hint": hint,
                    "answers": quoted["id"]}
        if reply_to:
            # A plain quote: always a new message in the chat, never a quote. The hub hands another connector's reply_to
            # to no other connector (it drops it when this one is chosen), so what the option says is what happens.
            # It still answers that message: one an automatic reply answers once (answers: auto_answer_send)
            return {"reply_to": "", "root": "", "in_thread": False,
                    "hint": "以你本人身份发时不引用原消息：会作为一条新消息发到这个会话",
                    "answers": str((quoted or {}).get("id") or "")}
        return {"reply_to": "", "root": "", "in_thread": False, "hint": "", "answers": ""}
