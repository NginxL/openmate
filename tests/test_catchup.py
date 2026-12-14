"""The catch-up after a reconnect: chats the service lists that the store never saw (a direct chat opened while
away), each chat read back to what is stored (a busy group's whole outage), a chat that cannot be read skipped, and
the first time done only once every read worked."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import contextlib
import json
import os
import sqlite3
import sys
import threading
import time
import unittest
from unittest.mock import patch

from harness import ROOT, FixtureWorld, Harness, HubSideError, fast, wait_until
from test_agent import running
from openmate_core.app import ConnectorApp
from openmate_core.backend import BackendError, Chat, Message, RecentChatsPage


def stored(h, chat_id):
    return [r["id"] for r in h.app.store._all("SELECT id FROM messages WHERE chat_id = ? ORDER BY position", (chat_id,))]


def caught_up(h):
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")


class RetryTimer:
    """Run the timer callback when the test has checked the preceding attempt."""

    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.cancelled = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self, h):
        assert not self.cancelled
        self.callback()
        caught_up(h)


def away(h, while_down, wait_for_up=True):
    """Drop the link, run while_down (the world changes), bring it back and wait for its catch-up."""
    caught_up(h)
    down(h)
    while_down()
    h.world.listen_error = None
    if wait_for_up:
        h.wait_ok()
    caught_up(h)


def down(h):
    h.world.listen_error = BackendError("网络不通", "unreachable")
    h.world.drop()
    wait_until(lambda: h.status()["state"] == "error", what="down")
    h.app._catchup_done.clear()


def debt(h):
    return {cid: row for cid, row in h.app.store.catchup_progress().items() if row[2] is not None}


def reads_of(h, chat):
    return [entry for entry in h.world.history_calls if entry[0] == chat]


@contextlib.contextmanager
def owed_reads_held(h):
    """The owed chats' read again (its timer's _request_owed) held while the test sets up and checks what it is to
    read: asked for meanwhile, it runs once this ends; asked for after, at once. Without it a short catchup_retry_min
    on a busy machine reads the chat back while the test is still pushing what comes after the gap."""
    real, mu, asked, holding = h.app._request_owed, threading.Lock(), [], [True]

    def request(gen):
        with mu:
            if holding:
                asked.append(gen)
                return
        real(gen)

    try:
        with patch.object(h.app, "_request_owed", request):
            yield
    finally:
        with mu:  # a timer that took the stand-in before it was put back is let through, not lost
            holding.clear()
            due = list(asked)
        for gen in due:
            real(gen)


def active_groups(count, old=1):
    world = FixtureWorld(seed=False)
    for i in range(count):
        chat = "group-%03d" % i
        world.add_chat(Chat(chat, "group", "Group %d" % i))
        for j in range(old):
            world.make(chat, "user_example_a", "old", ago=86400 - i - j)
    return world


class CatchUpTest(unittest.TestCase):
    def test_lid_closed_messages_arrive_before_disconnect_is_detected(self):
        world = active_groups(60)
        h = Harness(self, world=world, config={"history_chats": 50}, timing=fast(catchup_retries=0))
        h.sign_in()
        h.app.store.meta_set("caught_up_at", str(time.time() - 65 * 60))
        missed = [world.make("group-%03d" % (20 + (i * 17) % 40), "user_example_a", "while asleep",
                             ago=60 * (60 - i)) for i in range(40)]
        away(h, lambda: None)
        self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in missed))

    def test_message_delivered_at_wake_keeps_the_cutoff_at_send_time(self):
        world = active_groups(60)
        h = Harness(self, world=world, config={"history_chats": 50}, timing=fast(catchup_retries=0))
        h.sign_in()
        caught_up(h)
        h.app.store.meta_set("caught_up_at", str(time.time() - 2 * 3600))
        missed = [world.make("group-%03d" % (20 + (i * 17) % 40), "user_example_a", "while asleep",
                             ago=60 * (60 - 59 * i / 39)) for i in range(40)]
        woke = time.time()
        late = world.push("group-000", "user_example_a", "sent before sleep, delivered at wake", ago=64 * 60)
        with self.assertLogs("openmate", "INFO") as logs:
            away(h, lambda: None)
        self.assertEqual(sum(h.app.store.message(m.chat_id, m.id) is not None for m in missed), 40)
        self.assertEqual(float(h.app.store.meta_get("last_live_at")), late.at)
        self.assertGreaterEqual(h.app.last_event, woke)
        lookback = h.app._catchup_work.started - late.at + h.timing.catchup_margin
        self.assertTrue(any("lookback=%.0f list_end=end" % lookback in line for line in logs.output))

    def test_new_chat_keeps_messages_sent_before_wake(self):
        h = Harness(self)
        h.sign_in()
        h.app.store.meta_set("caught_up_at", str(time.time() - 50 * 60))
        chat = h.world.add_chat(Chat("sleep-dm", "dm", "Sleep DM"))
        missed = [h.world.make(chat.id, "user_example_a", "while asleep", ago=minutes * 60)
                  for minutes in (40, 30, 5)]
        away(h, lambda: None)
        self.assertEqual(stored(h, chat.id), [m.id for m in missed])

    def test_restart_uses_the_throttled_last_live_receipt(self):
        world = active_groups(24)
        h = Harness(self, world=world, config={"history_chats": 50})
        h.sign_in()
        caught_up(h)
        h.app.store.meta_set("caught_up_at", str(time.time() - 2 * 3600))
        first = world.push("group-019", "user_example_a", "first push", ago=3600)
        at = float(h.app.store.meta_get("last_live_at") or 0)
        self.assertEqual(at, first.at)
        for i in range(20):
            world.push("group-%03d" % i, "user_example_a", "delivered within the checkpoint interval", ago=3570)
        for i in range(20, 24):
            world.make("group-%03d" % i, "user_example_a", "outside the live lookback", ago=5400)
        self.assertEqual(float(h.app.store.meta_get("last_live_at")), at)
        world.history_calls.clear()
        h = h.restart()
        h.wait_ok()
        caught_up(h)
        self.assertEqual(float(h.app.store.meta_get("last_live_at")), at)
        self.assertEqual(len(world.history_calls), 20, "only the local list, whose 20 chats are an hour old")

    def test_debt_preserves_an_unknown_chats_cutoff_across_restart(self):
        h = Harness(self, timing=fast(catchup_retries=0))
        h.sign_in()
        h.app.store.meta_set("caught_up_at", str(time.time() - 3600))
        chat = h.world.add_chat(Chat("owed-dm", "dm", "Deferred DM"))
        missed = [h.world.make(chat.id, "user_example_a", "while asleep", ago=minutes * 60)
                  for minutes in (40, 30, 5)]
        h.world.history_fail_chats.add(chat.id)
        away(h, lambda: None)
        self.assertIn(chat.id, debt(h))
        self.assertLess(debt(h)[chat.id][1], missed[0].at)
        self.assertEqual(stored(h, chat.id), [])
        h.world.history_fail_chats.clear()
        h = h.restart()
        h.wait_ok()
        caught_up(h)
        self.assertEqual(stored(h, chat.id), [m.id for m in missed])
        self.assertEqual(debt(h), {})

    def test_start_records_the_boundary_before_restore_connects(self):
        h = Harness(self)
        h.sign_in()
        caught_up(h)
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")
        h.close()
        with patch("openmate_core.app.ConnectorApp._link_loop") as listen:
            h = h.restart()
            wait_until(lambda: listen.called, what="listener started")
            self.assertGreater(float(h.app.store.meta_get("catchup_before") or 0), 0)
            self.assertEqual(h.app.link, "connecting")

    def test_store_write_failure_during_disconnect_keeps_the_listener_running(self):
        h = Harness(self)
        h.sign_in()
        connections = h.world.connections
        begin = h.app.store.begin_catch_up
        missed = []
        inject = True

        def begin_once(at, last_event):
            nonlocal inject
            if inject:
                inject = False
                raise sqlite3.OperationalError("database is locked")
            return begin(at, last_event)

        with patch.object(h.app.store, "begin_catch_up", begin_once), self.assertLogs("openmate", "WARNING") as logs:
            away(h, lambda: missed.append(h.world.make("chat_example_team", "user_example_a", "missed")))
        self.assertFalse(inject)
        self.assertGreater(h.world.connections, connections)
        self.assertTrue(h.app.store.message(missed[0].chat_id, missed[0].id))
        self.assertTrue(any("could not record the outage boundary (database is locked)" in line for line in logs.output))

    def test_feed_retry_only_reads_chats_missing_from_the_counted_fallback(self):
        world = active_groups(60)
        h = Harness(self, world=world, config={"history_chats": 50})
        h.sign_in()
        caught_up(h)
        feed = h.app.backend.recent_chats_page
        calls, missed = [], []

        def fail_once(limit, cursor):
            calls.append(cursor)
            if len(calls) == 1:
                raise BackendError("暂时无法读取", "unreachable")
            return feed(limit, cursor)

        def miss():
            world.history_calls.clear()
            missed.extend(world.make(cid, "user_example_a", "missed") for cid in world.chats)

        with patch.object(h.app.backend, "recent_chats_page", fail_once), patch(
                "openmate_core.app.Timer", RetryTimer):
            away(h, miss)
            self.assertEqual(calls, [None])
            first = {chat for chat, _, _ in world.history_calls}
            self.assertTrue(first)
            self.assertIsNotNone(h.app._catchup_timer)
            self.assertEqual(h.app._catchup_timer.delay, 30)
            world.history_calls.clear()
            h.app._catchup_timer.fire(h)
        self.assertEqual(calls, [None, None, "20", "40"])
        self.assertEqual({chat for chat, _, _ in world.history_calls}, set(world.chats) - first)
        self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in missed))
        self.assertEqual(h.app._catchup_work.mode, "time")

    def test_four_hundred_chats_finish_at_the_cap_and_debts_precede_other_groups(self):
        world = active_groups(400, old=31)
        h = Harness(self, world=world, config={"history_chats": 50})
        h.sign_in()
        cut = h.app.store.meta_get("caught_up_at")
        missed = []

        def miss():
            world.history_calls.clear()
            missed.extend(world.make(cid, "user_example_a", "missed") for cid in world.chats)

        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "WARNING") as logs:
            away(h, miss)
            for _ in range(5):
                h.app._catchup_timer.fire(h)
        self.assertEqual(len(world.history_calls), 300)
        self.assertGreater(float(h.app.store.meta_get("caught_up_at")), float(cut))
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")
        self.assertEqual(len(debt(h)), 50)
        deferred = set(debt(h))
        self.assertTrue(any("(350 feed chats listed)" in line for line in logs.output))
        first = {cid for cid, _, _ in world.history_calls}
        new = world.make(missed[0].chat_id, "user_example_a", "new activity after the cap")
        with patch("openmate_core.app.Timer", RetryTimer):
            away(h, world.history_calls.clear)
            self.assertEqual({cid for cid, _, _ in world.history_calls}, deferred)
            h.app._catchup_timer.fire(h)
        self.assertEqual(debt(h), {})
        self.assertEqual(sum(h.app.store.message(m.chat_id, m.id) is not None for m in missed), 351)
        self.assertTrue(h.app.store.message(new.chat_id, new.id))
        self.assertLessEqual(len({cid for cid, _, _ in world.history_calls} & first), 20, "only the local list overlaps")
        self.assertIsNone(h.app._catchup_timer)

    def test_direct_chats_and_mentions_precede_debt_then_other_groups(self):
        h = Harness(self, world=FixtureWorld(seed=False), timing=fast(catchup_retries=0))
        h.sign_in()
        caught_up(h)
        owed = h.world.add_chat(Chat("owed", "group", "Owed"))
        h.world.history_fail_chats.add(owed.id)
        away(h, lambda: h.world.make(owed.id, "user_example_a", "owed"))
        self.assertIn(owed.id, debt(h))

        def missed():
            h.world.history_calls.clear()
            for cid, kind in (("direct", "dm"), ("mention", "group"), ("other", "group")):
                h.world.add_chat(Chat(cid, kind, cid))
                h.world.make(cid, "user_example_a", "missed", at_me=cid == "mention")

        away(h, missed)
        order = [cid for cid, _, _ in h.world.history_calls]
        self.assertEqual(set(order[:2]), {"direct", "mention"})
        self.assertEqual(order[2:], ["owed", "other"])

    def test_persistent_later_feed_failure_does_not_pin_the_outage(self):
        h = Harness(self, world=active_groups(60), timing=fast(catchup_retries=1))
        h.sign_in()
        cut = h.app.store.meta_get("caught_up_at")
        feed = h.app.backend.recent_chats_page

        def third_page_fails(limit, cursor):
            if cursor == "40":
                raise BackendError("暂时无法读取", "unreachable")
            return feed(limit, cursor)

        with patch.object(h.app.backend, "recent_chats_page", third_page_fails), patch(
                "openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "WARNING") as logs:
            away(h, lambda: [h.world.make(cid, "user_example_a", "missed") for cid in h.world.chats])
            h.app._catchup_timer.fire(h)
            self.assertGreater(float(h.app.store.meta_get("caught_up_at")), float(cut))
            self.assertEqual(h.app.store.meta_get("catchup_before"), "")
            away(h, h.world.history_calls.clear)
        self.assertEqual(len(h.world.history_calls), 20)
        self.assertTrue(any("(40 feed chats listed)" in line for line in logs.output))

    def test_final_attempt_stops_after_three_failures_and_untried_debts_do_not_age(self):
        h = Harness(self, world=active_groups(8), timing=fast(catchup_retries=0))
        h.sign_in()
        chats = set(h.world.chats)
        h.world.history_fail_chats.update(chats)
        away(h, lambda: [h.world.make(cid, "user_example_a", "missed") for cid in sorted(chats)])
        self.assertEqual(set(debt(h)), chats)
        self.assertEqual(len(h.world.history_calls), 11)  # eight initial reads and three failed reads
        with patch.object(h.app.backend, "history", wraps=h.app.backend.history) as read:
            away(h, lambda: None)
        tried = {c.args[0] for c in read.call_args_list}
        self.assertEqual(len(tried), 3)
        self.assertEqual({cid: row[2] for cid, row in debt(h).items()}, {cid: int(cid in tried) for cid in chats})
        self.assertIsNone(h.app._catchup_timer)

    def test_sixty_active_chats_are_paged_with_direct_chats_and_mentions_first(self):
        h = Harness(self, world=FixtureWorld(seed=False))
        h.sign_in()
        fresh = []

        for i in range(60):
            chat = "away-%02d" % i
            h.world.add_chat(Chat(chat, "dm" if i == 0 else "group", chat))
            for j in range(40):
                h.world.make(chat, "user_example_a", "old", ago=3600 - j)
        for i in range(40):
            chat = "quiet-%02d" % i
            h.world.add_chat(Chat(chat, "group", chat))
            h.world.make(chat, "user_example_a", "old", ago=3600)

        def missed():
            for i in range(60):
                fresh.append(h.world.make("away-%02d" % i, "user_example_a", "missed", at_me=i == 1))

        with patch("openmate_core.app.Timer", RetryTimer):
            away(h, missed)
            ids = [c for c, _, _ in h.world.history_calls]
            self.assertEqual(len(ids), 50)
            self.assertEqual(set(ids[:2]), {"away-00", "away-01"})
            self.assertEqual(sum(h.app.store.message(m.chat_id, m.id) is not None for m in fresh), 50)
            self.assertEqual(h.world.recent_page_calls, [(20, None), (20, "20"), (20, "40"), (20, "60")])
            h.app._catchup_timer.fire(h)
        self.assertEqual(len(h.world.history_calls), 60)
        self.assertTrue(all(stored(h, m.chat_id) == [m.id] for m in fresh))
        self.assertIsNone(h.app._catchup_timer)

    def test_the_chat_cap_leaves_the_feed_cursor_for_a_retry(self):
        h = Harness(self, timing=fast(catchup_chats=2, catchup_max_chats=5), world=FixtureWorld(seed=False))
        h.sign_in()
        cut = h.app.store.meta_get("caught_up_at")

        def missed():
            for i in range(8):
                chat = "away-%02d" % i
                h.world.add_chat(Chat(chat, "group", chat))
                h.world.make(chat, "user_example_a", "missed")

        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "INFO") as logs:
            away(h, missed)
            self.assertEqual(len(h.world.history_calls), 5)
            self.assertEqual(h.app.store.meta_get("caught_up_at"), cut)
            h.app._catchup_timer.fire(h)
        self.assertEqual(h.world.recent_page_calls, [(2, None), (2, "2"), (1, "4"), (2, None), (2, "5"), (2, "7")])
        self.assertEqual(len(h.world.history_calls), 8)
        self.assertGreater(float(h.app.store.meta_get("caught_up_at")), float(cut))
        self.assertTrue(any("list_end=cap" in line for line in logs.output))

    def test_missing_activity_times_read_one_history_page_per_chat(self):
        h = Harness(self, world=FixtureWorld(seed=False))
        h.sign_in()
        h.world.recent_times = False

        def missed():
            for i in range(24):
                chat = "away-%02d" % i
                h.world.add_chat(Chat(chat, "group", chat))
                for _ in range(31):
                    h.world.make(chat, "user_example_a", "missed")

        away(h, missed)
        self.assertEqual([c for c, _, _ in h.world.history_calls],
                         ["away-%02d" % i for i in reversed(range(24))])
        self.assertEqual(h.world.recent_page_calls, [(20, None), (20, "20")])
        self.assertEqual(len(stored(h, "away-00")), 30)
        self.assertIsNone(h.app._catchup_timer)

    def test_retry_backs_off_on_the_same_connection_and_reads_only_the_failed_chat(self):
        h = Harness(self)
        h.sign_in()
        failed, good = "chat_example_team", "chat_example_dm_a"
        cut = h.app.store.meta_get("caught_up_at")
        missed = []

        def fail():
            h.world.history_calls.clear()
            missed.extend(h.world.make(failed, "user_example_a", "missed") for _ in range(65))
            h.world.make(good, "user_example_a", "available")
            h.world.history_fail_chats.add(failed)

        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "INFO") as logs:
            away(h, fail)
            connections = h.world.connections
            for delay in (30, 60, 120, 240, 300):
                self.assertEqual(h.app.store.meta_get("caught_up_at"), cut)
                self.assertIsNotNone(h.app._catchup_timer, "an incomplete round schedules a retry on this link")
                self.assertEqual(h.app._catchup_timer.delay, delay)
                h.world.history_calls.clear()
                if delay == 300:
                    h.world.push(failed, "user_example_a", "live after the failed read")
                    h.world.history_fail_chats.clear()
                h.app._catchup_timer.fire(h)
                self.assertEqual({chat for chat, _, _ in h.world.history_calls}, {failed})
            self.assertEqual(h.world.connections, connections)
            self.assertGreater(float(h.app.store.meta_get("caught_up_at")), float(cut))
            self.assertTrue(set(m.id for m in missed) <= set(stored(h, failed)))
            self.assertEqual(len(h.world.recent_page_calls), 1, "a finished list never reads the feed during retries")
            self.assertIsNone(h.app._catchup_timer)
        self.assertTrue(any("messages_added=1 complete=False next_retry=" in line and "reason=failed" in line
                            for line in logs.output))
        self.assertTrue(any("chats_read=1 messages_added=65 complete=True next_retry=none" in line for line in logs.output))

    def busy_chat_away(self, h, chat, count):
        def flood():
            h.world.history_calls.clear()
            for _ in range(count):
                h.world.make(chat, "user_example_a", "missed")

        away(h, flood)

    def test_paging_that_makes_progress_goes_on_after_the_shortest_wait(self):
        h = Harness(self, timing=fast(catchup_pages=1, catchup_max_pages=4))
        h.sign_in()
        chat = "chat_example_chatter"  # (no @ of the user: the page cap is its)
        delays = []
        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "INFO") as logs:
            self.busy_chat_away(h, chat, 200)
            while h.app._catchup_timer is not None:
                delays.append(h.app._catchup_timer.delay)
                h.app._catchup_timer.fire(h)
        self.assertEqual(delays, [h.app.timing.catchup_retry_min] * 3, "each round stopped at the page cap with more read")
        reads = reads_of(h, chat)
        self.assertGreater(len(reads), 4, "the catch-up's four, then the rest owed")
        self.assertIsNotNone(reads[4][1], "read on from where the catch-up stopped, not from the newest")
        self.assertLess(reads[4][1], reads[3][1])
        self.assertTrue(any("reason=cap" in line and "(in 30s)" in line for line in logs.output))

    def test_a_failed_round_backs_off_by_the_failures_alone(self):
        h = Harness(self, timing=fast(catchup_pages=1, catchup_max_pages=10))
        h.sign_in()
        chat = "chat_example_team"
        delays = []
        with patch("openmate_core.app.Timer", RetryTimer):
            self.busy_chat_away(h, chat, 400)
            for fails in (True, True, False, True):
                delays.append(h.app._catchup_timer.delay)
                if fails:
                    h.world.history_fail_chats.add(chat)
                else:
                    h.world.history_fail_chats.discard(chat)
                h.app._catchup_timer.fire(h)
            delays.append(h.app._catchup_timer.delay)
        # cap → 30; failed → 30, 60 (its own count); cap again → 30; failed → 120 (the third failure)
        self.assertEqual(delays, [30, 30, 60, 30, 120])

    def test_failed_chat_becomes_debt_without_replaying_a_completed_chat(self):
        h = Harness(self, timing=fast(catchup_retries=1, catchup_debt_rounds=2))
        h.sign_in()
        cut = h.app.store.meta_get("caught_up_at")
        bad, busy = "chat_example_dm_a", "chat_example_team"
        missed = []

        def fail():
            h.world.history_fail_chats.add(bad)
            h.world.make(bad, "user_example_a", "unavailable")
            missed.append(h.world.make(busy, "user_example_a", "missed"))

        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "INFO") as logs:
            away(h, fail)
            boundary = float(h.app.store.meta_get("catchup_before"))
            for _ in range(100):
                h.world.push(busy, "user_example_a", "live")
            h.world.history_calls.clear()
            away(h, lambda: missed.append(h.world.make(busy, "user_example_a", "second outage")))
            self.assertEqual(float(h.app.store.meta_get("catchup_before")), boundary)
            self.assertEqual(reads_of(h, busy), [(busy, None, 30)])
            self.assertTrue(all(h.app.store.message(busy, m.id) for m in missed))
            h.app._catchup_timer.fire(h)
            self.assertGreater(h.app.store.meta_get("caught_up_at"), cut)
            self.assertEqual(h.app.store.meta_get("catchup_before"), "")
            self.assertEqual(debt(h)[bad][0], boundary)
            for round_number in (1, 2):
                h.world.history_calls.clear()
                away(h, lambda: None)
                h.app._catchup_timer.fire(h)
                self.assertEqual(len(reads_of(h, bad)), 2)
                self.assertEqual(reads_of(h, busy), [(busy, None, 30)])
                if round_number == 1:
                    self.assertEqual(debt(h)[bad][2], 1)
            self.assertEqual(debt(h), {})
            h.world.history_calls.clear()
            # Once the old activity leaves the overlap, the abandoned chat is no longer listed.
            h.app.timing.catchup_margin = 0
            h.app.timing.catchup_chats = 0
            away(h, lambda: None)
            self.assertEqual(reads_of(h, bad), [])
            self.assertIsNone(h.app._catchup_timer)
        self.assertTrue(any("abandoned a chat (retries)" in line for line in logs.output))

    def test_three_failed_reads_yield_to_the_remaining_chats_at_the_retry(self):
        h = Harness(self, timing=fast(catchup_retry_min=0.05), world=FixtureWorld(seed=False))
        h.sign_in()
        good = "available"

        def missed():
            h.world.add_chat(Chat(good, "group", good))
            h.world.make(good, "user_example_a", "missed")
            for i in range(3):
                chat = "unavailable-%02d" % i
                h.world.add_chat(Chat(chat, "dm", chat))
                h.world.make(chat, "user_example_a", "missed")
                h.world.history_fail_chats.add(chat)

        with self.assertLogs("openmate", "INFO") as logs:
            away(h, missed)
            wait_until(lambda: stored(h, good), what="the chat after the first three failed reads")
            caught_up(h)
        self.assertEqual([c for c, _, _ in h.world.history_calls].index(good), 3)
        self.assertTrue(any("catch-up stopped after 3 failed chats" in line for line in logs.output))

    def test_budget_exhaustion_continues_from_the_last_read_position(self):
        h = Harness(self)
        h.sign_in()
        h.app.timing.catchup_budget = 32
        cut = h.app.store.meta_get("caught_up_at")
        chat = "chat_example_team"
        missed = []

        def flood():
            h.world.history_calls.clear()
            missed.extend(h.world.make(chat, "user_example_a", "missed", at_me=True) for _ in range(43))

        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "INFO") as logs:
            away(h, flood)
            self.assertEqual(h.app.store.meta_get("caught_up_at"), cut)
            reads = [call for call in h.world.history_calls if call[0] == chat]
            self.assertEqual(reads, [(chat, None, 30), (chat, missed[13].position, 2)])
            h.app._catchup_timer.fire(h)
            self.assertEqual([call for call in h.world.history_calls if call[0] == chat][2:],
                             [(chat, missed[11].position, 30)])
            self.assertTrue(set(m.id for m in missed) <= set(stored(h, chat)))
            self.assertGreater(float(h.app.store.meta_get("caught_up_at")), float(cut))
        self.assertTrue(any("message budget is spent" in line for line in logs.output))
        self.assertTrue(any("complete=False" in line for line in logs.output))

    def test_disconnect_during_a_read_logs_the_interruption_and_triggers_a_fresh_read(self):
        h = Harness(self)
        h.sign_in()
        cut = h.app.store.meta_get("caught_up_at")
        chat = "chat_example_team"
        missed = []
        history = h.app.backend.history

        def disconnect(chat_id, before, limit):
            result = history(chat_id, before, limit)
            if chat_id == chat:
                h.world.listen_error = BackendError("网络不通", "unreachable")
                h.world.drop()
                wait_until(lambda: h.app.link == "down", what="the read's link is down")
            return result

        with patch.object(h.app.backend, "history", disconnect), self.assertLogs("openmate", "INFO") as logs:
            away(h, lambda: missed.append(h.world.make(chat, "user_example_a", "missed")), wait_for_up=False)
            self.assertIsNone(h.app.store.message(chat, missed[0].id))
            self.assertEqual(h.app.store.meta_get("caught_up_at"), cut)
            self.assertIsNone(h.app._catchup_timer)
        self.assertTrue(any("catch-up interrupted: the connection changed" in line for line in logs.output))
        self.assertTrue(any("complete=False next_retry=on reconnect" in line for line in logs.output))
        h.app._catchup_done.clear()
        h.world.listen_error = None
        h.wait_ok()
        caught_up(h)
        self.assertIn(missed[0].id, stored(h, chat))

    def test_a_short_page_above_the_anchor_does_not_end_the_read(self):
        h = Harness(self)
        h.sign_in()
        chat = "chat_example_team"
        missed = []
        history = h.app.backend.history

        def short_page(chat_id, before, limit):
            return history(chat_id, before, 3 if chat_id == chat and before is None else limit)

        with patch.object(h.app.backend, "history", short_page):
            away(h, lambda: missed.extend(h.world.make(chat, "user_example_a", "missed") for _ in range(8)))
        self.assertTrue(set(m.id for m in missed) <= set(stored(h, chat)))

    def test_restart_after_two_hundred_live_messages_only_reads_one_page(self):
        h = Harness(self)
        h.sign_in()
        chat = "chat_example_team"
        live = [h.world.push(chat, "user_example_a", "live") for _ in range(200)]
        self.assertTrue(all(h.app.store.message(chat, m.id) for m in live))
        h.world.history_calls.clear()
        h = h.restart()
        h.wait_ok()
        caught_up(h)
        self.assertEqual(reads_of(h, chat), [(chat, None, 30)])
        self.assertTrue(all(h.app.store.message(chat, m.id) for m in live))
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")
        self.assertIsNone(h.app._catchup_timer)

    def test_restart_preserves_the_boundary_of_an_unfinished_outage(self):
        h = Harness(self)
        h.sign_in()
        chat = "chat_example_team"
        missed = []

        def fail():
            missed.extend(h.world.make(chat, "user_example_a", "missed") for _ in range(65))
            h.world.history_fail_chats.add(chat)

        with patch("openmate_core.app.Timer", RetryTimer):
            away(h, fail)
            self.assertTrue(h.app.store.meta_get("catchup_before"))
            live = h.world.push(chat, "user_example_a", "after the outage")
            self.assertIn(live.id, stored(h, chat))
            h.world.history_fail_chats.clear()
            h = h.restart()
            h.wait_ok()
            caught_up(h)
        self.assertTrue(set(m.id for m in missed) <= set(stored(h, chat)))
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")

    def assert_counted_list_is_used(self, page, mode, reason=None, retries=0):
        h = Harness(self, timing=fast(catchup_retries=retries))
        h.sign_in()
        known = "chat_example_team"
        new = "opened-while-away"
        history = []

        def missed():
            h.world.add_chat(Chat(new, "dm", new))
            history.extend(h.world.make(chat, "user_example_a", "missed") for chat in (known, new))

        with patch("openmate_core.app.Timer", RetryTimer), patch.object(
                h.app.backend, "recent_chats_page", **page) as feed, patch.object(
                h.app.backend, "recent_chats", side_effect=lambda n: [h.world.chats[new]]) as recent, self.assertLogs(
                "openmate", "INFO") as logs:
            away(h, missed)
            for attempt in range(retries):
                self.assertEqual(recent.call_count, attempt + 1)
                self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in history))
                self.assertEqual(h.app._catchup_work.mode, "time")
                self.assertFalse(h.app._catchup_work.complete)
                h.app._catchup_timer.fire(h)
            if retries:
                self.assertEqual([c.args[1] for c in feed.call_args_list], [None] * (retries + 1))
        self.assertEqual([c.args for c in recent.call_args_list], [(20,)] * (retries + 1))
        self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in history))
        self.assertIsNone(h.app._catchup_timer)
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")
        self.assertTrue(any("mode=" + mode in line and (reason is None or reason in line) for line in logs.output))
        self.assertTrue(any("list_end=" + ("fallback" if mode == "fallback" else "end") in line for line in logs.output))
        return logs.output

    def test_first_page_backend_error_falls_back_to_service_and_local_chats(self):
        self.assert_counted_list_is_used({"side_effect": BackendError("暂时无法读取", "unreachable")},
                                         "fallback", "first_page_unreachable", retries=2)

    def test_first_page_unexpected_error_falls_back_to_service_and_local_chats(self):
        logs = self.assert_counted_list_is_used({"side_effect": AttributeError("bad fixture response")},
                                               "fallback", "first_page_unknown", retries=1)
        self.assertTrue(any("Traceback" in line for line in logs))

    def test_persistent_first_feed_failure_reads_twenty_one_chats_on_the_first_attempt(self):
        world = active_groups(60)
        h = Harness(self, world=world, config={"history_chats": 50})
        h.sign_in()
        caught_up(h)
        new = "new-dm"
        old = "group-059"
        missed = []

        def miss():
            world.history_calls.clear()
            world.add_chat(Chat(new, "dm", new))
            missed.append(world.make(old, "user_example_a", "missed in a local chat"))
            missed.extend(world.make(new, "user_example_a", "missed in a new chat") for _ in range(31))

        unavailable = BackendError("暂时无法读取", "unreachable")
        with patch("openmate_core.app.Timer", RetryTimer), patch.object(
                h.app.backend, "recent_chats_page", side_effect=unavailable) as feed, patch.object(
                h.app.backend, "recent_chats", side_effect=lambda n: [world.chats[new]]):
            away(h, miss)
            feed.assert_called_once_with(20, None)
            self.assertEqual(len({cid for cid, _, _ in world.history_calls}), 21)
            self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in missed))
            self.assertFalse(h.app._catchup_work.complete)

    def test_no_service_list_keeps_the_outage_for_the_next_connection(self):
        h = Harness(self, world=active_groups(60), timing=fast(catchup_retries=1, catchup_margin=0))
        h.sign_in()
        caught_up(h)
        before = h.app.store.meta_get("caught_up_at")
        unavailable = BackendError("暂时无法读取", "unreachable")
        with patch("openmate_core.app.Timer", RetryTimer), patch.object(
                h.app.backend, "recent_chats_page", side_effect=unavailable), patch.object(
                h.app.backend, "recent_chats", side_effect=unavailable):
            h.world.history_fail = True
            missed = []
            away(h, lambda: missed.extend(h.world.make(cid, "user_example_a", "missed") for cid in h.world.chats))
            boundary = h.app.store.meta_get("catchup_before")
            h.app._catchup_timer.fire(h)
            self.assertIsNone(h.app._catchup_timer)
            self.assertFalse(h.app._catchup_work.complete)
            self.assertEqual(h.app.store.meta_get("caught_up_at"), before)
            self.assertEqual(h.app.store.meta_get("catchup_before"), boundary)
        h.world.history_fail = False
        away(h, lambda: None)
        self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in missed))
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")

    def test_unsupported_pages_use_the_counted_service_and_local_chats(self):
        self.assert_counted_list_is_used({"return_value": None}, "count")

    def test_empty_first_page_with_a_cursor_falls_back(self):
        logs = self.assert_counted_list_is_used({"return_value": RecentChatsPage([], "next", {})},
                                                "fallback", "empty_first_page")
        self.assertTrue(any('feed_pages=[{"cards":0,"types":{}}]' in line for line in logs))

    def test_page_of_non_chat_cards_still_uses_its_next_cursor(self):
        h = Harness(self, world=FixtureWorld(seed=False))
        h.sign_in()
        chat = Chat("active", "group", "active", last_active_at=time.time())
        pages = [RecentChatsPage([], "next", {"3": 20}), RecentChatsPage([chat], None, {"1": 1})]
        with patch.object(h.app.backend, "recent_chats_page", side_effect=pages) as page:
            away(h, lambda: None)
        self.assertEqual([call.args[1] for call in page.call_args_list], [None, "next"])
        self.assertEqual(len(reads_of(h, chat.id)), 1)
        self.assertIsNone(h.app._catchup_timer)

    def test_repeating_the_first_page_falls_back(self):
        page = RecentChatsPage([Chat("shown-on-feed", "group", "shown", last_active_at=time.time())], "same", {"1": 1})
        self.assert_counted_list_is_used({"return_value": page}, "fallback", "first_cursor_stalled")

    def test_an_empty_or_stalled_later_page_finishes_listing(self):
        for later in (RecentChatsPage([], "next", {}),
                      RecentChatsPage([Chat("second", "group", "second")], "tail", {"1": 1})):
            with self.subTest(later=later):
                self.assert_later_page_finishes_listing(later)

    def assert_later_page_finishes_listing(self, later):
        h = Harness(self, world=FixtureWorld(seed=False))
        h.sign_in()
        pages = [RecentChatsPage([Chat("first", "group", "first")], "tail", {"1": 1}), later]
        with patch.object(h.app.backend, "recent_chats_page", side_effect=pages) as page, patch.object(
                h.app.backend, "recent_chats") as recent, self.assertLogs("openmate", "INFO") as logs:
            away(h, lambda: None)
        recent.assert_not_called()
        self.assertEqual([c.args for c in page.call_args_list], [(20, None), (20, "tail")])
        self.assertEqual(len(reads_of(h, "first")), 1)
        self.assertIsNone(h.app._catchup_timer)
        list_end = "cursor_stalled" if later.cursor == "tail" else "end"
        self.assertTrue(any("list_end=" + list_end in line for line in logs.output))

    def test_mid_feed_failure_keeps_the_cursor_for_a_retry(self):
        h = Harness(self, timing=fast(catchup_chats=1), world=FixtureWorld(seed=False))
        h.sign_in()
        recent = h.app.backend.recent_chats_page
        missed = []
        failed = False

        def page(limit, cursor):
            nonlocal failed
            if cursor == "1" and not failed:
                failed = True
                raise BackendError("暂时无法读取", "unreachable")
            return recent(limit, cursor)

        def while_down():
            for chat in ("one", "two", "three"):
                h.world.add_chat(Chat(chat, "group", chat))
                missed.append(h.world.make(chat, "user_example_a", "missed"))

        with patch.object(h.app.backend, "recent_chats_page", side_effect=page) as paged, patch(
                "openmate_core.app.Timer", RetryTimer):
            away(h, while_down)
            self.assertEqual(h.app._catchup_work.cursor, "1")
            self.assertEqual(sum(h.app.store.message(m.chat_id, m.id) is not None for m in missed), 1)
            h.app._catchup_timer.fire(h)
        self.assertEqual([c.args[1] for c in paged.call_args_list], [None, "1", None, "1", "2"])
        self.assertTrue(all(h.app.store.message(m.chat_id, m.id) for m in missed))
        self.assertIsNone(h.app._catchup_timer)

    def test_resume_reads_the_feed_top_before_resuming_the_cursor(self):
        h = Harness(self, timing=fast(catchup_chats=1, catchup_max_chats=1), world=FixtureWorld(seed=False))
        h.sign_in()
        first, promoted = "first", "promoted"
        missed = []

        def page(limit, cursor):
            chat_id = first if cursor or len(h.world.history[promoted]) == 1 else promoted
            at = h.world.history[chat_id][-1].at
            return RecentChatsPage([Chat(chat_id, "group", chat_id, last_active_at=at)], "tail", {"1": 1})

        def while_down():
            for chat in (promoted, first):
                h.world.add_chat(Chat(chat, "group", chat))
                missed.append(h.world.make(chat, "user_example_a", "missed"))

        with patch.object(h.app.backend, "recent_chats_page", side_effect=page) as paged, patch(
                "openmate_core.app.Timer", RetryTimer):
            away(h, while_down)
            self.assertNotIn(missed[0].id, stored(h, promoted))
            h.world.push(promoted, "user_example_a", "moved to the top")
            h.app._catchup_timer.fire(h)
        self.assertEqual([c.args[1] for c in paged.call_args_list], [None, None, "tail"])
        self.assertIn(missed[0].id, stored(h, promoted))
        self.assertEqual(len(reads_of(h, first)), 1)
        self.assertIsNone(h.app._catchup_timer)

    def test_retry_does_not_reopen_a_finished_feed_list(self):
        h = Harness(self, world=active_groups(75))
        h.sign_in()
        ids = sorted(h.world.chats)
        failed = ids[0]
        h.world.history_fail_chats.add(failed)
        with patch("openmate_core.app.Timer", RetryTimer):
            away(h, lambda: [h.world.make(cid, "user_example_a", "missed") for cid in ids[:60]])
            self.assertTrue(h.app._catchup_work.listed)
            for cid in ids[60:]:
                h.world.push(cid, "user_example_a", "live")
            h.world.recent_page_calls.clear()
            h.world.history_calls.clear()
            h.app._catchup_timer.fire(h)
        self.assertEqual(h.world.recent_page_calls, [])
        self.assertEqual([cid for cid, _, _ in h.world.history_calls], [failed])

    def test_short_outage_after_long_live_traffic_only_reads_recent_and_local_chats(self):
        world = FixtureWorld(seed=False)
        h = Harness(self, world=world, config={"history_chats": 50})
        h.sign_in()
        caught_up(h)
        h.app.store.meta_set("caught_up_at", str(time.time() - 7200))
        for i in range(80):
            chat = "group-%02d" % i
            world.add_chat(Chat(chat, "group", chat))
            for _ in range(40):
                world.make(chat, "user_example_a", "old", ago=86400)
            # known to the store already (a live message in a chat new to it has the page before it read)
            h.app.store.add_messages([world.history[chat][-1]], from_history=True)
            world.push(chat, "user_example_a", "live", ago=3600 - i)
        world.push("group-79", "user_example_a", "last live message before the outage")
        missed = []
        away(h, lambda: missed.append(world.make("group-00", "user_example_a", "missed")))
        self.assertIn(missed[0].id, stored(h, "group-00"))
        self.assertEqual(len(world.history_calls), 21)
        self.assertEqual(sum(limit for _, _, limit in world.history_calls), 630)
        self.assertIsNone(h.app._catchup_timer)

    def test_disconnect_cancels_a_retry_and_its_old_callback_cannot_replace_a_reconnect(self):
        h = Harness(self)
        h.sign_in()
        missing = []

        def fail():
            h.world.history_fail_chats.add("chat_example_team")
            missing.append(h.world.make("chat_example_team", "user_example_a", "missed"))

        with patch("openmate_core.app.Timer", RetryTimer):
            away(h, fail)
            timer = h.app._catchup_timer
            down(h)
            self.assertTrue(timer.cancelled)
            self.assertIsNone(h.app._catchup_timer)
            reads = list(h.world.history_calls)
            with patch.object(h.app, "_request_catch_up", wraps=h.app._request_catch_up) as request:
                timer.callback()
                request.assert_not_called()
            # Leave the reconnect queued, as it would be with the previous worker still in a history read.
            with h.app.lock:
                h.app._catchup_running = True
            h.world.history_fail_chats.clear()
            h.world.listen_error = None
            h.wait_ok()
            queued = wait_until(lambda: h.app._catchup_pending, what="reconnect queued")
            self.assertEqual(queued, (h.app._gen, h.app._catchup_link, False))
            timer.callback()
            self.assertEqual(h.app._catchup_pending, queued)
            self.assertEqual(h.world.history_calls, reads)
            h.app._catch_up_loop()
        self.assertIn(missing[0].id, stored(h, "chat_example_team"))
        self.assertIsNone(h.app._catchup_timer)

    def test_wechat_cursor_expiry_reports_up_without_replaying_live_history(self):
        sys.path.insert(0, os.path.join(ROOT, "extensions", "openmate-wechat"))
        try:
            import openmate_wechat
        finally:
            sys.path.pop(0)
        h = Harness(self, platform=openmate_wechat.platform())
        h.sign_in()
        chat = "chat_example_team"
        self.assertIsNone(h.app.backend.recent_chats_page(20))
        away(h, lambda: h.world.make(chat, "user_example_a", "missed in a previous outage"))
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")
        live = [h.world.push(chat, "user_example_a", "live") for _ in range(200)]
        self.assertIn(live[-1].id, stored(h, chat))
        connections = h.world.connections
        h.world.history_calls.clear()
        h.app._catchup_done.clear()
        with h.world.lock:
            # The AgentWechat event stream opens again after cursor expiry, without an intervening down event.
            h.world.link_notes.append(("up", ""))
        caught_up(h)
        self.assertEqual(h.world.connections, connections)
        self.assertEqual(reads_of(h, chat), [(chat, None, 30)])
        self.assertEqual(h.world.recent_page_calls, [])
        self.assertEqual(h.app.store.meta_get("catchup_before"), "")
        self.assertIsNone(h.app._catchup_timer)

    def test_history_depth_cap_spans_attempts(self):
        h = Harness(self, timing=fast(catchup_pages=1, catchup_max_pages=2))
        h.sign_in()
        chat = "chat_example_chatter"  # (no @ of the user: the page cap is its)

        def flood():
            h.world.history_calls.clear()
            for _ in range(150):
                h.world.make(chat, "user_example_a", "missed")

        with patch("openmate_core.app.Timer", RetryTimer), self.assertLogs("openmate", "INFO") as logs:
            away(h, flood)
            h.app._catchup_timer.fire(h)
        reads = reads_of(h, chat)
        self.assertIsNone(h.app._catchup_timer, "the catch-up is done with it after two pages")
        self.assertTrue(any("history depth limit (pages: 2): the rest is read on as history soon" in line
                            for line in logs.output))
        self.assertEqual(reads[2], (chat, reads[1][1] - 30, 30), "the rest, read on from where the catch-up stopped")
        self.assertIn(chat, json.loads(h.app.store.meta_get("catchup_owed") or "{}"), "owed till it is read through")

    def test_history_stops_when_a_page_reaches_the_three_day_window(self):
        h = Harness(self, world=FixtureWorld(seed=False), timing=fast(catchup_messages=2))
        h.sign_in()
        chat = h.world.add_chat(Chat("deep-history", "group", "Deep History"))
        anchor = h.world.make(chat.id, "user_example_a", "stored", ago=5 * 86400)
        h.app.store.add_messages([anchor], from_history=True)
        unread = h.world.make(chat.id, "user_example_a", "below the window", ago=4 * 86400)
        edge = h.world.make(chat.id, "user_example_a", "page crosses the window", ago=3 * 86400 + 60)
        h.world.make(chat.id, "user_example_a", "within the window", ago=2 * 86400)
        recent = h.world.make(chat.id, "user_example_a", "within the window", ago=86400)
        fresh = h.world.make(chat.id, "user_example_a", "latest")
        away(h, lambda: None)
        self.assertEqual(reads_of(h, chat.id), [(chat.id, None, 2), (chat.id, recent.position, 2)])
        self.assertIn(fresh.id, stored(h, chat.id))
        self.assertIn(edge.id, stored(h, chat.id))
        self.assertNotIn(unread.id, stored(h, chat.id))

    def test_debt_older_than_the_inbox_window_is_abandoned_without_a_read(self):
        h = Harness(self)
        h.sign_in()
        past = "expired-debt"
        active = "chat_example_team"
        expired = time.time() - h.timing.inbox_window - 1
        h.app.store.finish_catch_up(time.time(), False, dict.fromkeys((past, active), (expired, expired, 0)),
                                    (), limited_feed=False)
        missed = []
        with self.assertLogs("openmate", "INFO") as logs:
            away(h, lambda: missed.append(h.world.make(active, "user_example_a", "missed in this outage")))
        self.assertFalse(reads_of(h, past))
        self.assertEqual(debt(h), {})
        self.assertTrue(h.app.store.message(active, missed[0].id))
        self.assertTrue(any("abandoned a chat's old debt (window)" in line for line in logs.output))

    def test_not_found_is_abandoned_without_retries(self):
        h = Harness(self)
        h.sign_in()
        missing = "chat_example_dm_a"
        history = h.app.backend.history

        def read(chat_id, before, limit):
            if chat_id == missing:
                raise BackendError("没有这个会话", "not_found")
            return history(chat_id, before, limit)

        with patch.object(h.app.backend, "history", side_effect=read) as mock, self.assertLogs(
                "openmate", "INFO") as logs:
            away(h, lambda: h.world.make(missing, "user_example_a", "missed"))
            self.assertEqual(debt(h), {})
            self.assertIsNone(h.app._catchup_timer)
            away(h, lambda: None)
        self.assertEqual(sum(c.args[0] == missing for c in mock.call_args_list), 2, "new lists can rediscover the chat")
        self.assertEqual(debt(h), {})
        self.assertIsNone(h.app._catchup_timer)
        self.assertTrue(any("abandoned a chat (not_found)" in line for line in logs.output))

    def test_a_chat_opened_while_away_is_read(self):
        h = Harness(self)
        h.sign_in()
        msgs = []

        def opened():
            h.world.people["user_example_d"] = "示例同事丁"
            h.world.add_chat(Chat("chat_example_dm_d", "dm", "示例同事丁", peer_id="user_example_d"))
            msgs.append(h.world.make("chat_example_dm_d", "user_example_d", "在吗？新开的私聊"))

        away(h, opened)
        self.assertEqual(stored(h, "chat_example_dm_d"), [msgs[0].id])
        thing = [t for t in h.c("inbox.collect")["things"] if t["thread"] == "chat_example_dm_d"]
        self.assertTrue(thing, "in the inbox")

    def test_a_busy_chat_is_read_back_to_what_is_stored(self):
        h = Harness(self)
        h.sign_in()
        missed = []

        def busy():
            for i in range(100):
                missed.append(h.world.make("chat_example_chatter", "user_example_b", "断线时的第%d条" % i))

        away(h, busy)
        ids = set(stored(h, "chat_example_chatter"))
        self.assertEqual([m.id for m in missed if m.id not in ids], [], "every message of the outage")

    def test_the_pages_and_the_budget_bound_it(self):
        h = Harness(self)
        h.sign_in()
        t = h.app.timing
        t.catchup_pages, t.catchup_budget = 2, 1000

        def flood():
            for i in range(200):
                h.world.make("chat_example_chatter", "user_example_b", "刷屏第%d条" % i)

        away(h, flood)
        reads = [c for c in h.world.history_calls if c[0] == "chat_example_chatter" and c[2] == t.catchup_messages]
        self.assertEqual(len(reads), 2, "two pages, then the next chat")

    def test_a_chat_that_cannot_be_read_does_not_stop_the_others(self):
        h = Harness(self)
        h.sign_in()
        caught_up(h)
        cut = h.app.store.meta_get("caught_up_at")
        bad = h.app.store.chats_since(0, 1)[0]["id"]  # the one read first
        other = "chat_example_dm_b" if bad != "chat_example_dm_b" else "chat_example_dm_a"
        got = []

        def two():
            h.world.history_fail_chats.add(bad)
            got.append(h.world.make(other, "user_example_b", "断线时的私聊"))
            h.world.make(bad, "user_example_a", "读不到的消息")  # the newest: first in the service's list too

        away(h, two)
        self.assertIn(got[0].id, stored(h, other))
        self.assertEqual(h.app.store.meta_get("caught_up_at"), cut, "not whole: the next one reads from the same cut")

    def test_old_messages_of_a_chat_new_to_the_store_are_not_kept(self):
        h = Harness(self)
        h.sign_in()
        new = []

        def opened():
            h.world.add_chat(Chat("chat_example_old_group", "group", "示例老群", members=9))
            h.world.make("chat_example_old_group", "user_example_a", "很早以前的", ago=2 * 86400)
            new.append(h.world.make("chat_example_old_group", "user_example_a", "断线时的"))

        away(h, opened)
        self.assertEqual(stored(h, "chat_example_old_group"), [new[0].id])

    def test_the_first_time_counts_only_when_the_recent_chats_were_read(self):
        h = Harness(self, initialize=False)
        h.world.recent_fail = True
        h.initialize()
        h.sign_in()
        caught_up(h)
        self.assertNotEqual(h.app.store.meta_get("initial_history_done"), "1")
        h.world.recent_fail = False
        away(h, lambda: None)
        self.assertEqual(h.app.store.meta_get("initial_history_done"), "1")
        self.assertTrue(stored(h, "chat_example_dm_b"), "the initial history, read on the next link up")

    def test_a_live_message_after_a_failed_read_does_not_hide_the_earlier_gap(self):
        h = Harness(self)
        h.sign_in()
        chat = "chat_example_team"
        missed = []

        def fail():
            missed.extend(h.world.make(chat, "user_example_a", "missed") for _ in range(65))
            h.world.history_fail_chats.add(chat)

        away(h, fail)
        h.world.push(chat, "user_example_a", "live after the failed read")
        away(h, lambda: h.world.history_fail_chats.clear())
        ids = set(stored(h, chat))
        self.assertEqual([m.position for m in missed if m.id not in ids], [])


class OwedTest(unittest.TestCase):
    """A live message the store did not take, acked already (Feishu: never pushed again): its chat is read back to it,
    as history, however many of the chat's later messages were stored; nothing in it is acted on."""

    CHAT = "chat_example_dm_a"

    def signed_in(self, **timing):
        timing.setdefault("catchup_messages", 10)
        h = Harness(self, config={"agent": True}, timing=fast(**timing))
        h.sign_in()
        caught_up(h)
        return h

    def pushed_not_stored(self, h, text, chat=None, after=30):
        chat = chat or self.CHAT
        real = h.app.ingest

        def ingest(msgs, live, *a, **kw):
            if live and any(m.text == text for m in msgs):
                raise sqlite3.OperationalError("database is locked")
            return real(msgs, live, *a, **kw)

        with owed_reads_held(h):  # not read back before all that comes after it is stored
            with patch.object(h.app, "ingest", side_effect=ingest), self.assertLogs("openmate", "ERROR"), \
                    self.assertRaises(sqlite3.OperationalError):
                h.world.push(chat, "me", text)  # the backend logs it and goes on (Feishu's _take_pushed)
            m = h.world.history[chat][-1]
            for i in range(after):  # a page's worth and more after it, stored as they come
                h.world.push(chat, "user_example_a", "之后的第 %d 条" % i)
            self.assertNotIn(m.id, stored(h, chat))
        return m

    def test_read_again_as_history_soon(self):
        h = self.signed_in(catchup_retry_min=0.3)
        m = self.pushed_not_stored(h, "/agent 没存下的那条")
        wait_until(lambda: m.id in stored(h, self.CHAT), what="the message read again")
        self.assertEqual(h.app.store.runs_for_request(self.CHAT, m.id), [], "history: never acted on")
        self.assertEqual(h.http.starts(), [])
        wait_until(lambda: h.app.store.meta_get("catchup_owed") == "", what="nothing owed any more")

    def test_read_again_after_a_restart_past_what_the_catch_up_stops_at(self):
        h = self.signed_in(catchup_retry_min=60.0)  # not before the restart
        m = self.pushed_not_stored(h, "/agent 重启前没存下的那条")
        h2 = h.restart()  # its catch-up reads each chat back to what was stored before: the 30 after it
        h2.wait_ok()
        wait_until(lambda: m.id in stored(h2, self.CHAT), what="the message read again after the restart")
        self.assertEqual(h2.app.store.runs_for_request(self.CHAT, m.id), [])
        self.assertEqual(h2.http.starts(), [])

    def test_a_read_again_still_due_from_the_link_before_does_not_hold_up_the_new_links(self):
        # signed in again (a new link) while A's read again is still due: the new link's catch-up reads A; B, not
        # stored on the new link, is read again soon too, not only at its next catch-up. The link before's timer, when
        # it goes off, reads nothing (its link is over): it must not stand in for B's
        h = self.signed_in(catchup_retry_min=60.0)
        b_chat = "chat_example_dm_b"
        with patch("openmate_core.app.Timer", RetryTimer):  # each fired by hand
            a = self.pushed_not_stored(h, "/agent 上一条连接上没存下的 A", after=3)
            before = h.app._owed_timer
            self.assertIsNotNone(before, "A's read again is due")
            h.sign_in()  # the same account again: a new link
            caught_up(h)
            self.assertTrue(before.cancelled, "the link before's read again stops with it")
            self.assertIsNone(h.app._owed_timer)
            self.assertIn(a.id, stored(h, self.CHAT), "read again after the new link's catch-up")
            b = self.pushed_not_stored(h, "/agent 新连接上没存下的 B", chat=b_chat, after=3)
            due = h.app._owed_timer
            self.assertIsNotNone(due, "B's read again is due on the new link")
            self.assertEqual(due.delay, h.app.timing.catchup_retry_min)
            before.callback()  # it went off all the same (its cancel came too late): refused, another link's
            self.assertIs(h.app._owed_timer, due, "the link before's timer does not clear the new link's")
            self.assertNotIn(b.id, stored(h, b_chat), "nothing read for the link before's")
            c = self.pushed_not_stored(h, "/agent 新连接上又没存下的 C", chat=b_chat, after=1)
            self.assertIs(h.app._owed_timer, due, "one is due on this link already: not put off by each failure")
            self.assertFalse(due.cancelled)
            due.fire(h)
        self.assertIn(b.id, stored(h, b_chat), "B read again")
        self.assertIn(c.id, stored(h, b_chat), "C on the way to it")
        self.assertEqual(h.app.store.runs_for_request(b_chat, b.id), [], "history: never acted on")
        self.assertEqual(h.app.store.runs_for_request(b_chat, c.id), [])
        self.assertEqual(h.http.starts(), [])
        self.assertEqual(h.app.store.meta_get("catchup_owed"), "")

    def test_signing_out_or_closing_stops_the_read_again_due(self):
        # what is owed stays owed; the timer of the link that is over does not stay: it would only be refused when it
        # went off, and kept its thread and the app meanwhile (up to catchup_retry_max)
        for how in ("logout", "abandoned sign-in", "close"):
            with self.subTest(how=how):
                h = self.signed_in(catchup_retry_min=60.0)
                with patch("openmate_core.app.Timer", RetryTimer):
                    self.pushed_not_stored(h, "/agent 退出前没存下的")
                    due = h.app._owed_timer
                    self.assertIsNotNone(due)
                    if how == "logout":
                        h.c("logout")
                    elif how == "abandoned sign-in":  # signed in again, its credentials not saved: given up
                        h.hub.secrets_fail = True
                        with self.assertRaises(HubSideError):
                            h.sign_in()
                    else:
                        h.close()
                    self.assertTrue(due.cancelled, "it stops with the link")
                    self.assertIsNone(h.app._owed_timer)
                    due.callback()  # it went off all the same (its cancel came too late): nothing is read
                    self.assertFalse(h.app._owed_due)
                    self.assertFalse(h.app._catchup_running)
                    self.assertIsNone(h.app._owed_timer)
                if how != "close":
                    self.assertIn(self.CHAT, json.loads(h.app.store.meta_get("catchup_owed")), "still owed")

    def test_a_gap_heard_on_the_link_before_and_owed_after_a_sign_in_again_is_read_soon(self):
        # heard on one link, its write failing only once the same account signed in again (a new link, its catch-up
        # over): owed by the account, read again soon on the link there is now, not left for its next catch-up
        h = self.signed_in(catchup_retry_min=60.0)
        text = "/agent 换代前听到、换代后才没存下的"
        entered, release, refused = threading.Event(), threading.Event(), []
        real = h.app.ingest

        def ingest(msgs, live, *args, **kw):
            if live and any(m.text == text for m in msgs):
                entered.set()
                release.wait(10)  # the write under way while the account signs in again
                raise sqlite3.OperationalError("database is locked")
            return real(msgs, live, *args, **kw)

        def push():
            try:
                h.world.push(self.CHAT, "me", text)
            except sqlite3.OperationalError:
                refused.append(True)

        with patch("openmate_core.app.Timer", RetryTimer), patch.object(h.app, "ingest", side_effect=ingest), \
                self.assertLogs("openmate", "ERROR"):
            pusher = threading.Thread(target=push, daemon=True)
            pusher.start()
            self.assertTrue(entered.wait(5), "heard on the first link")
            m = h.world.history[self.CHAT][-1]
            for i in range(30):  # stored after it on the first link: the next catch-up stops at them
                h.world.push(self.CHAT, "user_example_a", "之后的第 %d 条" % i)
            h.sign_in()  # the same account again: a new link
            caught_up(h)
            self.assertIsNone(h.app._owed_timer)
            release.set()
            pusher.join(5)
            self.assertEqual(refused, [True], "not taken: the backend does not count it delivered")
            self.assertNotIn(m.id, stored(h, self.CHAT))
            due = h.app._owed_timer
            self.assertIsNotNone(due, "read again soon on the link there is now")
            self.assertEqual(due.delay, h.app.timing.catchup_retry_min)
            due.fire(h)
        self.assertIn(m.id, stored(h, self.CHAT))
        self.assertEqual(h.app.store.runs_for_request(self.CHAT, m.id), [], "history: never acted on")
        self.assertEqual(h.http.starts(), [])

    def test_a_new_link_tries_a_chat_that_cannot_be_read_afresh(self):
        # the link before gave up reading a chat again (catchup_retries failed in a row): signed in again, the new
        # link's first failure is tried again too, as many times
        h = self.signed_in(catchup_retry_min=60.0, catchup_retries=1)
        with patch("openmate_core.app.Timer", RetryTimer):
            m = self.pushed_not_stored(h, "/agent 一直读不出来的那条")
            h.world.history_fail_chats.add(self.CHAT)
            for _ in range(2):  # the first read again and its one retry, both failing
                h.app._owed_timer.fire(h)
            self.assertIsNone(h.app._owed_timer, "given up on this link")
            h.sign_in()  # the same account again: its catch-up reads the chat again, and fails again
            caught_up(h)
            due = h.app._owed_timer
            self.assertIsNotNone(due, "the new link tries again")
            self.assertEqual(due.delay, h.app.timing.catchup_retry_min, "its first failure")
            h.world.history_fail_chats.clear()
            due.fire(h)
        self.assertIn(m.id, stored(h, self.CHAT))
        self.assertEqual(h.app.store.meta_get("catchup_owed"), "")

    def test_a_read_again_of_the_link_before_failing_after_a_sign_in_again_does_not_count_on_the_new_one(self):
        # the link before's read again, under way when the account signs in again, fails only after: that failure is
        # the link before's, and the new link's own first failure is still tried again
        h = self.signed_in(catchup_retry_min=60.0, catchup_retries=1)
        entered, release = threading.Event(), threading.Event()
        real_history = h.app.backend.history

        def history(chat_id, *args, **kw):
            if chat_id == self.CHAT and not release.is_set():
                entered.set()
                release.wait(10)  # read while the account signs in again
                raise BackendError("网络不通", "unreachable")
            return real_history(chat_id, *args, **kw)

        with patch("openmate_core.app.Timer", RetryTimer):
            m = self.pushed_not_stored(h, "/agent 换代时正在补读的那条")
            with patch.object(h.app.backend, "history", history):
                h.app._owed_timer.callback()  # its time came: read on the catch-up thread
                self.assertTrue(entered.wait(5), "the link before's read again under way")
                again = threading.Thread(target=h.sign_in, daemon=True)  # the same account again
                again.start()
                wait_until(lambda: h.app._catchup_pending is not None, what="the new link's catch-up queued")
                h.world.history_fail_chats.add(self.CHAT)  # it cannot read the chat either
                release.set()
                again.join(10)
                self.assertFalse(again.is_alive())
                caught_up(h)
            due = h.app._owed_timer
            self.assertIsNotNone(due, "the new link's first failure is tried again")
            self.assertEqual(due.delay, h.app.timing.catchup_retry_min)
            h.world.history_fail_chats.clear()
            due.fire(h)
        self.assertIn(m.id, stored(h, self.CHAT))

    def test_a_gap_kept_from_before_a_restart_is_not_written_over_by_a_new_one(self):
        # astra b 3: after a restart, before its first catch-up is over, another live message is not stored (B): the
        # gap kept from the run before (A) stays owed beside it, in the same chat (the earliest) or in another one
        for other in (self.CHAT, "chat_example_dm_b"):
            with self.subTest(b_in=other):
                h = self.signed_in(catchup_retry_min=60.0)  # not before the restart
                a = self.pushed_not_stored(h, "/agent 重启前没存下的 A")
                real = ConnectorApp._catch_up
                gate = threading.Event()

                def held(app, *args, **kw):
                    gate.wait(10)  # the first catch-up after the restart is not over yet
                    return real(app, *args, **kw)

                with patch.object(ConnectorApp, "_catch_up", held):
                    h2 = h.restart()
                    h2.wait_ok()
                    wait_until(lambda: h2.app._catchup_running, what="the catch-up begun")
                    b = self.pushed_not_stored(h2, "/agent 重启后、补读结束前没存下的 B", chat=other)
                    gate.set()
                    wait_until(lambda: b.id in stored(h2, other), timeout=8, what="B read again")
                    wait_until(lambda: a.id in stored(h2, self.CHAT), timeout=8, what="A read again too")
                self.assertEqual(h2.http.starts(), [], "history: never acted on")
                wait_until(lambda: h2.app.store.meta_get("catchup_owed") == "", what="nothing owed any more")
                h2.close()

    def test_a_gap_deeper_than_one_read_back_is_read_on_until_it_is_reached(self):
        # astra b 3: 600 stored after it, a read back of 20 full pages of 30 ends just short of it: still owed (the
        # next read goes on from there), never dropped before it is reached
        h = self.signed_in(catchup_retry_min=0.3, catchup_messages=30, catchup_max_pages=20)
        m = self.pushed_not_stored(h, "/agent 后面又存了 600 条的那条", after=600)
        wait_until(lambda: m.id in stored(h, self.CHAT), timeout=15, what="the message read again")
        self.assertEqual(h.app.store.runs_for_request(self.CHAT, m.id), [], "history: never acted on")
        self.assertEqual(h.http.starts(), [])
        wait_until(lambda: h.app.store.meta_get("catchup_owed") == "", what="nothing owed any more")

    def test_a_chat_that_fails_again_while_another_is_read_back_is_not_written_off(self):
        # astra c (90da0c7): A and B each owe one, 600 stored after each; the first read back ends just short of both.
        # While the second reads A, B's 602nd is not stored and its 603rd is: B's read back, from the place the round's
        # snapshot kept (below 602), must not write off its gap; its earliest place stays owed, read from the newest
        h = self.signed_in(catchup_retry_min=60.0, catchup_messages=30, catchup_max_pages=20)  # rounds run by hand
        a_chat, b_chat = self.CHAT, "chat_example_dm_b"
        a = self.pushed_not_stored(h, "/agent A 没存下的那条", chat=a_chat, after=600)
        b = self.pushed_not_stored(h, "/agent B 没存下的那条", chat=b_chat, after=600)

        def round_():
            h.app._request_owed(h.app._gen)
            caught_up(h)

        round_()  # 20 pages of 30: each read back ends one short of its place
        self.assertEqual({c: v[3] for c, v in h.app._owed.items()}, {a_chat: a.position + 1, b_chat: b.position + 1})
        self.assertNotIn(a.id, stored(h, a_chat))
        self.assertNotIn(b.id, stored(h, b_chat))

        real_history, real_ingest, late = h.app.backend.history, h.app.ingest, []

        def ingest(msgs, live, *args, **kw):
            if live and any(m.text == "B 602" for m in msgs):
                raise sqlite3.OperationalError("database is locked")
            return real_ingest(msgs, live, *args, **kw)

        def history(chat_id, *args, **kw):
            if chat_id == a_chat and not late:  # while A is read back, before B is
                try:
                    h.world.push(b_chat, "me", "B 602")
                except sqlite3.OperationalError:
                    late.append(h.world.history[b_chat][-1])
                late.append(h.world.push(b_chat, "user_example_b", "B 603"))
            return real_history(chat_id, *args, **kw)

        with patch.object(h.app, "ingest", side_effect=ingest), patch.object(h.app.backend, "history", history), \
                self.assertLogs("openmate", "ERROR"):
            round_()
        self.assertEqual([m.text for m in late], ["B 602", "B 603"])
        self.assertNotIn(late[0].id, stored(h, b_chat))
        self.assertIn(late[1].id, stored(h, b_chat))
        self.assertIn(a.id, stored(h, a_chat))
        kept = json.loads(h.app.store.meta_get("catchup_owed") or "{}")
        self.assertEqual(list(kept), [b_chat], "B still owed, A read back to its place")
        self.assertEqual((kept[b_chat][0], kept[b_chat][3]), (b.position, 0), "its earliest place, from the newest")

        for _ in range(4):  # from the newest (603) 600 back, then on to its place
            if not h.app._owed:
                break
            round_()
        self.assertIn(late[0].id, stored(h, b_chat), "B's 602nd read again")
        self.assertIn(b.id, stored(h, b_chat))
        self.assertEqual(h.app.store.runs_for_request(b_chat, late[0].id), [], "history: never acted on")
        self.assertEqual(h.app.store.meta_get("catchup_owed"), "")

    def test_an_older_gap_merged_in_from_the_store_during_a_read_back_is_not_written_off(self):
        # the same when what the chat owes grows by the store's older gap (a run before), merged in only after the
        # round's snapshot (the store could not be read when it was taken): the read back to the newer place writes
        # nothing off
        h = self.signed_in(catchup_retry_min=60.0, catchup_messages=2)  # rounds run by hand
        old = self.pushed_not_stored(h, "/agent 之前那次运行留下的", after=3)
        new = self.pushed_not_stored(h, "/agent 这次运行的", after=3)
        self.assertEqual(json.loads(h.app.store.meta_get("catchup_owed"))[self.CHAT][0], old.position)
        with h.app.lock:  # as if this run knew only the newer one, the store's older one not merged in yet
            h.app._owed[self.CHAT][0] = new.position
            h.app._owed_synced = -1
        real_get, real_history, real_ingest, locked = h.app.store.meta_get, h.app.backend.history, h.app.ingest, [1]

        def meta_get(key, *args):
            if key == "catchup_owed" and locked:
                raise sqlite3.OperationalError("database is locked")
            return real_get(key, *args)

        def ingest(msgs, live, *args, **kw):
            if live and any(m.text == "另一个会话没存下的" for m in msgs):
                raise sqlite3.OperationalError("database is locked")
            return real_ingest(msgs, live, *args, **kw)

        def history(chat_id, *args, **kw):
            if chat_id == self.CHAT and locked:  # while it is read back: the store readable again, merged in on
                locked.clear()  # another chat's failure
                try:
                    h.world.push("chat_example_dm_b", "me", "另一个会话没存下的")
                except sqlite3.OperationalError:
                    pass
            return real_history(chat_id, *args, **kw)

        with patch.object(h.app.store, "meta_get", meta_get), patch.object(h.app, "ingest", side_effect=ingest), \
                patch.object(h.app.backend, "history", history), self.assertLogs("openmate", "ERROR"):
            h.app._request_owed(h.app._gen)
            caught_up(h)
        self.assertFalse(locked)
        self.assertIn(self.CHAT, h.app._owed, "the older gap merged in is still owed")
        self.assertEqual(h.app._owed[self.CHAT][0], old.position)
        for _ in range(4):
            if not h.app._owed:
                break
            h.app._request_owed(h.app._gen)
            caught_up(h)
        self.assertIn(old.id, stored(h, self.CHAT), "the older one read again")
        self.assertEqual(h.app.store.meta_get("catchup_owed"), "")


