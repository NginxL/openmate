"""Regression tests for page read models, disk scope, and rendering diagnostics."""

import datetime as dt
import os
import random
import stat
import statistics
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

    def chats_today(self, most=200):
        app = types.SimpleNamespace(store=self.store, tz=dt.timezone.utc, me_name=lambda: "我", backend=None,
                                    timing=types.SimpleNamespace(inbox_window=86400, inbox_most=most))
        app.people = People(app)
        return ui.ChatsToday(app)

    def test_migration_drops_redundant_chat_root_index(self):
        self.store._tx(lambda db: db.execute(
            "CREATE INDEX IF NOT EXISTS messages_chat_root ON messages (chat_id, root_id)"))
        self.store.add_messages([Message("root", "group", 1, text="begin"),
                                 Message("reply", "group", 2, text="continue", root_id="root")], False)
        self.store.close()
        for _ in range(2):
            reopened = self.open_store()
            indexes = {row["name"] for row in reopened._all("PRAGMA index_list(messages)")}
            self.assertNotIn("messages_chat_root", indexes)
            self.assertIn("messages_chat_root_pos", indexes)
            self.assertEqual([row["id"] for row in reopened.thread_messages("group", "root", 10)], ["root", "reply"])
            reopened.close()

    def test_default_transaction_write_invalidates_cached_needs(self):
        self.store.upsert_chat(Chat("dm", "dm", "旧会话名", peer_id="person"))
        self.store.add_messages([Message("dm-1", "dm", 1, sender_id="person", text="在吗？", at=time.time())], False)
        app = types.SimpleNamespace(store=self.store, tz=dt.timezone.utc, me_name=lambda: "我",
                                    timing=types.SimpleNamespace(inbox_window=86400, inbox_most=200))
        page = ui.ChatsToday(app)
        self.assertEqual([t["title"] for t in page.needs()], ["旧会话名"])
        before = self.store.changes
        generation, _ = self.store.chat_versions(["dm"])
        self.store._tx(lambda db: db.execute("UPDATE chats SET name = '新会话名' WHERE id = 'dm'"))
        self.assertEqual(self.store.changes, before + 1)
        self.assertEqual(self.store.chat_versions(["dm"]), (generation + 1, {"dm": 0}))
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
        one = self.chats_today()
        two = ui.ChatsToday(one.app)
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
            for i, (write, expected) in enumerate(writes):
                with self.subTest(write=write):
                    before = self.store.changes
                    write()
                    self.assertEqual(self.store.changes, before + 1)
                    queries.reset_mock()
                    self.assertEqual(len(two.needs()), expected)
                    self.assertGreater(queries.call_count, 0)
                    self.assertEqual(self.recent_query_ids(queries), ["dm"] if i == 0 else [])
                    queries.reset_mock()
                    self.assertEqual(one.needs(), two.needs())
                    self.assertEqual(queries.call_count, 0)

    @staticmethod
    def recent_query_ids(queries):
        return [cid for sql, args in (call.args for call in queries.call_args_list)
                if "FROM messages WHERE chat_id = ? ORDER BY position DESC" in sql for cid in args[::2]]

    def test_needs_incremental_matches_full_after_chat_writes(self):
        now = time.time()
        rng = random.Random(1703)
        store = self.store
        ids = ["dm-%d" % i for i in range(4)] + ["group-%d" % i for i in range(4)]
        store.wipe_account_data("first")
        for cid in ids:
            store.upsert_chat(Chat(cid, cid.split("-")[0], cid))
            store.add_messages([Message(str(j), cid, j, sender_id="peer", text="请确认？", at=now - 100 + j,
                                        at_me=cid.startswith("group-") and j == 2) for j in range(1, 65)], False)
        page, full = self.chats_today(), self.chats_today()

        def compare():
            got = page.needs()
            full._cache.clear()  # discard both levels so the same Store reads every chat again
            self.assertEqual(got, full.needs())
            self.assertEqual((page.done, page.bots, page.closed, page.expired),
                             (full.done, full.bots, full.closed, full.expired))
            return {t["_chat"]["id"]: t for t in got}

        group = rng.choice(ids[4:])
        self.assertEqual(compare()[group]["_version"], "2")  # older @ outside the 60 recent rows
        for mode in ("edit", "block", "recall"):
            row = Message("2", group, 2, sender_id="peer", text=mode, at=now - 98, edited=True,
                          blocked=mode == "block", type="SYSTEM" if mode == "recall" else "TEXT")
            with self.subTest(mode=mode), patch.object(store, "_all", wraps=store._all) as queries:
                store.add_messages([row], False)
                got = page.needs()
                self.assertEqual(self.recent_query_ids(queries), [group])
                compared = compare()
                self.assertEqual(got, list(compared.values()))
                if mode == "recall":
                    self.assertNotIn(group, compared)
                else:
                    self.assertEqual(compared[group]["preview"], mode)

        answered = rng.choice([cid for cid in ids[4:] if cid != group])
        self.assertIn(answered, compare())
        store.add_messages([Message("old-reply", answered, 3, mine=True, text="已回复", at=now - 97)], True)
        self.assertNotIn(answered, compare())  # the recovered @ is older than this reply, which is also outside the recent rows

        for pos in range(65, 80):
            changed = rng.sample(ids, 3)
            store.add_messages([Message(str(pos), cid, pos, sender_id="peer", text="还有一个问题？", at=now + pos,
                                        mine=i == 1, at_me=i == 2) for i, cid in enumerate(changed)], False)
            with patch.object(store, "_all", wraps=store._all) as queries:
                page.needs()
                self.assertCountEqual(self.recent_query_ids(queries), changed)
            compare()

        gone, stays = rng.sample(ids, 2)
        store.chat_gone(gone, now=now + 100)
        store.chat_gone(stays, now=now + 100)
        self.assertNotIn(gone, compare())
        generation, versions = store.chat_versions([gone, stays])
        self.assertEqual(store.chats_back({gone: now + 101, stays: now + 99}), 1)
        self.assertEqual(store.chat_versions([gone, stays]), (generation, {**versions, gone: versions[gone] + 1}))
        store.upsert_chat(Chat(gone, "dm", "复用会话名"))
        store.add_messages([Message("back", gone, 100, text="回来了？", at=now + 101)], False)
        self.assertEqual(compare()[gone]["title"], "复用会话名")

        store.wipe_account_data("second")
        self.assertEqual(store.chat_versions(ids), (generation + 1, dict.fromkeys(ids, 0)))
        self.assertEqual(compare(), {})
        store.upsert_chat(Chat(gone, "dm", "新账号"))
        store.add_messages([Message("back", gone, 100, text="新账号的消息？", at=now + 101)], False)
        self.assertEqual(compare()[gone]["preview"], "新账号的消息？")

    def test_needs_message_cache_evicts_least_recently_used_chat_and_keys_by_limit(self):
        cache = ui._NeedsMessagesCache()
        with patch.object(ui, "NEEDS_CACHE_CHATS", 3), patch.object(self.store, "_all", wraps=self.store._all) as queries:
            cache.read(self.store, ["a", "b", "c"])
            cache.read(self.store, ["a"])
            cache.read(self.store, ["d"])
            queries.reset_mock()
            cache.read(self.store, ["a", "c", "d"])
            self.assertEqual(self.recent_query_ids(queries), [])
            cache.read(self.store, ["b"])
            cache.read(self.store, ["d"], limit=10)
            self.assertEqual(self.recent_query_ids(queries), ["b", "d"])
            self.assertEqual(len(cache._entries), 3)

    def test_chat_versions_ignore_rolled_back_and_noop_writes(self):
        store = self.store
        msg = Message("1", "dm", 1, text="请确认？", at=time.time())
        store.add_messages([msg], False)
        before = store.changes, store.chat_versions(["dm"])

        def fail(db):
            db.execute("DELETE FROM messages")
            raise ValueError("synthetic rollback")

        with self.assertRaises(ValueError):
            store._tx(fail)
        store.add_messages([msg], False)
        self.assertEqual((store.changes, store.chat_versions(["dm"])), before)
        self.assertIsNotNone(store.message("dm", "1"))

    def test_needs_message_cache_keeps_newer_read_when_commit_overlaps(self):
        now = time.time()
        store = self.store
        store.add_messages([Message("before", "dm", 1, text="之前", at=now)], False)
        cache = ui._NeedsMessagesCache()
        read = store.inbox_rows_many

        def read_then_commit(chat_ids, limit):
            before = read(chat_ids, limit)
            store.add_messages([Message("after", "dm", 2, text="之后", at=now)], False)
            with patch.object(store, "inbox_rows_many", read):
                self.assertEqual(cache.read(store, ["dm"])["dm"].last["id"], "after")
            return before

        with patch.object(store, "inbox_rows_many", side_effect=read_then_commit):
            self.assertEqual(cache.read(store, ["dm"])["dm"].last["id"], "before")
        with patch.object(store, "inbox_rows_many", wraps=read) as reads:
            self.assertEqual(cache.read(store, ["dm"])["dm"].last["id"], "after")
            reads.assert_not_called()

    def test_needs_recompute_after_single_chat_write_at_scale(self):
        now = time.time()
        for i in range(387):
            cid = "chat-%03d" % i
            self.store.upsert_chat(Chat(cid, "dm" if i % 5 == 0 else "group", cid, peer_id="peer-%d" % i))
            self.store.add_messages([
                Message(str(j), cid, j, sender_id="peer-%d" % i, text="请确认这个测试条目？", at=now - 500 + j,
                        mine=j == 210, at_me=j == 300 and i % 3 == 0)
                for j in range(1, 415)
            ], False)
        self.assertEqual(self.store.message_count(), 160218)
        page = self.chats_today(most=387)
        self.assertTrue(page.needs())
        timings = []
        for i in range(9):
            self.store.add_messages([Message("latest", "chat-%03d" % i, 415, text="还有一个问题？", at=now + i)], False)
            start = time.perf_counter()
            page.needs()
            timings.append((time.perf_counter() - start) * 1000)
        print("needs() 387 chats / 160218 messages, one chat changed: median %.2f ms, range %.2f–%.2f ms"
              % (statistics.median(timings), min(timings), max(timings)), flush=True)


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
