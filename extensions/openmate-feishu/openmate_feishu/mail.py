"""Synchronize Feishu mail and serve the local cache to Today, Inbox and the knowledge base."""

import datetime as dt
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
import hashlib
import json
import re
import threading

from openmate_core.backend import BackendError, SendRejected
from openmate_core.textutil import one_line
from openmate_core.ui import empty, row, when
from openmate_core.views import rfc3339
from openmate_core.wire import RPCError

from .larkcli import CalendarError
from .mail_store import MailStore
from .meetings import _number, _time
from .sync_worker import ACTIVE, IDLE, Stopped, SyncWorker

DAY = 86400
BODY_LIMIT = 50 * 1024
DETAIL_LIMIT = 8000
STORE_CLIP = "\n（正文超过 50 KB，已截断）"
PAGE_CLIP = "\n（正文超过 8000 字，已截断）"
OPEN = "mail:open:"
BACK = "mail:back"
_PROFILE = ["mail", "user_mailboxes", "profile", "--params", '{"user_mailbox_id":"me"}']
_ID = re.compile(r"[A-Za-z0-9=]+")
_ADDRESS = re.compile(r"[^\s<>@,;]+@[^\s<>@,;]+")
_NOTICE = re.compile(r"no[._-]?reply|notifications?|notices?|mailer[._-]?daemon|postmaster|do[._-]?not[._-]?reply",
                     re.IGNORECASE)
_REPLY_PREFIX = re.compile(r"^(?:re:|fw:|fwd:|回复：|转发：)\s*", re.IGNORECASE)


def _string(value):
    return value if isinstance(value, str) else ""


def _address(value):
    value = _string(value).strip()
    return value if _ADDRESS.fullmatch(value) and all(ord(ch) >= 32 for ch in value) else ""


def _recipients(values):
    return [dict(name=_string(v.get("name")), address=_address(v.get("mail_address"))) for v in values
            if isinstance(v, dict) and _address(v.get("mail_address"))] if isinstance(values, list) else []


def _labels(value):
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value)
    return sorted({v.upper() for v in value if isinstance(v, str) and v}) if isinstance(value, list) else []


def _mail_date(value, tz):
    try:
        return dt.datetime.fromtimestamp(int(value) / 1000, tz).timestamp() if value else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _listing_date(value, tz):
    at = _time(value, tz)
    if at is not None:
        return at
    try:
        parsed = parsedate_to_datetime(_string(value))
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _clip_body(text):
    data = text.encode("utf-8")
    if len(data) <= BODY_LIMIT:
        return text
    return data[:BODY_LIMIT - len(STORE_CLIP.encode("utf-8"))].decode("utf-8", "ignore") + STORE_CLIP


def _sender(item):
    return item["from_name"] or item["from_addr"] or "（发件人未知）"


def _brief(item):
    return dict(message_id=item["message_id"], thread_id=item["thread_id"], at=rfc3339(item["at"]),
                sender=_sender(item), from_addr=item["from_addr"], subject=item["subject"],
                unread=bool(item["unread"]), important=bool(item["important"]))


def _subject(item):
    return item["subject"] or "（无主题）"


def _triage(data, tz):
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        raise CalendarError("lark-cli 的邮件列表看不懂")
    entries = {}
    for item in data["messages"]:
        if not isinstance(item, dict):
            continue
        mid, thread = _string(item.get("message_id")), _string(item.get("thread_id"))
        if _ID.fullmatch(mid) and _ID.fullmatch(thread):
            entries[mid] = dict(item, at=_listing_date(item.get("date"), tz))
    return entries