TEAM = "chat_example_team"
NOTIFY_SCOPES = ["agents.control", "agents.read", "assistant.ask", "kb.read", "notify"]


class DeepGapTest(unittest.TestCase):
    """A chat read to its page cap on one connection: a direct chat (or one @-ing the user) is read further; the rest
    of any other is owed, read on soon from where the catch-up stopped (12-11: five busy groups' rest never read)."""

    def test_a_gap_of_700_a_direct_chat_is_read_through_and_a_group_owes_the_rest(self):
        h = Harness(self, timing=fast(catchup_pages=30, catchup_budget=5000, catchup_retry_min=0.1))
        h.sign_in()
        dm, group = "chat_example_dm_a", "chat_example_chatter"
        missed = {dm: [], group: []}

        def flood():
            for chat in (dm, group):
                for i in range(700):
                    missed[chat].append(h.world.make(chat, "user_example_a", "断线时的第 %d 条" % i))

        with self.assertLogs("openmate", "INFO") as logs:
            away(h, flood)
            wait_until(lambda: h.app.store.meta_get("catchup_owed") == "", timeout=10, what="nothing owed any more")
        capped = [line for line in logs.output if "history depth limit (pages" in line]
        self.assertEqual(len(capped), 1, "the group only: the direct chat is read through")
        self.assertIn("(pages: 20): the rest is read on as history soon (1 chat(s) owed)", capped[0])
        self.assertTrue(capped[0].startswith("WARNING"))
        for chat in (dm, group):
            ids = set(stored(h, chat))
            self.assertEqual([m.id for m in missed[chat] if m.id not in ids], [], chat)
        self.assertEqual(h.http.starts(), [], "history: nothing acted on")

    def test_a_busy_chat_new_to_the_store_is_owed_down_to_its_cutoff_only(self):
        h = Harness(self, timing=fast(catchup_pages=30, catchup_budget=5000, catchup_retry_min=0.1))
        h.sign_in()
        caught_up(h)
        chat = "chat_example_busy_new"
        made = {"old": [], "new": []}

        def opened():
            h.world.add_chat(Chat(chat, "group", "示例新开的大群", members=200))
            made["old"] += [h.world.make(chat, "user_example_a", "很早以前", ago=6 * 3600) for _ in range(3)]
            made["new"] += [h.world.make(chat, "user_example_a", "断线时的第 %d 条" % i) for i in range(700)]

        with self.assertLogs("openmate", "INFO") as logs:
            away(h, opened)
            wait_until(lambda: h.app.store.meta_get("catchup_owed") == "", timeout=10, what="nothing owed any more")
        self.assertTrue(any("history depth limit (pages: 20)" in line for line in logs.output))
        ids = set(stored(h, chat))
        self.assertEqual([m.id for m in made["new"] if m.id not in ids], [], "every message since the cutoff")
        self.assertEqual([m.id for m in made["old"] if m.id in ids], [], "none before it, as the catch-up keeps none")


