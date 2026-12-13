"""The changed-event debouncer and the store's own guarantees."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import os
import shutil
import sqlite3
import stat
import tempfile
import time
import unittest

import harness  # noqa: F401  (puts the core on the path)
from harness import Harness, fast, wait_until
from openmate_core.backend import Message
from openmate_core.events import Changed
from openmate_core.store import Store


class CommitFailureTest(unittest.TestCase):
    def test_a_failed_commit_leaves_no_transaction_behind(self):
        d = tempfile.mkdtemp(prefix="openmate-tx-")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "t.db")
        st = Store(path)
        self.addCleanup(st.close)
        st._db.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
        st._db.execute("CREATE TABLE child (pid REFERENCES parent (id) DEFERRABLE INITIALLY DEFERRED)")
        with self.assertRaises(sqlite3.IntegrityError):
            st._tx(lambda db: db.execute("INSERT INTO child VALUES (42)"))
        self.assertFalse(st._db.in_transaction, "rolled back: not left open")
        self.assertEqual(st.changes, 0)
        self.assertEqual(st._all("SELECT * FROM child"), [])
        st.meta_set("k", "v2")  # the next write works
        self.assertEqual(st.meta_get("k"), "v2")


class RecallClearsMediaTest(unittest.TestCase):
    def test_a_message_renewed_as_a_notice_offers_no_media(self):
        from openmate_core.backend import Media

        d = tempfile.mkdtemp(prefix="openmate-recall-")
        self.addCleanup(shutil.rmtree, d, True)
        st = Store(os.path.join(d, "t.db"))
        self.addCleanup(st.close)
        pic = Message(id="m1", chat_id="c1", position=1, sender_id="u", type="IMAGE", text="[图片]", at=1.0,
                      media=[Media(kind="image", ref="wx:m1")])
        st.add_messages([pic], from_history=False)
        self.assertEqual(len(st.message("c1", "m1")["media"]), 1)
        recalled = Message(id="m1", chat_id="c1", position=1, sender_id="u", type="SYSTEM",
                           text="[撤回了一条消息]", at=1.0)
        st.add_messages([recalled], from_history=True)
        row = st.message("c1", "m1")
        self.assertEqual((row["type"], row["text"], row["media"]), ("SYSTEM", "[撤回了一条消息]", []))


class ChangedTest(unittest.TestCase):
    def test_at_most_one_per_interval_and_none_lost(self):
        got = []
        c = Changed(lambda s: got.append((time.monotonic(), s)), interval=0.2)
        self.addCleanup(c.stop)
        t0 = time.monotonic()
        for i in range(30):
            if i == 29:
                final = time.monotonic()  # the last marks are made after this: one emission after it tells them
            c.mark("inbox")
            c.mark("chats")
            time.sleep(0.01)
        last_mark = time.monotonic()

        def told(scope):  # (at most one interval after them, however late this thread or the emitter gets to it)
            times = [t for t, s in list(got) if s == scope]
            return len(times) >= 2 and times[-1] >= final

        wait_until(lambda: told("inbox") and told("chats"), what="the last change told")
        for scope in ("inbox", "chats"):
            times = [t for t, s in got if s == scope]
            self.assertGreaterEqual(len(times), 2)
            self.assertLessEqual(len(times), int((last_mark - t0) / 0.2) + 2)
            for a, b in zip(times, times[1:]):
                self.assertGreaterEqual(b - a, 0.19)
            self.assertGreaterEqual(times[-1], final, "the last change was dropped")

    def test_end_to_end_rate(self):
        h = Harness(self, timing=fast(debounce=0.3))
        h.sign_in()
        time.sleep(0.4)
        n0 = len(h.hub.changed("inbox"))
        for i in range(20):
            last = time.monotonic()  # the change of the last one is told after this (at once, or one interval later)
            h.world.push("chat_example_chatter", "user_example_a", "刷屏 %d" % i)
        wait_until(lambda: [e for e in h.hub.changed("inbox")[n0:] if e[0] >= last], what="the flood told")
        events = h.hub.changed("inbox")[n0:]
        self.assertGreaterEqual(len(events), 1)
        self.assertLessEqual(len(events), 4)
        for a, b in zip(events, events[1:]):
            self.assertGreaterEqual(b[0] - a[0], 0.28)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="openmate-store-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.store = Store(os.path.join(self.dir, "sub", "openmate.db"))
        self.addCleanup(self.store.close)

    def test_mode_and_dedupe(self):
        self.assertEqual(stat.S_IMODE(os.stat(self.store.path).st_mode), 0o600)
        m = Message(id="m1", chat_id="c1", position=1, sender_id="u", text="一", at=time.time())
        self.assertEqual(len(self.store.add_messages([m], from_history=False)), 1)
        m2 = Message(id="m1", chat_id="c1", position=1, sender_id="u", text="改过的", at=time.time())
        self.assertEqual(self.store.add_messages([m2], from_history=True), [])
        self.assertEqual(self.store.message("c1", "m1")["text"], "改过的")  # not new, but its text is renewed (an edit)
        # the same id in another chat is another message
        self.assertEqual(len(self.store.add_messages([Message(id="m1", chat_id="c2", position=1)], False)), 1)

    def test_pages_by_position(self):
        now = time.time()
        msgs = [Message(id="m%d" % i, chat_id="c", position=i, text=str(i), at=now + i) for i in (5, 1, 3, 2, 4)]
        self.store.add_messages(msgs, False)
        self.assertEqual([r["position"] for r in self.store.messages_before("c", None, 3)], [3, 4, 5])
        self.assertEqual([r["position"] for r in self.store.messages_before("c", 3, 10)], [1, 2])
        rows = self.store.archive_rows(0, 10)
        self.assertEqual([r["id"] for r in rows], ["m5", "m1", "m3", "m2", "m4"])  # the archive goes by arrival

    def test_newest_position_before_uses_when_the_store_received_the_row(self):
        self.store.add_messages([Message("known", "chat", 7, at=10)], from_history=True, now=20)
        self.store.add_messages([Message("late", "chat", 9, at=15)], from_history=False, now=30)
        self.store.add_messages([Message("other", "other", 100, at=0)], from_history=False, now=10)
        self.assertIsNone(self.store.newest_position_before("chat", 20))
        self.assertEqual(self.store.newest_position_before("chat", 30), 7)
        self.assertEqual(self.store.newest_position_before("chat", 31), 9)

    def test_account_switch_clears_all_catchup_state(self):
        self.store.finish_catch_up(10, True, {"old-chat": (8, 5, 1)}, (), limited_feed=True)
        self.store.meta_set("last_live_at", "15")
        self.store.begin_catch_up(20, 0)
        self.store.mark_catchup_chat("shared")
        self.store.begin_catch_up(30, 29)
        self.store.begin_catch_up(40, 39)
        self.assertEqual(self.store.meta_get("catchup_before"), "20")
        self.assertEqual(float(self.store.meta_get("catchup_alive")), 15)
        self.assertEqual(self.store.catchup_progress(), {"shared": (30, None, None), "old-chat": (8, 5, 1)})
        self.store.wipe_account_data("next-account")
        self.assertEqual(self.store.catchup_progress(), {})
        for key in ("initial_history_done", "caught_up_at", "catchup_before", "catchup_alive",
                    "last_live_at", "catchup_list_cutoff"):
            self.assertEqual(self.store.meta_get(key), "")

    def test_send_journal(self):
        self.assertTrue(self.store.send_claim("k", "x"))
        self.assertFalse(self.store.send_claim("k", "x"))
        self.store.send_release("k")
        self.assertTrue(self.store.send_claim("k", "x"))
        self.store.send_finish("k", "done", {"message_ref": "m"})
        self.store.send_release("k")  # a finished one is never released
        self.assertEqual(self.store.send_get("k")["result"], {"message_ref": "m"})
        self.assertTrue(self.store.send_claim("j", "x"))
        self.assertEqual(self.store.sends_interrupted(), 1)
        self.assertEqual(self.store.send_get("j")["state"], "uncertain")

    def test_runs_and_seen(self):
        run = {"id": "r1", "chat_id": "c", "request_id": "m", "thread_key": "m", "state": "running",
               "created": time.time(), "reply_ids": ["a"], "last_text": {"id": "i", "text": "t"}}
        self.store.run_put(run)
        got = self.store.run_get("r1")
        self.assertEqual(got["reply_ids"], ["a"])
        self.assertEqual(got["last_text"]["text"], "t")
        self.assertEqual([r["id"] for r in self.store.runs_in_state(["running"])], ["r1"])
        self.assertTrue(self.store.seen_add("x"))
        self.assertFalse(self.store.seen_add("x"))



class PlanTest(unittest.TestCase):
    def test_the_hot_reads_use_their_indexes(self):
        import tempfile, os
        from openmate_core.store import Store

        d = tempfile.mkdtemp(prefix="openmate-plan-")
        self.addCleanup(shutil.rmtree, d, True)
        st = Store(os.path.join(d, "t.db"))
        self.addCleanup(st.close)

        def plan(sql, args):
            return " ".join(str(r[-1]) for r in st._all("EXPLAIN QUERY PLAN " + sql, args))

        spoke = plan("SELECT chat_id, MAX(at) FROM messages WHERE mine = 1 AND type != 'SYSTEM' GROUP BY chat_id", ())
        self.assertIn("messages_spoke", spoke)
        today = plan("SELECT COUNT(*) AS n, COUNT(DISTINCT chat_id) AS c FROM messages "
                     "WHERE at >= ? AND mine = 0 AND type != 'SYSTEM'", (0,))
        self.assertIn("messages_others_at", today)


if __name__ == "__main__":
    unittest.main()