def _detail(mid, item, info, folder, floor, tz):
    at = _mail_date(item.get("internal_date"), tz) or _listing_date(item.get("date_formatted"), tz) or info["at"]
    if at < floor:
        return None
    thread = _string(item.get("thread_id")) or info["thread_id"]
    if not _ID.fullmatch(thread):
        return None
    sender = item.get("head_from")
    name, address = parseaddr(_string(info.get("from")))
    if isinstance(sender, dict):
        name = _string(sender.get("name")) or name
        address = _address(sender.get("mail_address")) or address
    attachments = item.get("attachments")
    return dict(message_id=mid, thread_id=thread, folder=folder, subject=_string(item.get("subject", info.get("subject"))),
                from_name=name, from_addr=_address(address), to=_recipients(item.get("to")), cc=_recipients(item.get("cc")),
                reply_to=[a for _, addr in getaddresses([_string(item.get("reply_to"))]) if (a := _address(addr))],
                at=at, labels=_labels(info.get("labels", item.get("label_ids"))),
                body=_clip_body(_string(item.get("body_plain_text"))),
                attachments=[a["filename"] for a in attachments if isinstance(a, dict) and _string(a.get("filename"))]
                if isinstance(attachments, list) else [])


def _direct(item, address):
    sender = item["from_addr"]
    return bool(address and sender and not _NOTICE.search(sender.partition("@")[0]) and
                any(v["address"].casefold() == address.casefold() for v in item["to"]))