class DefaultGapTest(unittest.TestCase):
    """The default paging (five pages a round, five retries a connection): a direct chat's gap of 1000 is read through,
    its rest owed from where the connection's rounds stopped (r17 review: P1-1, astra #3)."""

    def flood(self, h, chat, count):
        made = []

        def down_while():
            made.extend(h.world.make(chat, "user_example_a", "断线时的第 %d 条" % i) for i in range(count))
        return made, down_while

    def test_a_direct_chats_gap_of_1000_is_read_through_with_the_default_paging(self):
        h = Harness(self, timing=fast(catchup_retry_min=0.05, catchup_retry_max=0.1))
        h.sign_in()
        dm = "chat_example_dm_a"
        made, while_down = self.flood(h, dm, 1000)
        with self.assertLogs("openmate", "INFO") as logs:
            away(h, while_down)
            wait_until(lambda: all(h.app.store.message(dm, m.id) for m in made), timeout=20, what="read through")
            wait_until(lambda: h.app.store.meta_get("catchup_owed") == "", what="nothing owed")
        ids = set(stored(h, dm))
        self.assertEqual([m.id for m in made if m.id not in ids], [], "every message of the gap")
        self.assertEqual(debt(h), {}, "no debt read from the newest again")
        self.assertFalse(any("abandoned a chat" in line for line in logs.output))
        self.assertTrue(any("depth limit (this connection's rounds): the rest is read on" in line for line in logs.output))

    def test_a_gap_owed_survives_a_restart_and_is_read_after_it(self):
        h = Harness(self, timing=fast(catchup_retry_min=0.05, catchup_retry_max=0.1))
        h.sign_in()
        dm = "chat_example_dm_a"
        made, while_down = self.flood(h, dm, 1000)
        with patch.object(h.app, "_settle_owed"):  # stopped before the rest is read
            away(h, while_down)
            wait_until(lambda: not h.app._catchup_timer and dm in json.loads(h.app.store.meta_get("catchup_owed") or "{}"),
                       timeout=20, what="the rest owed")
        h2 = h.restart()
        h2.wait_ok()
        wait_until(lambda: h2.app.store.meta_get("catchup_owed") == "", timeout=20, what="read after the restart")
        ids = set(stored(h2, dm))
        self.assertEqual([m.id for m in made if m.id not in ids], [])

    def test_a_catch_up_a_drop_cut_short_owes_what_it_read_part_way(self):
        # astra r17 #3: 901 to read, a drop after its first round, and the next connection's feed says no times (one
        # page a chat): the rest is owed from where the first stopped, never taken as read
        h = Harness(self, timing=fast(catchup_retry_min=60.0))
        h.sign_in()
        dm = "chat_example_dm_a"
        made, while_down = self.flood(h, dm, 901)
        away(h, while_down)
        self.assertIsNotNone(h.app._catchup_timer, "its next round a minute away")
        with h.world.lock:
            h.world.recent_times = False
        h.app.timing.catchup_retry_min = 0.05  # (what is owed is read on in short rounds from here)
        away(h, lambda: None)
        wait_until(lambda: all(h.app.store.message(dm, m.id) for m in made), timeout=20, what="all of it")

    def cut_after_its_first_round(self, h):
        """901 to read in a direct chat; its first round reads 150 and puts its next off (a minute)."""
        dm = "chat_example_dm_a"
        made, while_down = self.flood(h, dm, 901)
        away(h, while_down)
        self.assertIsNotNone(h.app._catchup_timer)
        self.assertEqual(sum(1 for m in made if h.app.store.message(dm, m.id)), 150)
        return dm, made

    def test_a_restart_after_the_first_round_reads_it_all_with_or_without_feed_times(self):
        # astra r17 #3: a restart (not a drop) after the first round, its next due: with the feed's times, and without
        for times in (True, False):
            with self.subTest(times=times):
                h = Harness(self, timing=fast(catchup_retry_min=60.0))
                h.sign_in()
                dm, made = self.cut_after_its_first_round(h)
                with h.world.lock:
                    h.world.recent_times = times
                h2 = h.restart(timing=fast(catchup_retry_min=0.05))
                h2.wait_ok()
                wait_until(lambda: all(h2.app.store.message(dm, m.id) for m in made), timeout=20, what="all 901")

    def test_a_drop_with_the_owed_cap_full_keeps_the_chat_as_a_debt_and_reads_it_all_later(self):
        # astra r17 #4: 500 lost live messages owed already, a drop after the first round, no feed times: the rest
        # cannot be owed (the cap), so it is a debt, and once the others are read it is read through
        from openmate_core import app as app_module

        h = Harness(self, timing=fast(catchup_retry_min=60.0))
        h.sign_in()
        caught_up(h)
        now = time.time()
        full = {"chat_example_lost_%03d" % i: [100 + i, now - 60, now - 1000 + i, 0] for i in range(app_module.OWED_MOST)}
        h.app.store.meta_set("catchup_owed", json.dumps(full))
        h.app._owed, h.app._owed_synced = {}, -1
        with patch.object(h.app, "_settle_owed"):  # (the 500 stay owed meanwhile)
            dm, made = self.cut_after_its_first_round(h)
            with h.world.lock:
                h.world.recent_times = False
            h.app.timing.catchup_retry_min = 0.05
            away(h, lambda: None)
            wait_until(lambda: not h.app._catchup_timer, timeout=20, what="this connection's rounds over")
            self.assertIn(dm, debt(h), "kept as a debt, its rest could not be owed")
        for _ in range(40):  # the 500 read (gone: nothing to read), a round at a time
            h.app._settle_owed()
            if not h.app._owed:
                break
        self.assertEqual(h.app._owed, {})
        away(h, lambda: None)  # the debt read again; its rest owed now
        wait_until(lambda: all(h.app.store.message(dm, m.id) for m in made), timeout=20, what="all 901")

    def test_a_gap_not_written_down_as_owed_is_not_taken_as_read(self):
        # astra #4: the rest of a busy group could not be written down (the store locked a moment): the catch-up keeps
        # it as a debt, so a restart right after still reads it
        h = Harness(self, timing=fast(catchup_retries=0))
        h.sign_in()
        group = "chat_example_chatter"
        made, while_down = self.flood(h, group, 700)
        real = h.app.store.meta_set

        def meta_set(key, value):
            if key == "catchup_owed":
                raise sqlite3.OperationalError("database is locked")
            return real(key, value)

        with patch.object(h.app.store, "meta_set", side_effect=meta_set), patch.object(h.app, "_settle_owed"):
            away(h, while_down)
        self.assertIn(group, debt(h), "not taken as read")
        h2 = h.restart()
        h2.wait_ok()
        wait_until(lambda: h2.app.store.meta_get("catchup_owed") == "" and all(
            h2.app.store.message(group, m.id) for m in made), timeout=20, what="read after the restart")


