"""Paging back through a chat whose service gives windows of positions (some messages in them gone) and whose threads'
replies have no position of their own: every message is met once, and the start is where the service says it is."""

from __future__ import annotations

import os
import random
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_core_external_safety as fixture  # noqa: E402 (sets sys.path; a module, so its tests are not run twice)

from openmate_core import paging, tools  # noqa: E402
from openmate_core.backend import BackendError, Chat, Message  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402

sys.path.insert(0, os.path.join(fixture.ROOT, "extensions", "openmate-feishu"))
from openmate_feishu import messaging  # noqa: E402

C = "C1"


class _Windows(fixture._FakeExternalBackend):
    """Pages are windows of positions: what was removed leaves a gap, and the replies said meanwhile come along."""

    def __init__(self):
        super().__init__()
        self.all, self.calls, self.down, self.last = [], [], False, 0

    def history_page(self, chat_id, *, before_position=None, around_position=None, tail=False, limit=100):
        self.calls.append((before_position, limit))
        if self.down:
            raise BackendError("down", "unreachable")
        end = self.last if before_position is None else before_position - 1
        start = max(1, end - min(limit, 100) + 1)
        main = [m for m in self.all if start <= m.position <= end]
        after = min((m.at for m in self.all if m.position > end), default=float("inf"))
        said = [m for m in self.all if m.position <= 0 and main and main[0].at <= m.at < after]
        return {"items": main + said, "sync_state": "ready", "has_older": start > 1,
                "next_older_cursor": str(start) if start > 1 else ""}

    def history(self, chat_id, before_position=None, limit=50):
        return self.history_page(chat_id, before_position=before_position, limit=limit)["items"]


class PagingBase(unittest.TestCase):
    topic = False

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om-paging-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.b = _Windows()
        self.app = fixture._make_app(self.tmp, self.b)
        self.addCleanup(self.app.store.close)
        self.app.store.meta_set("account_id", "U100")
        self.app.store.upsert_chat(Chat(id=C, kind="group", name="Team", topic=self.topic))
        self.t0 = time.time() - 80000

    def main(self, p, **kw):
        return Message(**{**dict(id="M%d" % p, chat_id=C, position=p, sender_id="U200", text="line %d" % p,
                                 at=self.t0 + p * 10), **kw})

    def reply(self, n, after, **kw):
        """The nth reply, said just after main-stream message after, in a thread: no position of its own."""
        return Message(**{**dict(id="R%d" % n, chat_id=C, position=-3, root_id="M1", thread_id="M1", sender_id="U200",
                                 text="aside %d" % n, at=self.t0 + after * 10 + 1 + (n % 90) / 10), **kw})

    def serve(self, msgs, stored=()):
        self.b.all = sorted(msgs, key=lambda m: (m.at, m.id))
        self.b.last = max([m.position for m in msgs if m.position > 0], default=0)
        if stored:
            self.app.store.add_messages(list(stored), from_history=True)

    def pages(self, limit=20, most=200):
        """The Inbox pages of the chat back to its start: the ids of each, oldest first."""
        out, before = [], None
        for _ in range(most):
            page = self.app.m_thread_page({"thread": C, "limit": limit, **({"before": before} if before else {})})
            out.append([m["id"] for m in page["messages"]])
            self.assertLessEqual(len(out[-1]), limit)
            if "before" not in page:
                return out
            self.assertNotEqual(page["before"], before)
            before = page["before"]
        self.fail("the pages do not end")

    def in_order(self):
        return [m.id for m in self.b.all]

    def met(self, pages):
        return [mid for page in reversed(pages) for mid in page]


class Places(unittest.TestCase):
    def test_written_down_and_read_again(self):
        for place in (paging.Place(12), paging.Place(12, 7), paging.Place(12, 0, 1766.123456789, 4), paging.Place(-3, 9),
                      paging.Place(1, 0, 0.1 + 0.2, 0)):
            self.assertEqual(paging.parse(place.text()), place)
        self.assertEqual(paging.Place(12).text(), "12")
        self.assertIsNone(paging.parse(""))

    def test_anything_else_is_refused(self):
        for text in ("x", "1:2:3", "1:2:nan:3", "1:2:inf:3", "1.5", "9" * 40, ":1", "1:2:3:4:5", "t1:2:3"):
            with self.subTest(text), self.assertRaises(ValueError):
                paging.parse(text)


