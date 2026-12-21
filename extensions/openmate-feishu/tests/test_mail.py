"""Exercise the Feishu mail connector with synthetic responses and no real subprocess calls."""

import datetime as dt
import json
import os
import subprocess
import tempfile
import unittest
from email.utils import format_datetime
from unittest.mock import Mock, patch

from test_agenda import NOW, TZ, items, section
from test_approvals import failed, response
from test_today import make

from openmate_core.app import ConnectorApp
from openmate_core.store import Store
from openmate_core.wire import RPCError
from openmate_feishu import platform
from openmate_feishu.layout import Layout
from openmate_feishu.larkcli import LarkCLI
from openmate_feishu.mail import BODY_LIMIT, DAY, PAGE_CLIP, STORE_CLIP, Mail
from openmate_feishu.meetings import Meetings

ADDRESS = "self@example.org"
FROM = "source@example.org"
READ = "matefeishu_mail"
REPLY = "matefeishu_mail_reply"


class FakeMailCLI:
    def __init__(self, test):
        self.test = test
        self.owner = "ou_example"
        self.address = ADDRESS
        self.calls = []
        self.inbox, self.unread, self.sent, self.details = {}, set(), {}, {}
        self.batch_error, self.list_error, self.profile_error, self.reply_answer = None, None, None, None
        self.identity_after_details = ""

    def add(self, mid, thread=None, *, at=NOW - 3600, sent=False, unread=True, labels="IMPORTANT",
            sender=FROM, to=(ADDRESS,), cc=(), body="这是合成的邮件正文", reply_to=""):
        def contact(addr):
            return {"mail_address": addr, "name": ""}

        thread = thread or "T" + mid
        title = "合成主题 " + mid
        folder = "SENT" if sent else "INBOX"
        fields = dict(message_id=mid, thread_id=thread, subject=title)
        date = dt.datetime.fromtimestamp(at, TZ).strftime("%Y-%m-%d %H:%M")
        addresses = dict(head_from=contact(sender), to=[contact(addr) for addr in to], cc=[contact(addr) for addr in cc])
        listing = dict(fields, date=date, folder=folder, labels=labels, **{"from": "示例寄件人 <%s>" % sender})
        (self.sent if sent else self.inbox)[mid] = listing
        if unread and not sent:
            self.unread.add(mid)
        self.details[mid] = dict(fields, **addresses, date_formatted=date, internal_date=str(int(at * 1000)),
                                 label_ids=[labels], body_plain_text=body, reply_to=reply_to,
                                 attachments=[dict(filename="示例附件.txt", other="不落库")])

    def __call__(self, args, **_):
        a = args[3:]
        self.calls.append(a)
        if a == ["auth", "status"]:
            return response(args, {"identities": {"user": {"available": True, "openId": self.owner}}}, wrapped=False)
        assert a[a.index("--as") + 1] == "user" and a[-2:] == ["--format", "json"], a
        if a[:3] == ["mail", "user_mailboxes", "profile"]:
            return (failed(args, self.profile_error) if self.profile_error else
                    response(args, {"primary_email_address": self.address}))
        if a[:2] == ["mail", "+triage"]:
            folder = a[a.index("--folder-id") + 1]
            assert a[a.index("--max") + 1] == "20" and "--labels" in a
            assert "--page-token" not in a
            if self.list_error and "--is-unread" in a:
                return failed(args, self.list_error)
            entries = self.sent if folder == "SENT" else self.inbox
            data = [item for mid, item in entries.items() if "--is-unread" not in a or mid in self.unread]
            return response(args, dict(messages=data, count=len(data), has_more=True, page_token="unused"),
                            wrapped=folder == "SENT")
        if a[:2] == ["mail", "+messages"]:
            assert "--html=false" in a
            keys = a[a.index("--message-ids") + 1].split(",")
            if self.identity_after_details:
                self.owner = self.identity_after_details
            rows = [self.details[mid] for mid in keys if mid in self.details]
            data = {"messages": rows, "total": len(rows), "unavailable_message_ids": [i for i in keys if i not in self.details]}
            return failed(args, {"data": data, **self.batch_error}) if self.batch_error is not None else response(args, data)
        if a[:2] in (["mail", "+reply"], ["mail", "+reply-all"]):
            if isinstance(self.reply_answer, BaseException):
                raise self.reply_answer
            if isinstance(self.reply_answer, dict):
                return failed(args, self.reply_answer)
            if self.reply_answer is not None:
                return subprocess.CompletedProcess(args, 0, self.reply_answer, "")
            if "--confirm-send" in a:
                return response(args, {"message_id": "SentReply==", "thread_id": "ThreadReply=="})
            return response(args, {"draft_id": "DraftReply=="})
        self.test.fail("unexpected CLI command")

    def commands(self, command):
        return [a for a in self.calls if " ".join(a[:2]) == command]


class MailTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app = ConnectorApp(platform(), env={})
        self.app.config = dict(lark_cli="/bin/sh", lark_cli_profile="example")
        self.app.tz = TZ
        self.store_path = os.path.join(tmp.name, "openmate.db")
        self.app.store = Store(self.store_path)
        self.addCleanup(lambda: self.app.store.close())
        self.app.initialized = True
        self.app.ready.set()
        self.now = NOW
        self.fake = FakeMailCLI(self)
        self.cli = LarkCLI(self.app.config, run=self.fake, store=self.app.store)
        self.mail = self.app.mail = Mail(self.app, self.cli, clock=lambda: self.now)
        self.app.record_sent = Mock()

    def restart_mail(self):
        self.app.store.close()
        self.app.store = Store(self.store_path)
        self.app._account_epoch = 0
        self.cli = LarkCLI(self.app.config, run=self.fake, store=self.app.store)
        self.mail = self.app.mail = Mail(self.app, self.cli, clock=lambda: self.now)

    def rpc(self, method, **params):
        return self.app.handle("connector." + method, params)

    def collect(self):
        return {t["thread"]: t for t in self.rpc("inbox.collect")["things"]}

    def describe(self, **args):
        return self.rpc("actions.describe", name=REPLY, args=args)

    def do(self, request_id, **args):
        return self.rpc("actions.do", name=REPLY, request_id=request_id, args=args)

    def test_triage_shapes_new_body_batch_unread_and_14_day_floor(self):
        self.fake.add("Recent==")
        self.fake.add("Read==", unread=False)
        self.fake.inbox["Read=="]["date"] = format_datetime(dt.datetime.fromtimestamp(NOW - 3600, TZ))
        self.fake.add("Old==", at=NOW - 15 * DAY)
        self.fake.add("Outgoing==", sender=ADDRESS, sent=True, labels="OTHER")
        self.mail.sync()
        body_call, = self.fake.commands("mail +messages")
        self.assertEqual(set(body_call[body_call.index("--message-ids") + 1].split(",")),
                         {"Recent==", "Read==", "Outgoing=="})
        rows = self.app.store._all("SELECT message_id, unread, mine, body FROM mails ORDER BY message_id")
        self.assertEqual([(r["message_id"], r["unread"], r["mine"]) for r in rows],
                         [("Outgoing==", 0, 1), ("Read==", 0, 0), ("Recent==", 1, 0)])
        self.assertTrue(all(r["body"] == "这是合成的邮件正文" for r in rows))
        self.fake.unread.clear()
        self.fake.calls.clear()
        self.now += 300
        self.mail.sync()
        self.assertEqual(self.fake.calls, self.fake.commands("mail +triage"))
        self.assertEqual(len(self.fake.calls), 3)
        self.assertFalse(self.mail.get("Recent==", self.fake.owner)["unread"])
        self.assertIsNone(self.mail.get("Old==", self.fake.owner))

    def test_profile_falls_back_to_latest_sent_sender(self):
        self.fake.profile_error = {"error": {"type": "permission_denied"}}
        self.fake.add("Incoming==")
        self.fake.add("SentOlder==", at=NOW - 7200, sent=True, sender="alias@example.org", labels="OTHER")
        self.fake.add("SentNewer==", at=NOW - 300, sent=True, sender=ADDRESS, labels="OTHER")
        self.mail.sync()
        self.assertEqual(self.mail.db.settings(self.fake.owner)["address"], ADDRESS)
        self.assertIn("mail:TIncoming==", self.collect())

    def test_batch_successes_survive_failures_and_backoff(self):
        self.fake.add("Available==")
        self.fake.add("Denied==")
        self.fake.add("Unavailable==")
        del self.fake.details["Unavailable=="]
        self.fake.details["Denied=="] = {"message_id": "Denied==", "error": {"type": "permission_denied"}}
        self.fake.batch_error = {"error": {"type": "api", "message": "batch incomplete"}}
        self.mail.sync()
        self.assertIsNotNone(self.mail.get("Available==", self.fake.owner))
        self.assertIsNone(self.mail.get("Denied==", self.fake.owner))
        self.assertIsNone(self.mail.get("Unavailable==", self.fake.owner))
        self.assertEqual(set(self.mail._retry), {"Denied==", "Unavailable=="})
        self.fake.inbox.pop("Available==")
        self.now += 299
        self.fake.calls.clear()
        self.mail.sync()
        self.assertEqual(len(self.fake.calls), 3)
        self.now += 1
        self.mail.sync()
        self.assertIn("权限", self.mail._notice)
        self.assertEqual(self.mail._retry["Denied=="], (2, self.now + 600))
        self.assertEqual(len(self.fake.commands("mail +messages")), 1)

    def test_failed_unread_snapshot_does_not_close_anything(self):
        self.fake.add("Incoming==")
        self.mail.sync()
        self.fake.unread.clear()
        self.fake.list_error = {"error": "request timed out"}
        self.mail.sync()
        self.assertNotIn("done", self.collect()["mail:TIncoming=="])

    def test_read_mail_ages_out_of_a_warm_inbox_at_the_14_day_cutoff(self):
        at = self.now - 14 * DAY
        self.fake.add("Expiring==", at=at)
        self.fake.add("Unread==", at=at)
        self.mail.sync()
        self.fake.unread.remove("Expiring==")
        self.mail.sync()
        self.app.store.meta_set("inbox_topics_at", str(self.now))
        with patch("openmate_core.app.time.time", return_value=self.now) as clock:
            self.assertEqual(self.collect()["mail:TExpiring=="]["done"], "read")
            self.now += 1
            clock.return_value = self.now
            self.assertEqual(set(self.collect()), {"mail:TUnread=="})

    def test_switch_hides_old_account_and_rejects_inflight_details(self):
        self.fake.add("Incoming==")
        self.fake.identity_after_details = "ou_other"
        self.mail.sync()
        self.assertEqual(self.app.store._all("SELECT * FROM mails"), [])
        self.fake.identity_after_details = ""
        self.fake.inbox.clear()
        self.fake.unread.clear()
        self.fake.details.clear()
        self.fake.add("New==")
        self.mail.sync()
        self.assertEqual(set(self.collect()), {"mail:TNew=="})
        self.app.store.meta_set("lark_cli_open_id", "ou_example")
        self.assertEqual(self.collect(), {})
        self.assertEqual(self.rpc("archive.changes", cursor="0")["batches"], [])
        self.assertIn("没有找到", self.rpc("tools.call", name=READ, args={"action": "read", "message_id": "New=="})["text"])

    def test_inbox_filters_deduplicates_and_closes_read_and_replied(self):
        self.fake.add("Older==", "Thread==", at=NOW - 7200)
        self.fake.add("Incoming==", "Thread==", to=(ADDRESS.upper(),))
        self.fake.add("CcOnly==", to=("copy@example.org",), cc=(ADDRESS,))
        self.fake.add("UnreadOther==", labels="OTHER")
        self.fake.add("ReadImportant==", unread=False)
        for i, sender in enumerate(("NO-REPLY-list", "list-notification", "notice2", "mailer-daemon", "postmaster")):
            self.fake.add("Notice%d==" % i, sender=sender + "@example.org")
        self.fake.add("EndByRead==")
        self.app.config["triage_rules"] = "示例分拣规则"
        self.mail.sync()
        things = self.collect()
        self.assertEqual(set(things), {"mail:Thread==", "mail:TEndByRead=="})
        thing = things["mail:Thread=="]
        self.assertEqual((thing["kind"], thing["last"], thing["title"]), ("mail", "Incoming==", "合成主题 Incoming=="))
        self.assertEqual((thing["extra"], thing["rules"]), ({"rule_tier": "action"}, "示例分拣规则"))
        self.assertIn("示例寄件人 · 这是合成的邮件正文", thing["preview"])
        self.assertNotIn("tier", thing)
        self.fake.unread.remove("EndByRead==")
        self.fake.add("SentLater==", "Thread==", at=NOW - 600, sender=ADDRESS, sent=True, labels="OTHER")
        del self.fake.details["SentLater=="]
        self.mail.sync()
        updated = self.collect()
        self.assertEqual(updated["mail:Thread=="]["done"], "replied")
        self.assertEqual(updated["mail:TEndByRead=="]["done"], "read")
        self.app.config["mail_inbox"] = False
        self.assertEqual(self.collect(), {})

    def test_archive_legacy_and_independent_meeting_and_mail_cursors(self):
        self.fake.add("Incoming==", "Thread==")
        self.fake.add("Outgoing==", "Thread==", sent=True, sender=ADDRESS, labels="OTHER", at=NOW - 600)
        self.fake.add("Other==", labels="OTHER")
        self.mail.sync()
        meetings = self.app.meetings = Meetings(self.app, self.cli, clock=lambda: self.now)
        meetings._set_identity(self.now)
        owner = self.fake.owner
        meetings.db.discover(owner, {"example": ("合成会议", "")}, self.now)
        meetings.db.save(owner, "example", {"start": self.now - 600, "end": self.now - 300,
                                           "state": "ready", "summary": "虚构会议摘要"})
        first = self.rpc("archive.changes", cursor="0", limit=1)
        self.assertEqual(first["next"], "v1:0:mail=0:meetings=1:reactions=0")
        self.assertEqual(first["batches"][0]["chat"]["kind"], "meeting")
        self.assertTrue(first["more"])
        follow = self.rpc("archive.changes", cursor=first["next"], limit=1)
        self.assertEqual(follow["next"], "v1:0:mail=2:meetings=1:reactions=0")
        batch, = follow["batches"]
        self.assertEqual((batch["chat"]["id"], batch["chat"]["kind"]), ("mail-Thread==", "mail"))
        self.assertEqual([m["id"] for m in batch["messages"]], ["mail-Incoming==", "mail-Outgoing=="])
        for m, sender in zip(batch["messages"], (FROM, ADDRESS)):
            self.assertEqual(m["sender_handles"], [{"kind": "email", "value": sender}])
            self.assertIn("附件：示例附件.txt", m["text"])
            self.assertNotIn("不落库", m["text"])
        self.assertTrue(batch["messages"][-1]["mine"])
        self.assertEqual(self.rpc("archive.changes", cursor=follow["next"])["batches"], [])
        legacy = self.rpc("archive.changes", cursor="v1:0:meetings=1")
        self.assertEqual(legacy["batches"], [batch])
        self.fake.add("Late==")
        self.mail.sync()
        self.app.config["mail_kb"] = False
        off = self.rpc("archive.changes", cursor=follow["next"])
        self.assertEqual(off, {"batches": [], "next": "v1:0:mail=3:meetings=1:reactions=0", "more": False})

    def test_today_mail_and_detail_are_local_with_return_and_truncation(self):
        page, _, _ = make(self, clock=lambda: self.now)
        self.addCleanup(page.app.store.close)
        page.mail = self.mail
        params = {"ui_version": 8}
        self.assertNotIn("邮件", str(page.render(params)))
        self.fake.add("Long==", body="合" * 30000)
        self.fake.add("Other==", labels="OTHER")
        self.fake.add("Earlier==", at=NOW - 3 * DAY)
        self.mail.sync()
        calls = len(self.fake.calls)
        view = page.render(params)
        items(view)
        mail_rows = section(view, "邮件")
        self.assertEqual(len(mail_rows), 1)
        entry, = mail_rows
        self.assertEqual(entry["badge"]["text"], "未读")
        target = page.action(dict(params, action=entry["action"]))["push"]
        detail = page.render(dict(params, state=target["state"]))
        contents = items(detail)
        self.assertEqual(detail["title"], "合成主题 Long==")
        self.assertEqual(contents[0]["title"], "返回")
        self.assertEqual(page.action(dict(params, action=contents[0]["action"])), {"pop": True})
        text, = [v["text"] for v in contents if v["type"] == "text"]
        self.assertTrue(text.endswith(PAGE_CLIP))
        self.assertEqual(len(text), 8000)
        self.assertIn("示例附件.txt", str(contents))
        saved = self.mail.get("Long==", self.fake.owner)["body"]
        self.assertLessEqual(len(saved.encode()), BODY_LIMIT)
        self.assertTrue(saved.endswith(STORE_CLIP))
        self.assertEqual(len(self.fake.calls), calls)
        self.app.config["mail"] = False
        self.assertNotIn("邮件", str(page.render(params)))
        self.assertIn("现在看不到", str(page.render(dict(params, state=target["state"]))))

    def test_today_layout_and_empty_mail_block(self):
        page, _, _ = make(self, clock=lambda: self.now)
        self.addCleanup(page.app.store.close)
        page.mail = self.mail
        layout = Layout.load(page.app.store)
        self.assertEqual(layout.order[layout.order.index("needs") + 1], "approvals")
        self.assertEqual(layout.order[layout.order.index("feishu") + 1], "mail")
        self.mail.sync()
        view = page.render({"ui_version": 8})
        self.assertIn("这两天没有重要邮件", str(section(view, "邮件")))
        layout.change("hide", "mail")
        layout.save(page.app.store)
        self.assertFalse(any(s.get("title") == "邮件" for s in page.render({"ui_version": 8})["sections"]))

    def test_manifest_mail_defaults_and_action_confirmation_wording(self):
        conn = self.app.manifest["contributes"]["connectors"][0]
        self.assertIn("mail", conn["kinds"])
        self.assertEqual(conn["agent_tools"][-2:], [READ, REPLY])
        self.assertEqual(conn["confirm_always"], ["matefeishu_*"])
        settings = self.app.manifest["configuration"]["properties"]
        for name in ("approvals", "mail", "mail_inbox", "mail_kb"):
            self.assertTrue(settings[name]["default"])
        actions = self.rpc("actions.list")["tools"]
        self.assertEqual([a["name"] for a in actions], ["matefeishu_send", "matefeishu_send_dm", REPLY,
                                                        "matefeishu_react", "matefeishu_mark_read", "matefeishu_edit"])
        for action in actions[:2] + actions[3:]:
            self.assertIn("每次都要我在确认卡片上确认", action["description"])

    def test_mail_send_setting_defaults_to_false(self):
        settings = self.app.manifest["configuration"]["properties"]
        self.assertIs(settings["mail_send"]["default"], False)

    def test_mail_reply_schema_send_defaults_to_false(self):
        reply = next(tool for tool in self.rpc("actions.list")["tools"] if tool["name"] == REPLY)
        self.assertIs(reply["input_schema"]["properties"]["send"]["default"], False)

    def test_read_tools_list_and_read_thread(self):
        self.fake.add("First==", "Thread==", at=NOW - 7200, body="合" * 600, unread=False)
        self.fake.add("Second==", "Thread==", body="示例关键词")
        self.fake.add("FourDays==", at=NOW - 4 * DAY)
        self.mail.sync()
        before = len(self.fake.calls)

        def tool(**args):
            return self.rpc("tools.call", name=READ, args=args)["text"]

        self.assertEqual([m["message_id"] for m in json.loads(tool())["messages"]], ["Second==", "First=="])
        self.assertEqual(len(json.loads(tool(days=100))["messages"]), 3)
        self.assertEqual(json.loads(tool(query="示例关键词", unread_only=True))["messages"][0]["thread_id"], "Thread==")
        found = json.loads(tool(action="read", message_id="Second=="))
        self.assertEqual(found["body"], "示例关键词")
        self.assertEqual(len(found["thread"][0]["preview"]), 500)
        self.assertEqual(found["thread"][0]["sender"], "示例寄件人")
        self.app.config["mail"] = False
        self.assertIn("没开", tool())
        self.assertEqual(len(self.fake.calls), before)

    def test_reply_describe_send_draft_and_dedup_with_default_signature_and_hub_ledger(self):
        self.app.config["mail_send"] = True
        self.fake.add("Original==", "ThreadReply==", to=(ADDRESS, "to@example.org"), cc=("cc@example.org",),
                      reply_to="reply@example.org")
        self.mail.sync()
        send = dict(message_id="Original==", body="  <完整正文>\n第二行\n", reply_all=True, send=True)
        draft = dict(message_id="Original==", body="保存这个文本", send=False)
        self.fake.calls.clear()
        card = self.describe(**send)
        self.assertEqual(card["action"]["visible"], "reply@example.org、to@example.org、cc@example.org")
        self.assertIn("To：reply@example.org\nCc：to@example.org、cc@example.org", card["summary"])
        self.assertIn("主题：Re: 合成主题 Original==", card["summary"])
        self.assertEqual(card["summary"].splitlines()[0], "直接发出")
        self.assertTrue(card["summary"].endswith(send["body"]))
        draft_card = self.describe(**draft)
        self.assertIn("Cc：—", draft_card["summary"])
        self.assertEqual(draft_card["summary"].splitlines()[0], "只存草稿")
        self.assertFalse(self.fake.calls)
        with self.assertRaisesRegex(RPCError, "request_id"):
            self.do("", **send)
        result = self.do("send", **send)
        self.assertEqual(result, self.do("send", **send))
        self.assertEqual(result["message_ref"], "SentReply==")
        reply, = self.fake.commands("mail +reply-all")
        self.assertIn("--confirm-send", reply)
        self.assertIn("--plain-text", reply)
        self.assertNotIn("--no-signature", reply)
        self.assertEqual(reply[reply.index("--body") + 1], send["body"])
        first = self.do("draft", **draft)
        self.assertIn("DraftReply==", first["text"])
        self.assertEqual(first, self.do("draft", **draft))
        saved, = self.fake.commands("mail +reply")
        self.assertNotIn("--confirm-send", saved)
        self.assertNotIn("--no-signature", saved)
        self.app.record_sent.assert_not_called()

    def test_reply_saves_draft_when_send_is_omitted(self):
        self.fake.add("Original==")
        self.mail.sync()
        args = dict(message_id="Original==", body="示例回复")
        self.assertEqual(self.describe(**args)["summary"].splitlines()[0], "只存草稿")
        self.assertEqual(self.do("draft-default", **args)["text"],
                         "已保存回复草稿（草稿 id：DraftReply==），到飞书邮箱的草稿箱里检查后发出")
        saved, = self.fake.commands("mail +reply")
        self.assertNotIn("--confirm-send", saved)

    def test_reply_saves_draft_when_direct_send_is_disabled(self):
        self.app.config["mail_send"] = False
        self.fake.add("Original==")
        self.mail.sync()
        args = dict(message_id="Original==", body="示例回复", send=True)
        self.assertEqual(self.describe(**args)["summary"].splitlines()[0],
                         "只存草稿（设置里没有打开「回复邮件可以直接发出」）")
        self.assertIn("DraftReply==", self.do("draft-disabled", **args)["text"])
        saved, = self.fake.commands("mail +reply")
        self.assertNotIn("--confirm-send", saved)

    def test_reply_refuses_card_after_enabling_direct_send(self):
        self.app.config["mail_send"] = False
        self.fake.add("Original==")
        self.mail.sync()
        args = dict(message_id="Original==", body="示例回复", send=True)
        card = self.describe(**args)
        self.app.config["mail_send"] = True
        self.fake.calls.clear()
        with self.assertRaisesRegex(RPCError, "账号或回复信息有变化，邮件没有发出，请重新打开确认卡片"):
            self.do("enabled-after-card", **args)
        self.assertFalse(self.fake.calls)
        self.assertTrue(card["summary"].startswith("只存草稿"))

    def test_reply_refuses_card_after_disabling_direct_send(self):
        self.app.config["mail_send"] = True
        self.fake.add("Original==")
        self.mail.sync()
        args = dict(message_id="Original==", body="示例回复", send=True)
        self.assertEqual(self.describe(**args)["summary"].splitlines()[0], "直接发出")
        self.app.config["mail_send"] = False
        self.fake.calls.clear()
        with self.assertRaisesRegex(RPCError, "账号或回复信息有变化，邮件没有发出，请重新打开确认卡片"):
            self.do("disabled-after-card", **args)
        self.assertFalse(self.fake.calls)

    def test_reply_refuses_new_account_or_args_changed_since_card(self):
        self.fake.add("Original==")
        self.mail.sync()
        args = {"message_id": "Original==", "body": "示例回复"}
        self.describe(**args)
        with self.assertRaisesRegex(RPCError, "没有发出"):
            self.do("changed", **dict(args, body="修改后的示例回复"))
        self.fake.owner = "ou_replacement"
        with self.assertRaisesRegex(RPCError, "换了飞书邮箱账号"):
            self.do("changed-owner", **args)
        self.assertEqual(self.fake.commands("mail +reply"), [])
        self.app.record_sent.assert_not_called()

    def test_reply_card_survives_restart_with_different_process_epoch(self):
        self.app.config["mail_send"] = True
        self.fake.add("Original==")
        self.mail.sync()
        args = {"message_id": "Original==", "body": "示例回复", "send": True}
        self.app._account_epoch = 3
        self.describe(**args)
        self.now += 6 * DAY
        self.restart_mail()
        self.assertEqual(self.do("restart", **args)["message_ref"], "SentReply==")
        self.assertEqual(len(self.fake.commands("mail +reply")), 1)
        self.app.record_sent.assert_not_called()

    def test_reply_card_refuses_changed_recipients_after_restart(self):
        self.fake.add("Original==", to=(ADDRESS, "first@example.org"))
        self.mail.sync()
        args = {"message_id": "Original==", "body": "示例回复", "reply_all": True}
        self.assertIn("first@example.org", self.describe(**args)["summary"])
        self.restart_mail()
        self.app.store._tx(lambda db: db.execute(
            'UPDATE mails SET "to"=? WHERE message_id=?',
            (json.dumps([{"address": ADDRESS}, {"address": "changed@example.org"}]), "Original==")))
        with self.assertRaisesRegex(RPCError, "收件人有变化"):
            self.describe(**args)
        with self.assertRaisesRegex(RPCError, "没有发出"):
            self.do("changed-recipients", **args)
        self.assertEqual(self.fake.commands("mail +reply-all"), [])

    def test_reply_cards_keep_only_the_latest_256_and_expire_in_seven_days(self):
        self.fake.add("Original==")
        self.mail.sync()
        for i in range(257):
            self.describe(message_id="Original==", body="示例回复 %d" % i)
        self.assertEqual(self.app.store._one("SELECT count(*) FROM mail_reply_cards")[0], 256)
        with self.assertRaisesRegex(RPCError, "没有发出"):
            self.do("evicted", message_id="Original==", body="示例回复 0")
        self.now += 7 * DAY
        self.restart_mail()
        with self.assertRaisesRegex(RPCError, "没有发出"):
            self.do("expired", message_id="Original==", body="示例回复 256")
        self.assertFalse(self.fake.commands("mail +reply"))
        self.assertEqual(self.app.store._one("SELECT count(*) FROM mail_reply_cards")[0], 0)
        self.describe(message_id="Original==", body="示例回复 0")
        self.assertEqual(self.app.store._one("SELECT count(*) FROM mail_reply_cards")[0], 1)

    def test_reply_timeout_or_unknown_journals_uncertain_and_rejection_does_not(self):
        self.app.config["mail_send"] = True
        self.fake.add("Original==")
        self.mail.sync()
        args = {"message_id": "Original==", "body": "示例回复", "send": True}
        self.describe(**args)
        for key, answer in (("timeout", subprocess.TimeoutExpired("lark-cli", 25)), ("unknown", "{}")):
            with self.subTest(key=key):
                self.fake.reply_answer = answer
                with self.assertRaisesRegex(RPCError, "可能已经发出"):
                    self.do(key, **args)
                with self.assertRaisesRegex(RPCError, "可能已经发出"):
                    self.do(key, **args)
                self.assertEqual(self.app.store.send_get("action:" + key)["state"], "uncertain")
        self.assertEqual(len(self.fake.commands("mail +reply")), 2)
        self.fake.reply_answer = {"error": {"type": "validation", "subtype": "invalid_argument"}}
        with self.assertRaisesRegex(RPCError, "没有发出去"):
            self.do("rejected", **args)
        self.assertIsNone(self.app.store.send_get("action:rejected"))
        self.assertEqual(len(self.fake.commands("mail +reply")), 3)
        self.app.record_sent.assert_not_called()