class OwedMergeTest(unittest.TestCase):
    """What a chat owes, merged and capped (astra #5, #9)."""

    def setUp(self):
        self.h = Harness(self)
        self.h.sign_in()
        caught_up(self.h)
        soon = patch.object(self.h.app, "_owed_soon")  # nothing read here: only what is owed
        soon.start()
        self.addCleanup(soon.stop)

    def test_a_gap_keeps_its_floor_when_another_read_back_comes_in(self):
        from openmate_core import app as app_module

        app, epoch, now = self.h.app, self.h.app.account_epoch(), time.time()
        floor = now - 3600
        for first, second in ((dict(pos=970, at=now - 60, start=1000, kind=app_module.OWED_PAGE),
                               dict(pos=1, at=floor, start=400, floor=floor, kind=app_module.OWED_GAP)),
                              (dict(pos=1, at=floor, start=400, floor=floor, kind=app_module.OWED_GAP),
                               dict(pos=1200, at=now - 30))):  # a live message lost after the gap was owed
            chat = "chat_example_owes_%d" % first["pos"]
            app._owe_at(chat, first.pop("pos"), first.pop("at"), epoch, **first)
            app._owe_at(chat, second.pop("pos"), second.pop("at"), epoch, **second)
            with self.subTest(chat=chat):
                self.assertEqual(app._owed[chat][0], 1)
                self.assertEqual(app._owed[chat][5], floor, "the gap's floor is never lifted")
                self.assertEqual(json.loads(app.store.meta_get("catchup_owed"))[chat][4], floor)
        for at in (floor - 600, 0.0):  # a live message lost before the gap's floor, or with no time known…
            lost = "chat_example_owes_at_%d" % int(at)
            app._owe_at(lost, 50, at, epoch)
            app._owe_at(lost, 1, floor, epoch, start=400, floor=floor, kind=app_module.OWED_GAP)
            with self.subTest(at=at):
                self.assertEqual(app._owed[lost][5], floor, "the floor is never lifted")
                self.assertEqual(app._owed[lost][7], 50, "…and the lost one is read to by its place")
                self.assertEqual(json.loads(app.store.meta_get("catchup_owed"))[lost][4:7], [floor, 0, 50])

    def test_a_lost_message_with_no_time_reads_no_history_past_the_floor(self):
        from openmate_core import app as app_module

        h, app = self.h, self.h.app
        group = "chat_example_chatter"
        old = [h.world.make(group, "user_example_a", "十天前的第 %d 条" % i, ago=10 * 86400) for i in range(120)]
        recent = [h.world.make(group, "user_example_a", "最近的第 %d 条" % i, ago=600 - i) for i in range(90)]
        floor, epoch = time.time() - 3600, app.account_epoch()
        app._owe_at(group, 1, floor, epoch, start=0, floor=floor, kind=app_module.OWED_GAP)
        app._owe_at(group, recent[40].position, 0.0, epoch)  # a live message lost, its time not known
        for _ in range(10):
            app._settle_owed()
            if not app._owed:
                break
        self.assertEqual(app._owed, {})
        self.assertTrue(all(app.store.message(group, m.id) for m in recent), "the gap and the lost one read")
        self.assertEqual([m.id for m in old if app.store.message(group, m.id)], [], "nothing from before the floor")

    def test_the_cap_holds_after_the_stores_are_merged_and_a_page_before_goes_first(self):
        from openmate_core import app as app_module

        app, epoch, now = self.h.app, self.h.app.account_epoch(), time.time()
        kept = {"chat_example_lost_%03d" % i: [100 + i, now - 60, now - 1000 + i, 0] for i in range(app_module.OWED_MOST - 1)}
        kept["chat_example_page"] = [10, now - 60, now, 40, 0, app_module.OWED_PAGE]
        app.store.meta_set("catchup_owed", json.dumps(kept))
        app._owed, app._owed_synced = {}, -1  # (the run before's, not merged yet)
        app._owe_at("chat_example_new_lost", 7, now, epoch)
        owed = json.loads(app.store.meta_get("catchup_owed"))
        self.assertEqual(len(owed), app_module.OWED_MOST)
        self.assertNotIn("chat_example_page", owed, "a page before goes first")
        self.assertIn("chat_example_new_lost", owed)
        self.assertIn("chat_example_lost_000", owed, "a lost live message is kept over it")


    def test_a_gap_dropped_when_the_stores_are_merged_is_not_said_to_be_kept(self):
        from openmate_core import app as app_module

        app, epoch, now = self.h.app, self.h.app.account_epoch(), time.time()
        kept = {"chat_example_lost_%03d" % i: [100 + i, now - 60, now - 1000 + i, 0] for i in range(app_module.OWED_MOST)}
        app.store.meta_set("catchup_owed", json.dumps(kept))
        app._owed, app._owed_synced = {}, -1  # (the run before's 500, not merged yet)
        n, written = app._owe_at("chat_example_gap", 1, now - 3600, epoch, start=400, floor=now - 3600,
                                 kind=app_module.OWED_GAP)
        self.assertEqual((n, written), (None, False), "dropped at the cap: not owed, so the catch-up keeps its debt")
        self.assertNotIn("chat_example_gap", json.loads(app.store.meta_get("catchup_owed")))