class ServiceWindows(PagingBase):
    def test_removed_messages_do_not_end_the_chat(self):
        gone = set(range(40, 260)) | {5, 300, 301, 377}
        self.serve([self.main(p) for p in range(1, 401) if p not in gone])
        pages = self.pages()
        self.assertEqual(self.met(pages), self.in_order())
        self.assertLessEqual(len(pages), 12)

    def test_a_gap_longer_than_one_read_goes_is_passed(self):
        self.serve([self.main(p) for p in (*range(1, 11), *range(1500, 1511))])
        self.assertEqual(self.met(self.pages()), self.in_order())

    def test_one_page_asks_the_service_once(self):
        self.serve([self.main(p) for p in range(1, 401)])
        self.app.read_history_page(C, None, 20, None)
        self.assertEqual(len(self.b.calls), 1)
        self.b.calls.clear()
        self.app.read_history_page(C, paging.Place(381), 20, None)  # came along with the first
        self.assertEqual(self.b.calls, [])

    def test_more_than_the_service_gives_at_a_time(self):
        self.serve([self.main(p) for p in range(1, 401)])
        page = self.app.read_history_page(C, None, 200, None)
        self.assertEqual([r["position"] for r in page.rows], list(range(201, 401)))
        self.assertEqual((page.older, page.at_start), ("201", False))
        self.assertEqual(len(self.b.calls), 2)

    def test_a_read_that_fails_is_not_the_start(self):
        self.serve([self.main(p) for p in range(1, 101)], [self.main(p) for p in range(91, 101)])
        self.b.down = True
        page = self.app.m_thread_page({"thread": C, "limit": 20})
        self.assertEqual((len(page["messages"]), page["before"]), (10, "91"))
        self.assertNotIn("before", self.app.m_thread_page({"thread": C, "limit": 20, "before": "91"}))
        self.b.down = False
        self.assertEqual(self.met(self.pages()), self.in_order())

    def test_a_service_with_more_but_no_way_to_it_ends(self):
        self.b.history_page = lambda *a, **k: {"items": [], "has_older": True, "next_older_cursor": ""}
        self.assertEqual(self.pages(), [[]])


