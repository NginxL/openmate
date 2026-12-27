"""When and what an external backend's history is read back: once when the link comes back, only what changed in between,
the threads said to have changed on their own."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import unittest
from unittest.mock import patch

import harness  # noqa: F401  (puts the core on the path)
from harness import Harness, wait_until
from openmate_core import app as app_module
from openmate_core.backend import BackendError, Chat, Message, RecentChatsPage

NOW = time.time()


class Service:
    """The service behind an external backend: three chats of a few messages, one thread."""

    def __init__(self, app):
        self.asked, self.fail = [], set()
        self.chats = {"C%d" % n: [self.line("C%d" % n, p) for p in range(1, 4)] for n in (1, 2, 3)}
        self.thread = [Message("T%d" % n, "C1", -3, root_id="C1-1", thread_position=n, text="回复 %d" % n, at=NOW - 500 + n)
                       for n in range(1, 4)]
        b = app.backend
        b.reconcile_provider = True
        b.recent_chats_page = lambda limit, cursor: RecentChatsPage(
            chats=[Chat(c, "group", c, last_position=rows[-1].position) for c, rows in self.chats.items()], cursor=None,
            card_types={})
        b.history_page = self.history_page
        b.thread_history_page = self.thread_page
        b.active_thread_targets = lambda: []
        b.chat_info = lambda c: Chat(c, "group", c)
        b.message_detail = lambda c, m: None

    @staticmethod
    def line(chat, p):
        return Message("%s-%d" % (chat, p), chat, p, sender_id="u1", sender_name="甲", text="第 %d 句" % p, at=NOW - 1000 + p)

    def history_page(self, chat, *, before_position=None, tail=False, limit=30, **kw):
        self.asked.append(chat)
        if chat in self.fail:
            raise BackendError("暂时连不上", "unreachable")
        rows = [m for m in self.chats[chat] if before_position is None or m.position < before_position]
        return {"items": rows[-limit:], "sync_state": "ready", "has_older": len(rows) > limit}

    def thread_page(self, chat, root, *, before_thread_position=None, limit=100):
        self.asked.append(root)
        rows = [m for m in self.thread if before_thread_position is None or m.thread_position < before_thread_position]
        return {"root": None, "items": rows[-limit:], "has_older": len(rows) > limit}


class RoundsTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.h.sign_in()
        self.app = self.h.app
        wait_until(lambda: self.app._catchup_done.is_set(), what="catch-up")
        self.s = Service(self.app)

    def round(self, **kw):
        self.s.asked = []
        stats = self.app.reconcile_now(**kw)
        return stats, sorted(self.s.asked)

    def test_a_round_in_between_reads_only_the_chats_with_something_new(self):
        _, first = self.round()
        self.assertEqual([a for a in first if "-" not in a], ["C1", "C2", "C3"])
        stats, asked = self.round(full=False, include_audit=False)
        self.assertEqual(([a for a in asked if "-" not in a], stats["unchanged"]), ([], 3))
        self.app.backend.recent_chats_page = lambda limit, cursor: RecentChatsPage(chats=[
            Chat(c, "group", c, last_message_id=rows[-1].id if c != "C3" else "") for c, rows in self.s.chats.items()],
            cursor=None, card_types={})
        _, asked = self.round(full=False, include_audit=False)
        self.assertEqual([a for a in asked if "-" not in a], ["C3"], "the newest by its id, or nothing said: read")
        self.s.chats["C3"][-1].id = "C3-3"
        self.app.backend.recent_chats_page = lambda limit, cursor: RecentChatsPage(chats=[
            Chat(c, "group", c, last_message_id=rows[-1].id) for c, rows in self.s.chats.items()], cursor=None, card_types={})
        self.s.chats["C2"].append(self.s.line("C2", 4))
        _, asked = self.round(full=False, include_audit=False)
        self.assertEqual([a for a in asked if "-" not in a], ["C2"])
        self.assertIsNotNone(self.app.store.message("C2", "C2-4"))
        _, asked = self.round(include_audit=False)
        self.assertEqual([a for a in asked if "-" not in a], ["C1", "C2", "C3"], "a full one looks everywhere")

    def test_a_thread_misfiled_under_one_of_its_replies_is_read_whole_and_put_together(self):
        """Its first message could not be had when T2 came, so T2 was filed under T1, the reply it answers, which is not
        here: read by T1's name, the thread comes as its first message's, T1 in it."""
        self.app.backend.strict_origin = True
        self.app.store.add_messages([Message("T2", "C1", -3, root_id="T1", thread_id="C1-1", parent_id="T1", text="回复 2",
                                             at=NOW - 498)], from_history=False)
        for m in self.s.thread:
            m.thread_id, m.parent_id = "C1-1", "C1-1"
        read = self.s.thread_page
        self.app.backend.thread_history_page = lambda chat, root, **kw: dict(
            read(chat, root, **kw), root=self.s.line("C1", 1))
        _, asked = self.round()
        self.assertIn("T1", asked)
        self.assertEqual([r["id"] for r in self.app.store.thread_messages("C1", "C1-1", 50, by_time=True)],
                         ["C1-1", "T1", "T2", "T3"])

    def test_a_gap_before_the_newest_is_read_though_the_newest_is_here(self):
        self.round()
        self.s.chats["C2"] += [self.s.line("C2", 4), self.s.line("C2", 5)]
        self.app.store.add_messages([self.s.line("C2", 5)], from_history=False)  # a push brought the last one alone
        for by_id in (True, False):
            self.app.backend.recent_chats_page = lambda limit, cursor: RecentChatsPage(chats=[
                Chat(c, "group", c, last_message_id=rows[-1].id, last_position=None if by_id else rows[-1].position)
                for c, rows in self.s.chats.items()], cursor=None, card_types={})
            with patch.object(self.app.store, "sync_state_set"):  # (looked at, not noted)
                _, asked = self.round(full=False, include_audit=False)
            self.assertEqual([a for a in asked if "-" not in a], ["C2"])
        self.assertIsNotNone(self.app.store.message("C2", "C2-4"))

    def test_a_chat_a_read_failed_for_is_read_again_though_it_left_the_list(self):
        self.round()
        self.app.store._tx(lambda db: db.execute("UPDATE chats SET last_at = ?", (NOW,)))
        self.s.chats["C3"].append(self.s.line("C3", 4))
        self.s.fail = {"C3"}
        self.round(full=False)
        self.s.fail = set()
        c3 = self.s.chats.pop("C3")
        listed = self.s.chats
        page = self.s.history_page
        self.app.backend.history_page = lambda chat, **kw: page(chat, **kw) if chat in listed else {
            "items": c3, "sync_state": "ready", "has_older": False}
        self.round(full=False)
        self.assertIsNotNone(self.app.store.message("C3", "C3-4"))

    def test_a_new_chats_history_is_read_on_until_it_is_all_there(self):
        self.app.timing.catchup_pages, self.app.timing.catchup_messages = 2, 10
        self.s.chats["C1"] = [self.s.line("C1", p) for p in range(1, 51)]
        for _ in range(5):  # (each looks at the newest page again first)
            self.round(full=False, include_audit=False)
        self.assertEqual(len([r for r in self.app.store.messages_before("C1", None, 100) if not r["root_id"]]), 50)

    def test_a_long_threads_gap_is_gone_on_with(self):
        self.round()
        self.app.reconcile_now(include_audit=False, only_threads=[("C1", "C1-1")])
        self.s.thread = [Message("T%d" % n, "C1", -3, root_id="C1-1", thread_position=n, text="回复 %d" % n,
                                 at=NOW - 500 + n / 10) for n in range(1, 701)]
        with patch.object(app_module, "OWED_THREADS_A_ROUND", 10):
            for _ in range(5):
                self.app.reconcile_now(include_audit=False)
        self.assertEqual(len(self.app.store.thread_messages("C1", "C1-1", 2000)), 701)

    def test_what_the_service_had_kept_of_a_thread_is_not_taken_for_all_of_it(self):
        page = self.s.thread_page
        self.app.backend.thread_history_page = lambda *a, **kw: dict(page(*a, **kw), sync_state="partial")
        self.app.reconcile_now(include_audit=False, only_threads=[("C1", "C1-1")])
        owner = self.app.store.meta_get("account_id")
        self.assertEqual(self.app.store.owed_threads(self.app._backend_id(), owner, 0), [("C1", "C1-1")])
        self.assertIsNotNone(self.app.store.message("C1", "T3"), "what there was is kept all the same")

    def test_threads_said_to_have_changed_are_read_alone_and_once(self):
        self.round()
        self.s.asked = []
        with patch.object(app_module, "THREADS_TOGETHER", 0.2):
            for _ in range(5):
                self.app._on_threads_changed([("C1", "C1-1")], [])
            self.app._on_threads_changed([], ["C1-1"])
            wait_until(lambda: self.s.asked and not self.app._threads_running, what="the thread read")
        self.assertEqual(self.s.asked, ["C1-1"])

    def test_a_thread_is_found_by_its_own_id_and_one_nobody_knows_has_the_newest_looked_at(self):
        self.round()
        self.s.thread[0].thread_id = "TH1"
        self.app.store.add_messages([Message("T0", "C1", -3, root_id="C1-1", thread_id="TH1", text="早一句", at=NOW - 600)],
                                    from_history=False)
        self.s.asked, soon = [], []
        with patch.object(app_module, "THREADS_TOGETHER", 0.05), patch.object(
                self.app, "_reconcile_soon", side_effect=lambda full=False: soon.append(full)):
            self.app._on_threads_changed([], ["TH1"])
            wait_until(lambda: self.s.asked and not self.app._threads_running, what="the thread read")
            self.assertEqual((self.s.asked, soon), (["C1-1"], []))
            self.app._on_threads_changed([], ["nobody-knows"])
            self.assertEqual(soon, [False])

    def test_word_of_a_thread_while_it_is_read_is_not_lost(self):
        self.round()
        owner = self.app.store.meta_get("account_id")

        def read(chat, root, **kw):
            self.app._owe_threads([(chat, root)], self.app.account_epoch())  # …something new, this moment
            return {"root": None, "items": [], "has_older": False}

        self.app.backend.thread_history_page = read
        self.app.reconcile_now(include_audit=False, only_threads=[("C2", "NEW")])
        self.assertEqual(self.app.store.owed_threads(self.app._backend_id(), owner, 0), [("C2", "NEW")])
        self.app.backend.thread_history_page = lambda chat, root, **kw: {"root": None, "items": [], "has_older": False}
        self.round(full=False, include_audit=False)
        self.assertEqual(self.app.store.owed_threads(self.app._backend_id(), owner, 0), [])

    def test_threads_that_cannot_be_read_now_are_read_by_a_later_round_all_of_them(self):
        self.round()
        page, down = self.s.thread_page, [True]

        def read(chat, root, **kw):
            self.s.asked.append(root)
            if down:
                raise BackendError("暂时连不上", "unreachable")
            return {"root": None, "items": [], "has_older": False}

        self.app.backend.thread_history_page = read
        due = [("C2", "NEW%d" % n) for n in range(70)]  # nothing of any of them is here yet
        self.s.asked = []
        with patch.object(app_module, "THREADS_TOGETHER", 0.05):
            self.app._on_threads_changed(due, [])
            wait_until(lambda: len(self.s.asked) >= 70 and not self.app._threads_running, what="all tried")
        down.clear()
        got = set()
        for _ in range(12):
            _, asked = self.round(full=False, include_audit=False)
            got |= {a for a in asked if a.startswith("NEW")}
        self.assertEqual(len(got), 70)
        self.assertEqual(self.app.store.owed_threads(self.app._backend_id(), self.app.store.meta_get("account_id"), 0), [])
        self.assertIsNotNone(page)

    def test_a_link_that_came_back_is_read_back_once(self):
        rounds, now = [], []

        def reconcile(**kw):
            now.append(1)
            rounds.append((kw.get("full", True), len(now)))
            time.sleep(0.1)
            now.pop()
            return {}

        self.app.reconcile_now = reconcile
        with self.app.lock:
            self.app._catchup_link += 1
        self.app._request_catch_up(self.app._gen)
        self.app._on_resync_required("upstream_reconnected")
        self.app._on_resync_required("cursor_expired")
        wait_until(lambda: self.app._catchup_done.is_set() and not self.app._reconcile_running, what="read back")
        self.assertEqual({n for _, n in rounds}, {1}, "never two at once")
        self.assertLessEqual(len(rounds), 2)

    def test_a_round_ends_with_the_link_it_was_for(self):
        self.round()
        began, go = threading.Event(), threading.Event()
        page = self.s.history_page

        def slow(chat, **kw):
            began.set()
            go.wait(5)
            return page(chat, **kw)

        self.app.backend.history_page = slow
        self.s.asked = []
        t = threading.Thread(target=self.app.reconcile_now, daemon=True)
        t.start()
        self.assertTrue(began.wait(5))
        with self.app.lock:
            self.app._catchup_link += 1
        go.set()
        t.join(5)
        self.assertLessEqual(len(self.s.asked), 1, "the next link's round reads the rest")


class NamesTest(unittest.TestCase):
    def names(self, per_chat):
        h = Harness(self)
        h.sign_in()
        h.app.backend.names_per_chat = per_chat
        h.app.backend.user_name = lambda user, chat="": ""
        said = lambda n, chat, name: Message("N%d" % n, chat, 9000 + n, sender_id="wx_1", sender_name=name, text="x", at=NOW + n)  # noqa: E731
        h.app.ingest([said(1, "chat_example_team", "只在这个群的外号")], live=False)
        h.app.ingest([said(2, "chat_example_dm", "")], live=False)
        return h.app.store.message("chat_example_dm", "N2")["sender_name"]

    def test_a_groups_nickname_is_not_taken_to_another_chat(self):
        self.assertEqual(self.names(True), "")
        self.assertEqual(self.names(False), "只在这个群的外号", "where a person has one name it is")


class RestTest(unittest.TestCase):
    def test_the_wait_before_the_next_try_ends_with_a_sleep(self):
        clock = {"wall": 1000.0, "ran": 50.0}

        class Stop:
            waits = []

            def is_set(self):
                return False

            def wait(self, seconds):
                self.waits.append(seconds)
                clock["ran"] += seconds
                clock["wall"] += seconds + (900 if len(self.waits) == 3 else 0)  # the lid was closed

        with patch.object(app_module.time, "time", lambda: clock["wall"]), \
                patch.object(app_module.time, "monotonic", lambda: clock["ran"]):
            app_module.ConnectorApp._rest(Stop(), 60.0)
        self.assertEqual(len(Stop.waits), 3, "woken: tried at once, not a minute later")
        Stop.waits = [0, 0, 0]
        with patch.object(app_module.time, "time", lambda: clock["wall"]), \
                patch.object(app_module.time, "monotonic", lambda: clock["ran"]):
            app_module.ConnectorApp._rest(Stop(), 5.0)
        self.assertEqual(sum(Stop.waits), 5.0)


class ChangedTest(unittest.TestCase):
    def test_an_edit_tells_the_inbox_and_the_same_words_again_do_not(self):
        h = Harness(self)
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        m = h.world.push("chat_example_team", "user_example_a", "改之前", type="CARD")
        wait_until(lambda: h.app.store.message(m.chat_id, m.id), what="stored")
        kept, here, told = h.app.store.message(m.chat_id, m.id), threading.get_ident(), []
        h.app.mark_changed = lambda *what: told.append(what) if threading.get_ident() == here else None

        def read(text):
            del told[:]
            h.app.ingest([Message(m.id, m.chat_id, m.position, sender_id=m.sender_id, sender_name=kept["sender_name"],
                                  type="CARD", text=text, at=m.at, at_me=True)], live=False)
            return told

        read("改之前")  # (the @ this reading knows of is new)
        self.assertEqual(read("改之前"), [])
        self.assertEqual(read("改之后"), [("inbox", "chats")])


if __name__ == "__main__":
    unittest.main()