class OwedRoundTest(unittest.TestCase):
    def test_failed_reads_count_against_the_rounds_requests_and_a_page_takes_what_is_left(self):
        h = Harness(self, timing=fast(catchup_budget=45, catchup_messages=30, catchup_retry_min=60.0))
        h.sign_in()
        caught_up(h)
        epoch = h.app.account_epoch()
        with patch.object(h.app, "_owed_soon"):
            for i in range(10):
                h.app._owe_at("chat_example_failing_%d" % i, 1, 0.0, epoch)
        calls = []
        with patch.object(h.app.backend, "history", side_effect=lambda c, b, n: calls.append(n) or (_ for _ in ()).throw(
                BackendError("网络不通", "unreachable"))):
            h.app._settle_owed()
        self.assertEqual(len(calls), 2, "45 messages a round: two requests, failed or not (%s)" % calls)
        for i in range(10):
            h.app._owed.pop("chat_example_failing_%d" % i, None)
        group = "chat_example_chatter"
        for i in range(90):
            h.world.make(group, "user_example_a", "欠着的第 %d 条" % i)
        with patch.object(h.app, "_owed_soon"):
            h.app._owe_at(group, 1, 0.0, epoch)
        h.world.history_calls.clear()
        h.app._settle_owed()
        self.assertEqual([n for _, _, n in reads_of(h, group)], [30, 15], "the second page takes what is left")

    def test_a_round_reads_within_its_budget_and_a_gone_chat_is_owed_no_more(self):
        h = Harness(self, timing=fast(catchup_budget=60, catchup_messages=30, catchup_retry_min=60.0))
        h.sign_in()
        caught_up(h)
        for chat in ("chat_example_team", "chat_example_chatter", "chat_example_dm_b"):
            for i in range(90):
                h.world.make(chat, "user_example_a", "欠着的第 %d 条" % i)
        epoch = h.app.account_epoch()
        with patch.object(h.app, "_owed_soon"):
            for chat in ("chat_example_team", "chat_example_chatter", "chat_example_dm_b"):
                h.app._owe_at(chat, 1, 0.0, epoch)
            h.app._owe_at("chat_example_gone", 1, 0.0, epoch)
        h.world.history_calls.clear()
        h.app._settle_owed()
        self.assertLessEqual(len(h.world.history_calls), 3, "60 messages a round: two pages, and what overshoots")
        real = h.app.backend.history

        def history(chat_id, before, limit):
            if chat_id == "chat_example_gone":
                raise BackendError("没有这个会话", "not_found")
            return real(chat_id, before, limit)

        with patch.object(h.app.backend, "history", side_effect=history):
            for _ in range(20):
                h.app._settle_owed()
                if not h.app._owed:
                    break
        self.assertEqual(h.app._owed, {}, "read through over rounds; the gone chat owed no more")