class RepliesWithoutAPlace(PagingBase):
    def test_every_reply_is_met_once_where_it_was_said(self):
        replies = [self.reply(n, 150) for n in range(70)] + [self.reply(n, 200) for n in range(100, 130)]
        self.serve([self.main(p) for p in range(1, 201)] + replies)
        for limit in (7, 20, 50):
            with self.subTest(limit=limit):
                pages = self.pages(limit)
                self.assertEqual(self.met(pages), self.in_order())
                self.assertEqual(pages[0][-1], "R129")

    def test_the_first_page_may_be_replies_alone(self):
        self.serve([self.main(1)] + [self.reply(n, 1) for n in range(60)])
        self.assertEqual(self.met(self.pages(20)), self.in_order())

    def test_a_page_of_replies_asks_the_service_nothing_more(self):
        msgs = [self.main(p) for p in range(1, 6)] + [self.reply(n, 5) for n in range(80)]
        self.serve(msgs, msgs)
        self.app.read_history_page(C, None, 20, None)
        self.assertEqual(self.b.calls, [])

    def test_a_chat_of_replies_alone_ends(self):
        self.serve([], [self.reply(n, 1) for n in range(30)])
        self.assertEqual(len(self.met(self.pages(20))), 30)

    def test_rows_that_share_a_position_are_not_cut_apart(self):
        same = [self.main(50, id="S%d" % n, root_id="M1", thread_id="M1", at=self.t0 + 500 + n / 10) for n in range(1, 9)]
        msgs = [self.main(p) for p in range(1, 61)] + same
        self.serve(msgs, msgs)
        for limit in (3, 5, 12, 14):
            with self.subTest(limit=limit):
                met = self.met(self.pages(limit))
                self.assertEqual((len(met), set(met)), (len(msgs), {m.id for m in msgs}))

    def test_a_reply_given_anothers_position_says_nothing_of_the_time_there(self):
        self.serve([self.main(p) for p in range(1, 22)] + [self.reply(1, 1), self.reply(2, 2)],
                   [self.main(p) for p in range(3, 22)] + [self.reply(1, 1, position=3)])  # as a thread read back stores it
        self.assertEqual(sorted(self.met(self.pages(20))), sorted(self.in_order()))

    def test_a_first_page_of_replies_given_a_position_leaves_the_others(self):
        borrowed = [self.reply(n, 1, position=3) for n in range(21)]  # as a thread read back stores them
        late, m = self.reply(40, 2), self.main
        self.serve([m(1), self.reply(50, 1), m(2), late, m(3)] + [self.reply(n, 1) for n in range(21)],
                   [m(3), self.reply(50, 1)] + borrowed)
        self.assertEqual(sorted(self.met(self.pages(20))), sorted(self.in_order()))

    def test_a_reply_that_comes_between_two_pages_is_not_in_the_older(self):
        msgs = [self.main(p) for p in range(1, 41)] + [self.reply(1, 5)]
        self.serve(msgs, msgs)
        first = self.app.m_thread_page({"thread": C, "limit": 20})
        self.app.store.add_messages([self.reply(2, 40, at=time.time() + 1)], from_history=False)
        second = self.app.m_thread_page({"thread": C, "limit": 25, "before": first["before"]})
        self.assertNotIn("R2", [m["id"] for m in second["messages"]])

    def test_a_reply_given_anothers_position_brings_no_other_forward(self):
        borrowed = self.reply(1, 1, position=10)  # said long before the message at 10
        msgs = [self.main(p) for p in range(1, 21)] + [borrowed, self.reply(2, 3)]
        self.serve(msgs, msgs)
        self.assertEqual(self.pages(13)[0], ["R1"] + ["M%d" % p for p in range(9, 21)])

    def test_a_page_ending_beside_a_message_with_nothing_to_show(self):
        msgs = [self.main(1), self.main(2, text="", type="TEXT"), self.reply(3, 2), self.reply(4, 2, position=2)]
        self.serve(msgs, msgs)
        self.assertEqual(sorted(self.met(self.pages(1))), ["M1", "R3", "R4"])

    def test_messages_gone_between_two_pages_bring_no_reply_back(self):
        msgs = [self.main(1), self.main(2), self.reply(2, 2), self.main(3), self.main(4)]
        self.serve(msgs, msgs)
        first = self.app.m_thread_page({"thread": C, "limit": 4})
        self.assertEqual([m["id"] for m in first["messages"]], ["M2", "R2", "M3", "M4"])
        self.app.store._tx(lambda db: db.execute("DELETE FROM messages WHERE id IN ('M2', 'M3')"))
        second = self.app.m_thread_page({"thread": C, "limit": 4, "before": first["before"]})
        self.assertEqual([m["id"] for m in second["messages"]], ["M1"])

    def test_a_reply_older_than_what_could_be_read_waits(self):
        r1, r2 = self.reply(1, 1), self.reply(2, 2)
        self.serve([self.main(1), r1, self.main(2), r2, self.main(3)], [r1, self.main(3)])
        self.b.down = True
        first = self.app.m_thread_page({"thread": C, "limit": 5})
        self.assertEqual([m["id"] for m in first["messages"]], ["M3"])
        self.b.down = False
        second = self.app.m_thread_page({"thread": C, "limit": 5, "before": first["before"]})
        self.assertEqual([m["id"] for m in second["messages"]], ["M1", "R1", "M2", "R2"])

    def test_replies_alone_are_shown_while_nothing_can_be_read(self):
        self.serve([self.main(1), self.reply(1, 1)], [self.reply(1, 1)])
        self.b.down = True
        self.assertEqual(self.pages(20), [["R1"]])
        self.b.down = False
        self.assertEqual(self.pages(20), [["M1", "R1"]])

    def test_a_first_window_that_fills_the_page_is_enough(self):
        self.serve([self.main(1), self.main(500)] + [self.reply(n, 500) for n in range(25)])
        self.app.read_history_page(C, None, 20, None)
        self.assertEqual(len(self.b.calls), 1)

    def test_what_was_read_through_is_not_read_again(self):
        self.serve([self.main(1), self.main(1000)])
        self.assertEqual(self.met(self.pages()), ["M1", "M1000"])
        asked = [before for before, _ in self.b.calls]
        self.assertEqual(len(asked), len(set(asked)))

    def test_reading_on_ends_with_the_sign_in(self):
        self.serve([self.main(1), self.main(400)])
        read = self.b.history_page

        def page(*a, **k):
            got = read(*a, **k)
            self.app.link = "expired"
            return got
        self.b.history_page = page
        self.app.read_history_page(C, None, 20, None)
        self.assertEqual(len(self.b.calls), 1)

    def test_looking_back_goes_through_an_index(self):
        plans = []
        run = self.app.store._all
        self.app.store._all = lambda sql, args=(): plans.append(
            " ".join(str(r["detail"]) for r in run("EXPLAIN QUERY PLAN " + sql, args))) or run(sql, args)
        self.app.store.placeless_before(C, self.t0, 3, 20)
        self.app.store.main_time(C, 49000)
        self.app.store.main_before(C, 49000, 0, 20, heads=True)
        self.assertIn("messages_placeless (chat_id=? AND at<?)", plans[0])
        for plan in plans[1:]:
            self.assertRegex(plan, r"messages_chat_root_pos \(chat_id=\? AND root_id=\? AND position")
        self.assertNotIn("TEMP B-TREE", " ".join(plans))

    def test_a_pruned_place_below_zero_is_none(self):
        msgs = [self.main(p) for p in range(31, 41)]
        self.serve(msgs, msgs)
        self.app.store.pruned_position = lambda chat: -3
        self.b.down = True  # what was pruned is never shown without the service; nothing of the main stream was
        self.assertEqual(len(self.app.read_history_page(C, None, 20, None).rows), 10)

    def test_replies_wait_for_the_main_stream_they_were_said_in(self):
        self.serve([self.main(p) for p in (*range(1, 11), *range(1500, 1511))] + [self.reply(n, 5) for n in range(9)],
                   [self.reply(n, 5) for n in range(9)])
        pages = self.pages(20)
        self.assertEqual(pages[0], ["M%d" % p for p in range(1500, 1511)])
        self.assertEqual(self.met(pages), self.in_order())

    def test_any_mix_is_met_once(self):
        rnd = random.Random(1224)
        for turn in range(40):
            with self.subTest(turn=turn):
                self.setUp()
                last = rnd.randint(1, 260)
                msgs = [self.main(p, at=self.t0 + p * 10 + rnd.choice((0, 0, 0, 7, -12)),
                                  type=rnd.choice(("TEXT",) * 9 + ("SYSTEM",)))
                        for p in range(1, last + 1) if rnd.random() > 0.3 or p == last]
                msgs += [self.reply(n, rnd.randint(0, last), position=rnd.choice((-3, -3, -1, 0)),
                                    at=self.t0 + rnd.randint(0, last * 10)) for n in range(rnd.choice((0, 3, 120)))]
                newest = last - rnd.randint(0, 60)  # those that came live are here already, and so are the replies
                self.serve(msgs, [m for m in msgs if m.position <= 0 or m.position > newest])
                place, met = None, []
                for _ in range(400):
                    page = self.app.read_history_page(C, place, rnd.randint(1, 40), None)
                    met += [r["id"] for r in reversed(page.rows)]
                    if not page.older:
                        break
                    place = paging.parse(page.older)
                self.assertEqual(len(met), len(set(met)))
                self.assertEqual(set(met), {m.id for m in msgs})


