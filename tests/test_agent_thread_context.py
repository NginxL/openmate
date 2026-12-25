"""What a request asked inside a thread of an ordinary group is given to read. Feishu gives such a reply no place in the
chat (a position below zero), whether it was pushed or read back."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import os
import tempfile
import time
import unittest

import harness  # noqa: F401  (puts the core on the path)
from openmate_core.agent import PROMPT_MOST
from openmate_core.backend import Message
from openmate_core.store import Store
from test_agent import agent

TEAM = "chat_example_team"
ROOT = "7001"


class ThreadContextTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self)
        self.store = self.h.app.store
        self.now = time.time()
        base = max(r["position"] for r in self.store.messages_before(TEAM, None, 500)) + 1
        self.base = base
        self.live([Message(ROOT, TEAM, base, sender_id="u1", sender_name="甲", text="话题根：发布窗口定在几点", at=self.now - 600)])

    def live(self, msgs, history=False):
        return self.store.add_messages(msgs, from_history=history)

    def reply(self, n, ago, text="", **kw):
        return Message("R%d" % n, TEAM, -3, root_id=ROOT, thread_id=ROOT, sender_id=kw.pop("sender_id", "u2"),
                       sender_name="乙", text=text or "回复%d" % n, at=self.now - ago, placement="thread", **kw)

    def prompt(self, request, prev=None):
        row = self.live([request])[0]
        run = self.h.app.agent._new_run(row, "看一下", self.now)
        return self.h.app.agent.build_prompt(run, row, prev)

    def test_the_first_message_and_the_replies_are_there_in_the_order_they_were_said(self):
        self.live([self.reply(1, 500), self.reply(3, 300)])
        self.live([self.reply(2, 400)], history=True)  # one a sleep kept back, stored after a newer one
        text = self.prompt(self.reply(9, 10, "！看一下", sender_id="me", mine=True))
        at = [text.index(x) for x in ("话题根：发布窗口定在几点", "回复1", "回复2", "回复3")]
        self.assertEqual(at, sorted(at))
        self.assertEqual(text.count("话题根：发布窗口定在几点"), 1)

    def test_a_long_thread_still_says_what_it_is_about(self):
        self.live([self.reply(n, 500 - n) for n in range(1, 81)])
        text = self.prompt(self.reply(99, 10, "！看一下", sender_id="me", mine=True))
        self.assertIn("话题根消息", text)
        self.assertIn("话题根：发布窗口定在几点", text)
        self.assertIn("回复80", text)
        self.assertNotIn("回复1\n", text, "the newest ones")

    def test_a_few_long_replies_do_not_push_out_what_it_is_about(self):
        self.live([self.reply(n, 500 - n, "长" * 1990) for n in range(1, 31)])
        text = self.prompt(self.reply(99, 10, "！看一下", sender_id="me", mine=True, parent_id=ROOT))
        self.assertIn("话题根消息", text)
        self.assertEqual(text.count("话题根：发布窗口定在几点"), 1)
        self.assertLess(len(text), PROMPT_MOST + 500)

    def test_words_picked_out_of_the_first_message_are_named(self):
        self.live([self.reply(1, 500)])
        text = self.prompt(self.reply(9, 10, "！这个呢", sender_id="me", mine=True, parent_id=ROOT, quote_part="发布窗口"))
        self.assertIn("问的就是它：「发布窗口」", text)

    def test_a_first_message_recalled_while_the_thread_was_read_is_not_given(self):
        self.live([self.reply(n, 500 - n) for n in range(1, 81)])
        app, owner = self.h.app, self.store.meta_get("account_id")

        def recalled_meanwhile(chat_id, root_id, epoch):
            time.sleep(0.1)  # (the quoted message is read beside this)
            self.store.seen_add("recalled:%s:%s" % (chat_id, root_id))
            self.store.mark_tombstone(owner, chat_id, root_id)

        app.fill_thread = recalled_meanwhile
        for part in ("发布窗口", ""):
            text = self.prompt(self.reply(90 + len(part), 10, "！这个呢", sender_id="me", mine=True, parent_id=ROOT,
                                          quote_part=part))
            self.assertNotIn("发布窗口", text)

    def test_a_line_recalled_while_the_documents_were_asked_is_not_given(self):
        self.live([self.reply(1, 500, "口令是 1234"), self.reply(2, 400)])
        runner, lookup = self.h.app.agent, self.h.app.agent._lookup_context

        def meanwhile(*a):
            self.store.seen_add("recalled:%s:R1" % TEAM)
            return lookup(*a)

        runner._lookup_context = meanwhile
        text = self.prompt(self.reply(9, 10, "！看一下", sender_id="me", mine=True, parent_id="R1", quote_part="1234"))
        self.assertNotIn("1234", text)
        self.assertIn("回复2", text)

    def test_a_follow_up_is_given_what_was_said_since_the_last_request(self):
        self.live([self.reply(1, 500)])
        first = self.reply(2, 400, "！先看看", sender_id="me", mine=True)
        self.live([first])
        self.live([self.reply(3, 300, "补充：改到十点"), self.reply(4, 200, "补充：先不发")])
        prev = {"request_id": first.id, "id": "omr_prev"}
        text = self.prompt(self.reply(9, 10, "！那现在呢", sender_id="me", mine=True), prev)
        self.assertIn("上次请求之后的消息", text)
        self.assertIn("补充：改到十点", text)
        self.assertIn("补充：先不发", text)
        self.assertNotIn("回复1", text)

    def test_a_reply_no_push_brought_is_read_back_first(self):
        self.h.world.thread_only[(TEAM, ROOT)] = [self.reply(5, 250, "断线时说的")]
        text = self.prompt(self.reply(9, 10, "！看一下", sender_id="me", mine=True))
        self.assertIn("断线时说的", text)


class QuoteAndLinkTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self)
        self.now = time.time()

    def prompt(self, **kw):
        base = max(r["position"] for r in self.h.app.store.messages_before(TEAM, None, 500)) + 1
        m = Message("9100", TEAM, base, sender_id="me", mine=True, text="！为什么", at=self.now, placement="chat", **kw)
        row = self.h.app.store.add_messages([m], from_history=False)[0]
        return self.h.app.agent.build_prompt(self.h.app.agent._new_run(row, "为什么", self.now), row, None)

    def test_the_words_picked_out_of_a_long_quote_are_named(self):
        long = Message("9000", TEAM, 1, sender_id="u1", sender_name="甲", text="方案" * 4000 + "B 方案延期两周", at=self.now - 60)
        self.h.app.store.add_messages([long], from_history=False)
        text = self.prompt(parent_id="9000", quote_part="B 方案延期两周")
        self.assertIn("问的就是它：「B 方案延期两周」", text)

    def test_the_words_of_a_quote_recalled_since_are_not_given(self):
        said = Message("9002", TEAM, 1, sender_id="u1", sender_name="甲", text="口令是 1234", at=self.now - 60)
        self.h.app.store.add_messages([said], from_history=False)
        self.h.app.store.mark_tombstone(self.h.app.store.meta_get("account_id"), TEAM, "9002")
        text = self.prompt(parent_id="9002", quote_part="口令是 1234")
        self.assertNotIn("1234", text)

    def test_a_link_that_is_no_address_costs_only_itself(self):
        self.h.app.platform.doc_hosts = ("docs.example.com",)
        self.addCleanup(delattr, self.h.app.platform, "doc_hosts")
        said = Message("9001", TEAM, 1, sender_id="u1", sender_name="甲", text="服务在 http://[::1]:8080 上", at=self.now - 60)
        self.h.app.store.add_messages([said], from_history=False)
        text = self.prompt(parent_id="9001")
        self.assertIn("位置", text)
        self.assertIn("服务在 http://", text)


class PlaceTest(unittest.TestCase):
    """A thread's reply stands beside the main-stream messages of its time, pushed or read back."""

    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="openmate-place-")
        self.addCleanup(d.cleanup)
        self.path = os.path.join(d.name, "t.db")
        self.store = Store(self.path)
        self.addCleanup(lambda: self.store.close())
        self.t0 = time.time() - 9000
        self.store.add_messages([self.main(p) for p in range(1, 101)], from_history=False)

    def main(self, p):
        return Message("M%d" % p, "C", p, sender_id="u1", text="main %d" % p, at=self.t0 + p * 10)

    def reply(self, n, after, **kw):
        return Message("R%d" % n, "C", -3, root_id="M1", thread_id="M1", sender_id="u2", text="reply %d" % n,
                       at=self.t0 + after * 10 + 1, **kw)

    def place(self, mid):
        return self.store.message("C", mid)["position"]

    def test_pushed_and_read_back_alike(self):
        self.store.add_messages([self.reply(1, 40)], from_history=False)
        self.store.add_messages([self.reply(2, 60)], from_history=True)
        self.assertEqual((self.place("R1"), self.place("R2")), (40, 60))

    def test_an_at_in_a_busy_groups_thread_is_among_the_inboxs_rows(self):
        self.store.add_messages([self.reply(1, 99, at_me=True), self.reply(2, 100, mine=True)], from_history=False)
        ids = [r["id"] for r in self.store.inbox_rows("C", 60)]
        self.assertEqual(ids[-3:], ["R1", "M100", "R2"])

    def test_an_at_pushed_before_any_main_message_is_known_is_found_again(self):
        self.store.add_messages([Message("X1", "D", -3, root_id="X", sender_id="u2", text="@我", at_me=True,
                                         at=self.t0)], from_history=False)
        self.store.add_messages([Message("D%d" % p, "D", p, sender_id="u1", text="x", at=self.t0 + p)
                                 for p in range(1, 101)], from_history=False)
        self.assertIn("X1", [r["id"] for r in self.store.inbox_rows("D", 60)])

    def test_a_page_with_both_gives_a_reply_the_place_of_its_time(self):
        store = self.store
        store._tx(lambda db: db.execute("DELETE FROM messages WHERE position < 80"))
        store.add_messages([self.reply(1, 45)] + [self.main(p) for p in range(40, 80)], from_history=True)
        self.assertEqual(self.place("R1"), 45)

    def test_the_users_words_in_another_thread_settle_no_older_at(self):
        self.store.add_messages([Message("AT", "C", 20, sender_id="u9", text="@我 看下", at_me=True, at=self.t0 + 201)],
                                from_history=False)
        self.store.add_messages([self.reply(1, 100, mine=True)], from_history=False)
        self.assertIn("AT", [r["id"] for r in self.store.inbox_rows("C", 60)])
        self.store.add_messages([Message("A", "C", -3, root_id="AT", sender_id="me", mine=True, text="看了",
                                         at=self.t0 + 300)], from_history=False)
        self.assertNotIn("AT", [r["id"] for r in self.store.inbox_rows("C", 60)], "answered in its own thread")
        self.store.mark_tombstone("me", "C", "A")
        self.assertIn("AT", [r["id"] for r in self.store.inbox_rows("C", 60)], "an answer taken back is none")
        self.store.add_messages([Message("A2", "C", -3, root_id="AT", sender_id="me", mine=True, text="看了",
                                         at=self.t0 + 310)], from_history=False)
        self.store.add_messages([Message("AT2", "C", 25, sender_id="u9", text="@我 再看下", at_me=True, at=self.t0 + 251),
                                 Message("MINE", "C", 101, sender_id="me", mine=True, text="好", at=self.t0 + 1012)],
                                from_history=False)
        self.assertNotIn("AT2", [r["id"] for r in self.store.inbox_rows("C", 60)], "the user spoke in the group since")

    def test_a_threads_own_first_message_without_a_place_is_no_reply(self):
        self.store.add_messages([Message("X", "C", -3, root_id="X", text="x", at=self.t0 + 500)], from_history=False)
        self.assertEqual(self.place("X"), -3)

    def test_the_ones_an_older_version_kept_are_placed_once(self):
        self.store.add_messages([self.reply(1, 40), self.reply(2, 60)], from_history=False)
        self.store._tx(lambda db: [db.execute("UPDATE messages SET position = -3 WHERE root_id != ''"),
                                   db.execute("DELETE FROM meta WHERE key = 'replies_placed'")])
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual((self.place("R1"), self.place("R2")), (40, 60))
        self.store._tx(lambda db: db.execute("UPDATE messages SET position = -3 WHERE id = 'R1'"))
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.place("R1"), -3, "looked at once")

    def test_a_pruned_reply_is_not_brought_back_by_a_background_read(self):
        store, day, now = self.store, 86400.0, time.time()
        self.t0 = now - 90 * day
        store._tx(lambda db: [db.execute("DELETE FROM " + t) for t in ("messages", "meta")])
        old = [self.main(p) for p in range(1, 402)] + [self.reply(1, 5)]
        store.add_messages(old, from_history=True, now=now - 80 * day)
        store.observe_message_retention(now - 200 * day)
        store.prune_messages(30, now=now)
        self.assertIsNone(store.message("C", "R1"))
        store.add_messages([self.reply(1, 5), self.reply(3, 401)], from_history=True, catchup=True)
        self.assertIsNone(store.message("C", "R1"))
        self.assertIsNotNone(store.message("C", "R3"))
        # a version before this one noted only when the newest it pruned without a place was said, long before that
        store.meta_set("message_pruned_said:C", repr(self.t0 + 1))
        store._tx(lambda db: db.execute("DELETE FROM meta WHERE key = 'message_pruned_until:C'"))
        store.add_messages([self.reply(1, 5), self.reply(4, 401)], from_history=True, catchup=True)
        self.assertIsNone(store.message("C", "R1"))
        self.assertIsNotNone(store.message("C", "R4"))

    def test_a_reply_that_was_never_pruned_is_taken_though_what_is_kept_begins_later(self):
        store = self.store
        store._tx(lambda db: db.execute("DELETE FROM messages WHERE position <= 50"))
        store.meta_set("message_pruned_position:C", "40")
        store.meta_set("message_pruned_until:C", repr(self.t0 + 400))
        store.add_messages([self.reply(1, 39), self.reply(2, 45)], from_history=True, catchup=True)
        self.assertIsNone(store.message("C", "R1"))
        self.assertIsNotNone(store.message("C", "R2"), "said after everything that was pruned, before what is kept")


if __name__ == "__main__":
    unittest.main()