class NewChatTest(unittest.TestCase):
    def test_a_chat_new_to_the_store_has_the_page_before_its_first_live_message_read(self):
        h = Harness(self, config={"agent": True}, timing=fast(catchup_retry_min=0.1))
        h.sign_in()
        caught_up(h)
        chat = h.world.add_chat(Chat("chat_example_joined", "group", "示例刚进的群", members=4))
        h.app.store.autoreply_set(chat.id, True)
        before = h.world.make(chat.id, "user_example_b", "@示例用户 你进群前我就 @ 了你", at_me=True)
        h.world.push(chat.id, "user_example_c", "欢迎新同学")
        wait_until(lambda: h.app.store.message(chat.id, before.id) is not None, timeout=5, what="the @ before it")
        self.assertTrue(h.app.store.message(chat.id, before.id)["from_history"])
        self.assertEqual(h.app.store.runs_for_request(chat.id, before.id), [], "history: never answered")
        wait_until(lambda: h.app.store.meta_get("catchup_owed") == "", what="nothing owed any more")
        h.world.history_calls.clear()
        h.world.push(chat.id, "user_example_c", "第二条")
        h.world.push("chat_example_chatter", "user_example_c", "一个早有消息的群")
        wait_until(lambda: len(stored(h, chat.id)) == 3, what="the second")
        caught_up(h)
        self.assertEqual(h.world.history_calls, [], "a chat the store has: nothing read")