class AfterAPrune(PagingBase):
    def test_what_is_kept_below_a_gap_waits_for_its_page(self):
        msgs = [self.main(p, **({"text": ""} if p == 3 else {})) for p in range(1, 61)]
        self.serve(msgs, [msgs[0]] + msgs[52:])  # 1 is here again already, 2 to 52 are not
        self.app.store.pruned_position = lambda chat: 52
        shown = [m for m in self.in_order() if m != "M3"]
        for structured in (True, False):
            with self.subTest(structured=structured):
                if not structured:
                    windows = self.b.history_page
                    self.b.history = lambda chat, before=None, limit=50: windows(
                        chat, before_position=before, limit=limit)["items"]
                    self.b.history_page = lambda *a, **k: None
                    self.app.store._tx(lambda db: db.execute(
                        "DELETE FROM messages WHERE position BETWEEN 2 AND 52"))
                met, before = [], "53"
                while before:
                    page = self.app.m_thread_page({"thread": C, "limit": 50, "before": before})
                    met = [m["id"] for m in page["messages"]] + met
                    before = page.get("before")
                self.assertEqual(met, shown[:51])


    def test_background_reads_stop_at_what_was_pruned_by_when_it_was_said(self):
        day, now = 86400.0, time.time()
        self.t0 = now - 90 * day
        store = self.app.store
        for main_too in (True, False):
            with self.subTest(main_too=main_too):
                store._tx(lambda db: [db.execute("DELETE FROM " + t) for t in ("messages", "meta")])
                old = [self.main(p) for p in range(1, 402 if main_too else 301)] + [self.reply(1, 5), self.reply(2, 7)]
                store.add_messages(old, from_history=True, now=now - 80 * day)
                store._tx(lambda db: db.execute("UPDATE messages SET position = -3 WHERE root_id != ''"))  # as kept once
                store.observe_message_retention(now - 200 * day)
                store.prune_messages(30, now=now)
                gone = {m.id for m in old} - {r["id"] for r in store.messages_before(C, None, 1000)}
                self.assertTrue({"R1", "R2"} <= gone)
                self.assertEqual("M1" in gone, main_too)
                new = self.main(402)
                store.add_messages([self.reply(1, 5), self.reply(3, 402), new], from_history=True, catchup=True)
                have = {r["id"] for r in store.messages_before(C, None, 1000)}
                self.assertEqual(have & {"R1", "R3", "M402"}, {"R3", "M402"})
                if main_too:  # …and where an older version pruned without saying when
                    store._tx(lambda db: db.execute("DELETE FROM meta WHERE key LIKE 'message_pruned_said:%'"))
                    store.add_messages([self.reply(1, 5), self.reply(4, 402)], from_history=True, catchup=True)
                    have = {r["id"] for r in store.messages_before(C, None, 1000)}
                    self.assertEqual(have & {"R1", "R4"}, {"R4"})


