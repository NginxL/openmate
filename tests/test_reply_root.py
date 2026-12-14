"""A reply stays in the topic it was meant for (larkx #1778). A main-stream message A that quotes an earlier message O
and later becomes the root of a topic of its own keeps no topic root from its quote (the Feishu backend's reading:
extensions/openmate-feishu/tests/test_larkagentx.py, test_the_topic_a_reply_goes_to_is_never_its_quote_s), so neither
entry sends a reply to A, or into A's topic, to O's topic: the Inbox reply and <connector>_send(reply_to=…). A reply
that really is inside a topic (a group's, a topic group's, a direct chat's old topic) still goes into that topic."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import itertools
import unittest

from harness import CID, Harness, wait_until

TEAM, CHATTER, DM = "chat_example_team", "chat_example_chatter", "chat_example_dm_a"
A, B = "user_example_a", "user_example_b"


class ReplyRootTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.sign_in()
        wait_until(lambda: self.h.app._catchup_done.is_set(), what="catch-up")
        self.n = itertools.count(1)

    def push(self, chat, sender, text, **kw):
        m = self.h.world.push(chat, sender, text, **kw)
        wait_until(lambda: self.h.app.store.message(chat, m.id), what="kept")
        return m

    def things(self):
        return {t["thread"]: t for t in self.h.c("inbox.collect")["things"]}

    def inbox_reply(self, thread, last):
        self.h.c("inbox.reply", thread=thread, last=last, text="收到 %d" % next(self.n))
        s = self.h.sent()[-1]
        return s["reply_to"], s["root"]

    def send_tool(self, chat, reply_to):
        self.h.c("actions.do", name=CID + "_send", args={"chat": chat, "text": "回 %d" % next(self.n), "reply_to": reply_to},
                 request_id="req-root-%d" % next(self.n))
        s = self.h.sent()[-1]
        return s["reply_to"], s["root"]

    def test_a_quote_that_became_a_topic_s_root(self):
        o = self.push(TEAM, A, "更早的一条 O")
        in_o = self.push(TEAM, B, "O 的话题里", root_id=o.id, parent_id=o.id)
        a = self.push(TEAM, B, "引用 O 的主界面消息 A", parent_id=o.id)  # (its quote gives it no topic root)
        r = self.push(TEAM, A, "@我 A 的话题里", root_id=a.id, parent_id=a.id, at_me=True)
        topic = "%s:%s" % (TEAM, a.id)
        t = wait_until(lambda: self.things().get(topic), what="A's topic as a thing")
        self.assertEqual(self.inbox_reply(topic, t["last"]), (r.id, a.id), "the Inbox reply: into A's topic")
        self.assertEqual(self.inbox_reply(topic, ""), (a.id, a.id), "without a last line: under A")
        self.assertEqual(self.send_tool(TEAM, a.id), (a.id, None), "the send tool on A: a quote of A, never O's topic")
        self.assertEqual(self.send_tool(TEAM, r.id), (r.id, a.id), "on a reply in A's topic: that topic")
        self.assertEqual(self.send_tool(TEAM, in_o.id), (in_o.id, o.id), "a real reply in O's topic stays O's")
        self.assertNotIn(o.id, [s["root"] for s in self.h.sent() if s["reply_to"] in (a.id, r.id)])

    def test_a_plain_message(self):
        m = self.push(TEAM, A, "@我 普通的一条", at_me=True)
        self.assertEqual(self.inbox_reply(TEAM, m.id), (m.id, None))
        self.assertEqual(self.send_tool(TEAM, m.id), (m.id, None))

    def test_a_direct_chat_s_main_stream_quote(self):
        o = self.push(DM, A, "私聊里更早的一条")
        q = self.push(DM, A, "私聊主界面里引用它", parent_id=o.id)  # (a positive position: no topic root)
        self.assertEqual(self.inbox_reply(DM, q.id), (None, None), "a direct chat's item: a new message, as before")
        self.assertEqual(self.send_tool(DM, q.id), (q.id, None), "a quote of it, no topic")

    def test_a_direct_chat_s_old_topic_reply(self):
        o = self.push(DM, A, "私聊里的话题根")
        t = self.push(DM, A, "话题里的回复", root_id=o.id, parent_id=o.id)  # (a negative position: the topic's)
        self.assertEqual(self.inbox_reply(DM, t.id), (t.id, o.id))
        self.assertEqual(self.send_tool(DM, t.id), (t.id, o.id))

    def test_a_topic_group_s_reply(self):
        with self.h.app.store._lock:
            self.h.app.store._db.execute("UPDATE chats SET topic = 1 WHERE id = ?", (CHATTER,))
        root = self.push(CHATTER, A, "话题群的一个话题")
        r = self.push(CHATTER, B, "@我 话题里的回复", root_id=root.id, parent_id=root.id, at_me=True)
        topic = "%s:%s" % (CHATTER, root.id)
        t = wait_until(lambda: self.things().get(topic), what="the topic as a thing")
        self.assertEqual(self.inbox_reply(topic, t["last"]), (r.id, root.id))
        self.assertEqual(self.send_tool(CHATTER, r.id), (r.id, root.id))


if __name__ == "__main__":
    unittest.main()