class TailSweepTest(unittest.TestCase):
    """While the link is up, the feed's top against the store: what no push brought (most top-level cards) is read as
    history within a sweep."""

    def test_a_card_no_push_brought_is_read_as_history_within_a_sweep(self):
        h = Harness(self, config={"agent": True}, timing=fast(tail_sweep=0.2))
        h.sign_in()
        caught_up(h)
        h.app.store.autoreply_set(TEAM, True)
        card = h.world.make(TEAM, "bot_example_notice", "@示例用户 今天的构建卡片", at_me=True, type="CARD")
        with self.assertLogs("openmate", "INFO") as logs:
            wait_until(lambda: h.app.store.message(TEAM, card.id) is not None, timeout=5, what="the sweep")
        self.assertTrue(h.app.store.message(TEAM, card.id)["from_history"])
        self.assertEqual(h.app.store.runs_for_request(TEAM, card.id), [], "history: nothing acted on")
        self.assertEqual(h.http.starts(), [])
        self.assertTrue(any("tail sweep: 1 message(s) the live link did not bring" in line for line in logs.output))

    def test_a_position_read_for_is_not_read_for_again(self):
        h = Harness(self, timing=fast(tail_sweep=0.1))
        h.sign_in()
        caught_up(h)
        reads = []
        real = h.app.backend.history

        def history(chat_id, before, limit):
            reads.append(chat_id)
            return [] if chat_id == TEAM else real(chat_id, before, limit)  # the service gives nothing back

        with patch.object(h.app.backend, "history", side_effect=history):
            h.world.make(TEAM, "user_example_b", "@示例用户 读不回来的那条", at_me=True)
            wait_until(lambda: TEAM in reads, timeout=5, what="the first sweep's read")
            n = len(h.world.recent_page_calls)
            wait_until(lambda: len(h.world.recent_page_calls) >= n + 3, timeout=5, what="three sweeps more")
        self.assertEqual(reads.count(TEAM), 1, "the same position is not read for again")
        self.assertEqual(reads, [TEAM], "chats whose newest the store has are not read at all")

    def test_a_chat_that_cannot_be_read_holds_up_no_other_and_waits(self):
        h = Harness(self, timing=fast(tail_sweep=0.1))
        h.sign_in()
        caught_up(h)
        dm = "chat_example_dm_a"
        stuck = h.world.make(TEAM, "bot_example_notice", "@示例用户 读不出来的会话里的卡片", at_me=True, type="CARD")
        card = h.world.make(dm, "user_example_a", "另一个会话里没推送的消息")
        h.world.make(TEAM, "bot_example_notice", "这个会话更新得更晚", type="CARD")
        reads = []
        real = h.app.backend.history

        def history(chat_id, before, limit):
            reads.append(chat_id)
            if chat_id == TEAM:
                raise BackendError("网络不通", "unreachable")
            return real(chat_id, before, limit)

        with patch.object(h.app.backend, "history", side_effect=history):
            wait_until(lambda: h.app.store.message(dm, card.id) is not None, timeout=5, what="the other chat read")
            n = len(h.world.recent_page_calls)
            wait_until(lambda: len(h.world.recent_page_calls) >= n + 5, timeout=5, what="five sweeps more")
        self.assertEqual(reads.count(TEAM), 1, "the chat that failed waits its turn (%s)" % reads)
        self.assertIsNone(h.app.store.message(TEAM, stuck.id))

    def test_a_read_whose_messages_were_not_stored_is_read_again(self):
        h = Harness(self, timing=fast(tail_sweep=0.1))
        h.sign_in()
        caught_up(h)
        card = h.world.make(TEAM, "bot_example_notice", "@示例用户 卡片", at_me=True, type="CARD")
        real, failed = h.app.ingest, []

        def ingest(msgs, live, *a, **kw):
            if not live and not failed and any(m.id == card.id for m in msgs):
                failed.append(1)
                raise sqlite3.OperationalError("database is locked")
            return real(msgs, live, *a, **kw)

        with patch.object(h.app, "ingest", side_effect=ingest):
            wait_until(lambda: h.app.store.message(TEAM, card.id) is not None, timeout=5, what="stored at a later sweep")
        self.assertEqual(failed, [1])

    def test_a_thread_reply_taking_the_newest_position_hides_no_card(self):
        h = Harness(self, timing=fast(tail_sweep=0.1))
        h.sign_in()
        caught_up(h)
        root = h.world.history[TEAM][-2]
        card = h.world.make(TEAM, "bot_example_notice", "@示例用户 顶层卡片", at_me=True, type="CARD")
        # a reply in a thread, pushed and stored with the main stream's newest position (as Feishu's reading gives one
        # with no main-stream position of its own): the store's newest is the service's
        reply = Message("msg_example_borrowed", TEAM, card.position, sender_id="user_example_a", text="话题里回一句",
                        at=time.time(), root_id=root.id, thread_id=root.id)
        h.app.store.add_messages([reply], from_history=False)
        wait_until(lambda: h.app.store.message(TEAM, card.id) is not None, timeout=5, what="the card read all the same")

    def test_a_second_page_that_fails_once_leaves_nothing_behind(self):
        for broken in ("read", "store"):
            with self.subTest(broken=broken):
                h = Harness(self, timing=fast(tail_sweep=0.1))
                h.sign_in()
                caught_up(h)
                group = "chat_example_chatter"
                missed = [h.world.make(group, "user_example_c", "没推送的第 %d 条" % i) for i in range(70)]
                real_history, real_ingest, failed = h.app.backend.history, h.app.ingest, []

                def history(chat_id, before, limit):
                    if broken == "read" and chat_id == group and before is not None and not failed:
                        failed.append(1)
                        raise BackendError("网络不通", "unreachable")
                    return real_history(chat_id, before, limit)

                def ingest(msgs, live, *a, **kw):
                    if broken == "store" and not live and len(msgs) > 30 and not failed:
                        failed.append(1)
                        raise sqlite3.OperationalError("database is locked")
                    return real_ingest(msgs, live, *a, **kw)

                with patch.object(h.app.backend, "history", side_effect=history), \
                        patch.object(h.app, "ingest", side_effect=ingest), \
                        patch("openmate_core.app.TAIL_SWEEP_WAIT", 0.0):  # (its wait after the failure: none here)
                    wait_until(lambda: failed and all(h.app.store.message(group, m.id) for m in missed), timeout=5,
                               what="all seventy at a later sweep")

    def test_a_chat_further_behind_than_three_pages_owes_the_rest(self):
        h = Harness(self, timing=fast(tail_sweep=0.1, catchup_retry_min=0.05))
        h.sign_in()
        caught_up(h)
        group = "chat_example_chatter"
        missed = [h.world.make(group, "user_example_c", "没推送的第 %d 条" % i) for i in range(130)]
        wait_until(lambda: all(h.app.store.message(group, m.id) for m in missed), timeout=10, what="all of them")

    def test_a_chat_that_missed_more_than_a_page_is_read_back_to_what_was_stored(self):
        h = Harness(self, timing=fast(tail_sweep=0.1))
        h.sign_in()
        caught_up(h)
        missed = [h.world.make("chat_example_chatter", "user_example_c", "没推送的第 %d 条" % i) for i in range(70)]
        wait_until(lambda: all(h.app.store.message("chat_example_chatter", m.id) for m in missed), timeout=5,
                   what="all seventy read")

    def test_no_sweep_while_the_link_is_down_or_a_catch_up_runs(self):
        h = Harness(self)  # (tail_sweep 300: only the sweeps called here)
        h.sign_in()
        caught_up(h)
        card = h.world.make(TEAM, "bot_example_notice", "@示例用户 卡片", at_me=True, type="CARD")
        n = len(h.world.recent_page_calls)
        with h.app.lock:
            h.app._catchup_running = True
        try:
            h.app._tail_sweep(h.app._gen)
        finally:
            with h.app.lock:
                h.app._catchup_running = False
        self.assertEqual(len(h.world.recent_page_calls), n, "not while a catch-up runs")
        down(h)
        h.app._tail_sweep(h.app._gen)
        self.assertEqual(len(h.world.recent_page_calls), n, "not while the link is down")
        self.assertIsNone(h.app.store.message(TEAM, card.id))
        h.world.listen_error = None
        h.wait_ok()
        caught_up(h)
        h.app._tail_sweep(h.app._gen)
        self.assertEqual(len(h.world.recent_page_calls), n + 2, "the catch-up's page, then the sweep's")