class OlderServices(PagingBase):
    """One that gives only messages: a page of few positions, some of them gone, does not say where the chat starts."""

    def serve_older(self, msgs, stored):
        self.serve(msgs, stored)
        self.b.history_page = lambda *a, **k: None
        self.asked = asked = []

        def history(chat, before=None, limit=50):
            asked.append((before, limit))
            out = []
            for _ in range(4):  # so many windows of limit positions
                end = before - 1
                before = max(1, end - limit + 1)
                out = [m for m in msgs if before <= m.position <= end] + out
                if before == 1 or len(out) >= limit:
                    break
            return out[-limit:]
        self.b.history = history
        self.src = messaging.Messaging(os.path.join(self.tmp, "m.sock"))

    def test_the_messages_page_asks_for_more_than_it_misses(self):
        msgs = [self.main(p) for p in (1, *range(6, 25))]
        self.serve_older(msgs, msgs[1:])
        rows, older, _ = self.src._older(self.app, None, C, None, 20)
        self.assertEqual([r["position"] for r in rows], [1, *range(6, 25)])
        self.assertEqual((older, self.asked), (False, [(6, 21)]))

    def test_a_long_gap_is_not_the_start(self):
        msgs = [self.main(1)] + [self.main(p) for p in range(306, 356)]
        self.serve_older(msgs, msgs[1:])
        rows, older, floor = self.src._older(self.app, None, C, None, 50)
        self.assertEqual((len(rows), older), (50, True))
        rows, older, _ = self.src._older(self.app, None, C, 306, 50)
        self.assertEqual([r["id"] for r in rows], ["M1"])

    def test_a_topic_chats_replies_are_not_counted_for_its_start(self):
        self.app.store.upsert_chat(Chat(id=C, kind="group", name="Team", topic=True))
        said = lambda p: self.main(p, root_id="M1", thread_id="M1")  # noqa: E731
        msgs = [self.main(p) for p in (1, 2, 3)] + [said(p) for p in range(107, 126)] + [self.main(126)]
        have = [self.main(p) for p in range(128, 147)] + [said(147)]
        self.serve_older(msgs + have, have)
        met, before = [], None
        while True:
            rows, older, floor = self.src._older(self.app, None, C, before, 20)
            met = [r["position"] for r in rows] + met
            if not older:
                break
            before = floor
        self.assertEqual(met, [1, 2, 3, 126, *range(128, 147)])


