"""Regression tests for page read models, disk scope, and rendering diagnostics."""

import datetime as dt
import os
import stat
import tempfile
import threading
import time
import types
import unittest
from queue import Queue
from unittest.mock import patch

import _runtmp  # noqa: F401 (keeps temporary files in the test run directory)
import harness  # noqa: F401 (puts core on the path)
from openmate_core.backend import Chat, Message
from openmate_core.people import People
from openmate_core.store import Store
from openmate_core import ui


class StoreCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "cache.db")
        self.store = self.open_store()

    def open_store(self):
        store = Store(self.path)
        self.addCleanup(store.close)
        return store

    def test_default_transaction_write_invalidates_cached_needs(self):
        self.store.upsert_chat(Chat("dm", "dm", "旧会话名", peer_id="person"))
        self.store.add_messages([Message("dm-1", "dm", 1, sender_id="person", text="在吗？", at=time.time())], False)
        app = types.SimpleNamespace(store=self.store, tz=dt.timezone.utc, me_name=lambda: "我",
                                    timing=types.SimpleNamespace(inbox_window=86400, inbox_most=200))
        page = ui.ChatsToday(app)
        self.assertEqual([t["title"] for t in page.needs()], ["旧会话名"])
        before = self.store.changes
        self.store._tx(lambda db: db.execute("UPDATE chats SET name = '新会话名' WHERE id = 'dm'"))
        self.assertEqual(self.store.changes, before + 1)
        self.assertEqual([t["title"] for t in page.needs()], ["新会话名"])

        now = time.time()
        before = self.store.changes
        self.store._tx(lambda db: db.execute("UPDATE chats SET name = '无匹配行' WHERE id = 'missing'"))
        self.store.save_snapshot("fixture", now, ["cached"], self.store.snapshot_scope, lambda: True)
        self.assertEqual(self.store.snapshot("fixture"), (now, ["cached"]))
        self.store.drop_snapshot("fixture")
        self.assertIsNone(self.store.snapshot("fixture"))
        self.store.quota_backfill()
        self.store.quota_add("dm", "auto", now)
        self.assertTrue(self.store.seen_add("fixture", now))
        self.store.seen_prune(now + 1)
        self.assertTrue(self.store.channel_msg_put("dm", "m1", "in", now=now))
        self.assertTrue(self.store.send_claim("fixture", "reply", now))
        self.assertEqual(self.store.changes, before)

    def test_wal_reads_during_long_transaction_and_private_files(self):
        self.store.meta_set("key", "committed")
        started, release, read_done = threading.Event(), threading.Event(), threading.Event()
        result = []

        def write(db):
            db.execute("UPDATE meta SET value='uncommitted' WHERE key='key'")
            started.set()
            release.wait(5)

        def read():
            result.append(self.store.meta_get("key"))
            read_done.set()

        writer = threading.Thread(target=lambda: self.store._tx(write))
        reader = threading.Thread(target=read)
        writer.start()
        try:
            self.assertTrue(started.wait(2))
            reader.start()
            self.assertTrue(read_done.wait(1), "a reader may not wait for the writer to commit")
            self.assertEqual(result, ["committed"])
            for suffix in ("", "-wal", "-shm"):
                self.assertEqual(stat.S_IMODE(os.stat(self.path + suffix).st_mode), 0o600)
        finally:
            release.set()
            writer.join(5)
            if reader.ident is not None:
                reader.join(5)
        self.assertEqual(self.store.meta_get("key"), "uncommitted")
        self.assertEqual(self.store._db.execute("PRAGMA synchronous").fetchone()[0], 1)

    def test_snapshot_reopens_with_age_and_rejects_oversize(self):
        later = []
        self.store.wipe_account_data("first")
        f = ui.Fresh(lambda: {"rows": [1, 2]}, 30, 600, clock=lambda: 1000, spawn=lambda run: run(),
                     persist=(self.store, "fixture"))
        self.assertEqual(f.get(0), {"rows": [1, 2]})
        too_big = ui.Fresh(lambda: "例" * 360000, 30, 600, spawn=lambda run: run(),
                           persist=(self.store, "oversize"))
        self.assertTrue(too_big.get(0))
        self.assertIsNone(self.store.snapshot("oversize"))
        self.store.close()
        store = self.open_store()
        f = ui.Fresh(lambda: {"rows": [3]}, 30, 600, clock=lambda: 1120, spawn=later.append,
                     persist=(store, "fixture"))
        self.assertEqual(f.get(0), {"rows": [1, 2]})
        self.assertEqual(f.age(), 120)
        view = ui.snapshot_notice({"sections": [{"items": []}]}, ("", f))
        self.assertEqual(view["refresh_after"], 5)
        self.assertIn("2 分钟前的数据，正在更新", str(view))
        self.assertEqual(len(later), 1)
        later.pop()()
        self.assertEqual(f.get(0), {"rows": [3]})
        self.assertIsNone(f.stale_age())

    def test_account_wipe_rejects_memory_disk_and_inflight_snapshots(self):
        self.store.wipe_account_data("first")
        now = [1000.0]
        f = ui.Fresh(lambda: "first", 30, 600, clock=lambda: now[0], spawn=lambda run: run(),
                     persist=(self.store, "fixture"))
        self.assertEqual(f.get(0), "first")
        now[0] += 60

        def read():
            self.store.wipe_account_data("second")  # switch after the read started
            return "result from first"

        f.read = read
        with self.assertRaises(ui.NotYet):
            f.get(0)
        self.assertIsNone(f.peek())
        self.assertIsNone(self.store.snapshot("fixture"))
        f.read = lambda: "second"
        self.assertEqual(f.get(0), "second")

    def test_snapshot_owner_rejects_rows_left_by_an_older_release(self):
        self.store.wipe_account_data("first")
        f = ui.Fresh(lambda: ["first"], 30, 600, spawn=lambda run: run(), persist=(self.store, "fixture"))
        self.assertEqual(f.get(0), ["first"])
        self.store.meta_set("account_id", "second")  # simulate a release which never clears snapshots
        self.store.close()
        store = self.open_store()
        second = ui.Fresh(lambda: ["second"], 30, 600, spawn=lambda run: run(), persist=(store, "fixture"))
        self.assertIsNone(second.peek())
        self.assertEqual(second.get(0), ["second"])

    def test_needs_batches_and_reuses_reads_until_committed_changes(self):
        now = time.time()
        self.store.upsert_chat(Chat("dm", "dm", "fixture", peer_id="person"))
        msgs = [Message("dm-1", "dm", 1, sender_id="person", text="在吗？", at=now)]
        for i in range(20):
            cid = "group-%d" % i
            self.store.upsert_chat(Chat(cid, "group", cid))
            msgs.extend(Message(str(j), cid, j, sender_id="member", text="请确认", at=now, at_me=j == 1)
                        for j in range(1, 64))
        self.store.add_messages(msgs, False)
        app = types.SimpleNamespace(store=self.store, tz=dt.timezone.utc, me_name=lambda: "我", backend=None,
                                    timing=types.SimpleNamespace(inbox_window=86400, inbox_most=200),
                                    platform=types.SimpleNamespace(name="fixture"))
        app.people = People(app)
        one, two = ui.ChatsToday(app), ui.ChatsToday(app)
        with patch.object(self.store, "_all", wraps=self.store._all) as queries:
            self.assertEqual(len(one.needs()), 21)
            self.assertEqual({t["_version"] for t in one.needs() if t["kind"] == "mention"}, {"1"})
            self.assertLessEqual(queries.call_count, 6)
            queries.reset_mock()
            self.assertEqual(two.needs(), one.needs())
            self.assertEqual(queries.call_count, 0)

            writes = [
                (lambda: self.store.add_messages([Message("dm-2", "dm", 2, text="补充？", at=now)], False), 21),
                (lambda: self.store.dismiss("chat:dm", "dm-2"), 20),
                (lambda: self.store.set_people_kinds({"member": "bot"}), 0),
                (lambda: self.store.set_mute("group-0", "muted"), 0),
                (lambda: self.store.set_avatar("group-0", "synthetic"), 0),
            ]
            for write, expected in writes:
                with self.subTest(write=write):
                    before = self.store.changes
                    write()
                    self.assertEqual(self.store.changes, before + 1)
                    queries.reset_mock()
                    self.assertEqual(len(two.needs()), expected)
                    self.assertGreater(queries.call_count, 0)
                    queries.reset_mock()
                    self.assertEqual(one.needs(), two.needs())
                    self.assertEqual(queries.call_count, 0)