class Mail(SyncWorker):
    setting = "mail"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.db = MailStore(self.app.store, self.clock())
        self._retry = {}
        self._notice = ""
        self._address_due = threading.Event()

    @property
    def kb_enabled(self):
        return self.enabled and self.app.config.get("mail_kb", True)

    @property
    def inbox_enabled(self):
        return self.enabled and self.app.config.get("mail_inbox", True)

    @property
    def send_enabled(self):
        return self.enabled and self.app.config.get("mail_send") is True

    def owner_changed(self):
        self._retry = {}
        self._notice = ""
        self.on_change()
        self.app.mark_changed("inbox", "chats")

    def on_error(self, error):
        super().on_error(error)
        if error.kind in ("auth", "missing", "permission") and error.message != self._notice:
            self._notice = error.message
            self.on_change()

    def _list(self, folder, unread=False):
        return _triage(self.read(["mail", "+triage", "--folder-id", folder, "--max", "20", "--labels"] +
                                 (["--is-unread"] if unread else [])), self.app.tz)

    def _profile(self, read):
        data = read(_PROFILE)
        if isinstance(data, dict):
            return _address(data.get("primary_email_address"))
        return ""

    def _mailbox(self, sent):
        try:
            address = self._profile(self.read)
            if address:
                return address, True
        except CalendarError as error:
            super().on_error(error)
        if sent:
            latest = max(sent.values(), key=lambda item: item["at"] or 0)
            return _address(parseaddr(_string(latest.get("from")))[1]), False
        return "", False

    def _sync(self):
        owner = self.sync_owner()
        now, tz = self.clock(), self.app.tz
        settings = self.db.settings(owner)
        floor = settings.get("floor", now - 14 * DAY)
        inbox = self._list("INBOX")
        unseen = self._list("INBOX", unread=True)
        sent = self._list("SENT")
        listings = {mid: (item, "INBOX") for mid, item in {**unseen, **inbox}.items()
                    if item["at"] is not None and item["at"] >= floor}
        listings.update({mid: (item, "SENT") for mid, item in sent.items()
                         if item["at"] is not None and item["at"] >= floor})
        unread = unseen.keys() - sent.keys()
        in_inbox = (inbox.keys() | unseen.keys()) - sent.keys()
        known = self.db.known(owner, listings)
        pending = [mid for mid in listings if mid not in known and now >= self._retry.get(mid, (0, 0))[1]]
        if owner != self.current_owner:
            raise Stopped()
        needs_profile = (not settings or self._address_due.is_set() or
                         (not settings.get("verified") and pending and now >= settings.get("address_retry", 0)))
        if needs_profile:
            self._address_due.clear()
            address, verified = self._mailbox(sent)
            settings.update(address=address, verified=verified, address_retry=now + IDLE)
        settings["floor"] = floor
        rows, errors = self._details(pending, listings, floor, now, tz)
        if not self.running() or owner != self.current_owner:
            raise Stopped()
        if (pending or needs_profile) and self.refresh_owner() != owner:
            return
        address = settings.get("address", "")
        inbox_on = self.inbox_enabled
        updates = []
        for mid, cached in known.items():
            info, folder = listings[mid]
            labels = _labels(info["labels"]) if "labels" in info else cached["labels"]
            flag = mid in unread
            visible = inbox_on and folder == "INBOX" and flag and "IMPORTANT" in labels and _direct(cached, address)
            updates.append((mid, folder, labels, flag, cached["inbox_seen"] or visible))
        for item in rows:
            item["mine"] = item["folder"] == "SENT"
            item["important"] = "IMPORTANT" in item["labels"]
            item["unread"] = item["message_id"] in unread
            item["inbox_listed"] = item["message_id"] in in_inbox
            item["inbox_seen"] = bool(inbox_on and not item["mine"] and item["unread"] and item["important"]
                                      and _direct(item, address))
        sent_at = {}
        for item in sent.values():
            thread = item["thread_id"]
            if item["at"] is not None:
                sent_at[thread] = max(item["at"], sent_at.get(thread, 0))
        changed, archived = self.db.save(owner, settings, rows, updates, unread, in_inbox, sent_at, now=now)
        self._retry = {mid: retry for mid, retry in self._retry.items() if mid in listings}
        notice = next((e.message for e in errors if e.kind in ("auth", "missing", "permission")), "")
        if changed or notice != self._notice:
            self._notice = notice
            self.on_change()
        if changed and self.inbox_enabled:
            self.app.mark_changed("inbox")
        if archived and self.kb_enabled:
            self.app.mark_changed("chats")

    def _details(self, pending, listings, floor, now, tz):
        if not pending:
            return [], []
        try:
            data = self.read(["mail", "+messages", "--message-ids", ",".join(pending), "--html=false"])
        except CalendarError as error:
            if error.kind in ("auth", "missing"):
                raise
            data = None
            batch_error = error
        else:
            batch_error = CalendarError("邮件正文暂时读不到")
        returned = data.get("messages") if isinstance(data, dict) else None
        items = {v.get("message_id"): v for v in returned if isinstance(v, dict)
                 and isinstance(v.get("message_id"), str)} if isinstance(returned, list) else {}
        rows, errors = [], []
        for mid in pending:
            item = items.get(mid)
            if item is not None and not item.get("error"):
                row_data = _detail(mid, item, *listings[mid], floor, tz)
                if row_data is not None:
                    rows.append(row_data)
                    self._retry.pop(mid, None)
                    continue
            error = self.cli._error(item) if item and item.get("error") else batch_error
            super().on_error(error)
            errors.append(error)
            tries = self._retry.get(mid, (0, 0))[0] + 1
            self._retry[mid] = tries, now + ACTIVE * (2 ** min(tries - 1, 5))
        return rows, errors

    def inbox(self):
        owner = self.current_owner
        if not self.inbox_enabled or not owner:
            return []
        things = {}
        rules = str(self.app.config.get("triage_rules") or "").strip()[:4000]
        for item in self.db.inbox(owner, self.clock() - 14 * DAY):
            thread = "mail:" + item["thread_id"]
            done = "replied" if item["replied"] else (
                "read" if not item["unread"] or not item["important"] or item["folder"] != "INBOX" else "")
            if thread in things and (not things[thread].get("done") or done):
                continue
            sender, title = _sender(item), _subject(item)
            text = "%s · %s" % (sender, one_line(item["excerpt"], 200)) if item["excerpt"] else sender
            thing = dict(thread=thread, kind="mail", label="邮件", title=title, sender=sender, preview=text,
                         context=title + "\n" + text, at=rfc3339(item["at"]), last=item["message_id"],
                         extra={"rule_tier": "action"}, tags=[{"key": "sender", "name": sender, "value": item["from_addr"]}])
            if rules:
                thing["rules"] = rules
            if done:
                thing.update(done=done, why="我已经回复" if done == "replied" else "邮件已读或移出了重要收件箱")
            things[thread] = thing
        return list(things.values()) if owner == self.current_owner else []

    def archive(self, after, limit):
        if not self.kb_enabled:
            return [], max(after, self.db.high_water()), False
        owner = self.current_owner
        if not owner:
            return [], after, False
        data = self.db.archive(owner, after, 41)
        out, cursor = {}, after
        for item in data[:40]:
            eligible = item["important"] or item["mine"]
            chat = "mail-" + item["thread_id"]
            if eligible and chat not in out and len(out) >= limit:
                break
            cursor = item["kb_seq"]
            if not eligible:
                continue
            batch = out.setdefault(chat, {"chat": dict(id=chat, name=_subject(item), kind="mail",
                                                       updated_at=rfc3339(item["updated_at"])), "messages": []})
            body = "主题：" + _subject(item) + "\n" + item["body"]
            if item["attachments"]:
                body += "\n附件：" + "、".join(item["attachments"])
            handles = [{"kind": "email", "value": item["from_addr"]}] if item["from_addr"] else []
            batch["messages"].append(dict(id="mail-" + item["message_id"], position=str(cursor), type="TEXT",
                                          text=body, at=rfc3339(item["at"]), sender_name=_sender(item),
                                          sender_handles=handles, mine=bool(item["mine"])))
        more = bool(data and data[-1]["kb_seq"] > cursor)
        return (list(out.values()), cursor, more) if owner == self.current_owner else ([], after, False)

    def section(self, version, now):
        if not self.enabled:
            return None
        owner = self.current_owner
        if not owner or not self.db.settings(owner):
            return None
        rows = self.db.recent(owner, now.timestamp() - 2 * DAY, now.timestamp(), 5, inbox=True)
        if owner != self.current_owner:
            return None
        return {"title": "邮件", "items": [
            row(_subject(item), _sender(item), when(item["at"], self.app.tz, now.timestamp()),
                action=OPEN + item["message_id"] + ":" + owner, key="mail:" + item["message_id"],
                badge={"text": "未读", "tone": "caution"} if item["unread"] else None) for item in rows
        ] or [empty("这两天没有重要邮件", "", version)]}

    def get(self, mid, owner):
        return self.db.get(owner, mid) if self.enabled and owner and _ID.fullmatch(mid) else None

    def detail_items(self, mid, owner, version, now):
        item = self.get(mid, owner)
        if item is None or owner != self.current_owner:
            return "邮件", [empty("这封邮件现在看不到", "", version)]
        body = item["body"]
        if len(body) > DETAIL_LIMIT:
            body = body[:DETAIL_LIMIT - len(PAGE_CLIP)] + PAGE_CLIP
        return _subject(item), [
            row("发件人", _sender(item) + (" <" + item["from_addr"] + ">" if item["from_name"] and item["from_addr"] else "")),
            row("收件人", "、".join(v["address"] for v in item["to"]) or "—"),
            *([row("抄送", "、".join(v["address"] for v in item["cc"]))] if item["cc"] else []),
            row("时间", dt.datetime.fromtimestamp(item["at"], self.app.tz).strftime("%Y-%m-%d %H:%M")),
            {"type": "text", "text": body},
            *([row("附件", name) for name in item["attachments"]]),
        ]

    def tool(self, args):
        if not self.enabled:
            return "飞书邮箱功能没开"
        self.look()
        owner = self.current_owner
        action = args.get("action", "list")
        if action == "read":
            mid = _string(args.get("message_id")).strip()
            item = self.get(mid, owner)
            if not item:
                return "本地没有找到这封邮件"
            others = self.db.thread(owner, item["thread_id"], mid)
            result = dict(_brief(item), body=item["body"], to=item["to"], cc=item["cc"], attachments=item["attachments"],
                          thread=[dict(message_id=v["message_id"], sender=_sender(v), at=rfc3339(v["at"]),
                                       preview=v["preview"]) for v in reversed(others)])
        elif action == "list":
            days = _number(args.get("days"), 3, 1, 30)
            now = self.clock()
            items = self.db.recent(owner, now - days * DAY, now, 30, unread_only=args.get("unread_only") is True,
                                   query=_string(args.get("query")).strip()) if owner else []
            result = {"messages": [_brief(item) for item in items]}
            if self._notice:
                result["notice"] = self._notice
        else:
            raise RPCError("action 必须是 list 或 read")
        return json.dumps(result, ensure_ascii=False) if owner == self.current_owner else "刚换了飞书邮箱账号，请重新读取"

    def _reply_card(self, args):
        if not self.enabled:
            raise RPCError("飞书邮箱功能没开")
        mid, body = _string(args.get("message_id")).strip(), _string(args.get("body"))
        reply_all, send_requested = args.get("reply_all", False), args.get("send", False)
        if not body.strip() or "\x00" in body:
            raise RPCError("请填写纯文本回复正文")
        if not isinstance(reply_all, bool) or not isinstance(send_requested, bool):
            raise RPCError("reply_all 和 send 必须是布尔值")
        owner = self.current_owner
        item = self.get(mid, owner)
        if item is None:
            raise RPCError("本地没有找到要回复的邮件，请用 matefeishu_mail 查 message_id")
        address = self.db.settings(owner).get("address", "")
        if reply_all and not address:
            raise RPCError("还没识别出你的邮箱地址，无法确认回复全部的收件人")
        to, cc = _reply_recipients(item, address, reply_all)
        if not to and not cc:
            raise RPCError("没有可确认的回复收件人")
        subject = one_line(item["subject"], len(item["subject"]) or 1)
        while _REPLY_PREFIX.match(subject):
            subject = _REPLY_PREFIX.sub("", subject, count=1)
        subject = "Re: " + (subject or "（无主题）")
        send = send_requested and self.send_enabled
        request = (mid, body, reply_all, send)
        card = dict(owner=owner, thread_id=item["thread_id"], address=address, subject=subject, to=to, cc=cc)
        return request, card, send_requested and not send

    def describe(self, args):
        request, card, send_blocked = self._reply_card(args)
        _, body, _, send = request
        if card["owner"] != self.current_owner:
            raise RPCError("刚换了飞书邮箱账号，请重新生成确认卡片")
        # Describe has no request ID. Identical args must never rebind a pending card to another owner or recipients.
        if not self.db.remember_reply_card(_digest(request), card, self.clock()):
            raise RPCError("同一回复的账号或收件人有变化，请重新拟一份回复")
        address, subject, to, cc = (card[k] for k in ("address", "subject", "to", "cc"))
        visible = "、".join((*to, *cc))
        mode = "直接发出" if send else "只存草稿"
        if send_blocked:
            mode += "（设置里没有打开「回复邮件可以直接发出」）"
        summary = [mode, "发件邮箱：" + (address or "当前飞书邮箱"),
                   "To：" + ("、".join(to) or "—"), "Cc：" + ("、".join(cc) or "—"),
                   "主题：" + subject, "飞书会引用原邮件，并按邮箱设置添加默认回复签名。", "——", body]
        return visible, "\n".join(summary)

    def do(self, args, key, as_asked):
        request, card, _ = self._reply_card(args)
        mid, body, reply_all, send = request
        owner, address, subject = (card[k] for k in ("owner", "address", "subject"))

        def reply():
            as_asked()
            if self.db.reply_card(_digest(request), self.clock()) != card or owner != self.current_owner:
                raise RPCError("账号或回复信息有变化，邮件没有发出，请重新打开确认卡片")
            try:
                fresh = self.cli.user_open_id(refresh=True)
            except CalendarError as error:
                self.set_owner("")
                raise RPCError("无法核对飞书邮箱账号，邮件没有发出：" + error.message) from None
            if fresh != owner:
                self.set_owner(fresh)
                raise RPCError("刚换了飞书邮箱账号，邮件没有发出")
            if reply_all:
                try:
                    primary = self._profile(self.cli.read)
                except CalendarError:
                    primary = ""
                if primary and primary.casefold() != address.casefold():
                    self._address_due.set()
                    raise RPCError("飞书邮箱地址有变化，邮件没有发出，请在同步后重新确认")
            as_asked()
            if not self.enabled or owner != self.current_owner:
                raise RPCError("飞书邮箱设置或账号有变化，邮件没有发出")
            command = ["mail", "+reply-all" if reply_all else "+reply", "--message-id", mid,
                       "--body", body, "--plain-text", "--subject", subject]
            if address:
                command += ["--from", address, "--mailbox", "me"]
            if send:
                command.append("--confirm-send")
            try:
                result = self.cli.read(command)
            except CalendarError as error:
                if error.refused and error.kind != "timeout":
                    message = "lark-cli 没有完成此邮件操作的权限" if error.kind == "permission" else error.message
                    if send:
                        raise SendRejected(message) from None
                    raise RPCError("草稿没有保存：" + message) from None
                return self._uncertain(send, error.message)
            if isinstance(result, dict):
                if send and (result.get("automation_send_disable_reason") or result.get("automation_send_disable_reference")):
                    return {"text": "没有发出去：邮箱设置拦截了发送，请到飞书邮箱查看草稿"}
                ref = _string(result.get("message_id" if send else "draft_id"))
                if _ID.fullmatch(ref):
                    if not send:
                        return {"text": "已保存回复草稿（草稿 id：%s），到飞书邮箱的草稿箱里检查后发出" % ref}
                    return {"text": "已发送邮件回复", "message_ref": ref}
            return self._uncertain(send, "lark-cli 的回答看不懂")

        return self.app.send_once(key, self.app.cid + "_mail_reply", reply)

    @staticmethod
    def _uncertain(send, message):
        if send:
            # send_once journals this as uncertain and prevents another attempt with the same request ID.
            raise BackendError(message, "uncertain")
        return {"text": "草稿保存结果不确定（%s），可能已经保存，请先到飞书邮箱查看" % message}