class ToolReads(PagingBase):
    def read(self, **a):
        return tools._messages(self.app, {"chat": C, **a})

    def read_through(self, **a):
        """Every page of the tool: the lines' ids, newest page first."""
        out, before = [], None
        for _ in range(60):
            text = self.read(**a, **({"before": before} if before else {}))
            out.append(re.findall(r"\(id=([MRS]\d+)", text) or re.findall(r"id=([MRS]\d+)", text))
            more = re.search(r"before=(\S+?)(?:$|[，。；）\s])", text)
            if more is None:
                return out
            before = more.group(1)
        self.fail("the reads do not end")

    def test_pages_go_through_the_replies(self):
        self.serve([self.main(p) for p in range(1, 121)] + [self.reply(n, 60) for n in range(80)])
        self.assertEqual(self.met(self.read_through(limit=30)), self.in_order())

    def test_a_word_said_long_ago_is_found_past_removed_messages(self):
        gone = set(range(200, 420))
        msgs = [self.main(p) for p in range(1, 701) if p not in gone]
        self.serve(msgs + [self.main(710, text="needle now")])
        self.b.all[10].text = "a needle long ago"
        self.assertIn("needle long ago", self.read(query="needle"))

    def test_todays_replies_are_found_by_time_and_word(self):
        self.serve([self.main(p) for p in range(1, 301)] + [self.reply(n, 290, text="needle %d" % n) for n in range(5)])
        since = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.t0 + 2800))
        text = self.read(since=since, query="needle")
        for n in range(5):
            self.assertIn("needle %d" % n, text)

    def test_a_reply_given_an_older_position_does_not_end_a_search_by_time(self):
        msgs = [self.main(1), self.reply(3, 3, position=1, text="needle new"), self.reply(2, 2, position=1), self.main(4)]
        self.serve(msgs, msgs)
        since = datetime.fromtimestamp(self.t0 + 28, timezone.utc).isoformat()
        self.assertIn("needle new", self.read(since=since, query="needle"))
        self.app.store.add_messages([self.main(2)], from_history=True)  # …nor does one said before it
        self.assertIn("needle new", self.read(since=since, query="needle"))
        self.assertNotIn("aside 2", self.read(since=since))

    def test_replies_given_an_older_position_are_all_told_of(self):
        late = [self.reply(n, 5, position=1, text="needle" if n == 0 else "word") for n in range(230)]
        self.app.store.add_messages(late, from_history=True)
        self.serve([self.main(1), self.main(9)], [self.main(9), self.main(1)])  # 1 came last, at the same position
        since = datetime.fromtimestamp(self.t0 + 40, timezone.utc).isoformat()
        self.assertIn("needle", self.read(since=since, query="needle"))
        text = self.read(since=since, query="word", limit=20)
        self.assertEqual(text.count("(id=R"), 20)
        self.assertIn("还有 209 条", text)

    def test_hits_go_on_from_the_middle_of_the_replies(self):
        self.serve([self.main(p) for p in range(1, 51)] + [self.reply(n, 30, text="needle %d" % n) for n in range(45)])
        met = self.met(self.read_through(query="needle", limit=20))
        self.assertEqual(met, [mid for mid in self.in_order() if mid.startswith("R")])

    def test_hits_in_a_thread_go_on_where_all_share_a_position(self):
        msgs = [self.main(1)] + [self.reply(n, 1, text="needle %d" % n) for n in range(45)]
        self.serve(msgs, msgs)
        met = self.met(self.read_through(thread="M1", query="needle", limit=20))
        self.assertEqual(met, ["R%d" % n for n in range(45)])

    def test_a_before_from_nowhere_is_refused(self):
        for before in ("abc", "1:2:3"):
            with self.subTest(before), self.assertRaises(RPCError):
                self.read(before=before)


