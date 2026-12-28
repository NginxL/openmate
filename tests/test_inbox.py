"""inbox.collect (kinds, done, noise, context, tags, rules, the window) and inbox.reply (once, as the user)."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import datetime as dt
import os
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from harness import CID, Harness, HubSideError, fast, wait_until
import openmate_feishu
from openmate_core.app import ConnectorApp
from openmate_core.backend import Chat, Message
from openmate_core.store import Store


def things(h):
    return {t["thread"]: t for t in h.c("inbox.collect")["things"]}


class UnreadableBodyTest(unittest.TestCase):
    """An @ or a direct message whose body could not be read is a placeholder line, not nothing (views.unreadable)."""

    NOW = 1_800_000_000.0
    TEAM = {"id": "chat_example_team", "kind": "group", "name": "示例项目群"}
    DM = {"id": "chat_example_dm_a", "kind": "dm", "name": "示例同事甲"}

    def row(self, ago=700, **kw):
        base = {"id": "msg_example_1", "chat_id": self.TEAM["id"], "position": 5, "type": "TEXT", "text": "",
                "media": [], "mine": False, "at_me": True, "sender_id": "user_example_b", "sender_name": "示例同事乙",
                "at": self.NOW - ago, "received": self.NOW - ago}
        base.update(kw)
        return base

    def thing(self, chat, rows, ripening=None):
        from openmate_core import views

        return views.inbox_thing(chat, rows, platform="飞书", tz=dt.timezone(dt.timedelta(hours=8)), me="示例用户",
                                 rules="", can_reply=True, now=self.NOW, ripening=ripening)

    def test_an_at_with_no_readable_body_is_a_placeholder_after_ten_minutes(self):
        from openmate_core import views

        placeholder = "［这条消息的正文读不到，请在飞书里看］"
        thing = self.thing(self.TEAM, [self.row()])
        self.assertEqual((thing["kind"], thing["preview"], thing["last"]), ("mention", placeholder, "msg_example_1"))
        self.assertIn("示例同事乙: " + placeholder, thing["context"])
        ripening = []
        self.assertIsNone(self.thing(self.TEAM, [self.row(ago=60)], ripening), "not within ten minutes")
        self.assertEqual(ripening, [self.NOW - 60 + views.UNREADABLE_AFTER])
        dm = self.thing(self.DM, [self.row(chat_id=self.DM["id"], at_me=False, type="POST")])
        self.assertEqual((dm["kind"], dm["preview"]), ("dm", placeholder), "a direct message too")
        for other in (self.row(at_me=False), self.row(mine=True), self.row(type="CARD"), self.row(type="SYSTEM")):
            with self.subTest(row=other):
                self.assertIsNone(self.thing(self.TEAM, [other]))
        blocked = self.thing(self.TEAM, [self.row(text="[飞书的安全策略拦下了这条消息，内容看不到]", blocked=True)])
        self.assertNotEqual(blocked["preview"], placeholder, "a blocked one says so itself")
        read = self.thing(self.TEAM, [self.row(position=4, id="msg_example_0", text="@示例用户 前面那条能读到"),
                                      self.row()])
        self.assertEqual(read["preview"], placeholder, "the newest line, even after a readable one")
        wechat = views.inbox_thing(self.TEAM, [self.row()], platform="微信", tz=dt.timezone.utc, me="示例用户", rules="",
                                   can_reply=True, now=self.NOW)
        self.assertEqual(wechat["preview"], "［这条消息的正文读不到，请在微信里看］", "the platform's own name")

    def test_in_the_inbox_once_ten_minutes_old_and_never_in_the_archive(self):
        h = Harness(self)
        h.sign_in()
        wait_until(lambda: len(things(h)) >= 4, what="the seeded chats")
        h.world.add_chat(Chat("chat_example_quiet", "group", "示例安静群", members=3))
        now = time.time()
        late = Message("msg_example_blank_1", "chat_example_quiet", 1, sender_id="user_example_b",
                       sender_name="示例同事乙", type="TEXT", text="", at=now - 900, at_me=True)
        h.app.store.add_messages([late], from_history=True, now=now - 900)
        soon = Message("msg_example_blank_2", "chat_example_dm_b", 99, sender_id="user_example_b",
                       sender_name="示例同事乙", type="TEXT", text="", at=now - 599.6)
        h.app.store.add_messages([soon], from_history=True, now=now - 599.6)
        h.app.mark_changed("inbox")
        quiet = things(h).get("chat_example_quiet")
        self.assertIsNotNone(quiet, "a thread with only an unreadable @ is an item")
        self.assertEqual(quiet["preview"], "［这条消息的正文读不到，请在飞书里看］")
        wait_until(lambda: things(h)["chat_example_dm_b"]["last"] == soon.id, timeout=5,
                   what="the direct message once ten minutes old, the cached Inbox drawn again then")
        cursor, archived = "", []
        for _ in range(20):
            res = h.c("archive.changes", cursor=cursor, limit=100)
            archived += [m for b in res["batches"] for m in b["messages"]]
            cursor = res["next"]
            if not res["more"]:
                break
        self.assertTrue(archived, "the seeded chats are archived")
        self.assertFalse([m for m in archived if m["id"] in (late.id, soon.id) or "正文读不到" in m.get("text", "")],
                         "the archive never takes the placeholder")


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self, config={"triage_rules": "客户的消息都要我处理"})
        self.h.sign_in()
        wait_until(lambda: len(things(self.h)) >= 4, what="the seeded chats")

    def test_kinds_and_done(self):
        t = things(self.h)
        self.assertEqual(t["chat_example_dm_a"]["kind"], "dm")
        self.assertEqual(t["chat_example_team"]["kind"], "mention")
        self.assertEqual(t["chat_example_chatter"]["kind"], "group")
        dm_b = t["chat_example_dm_b"]
        self.assertEqual(dm_b["done"], "replied")
        self.assertEqual(dm_b["last"], self.h.world.history["chat_example_dm_b"][-1].id)
        for th in t.values():
            self.assertIn(th["kind"], ("dm", "mention", "group"))
            self.assertTrue(th["at"].endswith("Z"))
            self.assertTrue(th["last"])

    def test_unanswered_is_the_trailing_run(self):
        dm = things(self.h)["chat_example_dm_a"]
        hist = self.h.world.history["chat_example_dm_a"]
        self.assertEqual(dm["last"], hist[-1].id)  # the picture after the question
        self.assertEqual(dm["preview"], "[图片]")
        self.assertEqual(dm["sender"], "示例同事甲")
        self.assertNotIn("done", dm)

    def test_group_without_mention_is_noise_by_rule(self):
        t = things(self.h)
        g = t["chat_example_chatter"]
        self.assertEqual(g["tier"], "noise")
        self.assertIn("规则", g["why"])
        self.assertNotIn("tier", t["chat_example_team"])  # a mention goes to the model
        self.assertNotIn("tier", t["chat_example_dm_a"])

    def test_context_tags_rules_reply(self):
        team = things(self.h)["chat_example_team"]
        lines = team["context"].split("\n")
        self.assertIn("示例项目群", lines[0])
        self.assertTrue(any("@示例用户 接口文档" in l for l in lines))
        self.assertFalse(any("加入了群聊" in l for l in lines), "system lines stay out")
        self.assertLessEqual(len(lines), 9)
        self.assertEqual(team["rules"], "客户的消息都要我处理")
        self.assertTrue(team["can_reply"])
        self.assertIn("群里的人都能看到", team["reply_to"])
        self.assertIn({"key": "chat", "value": "chat_example_team", "name": "示例项目群"}, team["tags"])
        self.assertIn({"key": "sender", "value": "user_example_b", "name": "示例同事乙"}, team["tags"])
        self.assertEqual(team["label"], "@我")

    def test_context_is_the_last_eight(self):
        for i in range(12):
            self.h.world.push("chat_example_chatter", "user_example_b", "第 %d 条" % i)
        wait_until(lambda: "第 11 条" in things(self.h)["chat_example_chatter"]["context"], what="new messages")
        lines = things(self.h)["chat_example_chatter"]["context"].split("\n")
        self.assertEqual(len(lines), 9)
        self.assertIn("第 4 条", lines[1])

    def test_my_reply_ends_it_and_a_new_message_reopens(self):
        self.h.world.push("chat_example_team", "me", "我来更新")
        wait_until(lambda: things(self.h)["chat_example_team"].get("done") == "replied", what="replied")
        m = self.h.world.push("chat_example_team", "user_example_b", "谢谢")
        t = wait_until(lambda: (lambda x: x if x.get("last") == m.id else None)(things(self.h)["chat_example_team"]), what="reopened")
        self.assertNotIn("done", t)
        self.assertEqual(t["kind"], "group")  # no @me since my reply
        self.assertEqual(t["tier"], "noise")

    def test_stable_threads(self):
        a = sorted(things(self.h))
        b = sorted(things(self.h))
        self.assertEqual(a, b)


class WindowTest(unittest.TestCase):
    def test_three_days_and_most(self):
        h = Harness(self, timing=fast(inbox_most=3))
        h.world.make("chat_example_chatter", "user_example_a", "很久以前", ago=5 * 86400)
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        t = h.c("inbox.collect")["things"]
        self.assertEqual(len(t), 3)
        h2 = Harness(self)
        for cid in list(h2.world.history):
            for m in h2.world.history[cid]:
                m.at -= 4 * 86400
        h2.sign_in()
        wait_until(lambda: h2.app._catchup_done.is_set(), what="catch-up")
        self.assertEqual(h2.c("inbox.collect")["things"], [])

    def test_no_reply_offer_when_signed_out(self):
        h = Harness(self)
        h.sign_in()
        wait_until(lambda: h.c("inbox.collect")["things"], what="things")
        h.c("logout")
        for t in h.c("inbox.collect")["things"]:
            self.assertNotIn("can_reply", t)


class CollectCacheTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = ConnectorApp(openmate_feishu.platform(), fast(inbox_window=120))
        self.store = self.app.store = Store(os.path.join(directory.name, "inbox.db"))
        self.addCleanup(self.store.close)
        self.app.tz = dt.timezone.utc
        self.now = 1800000001.0
        self.store.meta_set("inbox_topics_at", str(self.now - 1000))
        clock = patch("openmate_core.app.time.time", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def collect(self):
        return {t["thread"]: t for t in self.app.m_inbox_collect({})["things"]}

    def test_batches_changes_and_reuses_unchanged_collection(self):
        store = self.store
        for cid, kind in (("d1", "dm"), ("d2", "dm"), ("g1", "group"), ("g2", "group")):
            store.upsert_chat(Chat(cid, kind, cid))
            store.add_messages([Message(cid + "-1", cid, 1, at=self.now, text="hello")], False)
        with patch.object(store, "inbox_rows_many", wraps=store.inbox_rows_many) as batch:
            before = self.collect()
            calls = [(set(call.args[0]), call.args[1]) for call in batch.call_args_list]
            self.assertEqual(sorted((len(ids), limit) for ids, limit in calls), [(2, 60), (2, 300)])
            batch.reset_mock()
            self.assertEqual(self.collect(), before)
            batch.assert_not_called()
            cid = "d1"
            msg = Message("d1-2", cid, 2, at=self.now, text="新的私聊")
            store.add_messages([msg], False)
            self.assertEqual(self.collect()[cid]["last"], msg.id)
            self.assertEqual([(list(call.args[0]), call.args[1]) for call in batch.call_args_list], [([cid], 60)])

    def test_topics_and_chats_age_out_within_the_same_minute(self):
        now, store = self.now, self.store
        store.upsert_chat(Chat("group", "group", "群", topic=True))
        store.upsert_chat(Chat("dm", "dm", "私聊"))
        store.add_messages([Message("old", "group", 1, at=now - 110, text="older"),
                            Message("recent", "group", 2, at=now, text="latest"),
                            Message("dm1", "dm", 1, at=now - 110, text="hello")], False)
        with patch.object(store, "inbox_rows_many", wraps=store.inbox_rows_many) as batch:
            self.assertEqual(set(self.collect()), {"group:old", "group:recent", "dm"})
            batch.reset_mock()
            self.clock.return_value += 20
            self.assertEqual(set(self.collect()), {"group:recent"})
            batch.assert_not_called()

    def test_mute_avatar_and_config_changes_invalidate_the_right_items(self):
        self.app.backend = types.SimpleNamespace(has_mute=True, has_avatars=True)
        self.app.creds = "present"
        for cid, kind in (("dm", "dm"), ("group", "group")):
            self.store.upsert_chat(Chat(cid, kind, cid, peer_id="person" if kind == "dm" else ""))
            self.store.add_messages([Message(cid + "1", cid, 1, at=self.now, text="hello")], False)
        with patch.object(self.store, "inbox_rows_many", wraps=self.store.inbox_rows_many) as batch:
            self.assertEqual(self.collect()["group"]["tier"], "noise")
            batch.reset_mock()
            self.store.set_mute("group", "muted")
            self.assertEqual(self.collect()["group"]["done"], "read")
            self.assertEqual([(list(call.args[0]), call.args[1]) for call in batch.call_args_list], [(["group"], 300)])
            batch.reset_mock()
            self.store.set_avatar("dm", "https://example.com/avatar")
            self.assertIn("avatar", self.collect()["dm"])
            batch.assert_not_called()
            self.app.config["inbox_private_dms"] = ["person"]
            self.assertNotIn("hello", self.collect()["dm"]["context"])
            self.app.creds = "none"
            self.assertNotIn("can_reply", self.collect()["dm"])

    def test_mute_write_uses_the_shared_store_generation(self):
        self.app.backend = types.SimpleNamespace(has_mute=True)
        store = self.store
        store.upsert_chat(Chat("group", "group", "群"))
        store.add_messages([Message("hello", "group", 1, at=self.now, text="hello")], False)
        self.assertNotIn("done", self.collect()["group"])
        before = store.changes
        generation, versions = store.chat_versions(["group"])
        store.set_mute("group", "muted")
        self.assertEqual(store.changes, before + 1)
        self.assertEqual(store.chat_versions(["group"]), (generation, versions))
        self.assertEqual(self.collect()["group"]["done"], "read")
        self.assertFalse(hasattr(store, "mute_version"))

    def test_avatar_value_and_refresh_time_are_read_on_a_cache_hit(self):
        self.app.backend = types.SimpleNamespace(has_avatars=True)
        self.store.upsert_chat(Chat("dm", "dm", "私聊", avatar="https://example.com/old"))
        self.store.add_messages([Message("hello", "dm", 1, at=self.now, text="hello")], False)
        with patch.object(self.app, "_ask_avatars") as ask, \
             patch.object(self.store, "inbox_rows_many", wraps=self.store.inbox_rows_many) as batch:
            self.assertEqual(self.collect()["dm"]["avatar"], "https://example.com/old")
            ask.assert_called_once_with([], epoch=self.app.account_epoch())
            ask.reset_mock()
            batch.reset_mock()
            # Simulate an aged picture without changing the wall clock or rewriting messages.
            with self.store._lock:
                self.store._db.execute("UPDATE avatars SET checked = ?, value = ? WHERE chat_id = ?",
                                       (self.now - self.app.timing.avatar_ttl - 1, "https://example.com/new", "dm"))
            self.assertEqual(self.collect()["dm"]["avatar"], "https://example.com/new")
            ask.assert_called_once_with(["dm"], epoch=self.app.account_epoch())
            batch.assert_not_called()

    def test_mute_refresh_time_is_read_on_a_cache_hit(self):
        self.app.backend = types.SimpleNamespace(has_mute=True)
        self.store.upsert_chat(Chat("group", "group", "群"))
        self.store.add_messages([Message("hello", "group", 1, at=self.now, text="hello")], False)
        self.store.set_mute("group", "muted")
        with patch.object(self.app, "_ask_mutes") as ask, \
             patch.object(self.store, "inbox_rows_many", wraps=self.store.inbox_rows_many) as batch:
            self.assertEqual(self.collect()["group"]["done"], "read")
            ask.assert_called_once_with([], epoch=self.app.account_epoch())
            ask.reset_mock()
            batch.reset_mock()
            with self.store._lock:
                self.store._db.execute("UPDATE mutes SET checked = ? WHERE chat_id = ?",
                                       (self.now - self.app.timing.mute_ttl - 1, "group"))
            self.assertEqual(self.collect()["group"]["done"], "read")
            ask.assert_called_once_with(["group"], epoch=self.app.account_epoch())
            batch.assert_not_called()

    def test_platform_presentation_and_topic_mode_invalidate_a_warm_cache(self):
        self.store.upsert_chat(Chat("group", "group", "群", topic=True))
        self.store.add_messages([Message("hello", "group", 1, at=self.now, text="hello")], False)
        self.assertIn("飞书群", self.collect()["group:hello"]["context"])
        self.app.platform.name = "示例"
        self.assertIn("示例群", self.collect()["group:hello"]["context"])
        self.app.platform.inbox_topics = False
        self.assertEqual(set(self.collect()), {"group"})


class ReplyTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.world.members["chat_example_team"] = [  # the group's list the @s are checked against
            {"id": "user_example_a", "name": "示例同事甲", "real_name": "示例同事甲", "kind": "user"},
            {"id": "user_example_b", "name": "乙在群里", "real_name": "示例同事乙", "kind": "user"}]
        self.h.sign_in()
        wait_until(lambda: len(things(self.h)) >= 4, what="the seeded chats")

    def test_reply_once_per_thread_last_text(self):
        t = things(self.h)["chat_example_team"]
        for _ in range(3):
            self.assertEqual(self.h.c("inbox.reply", thread=t["thread"], item_id="x", last=t["last"], text="我来更新"), {})
        sent = self.h.sent()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["chat"], "chat_example_team")
        self.assertEqual(sent[0]["reply_to"], t["last"])  # a group reply quotes the message it answers
        # another text is another reply
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="明天给")
        self.assertEqual(len(self.h.sent()), 2)
        wait_until(lambda: things(self.h)["chat_example_team"].get("done") == "replied", what="done")

    def test_a_reply_s_mentions_are_real_ats_and_its_markdown_formatted(self):
        t = things(self.h)["chat_example_team"]
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@示例同事甲 **今天**给你",
                 mentions=[{"id": "user_example_a", "name": "示例同事甲"}])
        s = self.h.sent()[-1]
        self.assertEqual((s["text"], s["rich"]), ("@示例同事甲 **今天**给你", True), "larkx #1262")
        self.assertEqual([(u, s["text"][at:at + len(n) + 1]) for u, n, at in s["mentions"]],
                         [("user_example_a", "@示例同事甲")])
        # the same words with other @s are another reply; the same again is not
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@示例同事甲 **今天**给你")
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@示例同事甲 **今天**给你",
                 mentions=[{"id": "user_example_a", "name": "示例同事甲"}])
        self.assertEqual(len(self.h.sent()), 2)
        self.assertFalse(self.h.sent()[-1]["mentions"], "without mentions: the @ is only words")

    def test_a_reply_s_mention_whose_name_is_another_s_is_refused(self):
        t = things(self.h)["chat_example_team"]
        with self.assertRaises(HubSideError) as e:
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@示例同事乙 好",
                     mentions=[{"id": "user_example_a", "name": "示例同事乙"}])
        self.assertIn("对不上", e.exception.message)
        self.assertEqual(self.h.sent(), [])

    def test_a_reply_never_ats_myself_nor_two_of_one_name(self):
        t = things(self.h)["chat_example_team"]
        me = self.h.app.account.id
        for mentions in ([{"id": me, "name": "示例用户"}],
                         [{"id": "user_example_a", "name": "同名"}, {"id": "user_example_b", "name": "同名"}]):
            with self.assertRaises(HubSideError):
                self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好", mentions=mentions)
        self.assertEqual(self.h.sent(), [])

    def test_a_mention_without_a_name_is_checked_by_the_name_known(self):
        t = things(self.h)["chat_example_team"]
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好",
                 mentions=[{"id": "user_example_a"}])
        self.assertEqual([u for u, _, _ in self.h.sent()[-1]["mentions"]], ["user_example_a"])

    def test_a_group_nickname_is_a_member_s_name_too(self):
        t = things(self.h)["chat_example_team"]
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@乙在群里 好",
                 mentions=[{"id": "user_example_b", "name": "乙在群里"}])
        s = self.h.sent()[-1]
        self.assertEqual([u for u, _, _ in s["mentions"]], ["user_example_b"])

    def test_the_same_reply_with_an_id_twice_is_one_reply(self):
        t = things(self.h)["chat_example_team"]
        for ids in (["user_example_a", "user_example_a"], ["user_example_a"]):
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@示例同事甲 好",
                     mentions=[{"id": i, "name": "示例同事甲"} for i in ids])
        self.assertEqual(len(self.h.sent()), 1)

    def test_a_reply_s_unknown_mention_is_refused(self):
        t = things(self.h)["chat_example_team"]
        with self.assertRaises(HubSideError):
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好", mentions=[{"id": "07", "name": "x"}])
        self.assertEqual(self.h.sent(), [])

    def test_reply_once_per_client_id(self):
        t = things(self.h)["chat_example_dm_a"]
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好的", client_id="c-1")
        self.h.c("inbox.reply", thread=t["thread"], last="other", text="好的，改了措辞", client_id="c-1")
        sent = self.h.sent()
        self.assertEqual(len(sent), 1)
        self.assertIsNone(sent[0]["reply_to"])  # a direct chat reply is a plain message

    def test_uncertain_reply_is_never_sent_again(self):
        t = things(self.h)["chat_example_dm_a"]
        self.h.world.send_fail = "uncertain"
        with self.assertRaises(HubSideError) as e:
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好的", client_id="c-2")
        self.assertIn("不确定", e.exception.message)
        with self.assertRaises(HubSideError) as e:
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好的", client_id="c-2")
        self.assertIn("不会再发", e.exception.message)
        self.assertEqual(self.h.sent(), [])

    def test_rejected_reply_may_be_tried_again(self):
        t = things(self.h)["chat_example_dm_a"]
        self.h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError) as e:
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好的", client_id="c-3")
        self.assertIn("没有发出去", e.exception.message)
        self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="好的", client_id="c-3")
        self.assertEqual(len(self.h.sent()), 1)

    def test_refusals(self):
        t = things(self.h)["chat_example_dm_a"]
        with self.assertRaises(HubSideError):
            self.h.c("inbox.reply", thread=t["thread"], last=t["last"], text="  ")
        with self.assertRaises(HubSideError):
            self.h.c("inbox.reply", thread=t["thread"], text="", changes=[{"ref": "r", "field": "f", "value": "v"}])
        with self.assertRaises(HubSideError):
            self.h.c("inbox.reply", thread="chat_unknown", text="你好")
        self.assertEqual(self.h.sent(), [])


class TypedAtsTest(unittest.TestCase):
    """inbox_reply_text_ats (off by default): an "@name" only typed in an Inbox reply's words is a real @ where it
    names exactly one member of the group; any other stays words, and the reply goes as written."""

    def setUp(self, **cfg):
        self.h = Harness(self, config=dict({"inbox_reply_text_ats": True}, **cfg))
        self.h.world.members["chat_example_team"] = [
            {"id": "user_example_a", "name": "示例同事甲", "real_name": "示例同事甲", "kind": "user"},
            {"id": "user_example_b", "name": "乙在群里", "real_name": "示例同事乙", "kind": "user"},
            {"id": "user_example_c", "name": "同名", "real_name": "示例同事丙", "kind": "user"},
            {"id": "user_example_d", "name": "同名", "real_name": "示例同事丁", "kind": "user"},
            {"id": self.h.world.me.id, "name": "示例用户", "real_name": "示例用户", "kind": "user"}]
        self.h.sign_in()
        wait_until(lambda: len(things(self.h)) >= 4, what="the seeded chats")
        self.t = things(self.h)["chat_example_team"]

    def reply(self, text, thread=None):
        self.h.c("inbox.reply", thread=thread or self.t["thread"], last=self.t["last"], text=text)
        s = self.h.sent()[-1]
        return s["text"], [(u, s["text"][at:at + len(n) + 1]) for u, n, at in s["mentions"] or ()]

    def test_one_member_by_that_name_is_a_real_at(self):
        self.assertEqual(self.reply("@示例同事甲 今天给你"), ("@示例同事甲 今天给你", [("user_example_a", "@示例同事甲")]))
        self.assertEqual(self.reply("好的 @乙在群里，明天"), ("好的 @乙在群里，明天", [("user_example_b", "@乙在群里")]),
                         "the name shown in the group")
        self.assertEqual(self.reply("@示例同事乙 收到"), ("@示例同事乙 收到", [("user_example_b", "@示例同事乙")]),
                         "their own name")
        self.assertEqual(self.reply("@示例同事甲 和 @示例同事丙 一起看")[1],
                         [("user_example_a", "@示例同事甲"), ("user_example_c", "@示例同事丙")])

    def test_no_one_or_more_than_one_stays_words(self):
        for text in ("@同名 看一下", "@不在群里的人 看一下", "@示例同事甲丙 看一下", "@示例用户 我自己", "邮件 a@示例同事甲"):
            self.assertEqual(self.reply(text), (text, []), text)

    def test_one_in_code_or_a_link_is_words_and_takes_no_other_with_it(self):
        text = "@示例同事甲 请检查 `@示例同事乙` 和 [@示例同事丙](https://example.com)"
        self.assertEqual(self.reply(text), (text, [("user_example_a", "@示例同事甲")]))
        self.assertTrue(self.h.sent()[-1]["rich"])
        for text in ("`@示例同事乙` 看", "@示例同事甲https://example.com **好**"):
            self.assertEqual(self.reply(text), (text, []), "no @ there, nor one with an address right after the name")
        self.assertEqual(self.reply("`x`@示例同事甲 看")[1], [("user_example_a", "@示例同事甲")])
        self.h.world.format_ok = False  # nothing is code in a plain text
        self.assertEqual(self.reply("@示例同事甲 看 `@示例同事乙`")[1],
                         [("user_example_a", "@示例同事甲"), ("user_example_b", "@示例同事乙")])

    def test_a_list_not_whole_or_not_read_stays_words(self):
        self.h.world.members["chat_example_team"][0]["partial"] = True
        self.assertEqual(self.reply("@示例同事甲 一"), ("@示例同事甲 一", []), "a big group: not every name is known")
        del self.h.world.members["chat_example_team"]
        self.assertEqual(self.reply("@示例同事甲 二"), ("@示例同事甲 二", []), "the list not read: words, still sent")

    def test_a_direct_chat_and_the_suggestion_s_own_ats_are_left_alone(self):
        dm = things(self.h)["chat_example_dm_a"]
        self.h.c("inbox.reply", thread=dm["thread"], last=dm["last"], text="@示例同事甲 好")
        self.assertFalse(self.h.sent()[-1]["mentions"])
        self.h.c("inbox.reply", thread=self.t["thread"], last=self.t["last"], text="@示例同事甲 和 @乙在群里",
                 mentions=[{"id": "user_example_b", "name": "乙在群里"}])
        self.assertEqual([u for u, _, _ in self.h.sent()[-1]["mentions"]], ["user_example_b"],
                         "the suggestion's @s only: a name it left out stays words")


class TypedAtsOffTest(unittest.TestCase):
    def test_off_by_default_an_at_is_only_words(self):
        h = Harness(self)
        h.world.members["chat_example_team"] = [
            {"id": "user_example_a", "name": "示例同事甲", "real_name": "示例同事甲", "kind": "user"}]
        h.sign_in()
        t = wait_until(lambda: things(h).get("chat_example_team"), what="the team's item")
        h.c("inbox.reply", thread=t["thread"], last=t["last"], text="@示例同事甲 好")
        self.assertFalse(h.sent()[-1]["mentions"])
        self.assertEqual(h.world.members_asked, [], "no list read for it")


class WechatReplyTest(unittest.TestCase):
    def test_wechat_s_reply_ignores_mentions_and_formats_nothing(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        h.world.format_ok = False  # as WeChat's backend: no formatted text (Backend.can_format)
        h.c("inbox.reply", thread="chat_example_dm_a", text="@示例同事甲 **好的**",
            mentions=[{"id": "user_example_a", "name": "示例同事甲"}])
        s = h.sent()[-1]
        self.assertEqual(s["text"], "@示例同事甲 **好的**")
        self.assertFalse(s.get("rich"))
        self.assertFalse(s.get("mentions"))


if __name__ == "__main__":
    unittest.main()