def _reply_recipients(item, address, reply_all):
    original_to = [v["address"] for v in item["to"]]
    original_cc = [v["address"] for v in item["cc"]]
    sender = item["reply_to"] or ([item["from_addr"]] if item["from_addr"] else [])
    if not reply_all:
        return sender, []
    seen = {address.casefold()}

    def unique(values):
        out = []
        for value in values:
            if value.casefold() not in seen:
                seen.add(value.casefold())
                out.append(value)
        return out

    if item["from_addr"].casefold() == address.casefold():
        return unique(original_to + sender), unique(original_cc)
    return unique(sender), unique(original_to + original_cc)


def _digest(request):
    return hashlib.sha256(json.dumps(request, ensure_ascii=False).encode("utf-8")).digest()


def tools(app):
    name = app.cid + "_mail"
    schema = {"name": name, "description": "只读查询本地飞书邮箱。list 找最近的邮件，read 读一封正文和同一会话的摘要。",
              "input_schema": {"type": "object", "properties": {
                  "action": {"type": "string", "enum": ["list", "read"], "default": "list"},
                  "days": {"type": "integer", "minimum": 1, "maximum": 30, "default": 3},
                  "unread_only": {"type": "boolean", "default": False},
                  "query": {"type": "string", "description": "按主题、发件人和正文搜索"},
                  "message_id": {"type": "string", "description": "read 要读取的邮件 id"}}}}

    def read(args):
        service = getattr(app, "mail", None)
        return service.tool(args) if service else "飞书邮箱尚未同步"

    return {name: (schema, read)}


def write_tools(app):
    name = app.cid + "_mail_reply"
    schema = {"name": name, "description": "回复飞书邮件。确认卡片会列出收件人、主题和完整正文。默认只存草稿，用户到飞书邮箱的草稿箱里发；"
              "send=true 直接发出，只在设置「回复邮件可以直接发出」打开时有效，否则仍只存草稿。",
              "input_schema": {"type": "object", "required": ["message_id", "body"], "properties": {
                  "message_id": {"type": "string", "description": "原邮件 id，由 matefeishu_mail 给出"},
                  "body": {"type": "string", "description": "完整回复正文（纯文本）"},
                  "reply_all": {"type": "boolean", "default": False},
                  "send": {"type": "boolean", "default": False}}}}

    def service():
        value = getattr(app, "mail", None)
        if value is None:
            raise RPCError("飞书邮箱尚未同步")
        return value

    return {name: (schema, lambda args: service().describe(args), lambda args, key, as_asked: service().do(args, key, as_asked))}