class TopicChat(PagingBase):
    """A topic chat's replies have positions in the chat, and may fill many pages between two topics."""
    topic = True

    def setUp(self):
        super().setUp()
        self.msgs = [self.main(p, **({} if p in (1, 2, 700) else {"root_id": "M1", "thread_id": "M1"}))
                     for p in range(1, 701)]
        self.serve(self.msgs)
        self.src = messaging.Messaging(os.path.join(self.tmp, "m.sock"))

    def back(self, limit):
        out, before = [], None
        for _ in range(60):
            rows, older, floor = self.src._older(self.app, None, C, before, limit)
            out.append([r["id"] for r in rows])
            if not older:
                return out
            now = floor  # (as the page's older_cursor says)
            self.assertTrue(before is None or now < before)
            before = now
        self.fail("the pages do not end")

    def test_a_later_reading_says_which_topic_a_reply_is_in(self):
        store = self.app.store

        def read(*msgs, history=True):
            store.add_messages(list(msgs), from_history=history, strict_origin=True, account_id="U100")
        read(self.main(1), self.main(2, parent_id="M1"), self.main(3), history=False)
        self.assertEqual([r["id"] for r in store.thread_messages(C, "M1", 10)], ["M1"])
        read(self.main(2, parent_id="M1", root_id="M1", thread_id="M1"))
        self.assertEqual([r["id"] for r in store.thread_messages(C, "M1", 10)], ["M1", "M2"])
        # …and none is moved to another, nor what answers nothing into any, nor by a copy of it
        read(self.main(2, parent_id="M1", root_id="M9", thread_id="M9"), self.main(3, root_id="M1"))
        read(self.main(4, parent_id="M1"))
        read(self.main(4, parent_id="M1", root_id="M1", same_as="M8"))
        self.assertEqual([store.message(C, i)["root_id"] for i in ("M2", "M3", "M4")], ["M1", "", ""])

    def test_the_messages_page_reaches_the_first_topics(self):
        self.assertEqual(self.met(self.back(50)), ["M1", "M2", "M700"])
        asked = len(self.b.calls)
        self.assertLessEqual(asked, 10)
        self.assertEqual(self.met(self.back(50)), ["M1", "M2", "M700"])  # the start is known now
        self.assertEqual(len(self.b.calls), asked)

    def test_a_start_a_service_was_wrong_about_is_asked_for_again(self):
        whole, self.b.last = self.b.history_page, 700
        self.b.history_page = lambda *a, **k: {"items": self.msgs[-1:], "has_older": False}
        self.assertEqual(self.back(50), [["M700"]])
        self.b.history_page = whole
        self.assertEqual(self.back(50), [["M700"]])
        clock = time.monotonic
        with mock.patch.object(messaging.time, "monotonic", lambda: clock() + messaging.START_FRESH + 1):
            self.assertEqual(self.met(self.back(50)), ["M1", "M2", "M700"])

    def test_a_page_says_how_far_it_looked(self):
        self.src._render = lambda app, epoch, owner, chat, rows: [r["id"] for r in rows]
        got = self.src.timeline(self.app, self.app.account_epoch(), "U100", C, {"limit": "20"})
        self.assertEqual((got["messages"], got["has_older"]), (["M700"], True))
        self.assertLess(int(got["older_cursor"]), 400)

    def test_going_forward_passes_the_replies_too(self):
        self.app.store.add_messages(self.msgs, from_history=True)
        self.src._render = lambda app, epoch, owner, chat, rows: [r["id"] for r in rows]
        epoch = self.app.account_epoch()
        got = self.src.timeline(self.app, epoch, "U100", C, {"after": "2", "limit": "20"})
        self.assertEqual((got["messages"], got.get("has_newer")), (["M700"], None))
        got = self.src.timeline(self.app, epoch, "U100", C, {"around": "2", "limit": "20"})
        self.assertEqual((got["messages"], got.get("has_newer")), (["M1", "M2", "M700"], None))

    def test_a_thousand_replies_are_passed_either_way(self):
        msgs = [self.main(p, **({} if p in (1, 1002) else {"root_id": "M1", "thread_id": "M1"})) for p in range(1, 1003)]
        msgs.append(self.main(1003))
        self.serve(msgs, msgs)
        self.src._render = lambda app, epoch, owner, chat, rows: [r["id"] for r in rows]
        got = self.src.timeline(self.app, self.app.account_epoch(), "U100", C, {"after": "1", "limit": "2"})
        self.assertEqual((got["messages"], got.get("has_newer")), (["M1002", "M1003"], None))
        self.assertEqual(self.met(self.back(20)), ["M1", "M1002", "M1003"])

    def test_a_gap_longer_than_one_round_is_read_on_in_the_next(self):
        self.b.chats = [Chat(id=C, kind="group", name="Team", topic=True, muted=False, muted_known=True)]
        self.app.store.sync_state_set("external", "U100", "chat_main", C, watermark_pos=100, watermark_at=1.0,
                                      cursor={}, now=time.time())
        self.app.timing.catchup_messages, self.app.timing.catchup_pages = 30, 5
        rounds = 0
        while True:
            rounds += 1
            self.app.reconcile_now(include_audit=False)
            state = self.app.store.sync_state_get("external", "U100", "chat_main", C)
            if not state["cursor"].get("owed"):
                break
            self.assertEqual(state["watermark_pos"], 100)
            self.assertLess(rounds, 8)
            if rounds == 2:  # a page more comes between two rounds, and a reply said just before it
                self.serve(self.msgs + [self.main(p) for p in range(701, 731)] +
                           [self.main(0, id="R9", position=-3, root_id="M1", at=self.t0 + 7005)])
        self.assertLessEqual(rounds, 6)
        self.assertEqual(state["watermark_pos"], 730)
        self.assertIsNotNone(self.app.store.message(C, "R9"))
        have = {r["position"] for r in self.app.store.messages_before(C, None, 2000)}
        self.assertTrue(set(range(100, 731)) <= have)

    def test_a_catch_up_goes_on_through_a_page_of_replies(self):
        self.b.chats = [Chat(id=C, kind="group", name="Team", topic=True, muted=False, muted_known=True)]
        self.serve(self.msgs[:-1])  # the newest three hundred are replies
        self.app.store.sync_state_set("external", "U100", "chat_main", C, watermark_pos=640, watermark_at=1.0,
                                      cursor={"owed": True}, now=time.time())
        self.app.timing.catchup_messages, self.app.timing.catchup_pages = 30, 5
        stats = self.app.reconcile_now(include_audit=False)
        self.assertEqual((stats["owed"], stats["main_stored"]), (0, 90))
        state = self.app.store.sync_state_get("external", "U100", "chat_main", C)
        self.assertEqual((state["watermark_pos"], state["cursor"].get("owed")), (699, False))


class OwedReads(PagingBase):
    def test_a_reply_without_a_place_does_not_end_a_read_back(self):
        self.serve([self.main(p) for p in range(1, 201)] + [self.reply(n, 199) for n in range(3)])
        self.app.timing.catchup_messages, self.app.timing.catchup_max_pages = 30, 10
        self.assertEqual(self.app._read_owed(C, 100, 0, self.app._gen, self.app.account_epoch()), (True, 0))
        have = {r["position"] for r in self.app.store.messages_before(C, None, 400)}
        self.assertTrue(set(range(100, 201)) <= have)


if __name__ == "__main__":
    unittest.main()