class MissedAtTest(unittest.TestCase):
    """@s a catch-up read in too late for 自动代答: told once (P1), an hour apart at most."""

    def setUp(self):
        self.h = h = Harness(self, config={"agent": True}, scopes=NOTIFY_SCOPES)
        h.sign_in()
        caught_up(h)
        h.app.store.autoreply_set(TEAM, True)
        h.app.store.set_people_kinds({"user_example_b": "user", "user_example_c": "user", "bot_example_notice": "bot"})

    def notices(self):
        with self.h.http.lock:
            return [r["body"] for r in self.h.http.requests
                    if r["path"] == "/api/v1/notify" and str(r["body"].get("id", "")).startswith("openmate-missed-at-")]

    def test_ats_brought_too_late_are_told_once(self):
        h = self.h

        def asleep():
            h.world.make(TEAM, "user_example_b", "@示例用户 第一个问题", at_me=True, ago=1500)
            h.world.make(TEAM, "bot_example_notice", "@示例用户 构建卡片", at_me=True, ago=1400)  # a bot's
            h.world.make(TEAM, "user_example_b", "@示例用户 第二个问题", at_me=True, ago=1300)
            h.world.make("chat_example_chatter", "user_example_c", "@示例用户 没开代答的群", at_me=True, ago=1200)
            h.world.make(TEAM, "user_example_c", "@示例用户 刚刚的", at_me=True, ago=60)  # said while down: counted

        away(h, asleep)
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]["push_level"], "P1")
        self.assertIn("有 3 条 @ 没有自动代答", notices[0]["title"])
        self.assertIn("开了自动代答的 1 个群里有 3 条", notices[0]["body"])
        away(h, lambda: h.world.make(TEAM, "user_example_b", "@示例用户 又一个", at_me=True, ago=1300))
        self.assertEqual(len(self.notices()), 1, "an hour apart at most")

    def test_an_at_the_user_spoke_after_is_not_counted(self):
        h = self.h

        def asleep():
            h.world.make(TEAM, "user_example_b", "@示例用户 这个问题", at_me=True, ago=1500)
            h.world.make(TEAM, "me", "我来看", ago=1000)

        away(h, asleep)
        self.assertEqual(self.notices(), [])

    def test_an_at_said_during_a_short_outage_is_told(self):
        h = self.h
        away(h, lambda: h.world.make(TEAM, "user_example_b", "@示例用户 断线一分钟里的问题", at_me=True, ago=60))
        notices = self.notices()
        self.assertEqual(len(notices), 1)
        self.assertIn("有 1 条 @ 没有自动代答", notices[0]["title"])

    def test_an_at_said_after_the_catch_up_began_whose_push_comes_later_is_answered_not_told(self):
        h = self.h
        later = []
        # said just after the link came back (its time after the catch-up's start): the catch-up reads it first
        away(h, lambda: later.append(h.world.make(TEAM, "user_example_b", "@示例用户 刚连上时的问题", at_me=True,
                                                  ago=-30)))
        self.assertIsNotNone(h.app.store.message(TEAM, later[0].id))
        with h.world.lock:
            listener = h.world.listener
        listener(later[0])  # its push, after
        running(h, later[0])
        self.assertEqual(self.notices(), [])

    def test_ats_of_a_catch_up_cut_short_are_told_by_the_one_that_reads_through(self):
        h = Harness(self, config={"agent": True}, scopes=NOTIFY_SCOPES, timing=fast(catchup_pages=1, catchup_retry_min=60.0))
        h.sign_in()
        caught_up(h)
        h.app.store.autoreply_set(TEAM, True)
        h.app.store.set_people_kinds({"user_example_b": "user"})

        def busy():
            for i in range(60):
                h.world.make(TEAM, "user_example_a", "刷屏第 %d 条" % i, ago=900 - i)
            h.world.make(TEAM, "user_example_b", "@示例用户 刷屏里的问题", at_me=True, ago=600)

        away(h, busy)  # its first round reads one page, the @ among it; the next round is a minute away
        self.assertIsNotNone(h.app._catchup_timer)
        h.app.timing.catchup_pages = 10
        away(h, lambda: None)  # cut short by a reconnect; the next catch-up reads through (the @ stored already)
        self.h = h
        self.assertEqual(len(self.notices()), 1)

    def test_a_sender_the_store_does_not_know_is_asked_of_the_service(self):
        h = self.h
        h.world.people["user_example_d"] = "示例同事丁"
        with patch.object(h.app.people, "ask_unknown"):  # (nothing learned while the messages come in)
            away(h, lambda: h.world.make(TEAM, "user_example_d", "@示例用户 新同事的问题", at_me=True, ago=300))
        self.assertEqual(len(self.notices()), 1)

    def test_an_at_in_a_gaps_rest_read_back_later_is_told(self):
        h = Harness(self, config={"agent": True}, scopes=NOTIFY_SCOPES, timing=fast(catchup_retry_min=0.05))
        h.sign_in()
        caught_up(h)
        group = "chat_example_chatter"
        h.app.store.autoreply_set(group, True)
        h.app.store.set_people_kinds({"user_example_c": "user"})

        def busy():
            h.world.make(group, "user_example_c", "@示例用户 很早就问的", at_me=True, ago=3000)
            for i in range(700):
                h.world.make(group, "user_example_a", "刷屏第 %d 条" % i, ago=2000 - i)

        away(h, busy)
        self.h = h
        wait_until(lambda: self.notices(), timeout=10, what="the notice")
        self.assertIn("有 1 条 @ 没有自动代答", self.notices()[0]["title"])

    def test_an_at_in_a_gap_merged_with_a_lost_live_message_is_still_told(self):
        # astra r17 #8: a gap's read back merged with a live message the store did not take is still a gap's
        from openmate_core import app as app_module

        h = self.h
        group = "chat_example_chatter"
        h.app.store.autoreply_set(group, True)
        h.app.store.set_people_kinds({"user_example_c": "user"})
        early = h.world.make(group, "user_example_c", "@示例用户 很早就问的", at_me=True, ago=2000)
        busy = [h.world.make(group, "user_example_a", "刷屏第 %d 条" % i, ago=1900 - i) for i in range(80)]
        epoch, floor = h.app.account_epoch(), time.time() - 3 * 86400
        with patch.object(h.app, "_owed_soon"):
            h.app._owe_at(group, 1, floor, epoch, start=busy[40].position, floor=floor, kind=app_module.OWED_GAP)
            h.app._owe_at(group, busy[-1].position, busy[-1].at, epoch)  # a live message not stored, meanwhile
            self.assertEqual(h.app._owed[group][6], app_module.OWED_LIVE, "kept as long as a lost live message")
            for _ in range(5):
                h.app._settle_owed()
        self.assertIsNotNone(h.app.store.message(group, early.id))
        h.app._missed_flush()
        self.assertEqual(len(self.notices()), 1)

    def test_a_notice_not_delivered_costs_no_hour_and_each_batch_has_its_own_id(self):
        h = self.h
        h.http.notify_answers = [(503, {"error": "offline", "code": "manager_offline"}),
                                 (200, {"sent": False, "reason": "no_device"})]
        away(h, lambda: h.world.make(TEAM, "user_example_b", "@示例用户 第一批", at_me=True, ago=300))
        first = self.notices()
        self.assertEqual(len(first), 1)
        for _ in range(2):  # its waits over: tried again, the same batch
            doc = json.loads(h.app.store.meta_get("missed_ats"))
            self.assertTrue(doc["items"], "kept to try again")
            doc["retry_at"] = 0
            h.app.store.meta_set("missed_ats", json.dumps(doc))
            h.app._missed_flush()
        notices = self.notices()
        self.assertEqual(len(notices), 3)
        self.assertEqual(len({n["id"] for n in notices}), 1, "one batch, one id")
        away(h, lambda: h.world.make(TEAM, "user_example_b", "@示例用户 第二批", at_me=True, ago=300))
        self.assertEqual(len(self.notices()), 3, "an hour after the last delivered one")
        doc = json.loads(h.app.store.meta_get("missed_ats"))
        doc["last_sent"] = 0
        h.app.store.meta_set("missed_ats", json.dumps(doc))
        h.app._missed_flush()
        notices = self.notices()
        self.assertEqual(len(notices), 4)
        self.assertNotEqual(notices[3]["id"], notices[0]["id"], "the next batch, another id")

    def test_without_the_notify_scope_nothing_is_sent(self):
        h = Harness(self, config={"agent": True})
        h.sign_in()
        caught_up(h)
        h.app.store.autoreply_set(TEAM, True)
        h.app.store.set_people_kinds({"user_example_b": "user"})
        with self.assertLogs("openmate", "INFO") as logs:
            away(h, lambda: h.world.make(TEAM, "user_example_b", "@示例用户 问题", at_me=True, ago=1500))
        with h.http.lock:
            self.assertFalse([r for r in h.http.requests if r["path"] == "/api/v1/notify"])
        self.assertTrue(any("自动代答 never saw: not told (no notify permission)" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