class RenderDiagnosticsTest(unittest.TestCase):
    def test_watchdog_dumps_a_blocked_render_once_and_limits_an_hour(self):
        started, release = threading.Event(), threading.Event()
        checked = Queue()
        offset = [0.0]
        watchdog = ui.RenderWatchdog(delay=0.02, clock=lambda: time.monotonic() + offset[0])
        self.addCleanup(watchdog.close)
        page = ui.UI(types.SimpleNamespace())
        page._watchdog = watchdog
        page._render_stats = types.SimpleNamespace(record=lambda *_: None)

        def blocked_render(params):
            fixture_value = "should not be in a stack dump"
            started.set()
            release.wait(3)
            return {"title": fixture_value}

        page.pages["blocked"] = types.SimpleNamespace(render=blocked_render)
        dump = watchdog._dump

        def capture(contribution):
            dump(contribution)
            checked.put(contribution)

        with self.assertLogs("openmate.ui", "WARNING") as logs, patch.object(watchdog, "_dump", side_effect=capture):
            thread = threading.Thread(target=lambda: page.render({"contribution": "blocked"}))
            thread.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(checked.get(timeout=1), "blocked")
                self.assertEqual(len(logs.output), 1)
                self.assertIn("in blocked_render", logs.output[0])
                self.assertNotIn("should not be in a stack dump", logs.output[0])
                others = ["fixture-%d" % n for n in range(5)]
                for name in others:
                    watchdog.start(name)
                self.assertEqual([checked.get(timeout=1) for _ in others], others)
                self.assertEqual(len(logs.output), 3)
                self.assertEqual(sum("ui.render blocked watchdog" in line for line in logs.output), 1)
                offset[0] += 3600
                watchdog.start("next-hour")
                self.assertEqual(checked.get(timeout=1), "next-hour")
                self.assertEqual(len(logs.output), 4)
            finally:
                release.set()
                thread.join(3)

    def test_watchdog_reuses_worker_and_waits_indefinitely_when_idle(self):
        waits = Queue()
        workers = []
        watchdog = ui.RenderWatchdog()
        self.addCleanup(watchdog.close)
        wait = watchdog._condition.wait

        def observe_wait(timeout=None):
            waits.put((threading.current_thread(), timeout))
            return wait(timeout)

        with patch.object(watchdog._condition, "wait", side_effect=observe_wait):
            for _ in range(2):
                token = watchdog.start("fixture")
                worker, timeout = waits.get(timeout=1)
                workers.append(worker)
                self.assertTrue(worker.daemon)
                self.assertGreater(timeout, 0)
                self.assertLessEqual(timeout, 2)
                watchdog.finish(token)
                self.assertEqual(waits.get(timeout=1), (worker, None))
            self.assertIs(workers[0], workers[1])
            watchdog.close()
            worker.join(1)
            self.assertFalse(worker.is_alive())

    def test_render_stats_emit_one_line_per_hour_with_percentiles(self):
        timers = []

        class Timer:
            def __init__(self, interval, run):
                timers.append((interval, run))

            def start(self):
                pass

        stats = ui.RenderStats()
        with patch.object(ui.threading, "Timer", Timer), self.assertLogs("openmate.ui", "INFO") as logs:
            for elapsed in range(1, 21):
                stats.record("today", elapsed / 1000)
            stats.record("chats", 0.003)
            self.assertEqual([t[0] for t in timers], [3600])
            timers[0][1]()
            self.assertEqual(len(logs.output), 1)
            self.assertIn("today n=20 p50=10.00ms p95=19.00ms max=20.00ms", logs.output[0])
            self.assertIn("chats n=1", logs.output[0])
            stats.record("today", 0.001)
            self.assertEqual([t[0] for t in timers], [3600, 3600])
            timers[1][1]()
            self.assertEqual(len(logs.output), 2)
            self.assertIn("today n=1", logs.output[1])
