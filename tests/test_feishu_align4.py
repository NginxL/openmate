"""Feishu, larkx 0.5.0 and 0.6.0 (nwverse/persona-extensions PR #2126 and #2129), the fourth batch:

1. inbox.settle: an item read or put in 完成 in Feishu ends ("read"), one answered ("replied"), one in a chat gone
   ("gone"), a muted group's chatter ("muted"), an excluded chat's ("excluded"); inbox.collect hands what was read
   there done "read" too, so the hub does not open it again;
2. snapshot.get: the unread chats from the store alone;
3. matefeishu_search_messages (Feishu's own search, the store's lines when it cannot be asked), matefeishu_context
   (the lines around one, the positions the store lacks read first), matefeishu_chats' unread_only;
4. matefeishu_read_state: who read one message;
5. matefeishu_search_docs: cloud documents and wiki pages through Feishu's own search;
6. inbox_exclude_chats / inbox_exclude_direct_chats: out of the Inbox, settle, snapshot, archive, history and anchors;
   none set: as before;
7. inbox_bot_kind (off by default): a direct chat with a program is kind "bot", for reference;
8. history.anchors: the user's own lines and the @s (Feishu's search, the store's lines; fill "local": the store alone);
and matefeishu_edit: the user's own text message changed, every time after a card with the chat, the text before and
the whole text after; once per request id; an outcome not known is never tried again. WeChat: none of it."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import fnmatch
import json
import os
import time
import unittest

from harness import ROOT, Harness, HubSideError, wait_until
from openmate_core.backend import Chat, Media, Message
from test_agent import agent

TEAM, CHATTER, DM_A, DM_B = "chat_example_team", "chat_example_chatter", "chat_example_dm_a", "chat_example_dm_b"
BOT = "chat_example_bot_dm"
CID = "matefeishu"


def things(h):
    return {t["thread"]: t for t in h.c("inbox.collect")["things"]}


def owner(h):
    return h.app.store.meta_get("account_id")


def note(h, **reads):
    h.app.store.note_read_states({c: {"read_position": p} for c, p in reads.items()}, owner(h))


def settle(h, *threads):
    return h.c("inbox.settle", threads=list(threads))["settled"]


def stored(h, chat, mid):
    return wait_until(lambda: h.app.store.message(chat, mid), what="stored")


def stored_or_none(h, chat, mid):
    return h.app.store.message(chat, mid)


def wechat(test, **cfg):
    from test_wechat_platform import wechat as make

    return make(test, **cfg)


class SettleTest(unittest.TestCase):
    def test_read_in_feishu_settles_and_collect_hands_it_done(self):
        h = agent(self, agent=False)
        self.assertNotIn("done", things(h)[DM_A])
        self.assertEqual(settle(h, DM_A, TEAM, DM_B, "mail:thread_example"), {DM_B: "replied"})
        h.world.read_upto[DM_A] = 4  # read the newest line in Feishu
        self.assertEqual(settle(h, DM_A, TEAM, DM_B, "mail:thread_example"), {DM_A: "read", DM_B: "replied"})
        self.assertIn([DM_A, TEAM, DM_B], h.world.read_state_asks, "the chats asked about, a mail item never")
        t = things(h)[DM_A]
        self.assertEqual(t["done"], "read")
        self.assertIn("飞书里已读", t["why"])
        self.assertNotIn("done", things(h)[TEAM], "read up to an older line only: still open")

    def test_a_new_line_after_the_read_position_is_open_again(self):
        h = agent(self, agent=False)
        h.world.read_upto[DM_A] = 4
        settle(h, DM_A)
        self.assertEqual(things(h)[DM_A]["done"], "read")
        m = h.world.push(DM_A, "user_example_a", "还有一件事")
        stored(h, DM_A, m.id)
        self.assertNotIn("done", things(h)[DM_A])
        self.assertEqual(settle(h, DM_A), {})

    def test_done_in_feishu_gone_and_muted(self):
        h = agent(self, agent=False)
        h.world.mark_done(TEAM, push=False)
        h.world.unreadable.add(DM_A)
        h.world.mute_ok = True  # (a backend that says which groups are muted, as Feishu's does)
        h.app.store.set_mute(CHATTER, "muted", owner(h))
        self.assertEqual(things(h)[CHATTER]["done"], "read", "inbox.collect: muted chatter handed done")
        got = settle(h, TEAM, DM_A, CHATTER)
        self.assertEqual(got, {TEAM: "read", DM_A: "gone", CHATTER: "muted"})
        self.assertIn("标了完成", things(h)[TEAM]["why"])

    def test_a_muted_group_s_older_mention_is_not_ended_as_muted(self):
        h = agent(self, agent=False)
        h.world.mute_ok = True
        h.app.store.set_mute(CHATTER, "muted", owner(h))
        at = h.world.make(CHATTER, "user_example_a", "@我 这个要你拍板", at_me=True)
        rest = [h.world.make(CHATTER, "user_example_b", "闲聊 %d" % i) for i in range(70)]
        h.app.ingest([at] + rest, live=False)
        self.assertEqual(things(h)[CHATTER]["kind"], "mention", "inbox.collect brings the older @ back")
        self.assertEqual(settle(h, CHATTER), {}, "so inbox.settle does not end it as muted chatter")

    def test_a_muted_topic_s_mention_under_many_replies_stays_open(self):
        h = agent(self, agent=False)
        h.world.mute_ok = True
        h.app.store.set_mute(CHATTER, "muted", owner(h))
        root = h.world.make(CHATTER, "user_example_b", "这周的安排")
        at = h.world.make(CHATTER, "user_example_a", "@我 你那天在吗", at_me=True, root_id=root.id)
        rest = [h.world.make(CHATTER, "user_example_b", "接龙 %d" % i, root_id=root.id) for i in range(70)]
        h.app.ingest([root, at] + rest, live=False)
        thread = "%s:%s" % (CHATTER, root.id)
        self.assertEqual(things(h)[thread]["kind"], "mention")
        self.assertNotIn("done", things(h)[thread])
        self.assertEqual(settle(h, thread), {}, "the @ the topic's newest 60 replies leave out still counts")

    def test_own_reply_in_a_topic_ends_the_group_s_item_as_inbox_collect_does(self):
        h = agent(self, agent=False)
        ask = h.world.make(TEAM, "user_example_a", "谁来看一下这个问题")
        mine = h.world.make(TEAM, "me", "我来看", root_id=ask.id)
        h.app.ingest([ask, mine], live=False)
        self.assertEqual(things(h)[TEAM]["done"], "replied")
        self.assertEqual(settle(h, TEAM), {TEAM: "replied"})

    def test_the_service_away_the_kept_read_positions_count(self):
        h = agent(self, agent=False)
        note(h, **{DM_A: 4})
        h.world.read_states_fail = True
        self.assertEqual(settle(h, DM_A, TEAM), {DM_A: "read"})

    def test_a_topic_s_item_is_never_settled_by_the_chat_s_read_position(self):
        h = agent(self, agent=False)
        root = h.world.push(TEAM, "user_example_a", "话题：发布计划")
        reply = h.world.push(TEAM, "user_example_b", "@示例用户 你看下", root_id=root.id, thread_id="t1", at_me=True)
        stored(h, TEAM, reply.id)
        h.world.read_upto[TEAM] = 100
        got = settle(h, TEAM, "%s:%s" % (TEAM, root.id))
        self.assertEqual(got, {TEAM: "read"})

    def test_own_line_moves_the_read_position(self):
        h = agent(self, agent=False)
        m = h.world.push(TEAM, "me", "我来更新")
        stored(h, TEAM, m.id)
        self.assertEqual(h.app.store.read_states([TEAM], owner(h))[TEAM]["read_position"], m.position)

    def test_wechat_has_no_settle(self):
        h = wechat(self)
        with self.assertRaises(HubSideError):
            h.c("inbox.settle", threads=["x"])


class SnapshotTest(unittest.TestCase):
    def test_unread_chats_from_the_store(self):
        h = agent(self, agent=False)
        note(h, **{DM_A: 2, TEAM: 1})
        h.world.msg_searches.clear()
        asks = len(h.world.read_state_asks)
        started = time.monotonic()
        got = h.c("snapshot.get", tz="Asia/Shanghai")
        self.assertLess(time.monotonic() - started, 3.0)
        at_me = {e["name"]: e for e in got["chats"]["at_me"]}
        other = {e["name"]: e for e in got["chats"]["other"]}
        self.assertEqual(at_me["示例同事甲"]["unread"], 2)
        self.assertEqual(at_me["示例项目群"]["unread"], 2)
        self.assertIn("接口文档", at_me["示例项目群"]["preview"], "the @ line's words")
        self.assertEqual(other, {"示例闲聊群": {"name": "示例闲聊群", "unread": 2}}, "no read state: after my last line")
        self.assertNotIn("示例同事乙", at_me, "I answered last")
        self.assertEqual(len(h.world.read_state_asks), asks, "the store alone")

    def test_wechat_has_no_snapshot(self):
        with self.assertRaises(HubSideError):
            wechat(self).c("snapshot.get")


class TopicUnreadTest(unittest.TestCase):
    def test_a_topic_s_mention_counts_though_the_main_stream_is_read(self):
        h = agent(self, agent=False)
        root = h.world.make(TEAM, "user_example_b", "上线方案")
        h.app.ingest([root], live=False)
        note(h, **{TEAM: root.position})  # the main stream read to its newest line
        reply = h.world.make(TEAM, "user_example_a", "@我 这个你确认下", at_me=True, root_id=root.id)
        h.app.ingest([reply], live=False)
        at_me = {e["name"]: e for e in h.c("snapshot.get")["chats"]["at_me"]}
        self.assertIn("示例项目群", at_me)
        self.assertEqual(at_me["示例项目群"]["unread"], 1)
        self.assertIn("这个你确认下", at_me["示例项目群"]["preview"])
        out = h.tool("chats", unread_only=True)
        self.assertIn(TEAM, out)
        self.assertIn("飞书里未读 1 条", out)
        h.world.make(TEAM, "me", "确认了", root_id=root.id)
        h.app.ingest([h.world.history[TEAM][-1]], live=False)
        self.assertNotIn("示例项目群", {e["name"] for e in h.c("snapshot.get")["chats"]["at_me"]}, "answered there")


class TopicUnreadMoreTest(unittest.TestCase):
    def test_an_older_topic_mention_under_newer_read_lines_still_counts(self):
        h = agent(self, agent=False)
        root = h.world.make(TEAM, "user_example_b", "上线方案")
        reply = h.world.make(TEAM, "user_example_a", "@我 这个你确认下", at_me=True, root_id=root.id)
        rest = [h.world.make(TEAM, "user_example_b", "进度 %d" % i) for i in range(70)]
        h.app.ingest([root, reply] + rest, live=False)
        note(h, **{TEAM: rest[-1].position})  # the main stream read to its newest line
        at_me = {e["name"]: e for e in h.c("snapshot.get")["chats"]["at_me"]}
        self.assertIn("示例项目群", at_me, "the topic's @ the newest 60 lines leave out")
        self.assertEqual(at_me["示例项目群"]["unread"], 1)

    def test_a_line_answered_in_its_topic_is_not_unread(self):
        h = agent(self, agent=False)
        base = h.world.history[TEAM][-1].position
        ask = h.world.make(TEAM, "user_example_a", "@我 这个谁来跟", at_me=True)
        mine = h.world.make(TEAM, "me", "我来", root_id=ask.id)
        h.app.ingest([ask, mine], live=False)
        note(h, **{TEAM: base})  # read up to before the @ in Feishu
        self.assertEqual(things(h)[TEAM]["done"], "replied")
        names = {e["name"] for part in h.c("snapshot.get")["chats"].values() for e in part}
        self.assertNotIn("示例项目群", names, "answered in its topic, as inbox.collect has it")
        self.assertNotIn(TEAM, h.tool("chats", unread_only=True))


class UnreadScopesTest(unittest.TestCase):
    def snap(self, h):
        return {e["name"]: e for part in h.c("snapshot.get")["chats"].values() for e in part}

    def test_without_a_read_state_each_topic_on_its_own(self):
        h = Harness(self, config={"agent": False})
        # (the feed says no read position: none is noted. Before the sign-in: a done round follows its catch-up)
        h.world.read_states_fail = h.world.done_fail = True
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        a, b = h.world.make(TEAM, "user_example_b", "话题 A"), h.world.make(TEAM, "user_example_b", "话题 B")
        at = h.world.make(TEAM, "user_example_a", "@我 A 这边要你看", at_me=True, root_id=a.id)
        mine = h.world.make(TEAM, "me", "B 这边我回了", root_id=b.id)
        h.app.ingest([a, b, at, mine], live=False)
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        self.assertIsNone(h.app.store.read_states([TEAM], owner(h)).get(TEAM))
        snap = self.snap(h)
        self.assertIn("示例项目群", snap, "my reply in B answers not A")
        self.assertIn("A 这边要你看", snap["示例项目群"].get("preview", ""))

    def test_a_topic_group_s_lone_root_is_the_topic_s_as_inbox_collect_has_it(self):
        h = agent(self, agent=False)
        h.world.add_chat(Chat("chat_example_topics", "group", "示例话题群", members=6, topic=True))
        root = h.world.push("chat_example_topics", "user_example_a", "@我 新话题：要你拍板", at_me=True)
        stored(h, "chat_example_topics", root.id)
        note(h, chat_example_topics=root.position)  # the chat's read position past the root
        thread = "chat_example_topics:%s" % root.id
        self.assertNotIn("done", things(h)[thread], "a topic's item is never read by the chat's position")
        self.assertIn("示例话题群", self.snap(h), "nor is its line in the snapshot")

    def test_a_long_unread_run_is_counted_in_the_rows_inbox_collect_reads(self):
        h = agent(self, agent=False)
        base = h.world.history[DM_A][-1].position
        said = [h.world.make(DM_A, "user_example_a", "第 %d 条" % i) for i in range(80)]
        h.app.ingest(said, live=False)
        note(h, **{DM_A: base})
        self.assertEqual(self.snap(h)["示例同事甲"]["unread"], 60, "a direct chat's newest 60")

    def test_a_line_with_nothing_to_show_still_ties_my_topic_reply_to_the_main_stream(self):
        h = agent(self, agent=False)
        base = h.world.history[TEAM][-1].position
        at = h.world.make(TEAM, "user_example_a", "@我 这个谁来跟", at_me=True)
        blank = h.world.make(TEAM, "user_example_b", "")  # (nothing to show: no text, no media)
        mine = h.world.make(TEAM, "me", "我来跟", root_id=blank.id)
        h.app.ingest([at, blank, mine], live=False)
        note(h, **{TEAM: base})
        self.assertEqual(things(h)[TEAM]["done"], "replied")
        self.assertNotIn("示例项目群", self.snap(h))


    def test_the_lines_past_the_window_go_in_their_places(self):
        h = agent(self, agent=False)
        base = h.world.history[DM_A][-1].position
        first = [h.world.make(DM_A, "user_example_a", "前 %d" % i) for i in range(20)]
        mine = h.world.make(DM_A, "me", "这个我看了", root_id=first[-1].id)  # (a reply in a topic of the direct chat)
        after = [h.world.make(DM_A, "user_example_a", "后 %d" % i) for i in range(50)]
        h.app.ingest(first + [mine] + after, live=False)
        note(h, **{DM_A: base + 5})
        self.assertEqual(self.snap(h)["示例同事甲"]["unread"], 50, "after my reply, not the older ones put after it")

    def test_no_line_before_my_topic_reply_past_the_window(self):
        h = agent(self, agent=False)
        base = h.world.history[DM_A][-1].position
        first = [h.world.make(DM_A, "user_example_a", "前 %d" % i, at_me=(i == 69)) for i in range(70)]
        mine = h.world.make(DM_A, "me", "收到", root_id=first[-1].id)  # (moves no read position)
        after = [h.world.make(DM_A, "user_example_a", "后 %d" % i) for i in range(70)]
        h.app.ingest(first + [mine] + after, live=False)
        note(h, **{DM_A: base})
        lines = h.app.unread_lines(DM_A, h.app.store.read_states([DM_A], owner(h))[DM_A])
        self.assertEqual(len(lines), 60)
        self.assertEqual([r for r in lines if not r["text"].startswith("后")], [], "none from before my reply")

    def test_lines_with_nothing_to_show_do_not_use_up_the_count(self):
        h = agent(self, agent=False)
        base = h.world.history[DM_A][-1].position
        ask = h.world.make(DM_A, "user_example_a", "在吗，有个事")
        blank = [h.world.make(DM_A, "user_example_a", "", type="CARD") for _ in range(30)]
        h.app.ingest([ask] + blank, live=False)
        note(h, **{DM_A: base})
        entry = self.snap(h).get("示例同事甲")
        self.assertIsNotNone(entry, "the line before the blank ones is unread")
        self.assertEqual(entry["unread"], 1)
        self.assertIn("在吗", entry["preview"])

    def test_a_direct_message_whose_body_could_not_be_read_counts_as_inbox_collect_has_it(self):
        h = agent(self, agent=False)
        now = time.time()
        late = Message("msg_example_blank_dm", DM_B, h.world.history[DM_B][-1].position + 1,
                       sender_id="user_example_b", sender_name="示例同事乙", type="TEXT", text="", at=now - 900)
        h.app.store.add_messages([late], from_history=True, now=now - 900)
        note(h, **{DM_B: late.position - 1})
        self.assertNotIn("done", things(h)[DM_B], "a placeholder item, open")
        entry = self.snap(h).get("示例同事乙")
        self.assertIsNotNone(entry, "and unread in the snapshot")
        self.assertEqual(entry["unread"], 1)
        self.assertIn("正文读不到", entry["preview"])

    def test_a_direct_chat_read_there_is_read_whatever_of_it_is_in_a_topic(self):
        h = agent(self, agent=False)
        root = h.world.make(DM_A, "user_example_a", "看下这个")
        reply = h.world.make(DM_A, "user_example_a", "补充一句", root_id=root.id)
        last = h.world.make(DM_A, "user_example_a", "好了")
        h.app.ingest([root, reply, last], live=False)
        note(h, **{DM_A: last.position})
        self.assertEqual(things(h)[DM_A].get("done"), "read")
        self.assertEqual(settle(h, DM_A), {DM_A: "read"})
        self.assertNotIn("示例同事甲", self.snap(h), "read in Feishu, as inbox.collect and inbox.settle have it")


    def test_a_topic_reply_stays_unread_while_inbox_collect_has_it_open(self):
        h = agent(self, agent=False)
        root = h.world.make(DM_A, "user_example_a", "看下这个")
        reply = h.world.make(DM_A, "user_example_a", "@我 补充一句", root_id=root.id)
        h.app.ingest([root, reply], live=False)
        with h.world.lock:
            h.world.done[DM_A] = reply.at + 1  # (in 完成 after both)
        h.app.store.note_read_states({DM_A: {"done_at": reply.at + 1}}, owner(h))
        self.assertNotIn("done", things(h)[DM_A], "inbox.collect: open (a topic's reply is not read by 完成)")
        self.assertEqual(settle(h, DM_A), {})
        entry = self.snap(h).get("示例同事甲")
        self.assertIsNotNone(entry, "nor is it read in the snapshot")
        self.assertEqual(entry["unread"], 1)
        self.assertIn("补充一句", entry["preview"])

    def test_a_muted_group_s_mention_read_there_takes_its_chatter_along(self):
        h = agent(self, agent=False)
        h.world.mute_ok = True
        h.app.store.set_mute(TEAM, "muted", owner(h))
        at = h.world.make(TEAM, "user_example_a", "@我 这个你看下", at_me=True)
        chatter = h.world.make(TEAM, "user_example_b", "随便聊聊")
        h.app.ingest([at, chatter], live=False)
        note(h, **{TEAM: at.position})  # the @ read, the chatter after it not
        self.assertEqual(things(h)[TEAM].get("done"), "read")
        self.assertEqual(settle(h, TEAM), {TEAM: "read"})
        self.assertNotIn("示例项目群", self.snap(h), "read there, as inbox.collect and inbox.settle have it")
        self.assertNotIn(TEAM, h.tool("chats", unread_only=True))

    def test_lines_in_the_order_they_were_kept(self):
        h = agent(self, agent=False)
        pos = h.world.history[TEAM][-1].position
        r1, r2 = h.world.make(TEAM, "user_example_b", "方案一"), h.world.make(TEAM, "user_example_b", "方案二")
        h.app.ingest([r1, r2], live=False)
        when = time.time()
        said = [Message("msg_example_same_%d" % i, TEAM, pos + 3, sender_id="user_example_a", sender_name="示例同事甲",
                        text="@我 %s" % t, at=when, at_me=True, root_id=root.id)
                for i, (t, root) in enumerate([("一的第一句", r1), ("二的那句", r2), ("一的第二句", r1)])]
        for m in said:  # (one by one: kept in this order)
            h.app.ingest([m], live=False)
        note(h, **{TEAM: r2.position})
        self.assertIn("一的第二句", self.snap(h)["示例项目群"]["preview"], "the newest @ kept, of the same place")


class SnapshotPrivacyTest(unittest.TestCase):
    def test_a_direct_chat_kept_from_the_inbox_ai_has_no_words_in_the_snapshot(self):
        for listed in (DM_A, "user_example_a"):  # (by the chat, or by the other person)
            with self.subTest(listed=listed):
                h = agent(self, agent=False, inbox_private_dms=[listed])
                at_me = {e["name"]: e for e in h.c("snapshot.get")["chats"]["at_me"]}
                self.assertIn("示例同事甲", at_me, "still unread")
                self.assertNotIn("preview", at_me["示例同事甲"], "no words of it leave")
                self.assertIn("preview", at_me["示例项目群"], "the others' as before")

    def test_the_chat_list_read_across_an_account_switch_says_so(self):
        h = agent(self, agent=False)
        unread_lines = h.app.unread_lines

        def switched(*a, **kw):  # (another account's sign-in while the list is read)
            h.app._account_epoch += 1
            return unread_lines(*a, **kw)

        h.app.unread_lines = switched
        with self.assertRaises(HubSideError) as e:
            h.tool("chats", unread_only=True)
        self.assertIn("刚换了", str(e.exception))


class SearchMessagesTest(unittest.TestCase):
    def search(self, h, **a):
        return json.loads(h.tool("search_messages", **a))

    def test_feishu_s_own_search(self):
        h = agent(self, agent=False)
        got = self.search(h, query="周会")
        self.assertEqual(got["source"], "feishu")
        self.assertEqual([(x["chat"], x["text"], x["chat_name"]) for x in got["hits"]],
                         [(TEAM, "下午三点开周会", "示例项目群")])
        mine = self.search(h, at_me=True, all_history=True)
        self.assertEqual([x["chat"] for x in mine["hits"]], [TEAM])
        last = h.world.msg_searches[-1]
        self.assertEqual((last["at_user"], last["all_history"]), (owner(h), True))

    def test_the_store_when_feishu_cannot_be_asked(self):
        h = agent(self, agent=False)
        h.world.msg_search_fail = True
        got = self.search(h, query="周会", limit=1)
        self.assertEqual(got["source"], "local")
        self.assertEqual([x["text"] for x in got["hits"]], ["下午三点开周会"])
        h.world.msg_search_kind = "rate_limited"
        with self.assertRaises(HubSideError) as e:
            self.search(h, query="周会")
        self.assertIn("限流", e.exception.message)

    def test_something_to_look_for(self):
        h = agent(self, agent=False)
        with self.assertRaises(HubSideError) as e:
            self.search(h)
        self.assertIn("至少给一个", e.exception.message)

    def test_the_next_page_by_its_cursor_alone(self):
        h = agent(self, agent=False)
        for fail in (False, True):  # Feishu's search, then the store's lines
            with self.subTest(store=fail):
                h.world.msg_search_fail = fail
                first = self.search(h, query="周", chat=TEAM, limit=1)
                self.assertTrue(first["more"])
                again = self.search(h, cursor=first["next"])  # the cursor alone: the same search goes on
                self.assertEqual(again["source"], first["source"])
                self.assertTrue(again["hits"])
                self.assertNotEqual(again["hits"][0]["id"], first["hits"][0]["id"])
                self.assertEqual({x["chat"] for x in first["hits"] + again["hits"]}, {TEAM})
                if not fail:
                    self.assertEqual((h.world.msg_searches[-1]["query"], h.world.msg_searches[-1]["chat"]),
                                     ("周", TEAM))
        with self.assertRaises(HubSideError):
            self.search(h, cursor="local:1")
        h.world.docs = [{"token": "doxExample%d" % i, "kind": "doc", "doc_type": "docx", "title": "周报 %d" % i}
                        for i in range(3)]
        docs_next = json.loads(h.tool("search_docs", query="周报", limit=1))["next"]
        asked = len(h.world.msg_searches)
        with self.assertRaises(HubSideError):  # another tool's cursor: refused, nothing asked
            self.search(h, cursor=docs_next)
        self.assertEqual(len(h.world.msg_searches), asked)


class ContextTest(unittest.TestCase):
    def test_around_a_message_and_the_missing_positions_read_first(self):
        h = agent(self, agent=False)
        at = next(m for m in h.world.history[TEAM] if m.at_me)
        out = h.tool("context", chat=TEAM, message_id=at.id, before=1, after=0)
        self.assertIn(">>> [3]", out)
        self.assertIn("下午三点开周会", out)
        late = h.world.make(TEAM, "user_example_a", "不在本地的那条")  # Feishu has it, the store not yet
        calls = len(h.world.history_calls)
        out = h.tool("context", chat=TEAM, position=late.position, before=1, after=0)
        self.assertIn("不在本地的那条", out)
        self.assertGreater(len(h.world.history_calls), calls)
        self.assertIsNone(h.app.store.message(TEAM, late.id), "shown, never stored: no run of lines apart from the rest")
        doc = h.world.make(TEAM, "user_example_a", "", type="FILE",
                           media=[Media(kind="file", ref="file_example_ref", name="周报.pdf", size=1234)])
        out = h.tool("context", chat=TEAM, position=doc.position, before=0, after=0)
        self.assertIn("周报.pdf", out, "its file named")
        self.assertNotIn("matefeishu_media", out, "matefeishu_media fetches stored messages only")

    def test_a_message_the_store_does_not_have_by_its_id_alone(self):
        h = agent(self, agent=False)
        late = h.world.make(TEAM, "user_example_a", "搜索找到的那条")  # Feishu has it, the store does not
        with self.assertRaises(HubSideError):  # Feishu not asked by id (the fixture's default): as before
            h.tool("context", chat=TEAM, message_id=late.id)
        h.world.by_id_reads = True
        out = h.tool("context", chat=TEAM, message_id=late.id, before=1, after=0)
        self.assertIn(">>> [%d]" % late.position, out)
        self.assertIn("搜索找到的那条", out)
        self.assertIsNone(h.app.store.message(TEAM, late.id), "never stored")
        h.world.history_fail = True  # the lines around cannot be read: the one read by its id is still shown
        out = h.tool("context", chat=TEAM, message_id=late.id, before=2, after=2)
        self.assertIn(">>> [%d]" % late.position, out)
        self.assertIn("没能从飞书读到", out)
        h.world.history_fail = False
        h.world.receipts[late.id] = {"read_count": 0, "unread_count": 1, "read_user_ids": [],
                                     "unread_user_ids": ["user_example_a"]}
        self.assertEqual(json.loads(h.tool("read_state", chat=TEAM, message_id=late.id))["unread_count"], 1)

    def test_a_message_or_a_position(self):
        h = agent(self, agent=False)
        for a, words in (({"chat": TEAM}, "至少给一个"), ({"chat": TEAM, "position": 0}, "正整数"),
                         ({"chat": TEAM, "message_id": "nope"}, "没有这条消息")):
            with self.subTest(a=a), self.assertRaises(HubSideError) as e:
                h.tool("context", **a)
            self.assertIn(words, e.exception.message)


class ReadStateTest(unittest.TestCase):
    def test_who_read_it(self):
        h = agent(self, agent=False)
        m = h.world.push(TEAM, "me", "周会改到三点")
        stored(h, TEAM, m.id)
        h.world.receipts[m.id] = {"read_count": 1, "unread_count": 1, "read_user_ids": ["user_example_a"],
                                  "unread_user_ids": ["user_example_b"]}
        got = json.loads(h.tool("read_state", chat=TEAM, message_id=m.id))
        self.assertEqual((got["read_count"], got["unread_count"]), (1, 1))
        self.assertEqual(got["read_users"], [{"id": "user_example_a", "name": "示例同事甲"}])
        self.assertEqual(got["unread_users"], [{"id": "user_example_b", "name": "示例同事乙"}])
        with self.assertRaises(HubSideError):
            h.tool("read_state", chat=DM_A, message_id=m.id)  # another chat's: not known there


class SearchDocsTest(unittest.TestCase):
    def test_docs_and_wiki_through_feishu(self):
        h = agent(self, agent=False)
        h.world.docs = [{"token": "doxExample1", "kind": "doc", "doc_type": "docx", "title": "周报模板",
                         "url": "https://example.feishu.cn/docx/doxExample1", "owner_name": "示例同事甲",
                         "update_at": 1796083200.0, "snippet": "每周五"},
                        {"token": "wikExample2", "kind": "wiki", "doc_type": "wiki", "title": "发布流程",
                         "url": "https://example.feishu.cn/wiki/wikExample2"}]
        got = json.loads(h.tool("search_docs", query="周报"))
        self.assertEqual(got["hits"], [{"title": "周报模板", "url": "https://example.feishu.cn/docx/doxExample1",
                                        "kind": "doc", "doc_type": "docx", "token": "doxExample1",
                                        "owner": "示例同事甲", "snippet": "每周五",
                                        "updated_at": "2026-12-01T00:00:00Z"}])
        self.assertFalse(got["more"])
        h.world.docs.append({"token": "doxExample3", "kind": "doc", "doc_type": "docx", "title": "周报汇总",
                             "url": "https://example.feishu.cn/docx/doxExample3"})
        first = json.loads(h.tool("search_docs", query="周报", limit=1))
        schema = next(t for t in h.c("tools.list")["tools"] if t["name"] == CID + "_search_docs")["input_schema"]
        self.assertNotIn("query", schema.get("required", []), "a next page is asked with its cursor alone")
        again = json.loads(h.tool("search_docs", cursor=first["next"]))  # the cursor alone
        self.assertEqual([x["token"] for x in first["hits"] + again["hits"]], ["doxExample1", "doxExample3"])


class ChatsUnreadTest(unittest.TestCase):
    def test_unread_only(self):
        h = agent(self, agent=False)
        note(h, **{DM_A: 4, TEAM: 1, CHATTER: 2, DM_B: 2})
        out = h.tool("chats", unread_only=True)
        self.assertIn("示例项目群", out)
        self.assertIn("飞书里未读 2 条", out)
        for name in ("示例同事甲", "示例闲聊群", "示例同事乙"):
            self.assertNotIn(name, out)
        self.assertIn("示例同事甲", h.tool("chats"))

    def test_wechat_lists_as_before(self):
        h = wechat(self)
        tool = next(t for t in h.c("tools.list")["tools"] if t["name"] == "matewechat_chats")
        self.assertNotIn("unread_only", tool["input_schema"]["properties"])


class ExcludeTest(unittest.TestCase):
    def archived(self, h):
        return {b["chat"]["id"] for b in h.c("archive.changes", cursor="", limit=100)["batches"]}

    def test_none_set_everything_as_before(self):
        h = agent(self, agent=False)
        self.assertIn(TEAM, things(h))
        self.assertIn(TEAM, self.archived(h))
        self.assertIn(TEAM, [c["id"] for c in h.c("history.chats")["chats"]])
        self.assertNotIn(TEAM, settle(h, TEAM))

    def test_an_excluded_chat_is_out_of_everything(self):
        h = agent(self, agent=False, inbox_exclude_chats=[TEAM])
        note(h, **{TEAM: 1})
        self.assertNotIn(TEAM, things(h))
        self.assertIn(DM_A, things(h))
        self.assertEqual(settle(h, TEAM, DM_A), {TEAM: "excluded"})
        names = [e["name"] for part in h.c("snapshot.get")["chats"].values() for e in part]
        self.assertNotIn("示例项目群", names)
        self.assertNotIn(TEAM, self.archived(h))
        self.assertIn(DM_A, self.archived(h))
        self.assertNotIn(TEAM, [c["id"] for c in h.c("history.chats")["chats"]])
        self.assertEqual(h.c("archive.history", chat=TEAM), {"unreadable": True})
        first = h.c("history.anchors")
        anchors = first["anchors"] + h.c("history.anchors", cursor=first["next"])["anchors"]
        self.assertNotIn(TEAM, [a["chat"] for a in anchors])
        self.assertEqual(h.c("history.anchors", chat=TEAM)["anchors"], [])

    def test_every_direct_chat(self):
        h = agent(self, agent=False, inbox_exclude_direct_chats=True)
        self.assertEqual({t for t in things(h)} & {DM_A, DM_B}, set())
        self.assertEqual(settle(h, DM_A, DM_B), {DM_A: "excluded", DM_B: "excluded"})
        self.assertEqual(self.archived(h) & {DM_A, DM_B}, set())
        self.assertIn(TEAM, self.archived(h))

    def test_every_direct_chat_and_a_chat_whose_kind_is_not_known_yet(self):
        unseen = "chat_example_unseen"  # the service says nothing of it: the store keeps a nameless "group"
        for dms in (False, True):
            with self.subTest(exclude_direct_chats=dms):
                h = agent(self, agent=False, inbox_exclude_direct_chats=dms)
                m = h.world.push(unseen, "user_example_a", "在吗")
                stored(h, unseen, m.id)
                self.assertEqual(h.app.store.get_chat(unseen)["kind"], "group")
                self.assertEqual(unseen not in things(h), dms)
                self.assertEqual(unseen not in self.archived(h), dms)
                self.assertEqual(unseen not in [c["id"] for c in h.c("history.chats")["chats"]], dms)
                self.assertNotIn(unseen, settle(h, unseen), "an item is not ended on a guess")


class BotKindTest(unittest.TestCase):
    def with_bot(self, **cfg):
        h = agent(self, agent=False, **cfg)
        h.world.add_chat(Chat(BOT, "dm", "示例通知机器人", peer_id="bot_example_notice"))
        m = h.world.push(BOT, "bot_example_notice", "你的报销单已审批通过")
        stored(h, BOT, m.id)
        return h

    def test_off_by_default_a_direct_chat_as_before(self):
        h = self.with_bot()
        wait_until(lambda: h.app.store.people_kinds(["bot_example_notice"]), what="asked") if h.app.people else None
        t = things(h)[BOT]
        self.assertEqual(t["kind"], "dm")
        self.assertNotIn("tier", t)

    def test_on_a_bot_s_chat_is_for_reference(self):
        h = self.with_bot(inbox_bot_kind=True)
        t = wait_until(lambda: (lambda t: t if t["kind"] == "bot" else None)(things(h)[BOT]), what="bot kind")
        self.assertEqual((t["tier"], t["label"]), ("fyi", "机器人消息"))
        self.assertEqual(things(h)[DM_A]["kind"], "dm", "a person's chat stays a direct chat")


class AnchorsTest(unittest.TestCase):
    def test_mine_then_mentions_through_feishu(self):
        h = agent(self, agent=False)
        first = h.c("history.anchors", since="2020-01-01T00:00:00Z")
        self.assertTrue(first["more"])
        self.assertTrue(first["next"].startswith("a1."))
        self.assertEqual({a["chat"] for a in first["anchors"]}, {DM_A, DM_B})
        self.assertTrue(all(a["mine"] and a["message"]["mine"] for a in first["anchors"]))
        self.assertEqual(h.world.msg_searches[-1]["sender"], owner(h))
        self.assertTrue(h.world.msg_searches[-1]["all_history"])
        second = h.c("history.anchors", cursor=first["next"])
        self.assertEqual([(a["chat"], a["position"], a.get("mention")) for a in second["anchors"]], [(TEAM, "3", True)])
        self.assertFalse(second["more"])
        page = h.c("archive.history", chat=TEAM, around=second["anchors"][0]["position"])
        self.assertIn("3", [m["position"] for m in page["messages"]])

    def test_only_lines_the_store_has_and_hands_over(self):
        h = agent(self, agent=False)
        old = h.world.make(TEAM, "me", "登录前说过的话")  # Feishu's search finds it, the store never read it
        hidden = h.world.push(TEAM, "me", "被屏蔽的那条")
        stored(h, TEAM, hidden.id)
        h.app.store._tx(lambda c: c.execute("UPDATE messages SET blocked = 1 WHERE id = ?", (hidden.id,)))
        anchors, page = [], {"next": None}
        while True:
            page = h.c("history.anchors", **({"cursor": page["next"]} if page["next"] else {"chat": TEAM}))
            anchors += page["anchors"]
            if not page.get("next"):
                break
        self.assertTrue(h.world.msg_searches[-1]["all_history"])
        positions = [a["position"] for a in anchors]
        self.assertTrue(positions, "the @ of the user the store has")
        self.assertNotIn(str(old.position), positions, "archive.history could not page from it")
        self.assertNotIn(str(hidden.position), positions, "kept out of the archive: no anchor either")
        for a in anchors:
            self.assertIn("messages", h.c("archive.history", chat=TEAM, around=a["position"]))

    def test_a_hit_without_a_place_is_taken_at_the_stored_one(self):
        h = agent(self, agent=False)
        search = h.app.backend.search_messages

        def placeless(*a, **kw):  # Feishu's search may say no place (or a topic's own) for a topic's reply
            res = search(*a, **kw)
            return dict(res, hits=[dict(x, position=-3) for x in res["hits"]])

        h.app.backend.search_messages = placeless
        first = h.c("history.anchors", chat=TEAM)
        page = h.c("history.anchors", cursor=first["next"])
        at = next(m for m in h.world.history[TEAM] if m.at_me)
        self.assertEqual([a["position"] for a in page["anchors"]], [str(at.position)])

    def test_the_pages_after_the_first_keep_its_chat_and_times(self):
        h = agent(self, agent=False)
        first = h.c("history.anchors", chat=DM_A, since="2020-01-01T00:00:00Z")
        self.assertEqual({a["chat"] for a in first["anchors"]}, {DM_A})
        nxt, seen = first.get("next"), []
        while nxt:
            page = h.c("history.anchors", cursor=nxt)  # the cursor alone
            seen += [a["chat"] for a in page["anchors"]]
            self.assertEqual((h.world.msg_searches[-1]["chat"], h.world.msg_searches[-1]["since"] > 0), (DM_A, True))
            nxt = page.get("next")
        self.assertEqual(set(seen) - {DM_A}, set(), "never another chat's: TEAM's @ stays out")
        with self.assertRaises(HubSideError):
            h.c("history.anchors", cursor="mention:")

    def test_the_store_when_feishu_cannot_be_asked_and_fill_local_asks_nothing(self):
        h = agent(self, agent=False)
        h.world.msg_search_fail = True
        got = h.c("history.anchors", limit=1)
        self.assertEqual(len(got["anchors"]), 1)
        self.assertTrue(got["more"])
        h.world.msg_search_fail = False
        again = h.c("history.anchors", cursor=got["next"])  # a local cursor stays local
        self.assertNotIn(got["anchors"][0]["message"]["id"], [a["message"]["id"] for a in again["anchors"]])
        asked = len(h.world.msg_searches)
        local = h.c("history.anchors", fill="local", limit=50)
        self.assertEqual(local["fill"], "local")
        self.assertEqual({a["chat"] for a in local["anchors"]}, {DM_A, DM_B})
        mentions = h.c("history.anchors", fill="local", cursor=local["next"])
        self.assertEqual((mentions["fill"], [a["chat"] for a in mentions["anchors"]], mentions["more"]),
                         ("local", [TEAM], False))
        self.assertEqual(len(h.world.msg_searches), asked, "fill local: no request")

    def test_wechat_has_no_anchors(self):
        with self.assertRaises(HubSideError):
            wechat(self).c("history.anchors")


class EditTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self, agent=False)
        self.m = self.h.world.push(TEAM, "me", "周会改到三点")
        stored(self.h, TEAM, self.m.id)

    def args(self, **kw):
        return dict({"chat": TEAM, "message_id": self.m.id, "text": "周会改到四点，地点不变"}, **kw)

    def test_listed_as_a_write_and_always_confirmed(self):
        names = [a["name"] for a in self.h.c("actions.list")["tools"]]
        self.assertIn(CID + "_edit", names)
        self.assertNotIn(CID + "_edit", [t["name"] for t in self.h.c("tools.list")["tools"]])
        with open(os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"), encoding="utf-8") as f:
            conn = json.load(f)["contributes"]["connectors"][0]
        self.assertTrue(any(fnmatch.fnmatch(CID + "_edit", g) for g in conn["confirm_always"]))
        d = self.h.c("actions.describe", name=CID + "_edit", args=self.args())
        self.assertEqual(d["action"], {"name": CID + "_edit", "visible": "示例项目群"})
        self.assertIn("『示例项目群』", d["summary"])
        self.assertIn("原文（全文）：\n周会改到三点", d["summary"])
        self.assertIn("改后（全文）：\n周会改到四点，地点不变", d["summary"])
        self.assertEqual(self.h.world.edits, [], "a card changes nothing")

    def test_edited_read_back_once_per_request(self):
        h = self.h
        res = h.c("actions.do", name=CID + "_edit", args=self.args(), request_id="e1")
        self.assertEqual(res["text"], "已修改这条消息")
        self.assertEqual(h.world.edits, [(TEAM, self.m.id, "周会改到四点，地点不变")])
        self.assertEqual(h.c("actions.do", name=CID + "_edit", args=self.args(), request_id="e1"), res)
        self.assertEqual(len(h.world.edits), 1, "the same request id: once")
        self.assertEqual(h.app.store.message(TEAM, self.m.id)["text"], "周会改到四点，地点不变",
                         "the stored line says what Feishu holds now (no edit push came)")
        d = h.c("actions.describe", name=CID + "_edit", args=self.args(text="周会改到五点"))
        self.assertIn("原文（全文）：\n周会改到四点，地点不变", d["summary"], "the next card starts from the edit")

    def test_not_read_back_is_uncertain_and_never_tried_again(self):
        h = self.h
        h.world.edit_unapplied = True
        with self.assertRaises(HubSideError) as e:
            h.c("actions.do", name=CID + "_edit", args=self.args(), request_id="e1")
        self.assertIn("不确定", e.exception.message)
        h.world.edit_unapplied = False
        with self.assertRaises(HubSideError) as e:
            h.c("actions.do", name=CID + "_edit", args=self.args(), request_id="e1")
        self.assertIn("不会再发", e.exception.message)
        self.assertEqual(len(h.world.edits), 1, "not tried again")

    def test_blanks_at_the_ends_alone_are_no_change(self):
        with self.assertRaises(HubSideError) as e:
            self.h.c("actions.describe", name=CID + "_edit", args=self.args(text="  周会改到三点 \n"))
        self.assertIn("一样", e.exception.message)
        self.assertEqual(self.h.world.edits, [])

    def test_only_the_user_s_own_recent_text(self):
        h = self.h
        theirs = h.world.push(TEAM, "user_example_a", "收到")
        old = h.world.push(TEAM, "me", "上周的安排", ago=2 * 86400)
        stored(h, TEAM, theirs.id)
        stored(h, TEAM, old.id)
        for args, words in ((self.args(message_id=theirs.id), "不是你自己发的"), (self.args(chat=DM_A), "没有这条消息"),
                            (self.args(message_id=old.id), "24 小时"), (self.args(text="周会改到三点"), "一样"),
                            (self.args(text="  "), "空"), (self.args(text="长" * 4001), "太长")):
            for method in ("actions.describe", "actions.do"):
                with self.subTest(args=args, method=method), self.assertRaises(HubSideError) as e:
                    h.c(method, name=CID + "_edit", args=args, request_id="x-%s" % method)
                self.assertIn(words, e.exception.message)
        self.assertEqual(h.world.edits, [])


class ManifestTest(unittest.TestCase):
    def test_capabilities_and_settings(self):
        with open(os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"), encoding="utf-8") as f:
            m = json.load(f)
        conn = m["contributes"]["connectors"][0]
        for cap in ("settle", "snapshot", "history_anchors", "history_local_anchors"):
            self.assertIn(cap, conn["capabilities"])
        self.assertIn("bot", conn["kinds"])
        props = m["configuration"]["properties"]
        self.assertEqual(props["inbox_exclude_chats"]["default"], [])
        self.assertEqual(props["inbox_exclude_chats"]["maxItems"], 100)
        self.assertIs(props["inbox_exclude_direct_chats"]["default"], False)
        self.assertIs(props["inbox_bot_kind"]["default"], False)
        with open(os.path.join(ROOT, "extensions", "openmate-wechat", "persona-extension.json"), encoding="utf-8") as f:
            w = json.load(f)
        wconn = w["contributes"]["connectors"][0]
        for cap in ("settle", "snapshot", "history_anchors", "history_local_anchors"):
            self.assertNotIn(cap, wconn["capabilities"])


if __name__ == "__main__":
    unittest.main()
