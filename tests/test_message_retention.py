"""Feishu message retention through the store, archive, catch-up, Inbox and conversation entry points."""

import _runtmp  # noqa: F401

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from harness import ROOT, ConnectorApp, FixtureBackend, FixtureWorld, fast, openmate_feishu, wait_until
from openmate_core import tools
from openmate_core.app import _CatchUpAttempt
from openmate_core.agent import AgentRunner
from openmate_core.backend import BackendError, Chat, Media, Message
from openmate_core.people import People
from openmate_core.store import Store
from openmate_core.ui import ChatsToday
from openmate_core.wire import RPCError

sys.path.insert(0, os.path.join(ROOT, "extensions", "openmate-wechat"))
import openmate_wechat  # noqa: E402

DAY = 86400
CHAT = "retention-chat"


class StoreRetentionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "test.db")
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.now = time.time()

    def put(self, chat, positions, age=20 * DAY, received=3 * DAY, **kw):
        rows = [Message(kw.get("prefix", "") + str(p), chat, p, at=self.now - age if age else 0,
                        text="sample", markdown=kw.get("markdown", "")) for p in positions]
        return self.store.add_messages(rows, from_history=True, now=self.now - received)

    def test_cut_by_time_position_ties_fallback_time_and_grace(self):
        self.put(CHAT, range(1, 401), age=14 * DAY + 1)
        self.put(CHAT, [25], age=14 * DAY, prefix="at-cut-")
        self.put(CHAT, [25], prefix="tie-")
        self.put(CHAT, [10], received=DAY, prefix="grace-")
        self.put(CHAT, [12], received=0, prefix="pulled-")
        self.put("no-at", range(1, 401), received=20 * DAY)
        self.put("no-at", [20], age=0, received=13 * DAY, prefix="unknown-time-")
        self.put("quiet", range(1, 305))
        self.put("short", range(1, 300))
        self.store.acknowledge_message_archive(100000)

        self.assertEqual(self.store.prune_messages(14, self.now), 24 + 19 + 4)
        self.assertIsNone(self.store.message(CHAT, "24"))
        for key in ("25", "tie-25", "at-cut-25", "grace-10", "pulled-12"):
            self.assertIsNotNone(self.store.message(CHAT, key), key)
        self.assertIsNone(self.store.message("no-at", "19"))
        self.assertIsNotNone(self.store.message("no-at", "20"))
        self.assertIsNotNone(self.store.message("no-at", "unknown-time-20"))
        self.assertEqual(len(self.store.messages_before("quiet", None, 400)), 300)
        self.assertEqual(len(self.store.messages_before("short", None, 400)), 299)

    def test_cursor_limits_prune_and_keeps_matching_markdown(self):
        oldest = self.put(CHAT, [1], age=61 * DAY, markdown="old")[0]
        self.put(CHAT, [2], age=60 * DAY, markdown="at the age limit")
        self.put(CHAT, range(3, 306), markdown="retained")
        self.put("other", [1], markdown="same id in another chat")
        self.store.acknowledge_message_archive(oldest["seq"], now=self.now)
        self.assertEqual(self.store.prune_messages(14, self.now), 1)
        self.assertEqual(self.store.markdowns(CHAT, ["1", "2"]), {"2": "at the age limit"})
        self.assertEqual(self.store.markdowns("other", ["1"]), {"1": "same id in another chat"})

        seq2 = self.store.message(CHAT, "2")["seq"]
        self.store.acknowledge_message_archive(0)
        self.put(CHAT, [0], age=90 * DAY, markdown="awaiting archive")
        self.assertEqual(self.store.prune_messages(14, self.now), 0)
        self.store.acknowledge_message_archive(seq2)
        self.assertEqual(self.store.prune_messages(14, self.now), 1)
        self.assertIsNotNone(self.store.message(CHAT, "0"))
        self.assertIsNone(self.store.message(CHAT, "2"))
        self.assertEqual(self.store.markdowns(CHAT, ["0", "2", "3"]), {"0": "awaiting archive", "3": "retained"})

    def test_batches_release_writer_and_only_invalidate_touched_chats(self):
        self.put(CHAT, range(1, 10304))
        self.put("untouched", [1])
        gen, versions = self.store.chat_versions([CHAT, "untouched"])
        self.store.acknowledge_message_archive(20000)
        observed = []
        tx = self.store._tx

        def observe(*args, **kw):
            out = tx(*args, **kw)
            # Read each committed message batch from a different connection.
            if kw.get("chat_ids"):
                observed.append(self.store.message_count())
            return out

        with patch.object(self.store, "_tx", side_effect=observe):
            self.assertEqual(self.store.prune_messages(14, self.now), 10003)
        self.assertEqual(list(dict.fromkeys(observed)), [5304, 304, 301])
        new_gen, new_versions = self.store.chat_versions([CHAT, "untouched"])
        self.assertEqual(gen, new_gen)
        self.assertEqual(new_versions, {CHAT: versions[CHAT] + 3, "untouched": versions["untouched"]})

    def test_stale_archive_cursor_falls_back_until_it_advances(self):
        self.assertEqual(self.store.prune_messages(14, self.now - 10 * DAY), 0)
        self.put(CHAT, [1, 2], age=61 * DAY)
        self.put(CHAT, range(3, 405))
        self.put("within-14d", [1], age=61 * DAY)
        self.put("within-14d", [2], age=7 * DAY)
        self.put("within-14d", range(3, 405), age=61 * DAY)
        self.put("quiet", range(1, 301), age=61 * DAY)
        started = self.now - 7 * DAY
        self.store.acknowledge_message_archive(0, now=started)
        self.store.acknowledge_message_archive(0, now=self.now - DAY)
        self.assertEqual(self.store.prune_messages(14, self.now - 1), 0)
        self.assertEqual(self.store.prune_messages(14, self.now), 105)
        self.assertIsNone(self.store.message(CHAT, "3"))
        self.assertIsNotNone(self.store.message("within-14d", "2"))
        self.assertEqual(len(self.store.messages_before("quiet", None, 400)), 300)

        extra = self.put(CHAT, [0, -1])
        self.store.acknowledge_message_archive(extra[0]["seq"], now=self.now)
        self.assertEqual(self.store.prune_messages(14, self.now), 1)
        self.assertIsNone(self.store.message(CHAT, "0"))
        self.assertIsNotNone(self.store.message(CHAT, "-1"))

    def test_legacy_archive_cursor_gets_a_week_to_show_progress(self):
        self.put(CHAT, [1], age=61 * DAY)
        self.put(CHAT, range(2, 305))
        self.store.meta_set("message_archive_ack", "0")
        self.assertEqual(self.store.prune_messages(14, self.now), 0)
        self.store.close()
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.prune_messages(14, self.now + 7 * DAY), 4)

    def test_main_archive_read_marker_preserves_progress_and_protects_a_replay(self):
        rows = self.put(CHAT, range(1, 306))
        self.store.meta_set("archive_read", "%d:%f" % (rows[2]["seq"], self.now))
        self.assertEqual(self.store.prune_messages(14, self.now), 3)
        self.store.acknowledge_message_archive(0, now=self.now)
        self.assertEqual(self.store.meta_get("message_archive_ack"), str(rows[2]["seq"]))
        self.assertEqual(self.store.meta_get("message_archive_replay"), "0")
        self.assertEqual(self.store.prune_messages(14, self.now), 0)
        self.store.acknowledge_message_archive(rows[4]["seq"], now=self.now)
        self.assertEqual(self.store.prune_messages(14, self.now), 2)

    def test_never_seen_cursor_waits_a_week_across_restarts(self):
        self.assertEqual(self.store.prune_messages(14, self.now), 0)
        self.put(CHAT, [1], age=70 * DAY)
        self.put(CHAT, range(2, 306))
        self.store.close()
        self.store = Store(self.path)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.prune_messages(14, self.now + 6.9 * DAY), 0)
        self.assertEqual(self.store.prune_messages(14, self.now + 7.1 * DAY), 5)
        self.assertIsNone(self.store.message(CHAT, "5"))
        self.assertIsNotNone(self.store.message(CHAT, "6"))

    def test_without_a_cursor_the_configured_window_can_exceed_sixty_days(self):
        self.assertEqual(self.store.prune_messages(90, self.now - 7.1 * DAY), 0)
        self.put(CHAT, [1], age=91 * DAY)
        self.put(CHAT, [2], age=90 * DAY)
        self.put(CHAT, range(3, 306), age=61 * DAY)
        self.assertEqual(self.store.prune_messages(90, self.now), 1)
        self.assertIsNotNone(self.store.message(CHAT, "2"))
        self.assertIsNotNone(self.store.message(CHAT, "3"))

    def test_store_refuses_zero_days_even_with_archive_progress(self):
        rows = self.put(CHAT, range(1, 306), age=91 * DAY)
        self.store.acknowledge_message_archive(rows[-1]["seq"], now=self.now)
        self.assertEqual(self.store.prune_messages(0, self.now), 0)
        self.assertEqual(self.store.message_count(), len(rows))
        self.assertEqual(self.store._one("PRAGMA auto_vacuum")[0], 0)

    def test_stop_between_prune_batches_skips_the_rest_and_vacuum(self):
        self.put(CHAT, range(1, 10304))
        self.store.acknowledge_message_archive(20000)
        stopping = Mock(side_effect=[False, False, True, True])
        self.assertEqual(self.store.prune_messages(14, self.now, stopping=stopping), 5000)
        self.assertEqual(self.store.message_count(), 5303)
        self.assertEqual(self.store._one("PRAGMA auto_vacuum")[0], 0)

    def test_account_wipe_clears_pruned_positions_and_preserves_archive_sequence(self):
        rows = self.put(CHAT, range(1, 401))
        last_seq = rows[-1]["seq"]
        self.store.acknowledge_message_archive(last_seq)
        self.assertEqual(self.store.prune_messages(14, self.now), 100)
        self.assertEqual(self.store.meta_get("message_pruned_position:" + CHAT), "100")
        self.store.wipe_account_data("next")
        self.assertEqual(self.store.meta_get("message_pruned_position:" + CHAT), "")
        self.assertEqual(self.store.meta_get("message_archive_ack"), str(last_seq))
        row = self.store.add_messages([Message("next", CHAT, 1, text="next account")],
                                      from_history=True, catchup=True)[0]
        self.assertGreater(row["seq"], last_seq)

    def test_catchup_refreshes_existing_rows_below_the_pruned_position(self):
        self.put(CHAT, range(1, 401))
        self.put(CHAT, [5], received=0, prefix="fresh-")
        self.store.acknowledge_message_archive(1000)
        self.assertEqual(self.store.prune_messages(14, self.now), 100)
        self.store.add_messages([Message("fresh-5", CHAT, 5, text="edited words"),
                                 Message("4", CHAT, 4, text="pruned")], from_history=True, catchup=True)
        self.assertEqual(self.store.message(CHAT, "fresh-5")["text"], "edited words")
        self.assertIsNone(self.store.message(CHAT, "4"))

    def test_vacuum_is_deferred_runs_once_and_allows_a_wal_reader(self):
        self.put(CHAT, range(2, 350))
        oldest = self.put(CHAT, [1])[0]
        self.assertEqual(self.store._one("PRAGMA auto_vacuum")[0], 0)
        self.store.acknowledge_message_archive(oldest["seq"])
        reader = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        self.assertEqual(reader.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 349)
        trace, outcomes = [], []
        checkpoint = threading.Event()

        def traced(sql):
            trace.append(sql)
            if sql == "PRAGMA wal_checkpoint(TRUNCATE)":
                checkpoint.set()

        self.store._db.set_trace_callback(traced)
        worker = threading.Thread(target=lambda: outcomes.append(self.store.prune_messages(14, self.now)), daemon=True)
        worker.start()
        try:
            self.assertTrue(checkpoint.wait(5))
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 349)
        finally:
            reader.execute("COMMIT")
            worker.join(5)
        self.assertEqual(outcomes, [49])
        self.assertEqual(os.path.getsize(self.path + "-wal"), 0)
        check = sqlite3.connect(self.path)
        try:
            self.assertEqual(check.execute("PRAGMA auto_vacuum").fetchone()[0], 2)
        finally:
            check.close()
        self.assertEqual(self.store.prune_messages(14, self.now), 0)
        self.assertEqual(trace.count("VACUUM"), 1)
        self.assertIn("PRAGMA incremental_vacuum", trace)
        self.assertEqual(self.store._one("PRAGMA integrity_check")[0], "ok")

        # A re-read of a pruned id receives a new archive sequence, even after VACUUM and reopening.
        self.store.close()
        reopened = Store(self.path)
        self.addCleanup(reopened.close)
        new = reopened.add_messages([Message("1", CHAT, 1, text="read again")], from_history=True)[0]
        self.assertGreater(new["seq"], oldest["seq"])


class ConnectorRetentionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = FixtureWorld()
        self.chat = Chat(CHAT, "group", "Retention fixture", open_id="oc_retention")
        self.world.add_chat(self.chat)
        platform = replace(openmate_feishu.platform(), inbox_extra=None,
                           archive_feeds={"mail": lambda app, after, limit: ([], after, False)})
        self.app = ConnectorApp(platform, timing=fast(), env={})
        self.app.config.update(agent=True, message_retention_days=14)
        self.app.store = self.store = Store(os.path.join(tmp.name, "test.db"))
        self.app.backend = FixtureBackend(self.world)
        self.app.backend.signed_in = self.app.account = self.world.me
        self.app.creds = "present"
        self.app.link = "up"
        self.app.agent = AgentRunner(self.app)
        self.addCleanup(self.app.shutdown)
        self.store.upsert_chat(self.chat)
        self.now = time.time()

    def history(self, n=310, chat=CHAT):
        messages = [self.world.make(chat, "user_example_a", "fixture-%03d" % i, at=self.now - 20 * DAY + i)
                    for i in range(n)]
        self.store.add_messages(messages, from_history=True, now=self.now - 2 * DAY)
        return messages

    def acknowledge(self, seq):
        return self.app.m_archive_changes({"cursor": "v1:%d:mail=43210" % seq})

    def test_archive_only_uses_the_acknowledged_cursor_and_bare_positions_survive_a_cut(self):
        msgs = self.history()
        first_seq = self.store.message(CHAT, msgs[0].id)["seq"]
        offered = self.acknowledge(first_seq)
        self.assertEqual(self.app.prune_messages(now=self.now), 1)
        self.assertIsNotNone(self.store.message(CHAT, msgs[1].id))
        self.app.m_archive_changes({"cursor": offered["next"]})
        self.assertEqual(self.app.prune_messages(now=self.now), 9)
        bare = str(msgs[9].position)
        self.assertEqual(self.app.m_archive_history({"chat": CHAT, "before": bare}), {})
        for values in ({"after": bare}, {"around": bare}):
            page = self.app.m_archive_history(dict(values, chat=CHAT, limit=3))
            self.assertEqual([m["id"] for m in page["messages"]], [m.id for m in msgs[10:13]])
        delta = self.app.m_archive_changes({"cursor": offered["next"]})
        self.assertEqual(delta, {"next": offered["next"], "batches": [], "more": False})

    def test_rearchive_protects_unread_rows_without_rewinding_the_archive_high_water(self):
        msgs = self.history(400)
        first_seq = self.store.message(CHAT, msgs[0].id)["seq"]
        last_seq = self.store.message(CHAT, msgs[-1].id)["seq"]
        self.acknowledge(last_seq)
        replay = self.acknowledge(0)
        self.assertTrue(replay["batches"])
        self.assertEqual(self.app.prune_messages(now=self.now), 0)
        self.assertEqual(self.store.meta_get("message_archive_ack"), str(last_seq))
        self.acknowledge(first_seq)
        self.assertEqual(self.app.prune_messages(now=self.now), 1)
        self.assertIsNotNone(self.store.message(CHAT, msgs[1].id))
        self.acknowledge(last_seq)
        self.assertEqual(self.app.prune_messages(now=self.now), 99)

    def test_catchup_keeps_quiet_chat_at_300_without_resurrecting_pruned_ids(self):
        msgs = self.history()
        self.acknowledge(self.store.message(CHAT, msgs[-1].id)["seq"])
        self.assertEqual(self.app.prune_messages(now=self.now), 10)
        missed = self.world.make(CHAT, "user_example_a", "missed while away")
        self.app.timing.catchup_messages = 400  # deliberately crosses the prune boundary on the last catch-up page
        self.store.meta_set("initial_history_done", "1")
        self.store.meta_set("caught_up_at", str(self.now))
        cycle = self.app._new_catch_up(self.app._gen)
        cycle.pending[CHAT] = None
        self.assertTrue(self.app._catch_up_chat(CHAT, cycle, _CatchUpAttempt(500)))
        self.assertEqual([r["id"] for r in self.store.messages_before(CHAT, None, 400)],
                         [m.id for m in msgs[10:]] + [missed.id])

    def test_session_and_tools_page_across_the_cut_without_pinning_roots(self):
        msgs = self.history()
        last = self.world.make(CHAT, "user_example_a", "new reply", root_id=msgs[0].id, thread_id=msgs[0].id)
        self.store.add_messages([last], from_history=True)
        self.acknowledge(self.store.message(CHAT, last.id)["seq"])
        self.assertEqual(self.app.prune_messages(now=self.now), 11)
        self.assertIsNone(self.store.message(CHAT, msgs[0].id))
        cut = str(msgs[11].position)
        page = self.app.m_thread_page({"thread": CHAT, "before": cut, "limit": 4})
        self.assertEqual([m["id"] for m in page["messages"]], [m.id for m in msgs[7:11]])
        args = {"chat": CHAT, "before": page["before"], "limit": 5}
        result = tools._messages(self.app, args)
        self.assertIn(msgs[2].text, result)
        self.assertIn(msgs[6].text, result)
        self.assertNotIn(msgs[7].text, result)
        args.update(before=cut, query="fixture-00", limit=10)
        self.assertIn(msgs[0].text, tools._messages(self.app, args))

    def moving_cut(self):
        msgs = self.history(400)
        self.acknowledge(10 ** 9)
        self.assertEqual(self.app.prune_messages(now=self.now), 100)
        self.app.fill_older(CHAT, msgs[100].position, 50)
        new = [self.world.make(CHAT, "user_example_a", "later", at=self.now - 10) for _ in range(100)]
        self.store.add_messages(new, from_history=False, now=self.now - 2 * DAY)
        self.assertEqual(self.app.prune_messages(now=self.now), 100)
        self.assertIsNotNone(self.store.message(CHAT, msgs[99].id))
        self.assertIsNone(self.store.message(CHAT, msgs[199].id))
        self.world.history_calls.clear()
        return msgs

    def test_session_pages_refill_at_the_cut_before_using_older_grace_rows(self):
        msgs = self.moving_cut()
        before = str(msgs[205].position)
        for indexes in (range(185, 205), range(165, 185)):
            page = self.app.m_thread_page({"thread": CHAT, "before": before, "limit": 20})
            self.assertEqual([line["id"] for line in page["messages"]], [msgs[i].id for i in indexes])
            before = page["before"]
        self.assertEqual(self.world.history_calls, [(CHAT, msgs[200].position, 15), (CHAT, msgs[185].position, 20)])

    def test_full_page_refills_at_the_highest_deleted_position(self):
        msgs = self.history()
        self.acknowledge(10 ** 9)
        self.assertEqual(self.app.prune_messages(now=self.now), 10)
        self.assertEqual(self.store.pruned_position(CHAT), msgs[9].position)
        before = str(msgs[14].position)
        page = self.app.m_thread_page({"thread": CHAT, "before": before, "limit": 4})
        self.assertEqual([line["id"] for line in page["messages"]], [m.id for m in msgs[10:14]])
        self.assertEqual(self.world.history_calls, [])

        self.store.add_messages([msgs[9]], from_history=True)
        page = self.app.m_thread_page({"thread": CHAT, "before": before, "limit": 5})
        self.assertEqual([line["id"] for line in page["messages"]], [m.id for m in msgs[9:14]])
        self.assertEqual(self.world.history_calls, [(CHAT, msgs[9].position + 1, 1)])

    def test_messages_tool_refills_a_full_page_at_the_cut(self):
        msgs = self.moving_cut()
        text = tools._messages(self.app, {"chat": CHAT, "before": str(msgs[205].position), "limit": 20})
        self.assertEqual([i for i, m in enumerate(msgs) if m.text in text], list(range(185, 205)))

    def test_filtered_messages_refill_a_full_scan_page_at_the_cut(self):
        msgs = self.moving_cut()
        with patch.object(tools, "SCAN_PAGE", 20):
            text = tools._messages(self.app, {"chat": CHAT, "before": str(msgs[205].position),
                                              "query": "fixture-18", "limit": 5})
        self.assertEqual([i for i, m in enumerate(msgs) if m.text in text], list(range(185, 190)))

    def test_failed_gap_fetch_does_not_return_a_cursor_past_missing_history(self):
        msgs = self.moving_cut()
        self.world.history_fail = True
        with self.assertRaisesRegex(RPCError, "稍后再试"):
            self.app.m_thread_page({"thread": CHAT, "before": str(msgs[205].position), "limit": 20})

    def test_thread_only_rows_below_the_cut_do_not_fill_a_main_stream_page(self):
        msgs = self.history(400)
        self.acknowledge(10 ** 9)
        self.assertEqual(self.app.prune_messages(now=self.now), 100)
        root = msgs[5].id
        self.world.thread_only[(CHAT, root)] = [
            Message("thread-%d" % i, CHAT, m.position, root_id=root, text="thread-only", at=m.at)
            for i, m in enumerate(msgs[10:40])
        ]
        self.assertEqual(self.app.fill_thread(CHAT, root), 30)
        page = self.app.m_thread_page({"thread": CHAT, "before": str(msgs[100].position), "limit": 20})
        self.assertEqual([line["id"] for line in page["messages"]], [m.id for m in msgs[80:100]])

    def test_prompt_reads_missing_root_and_quote_without_storing_either(self):
        root = Message("501", CHAT, 1, text="old thread root")
        quote = Message("502", CHAT, 2, text="old quoted line")
        request = Message("503", CHAT, 900, text="/agent check", root_id=root.id, parent_id=quote.id,
                          mine=True, at=self.now, placement="thread")
        row = self.store.add_messages([request], from_history=False)[0]
        run = self.app.agent._new_run(row, "check", self.now)
        with patch.object(self.app.backend, "quoted_message", side_effect=[quote, root]) as lookup:
            prompt = self.app.agent.build_prompt(run, row, None)
        self.assertIn(root.text, prompt)
        self.assertIn(quote.text, prompt)
        self.assertEqual({c.args for c in lookup.call_args_list}, {(CHAT, root.id), (CHAT, quote.id)})
        self.assertIsNone(self.store.message(CHAT, root.id))
        self.assertIsNone(self.store.message(CHAT, quote.id))

    def test_prompt_only_offers_media_hints_for_stored_messages(self):
        image = [Media("image", ref="img:fixture")]
        root = Message("501", CHAT, 1, type="IMAGE", media=image)
        quote = Message("502", CHAT, 2, type="POST", text="old quoted picture", media=image)
        kept = Message("503", CHAT, 3, type="IMAGE", media=image, root_id=root.id)
        request = Message("504", CHAT, 4, text="/agent check", root_id=root.id, parent_id=quote.id, mine=True)
        _, row = self.store.add_messages([kept, request], from_history=False)
        run = self.app.agent._new_run(row, "check", self.now)
        with patch.object(self.app.backend, "quoted_message", side_effect=[quote, root]):
            prompt = self.app.agent.build_prompt(run, row, None)
        self.assertIn("话题根消息", prompt)
        self.assertIn(quote.text, prompt)
        self.assertIn("matefeishu_media message=" + kept.id, prompt)
        for msg in (root, quote):
            self.assertNotIn("matefeishu_media message=" + msg.id, prompt)
            self.assertIsNone(self.store.message(CHAT, msg.id))

    def test_prompt_handles_failed_quote_and_root_lookups(self):
        request = Message("503", CHAT, 3, text="/agent check", root_id="501", parent_id="502", mine=True)
        row = self.store.add_messages([request], from_history=False)[0]
        run = self.app.agent._new_run(row, "check", self.now)
        with patch.object(self.app.backend, "quoted_message", side_effect=BackendError("down", "unreachable")) as lookup:
            prompt = self.app.agent.build_prompt(run, row, None)
        self.assertTrue(prompt.endswith("check"))
        self.assertIn("没能读到（消息 id=502）", prompt)  # …and says so, rather than leave "this one" to be guessed
        self.assertEqual([call.args for call in lookup.call_args_list], [(CHAT, "502"), (CHAT, "501")])

    def test_recalled_quote_is_not_used_as_prompt_context(self):
        quote = Message("501", CHAT, 1, text="recalled fixture")
        self.store.seen_add("recalled:%s:%s" % (CHAT, quote.id))
        request = Message("502", CHAT, 2, text="/agent check", root_id="500", parent_id=quote.id, mine=True)
        row = self.store.add_messages([request], from_history=False)[0]
        run = self.app.agent._new_run(row, "check", self.now)
        with patch.object(self.app.backend, "quoted_message", side_effect=[quote, None]):
            prompt = self.app.agent.build_prompt(run, row, None)
        self.assertNotIn(quote.text, prompt)

    def test_quote_lookup_for_a_stale_account_epoch_never_asks_the_service(self):
        with patch.object(self.app.backend, "quoted_message") as lookup:
            self.assertIsNone(self.app.read_quoted_message(CHAT, "501", self.app.account_epoch() + 1))
        lookup.assert_not_called()

    def topic(self):
        """A thread whose root and one reply are cards the store has without their body, and a request in it."""
        root = Message("601", CHAT, 1, type="CARD", text="[卡片]（内容请在飞书里查看）", at=self.now - 30)
        reply = Message("602", CHAT, 2, type="CARD", text="示例机器人", root_id=root.id, placement="thread",
                        at=self.now - 20)
        request = Message("605", CHAT, 900, text="/agent 总结", root_id=root.id, mine=True, at=self.now,
                          placement="thread")
        rows = self.store.add_messages([root, reply, request], from_history=False)
        row = next(r for r in rows if r["id"] == request.id)
        return root, reply, request, row, self.app.agent._new_run(row, "总结", self.now)

    def test_prompt_reads_a_topic_s_cards_for_this_request_without_storing_them(self):
        root, reply, request, row, run = self.topic()
        cards = [replace(root, text="示例看板\n根卡片的正文"), replace(reply, text="示例机器人\n回复卡片的正文"),
                 Message("604", CHAT, -1, type="CARD", text="示例机器人\n没推来的卡片", root_id=root.id,
                         sender_name="示例机器人", at=self.now - 10)]
        with patch.object(self.app.backend, "topic_cards", return_value=cards) as read:
            prompt = self.app.agent.build_prompt(run, row, None)
        read.assert_called_once_with(CHAT, root.id, request.at, request.id, 8)
        for text in ("根卡片的正文", "回复卡片的正文", "没推来的卡片"):
            self.assertIn(text, prompt)
        self.assertNotIn("[卡片]（内容请在飞书里查看）", prompt)
        context = prompt.split('title="话题里的消息"')[1].split("</persona-context>")[0]
        self.assertLess(context.index("回复卡片的正文"), context.index("没推来的卡片"))
        self.assertLess(context.index("没推来的卡片"), context.index("/agent 总结"), "by its time, before the request")
        self.assertEqual(self.store.message(CHAT, root.id)["text"], root.text, "nothing read here is stored")
        self.assertEqual(self.store.message(CHAT, reply.id)["text"], reply.text)
        self.assertIsNone(self.store.message(CHAT, "604"))

    def test_after_an_earlier_request_only_the_cards_after_it_come_in(self):
        root, reply, request, row, run = self.topic()
        self.store.add_messages([Message("603", CHAT, 3, text="/agent 上一个", root_id=root.id, mine=True,
                                         at=self.now - 15, placement="thread")], from_history=False)
        cards = [replace(reply, text="示例机器人\n上次之前的回复卡片"),
                 Message("607", CHAT, -1, type="CARD", text="上次之前没推来的卡片", root_id=root.id, at=self.now - 16),
                 Message("608", CHAT, -1, type="CARD", text="上次之后没推来的卡片", root_id=root.id, at=self.now - 5)]
        with patch.object(self.app.backend, "topic_cards", return_value=cards):
            prompt = self.app.agent.build_prompt(run, row, {"request_id": "603"})
        self.assertIn("上次之后没推来的卡片", prompt)
        self.assertNotIn("上次之前没推来的卡片", prompt)
        self.assertNotIn("上次之前的回复卡片", prompt)

    def test_prompt_keeps_the_stored_topic_when_its_cards_cannot_be_read(self):
        root, reply, request, row, run = self.topic()
        for failure in (BackendError("down", "unreachable"), RuntimeError("unexpected")):
            with self.subTest(failure=type(failure).__name__), \
                    patch.object(self.app.backend, "topic_cards", side_effect=failure):
                prompt = self.app.agent.build_prompt(run, row, None)
                self.assertIn("示例机器人", prompt)
                self.assertTrue(prompt.endswith("总结"), prompt[-40:])
        kept = replace(reply, text="示例机器人", keep_text=True)  # a reading that still lacks its body
        with patch.object(self.app.backend, "topic_cards", return_value=[kept]):
            self.assertIn("示例机器人", self.app.agent.build_prompt(run, row, None))
        self.assertIsNone(self.app.backend.topic_cards(CHAT, root.id, self.now), "a service that cannot: None")
        self.assertEqual(self.app.read_topic_cards(CHAT, root.id, self.now, request.id), [])

    def test_a_guest_s_request_or_one_outside_a_topic_reads_no_cards(self):
        root, reply, request, row, run = self.topic()
        with patch.object(self.app.backend, "topic_cards") as read, \
                patch.object(self.app.agent, "_guest", return_value=True):
            self.app.agent.build_prompt(run, row, None)
        read.assert_not_called()
        plain = self.store.add_messages([Message("606", CHAT, 901, text="/agent 看看", mine=True, at=self.now)],
                                        from_history=False)[0]
        with patch.object(self.app.backend, "topic_cards") as read:
            self.app.agent.build_prompt(self.app.agent._new_run(plain, "看看", self.now), plain, None)
        read.assert_not_called()

    def test_topic_cards_are_this_chat_s_cards_up_to_the_request_within_their_limits(self):
        def card(mid, at, size=10, **kw):
            return Message(mid, kw.pop("chat", CHAT), -1, type=kw.pop("type", "CARD"), text="卡" * size, at=at, **kw)

        now = self.now
        self.store.seen_add("recalled:%s:%s" % (CHAT, "c-recalled"))
        got = [card("c-other-chat", now - 9, chat="another-chat"), card("c-text", now - 9, type="TEXT"),
               card("c-later", now + 1), card("605", now - 9), card("c-recalled", now - 9), card("c-empty", now - 9, 0),
               card("c-long", now - 8, 12001), card("601", now - 100, 12000), card("c-big", now - 7, 12000)]
        small = [card("c-%d" % i, now - 50 + i) for i in range(10)]
        with patch.object(self.app.backend, "topic_cards", return_value=got + small):
            out = self.app.read_topic_cards(CHAT, "601", now, "605")
        self.assertEqual([m.id for m in out], ["601", "c-big"],
                         "the root first, then the newest; 12000 characters each, 24000 in all")
        with patch.object(self.app.backend, "topic_cards", return_value=got[:6] + [card("601", now - 100)] + small):
            out = self.app.read_topic_cards(CHAT, "601", now, "605")
        self.assertEqual([m.id for m in out], ["601"] + ["c-%d" % i for i in range(3, 10)], "8 at most, oldest first")
        with patch.object(self.app.backend, "topic_cards") as read:
            self.assertEqual(self.app.read_topic_cards(CHAT, "601", now, "605", self.app.account_epoch() + 1), [])
        read.assert_not_called()

    def test_first_live_edit_reaches_normal_handlers_only_within_ten_minutes(self):
        agent, channel = self.app.agent, Mock()
        self.app.channel = channel
        channel.take.side_effect = lambda row, body, epoch: body == "channel message"
        cases = [("/agent edited", True), ("edited @", False), ("/stop", True), ("channel message", True)]
        for group, (at, fresh) in enumerate(((0, False), (self.now - 601, False), (self.now - 600, True),
                                             (self.now - 120, True))):
            with self.subTest(at=at), patch("openmate_core.agent.time.time", return_value=self.now), \
                    patch.object(agent, "_start_run") as start, patch.object(agent, "_maybe_auto") as auto, \
                    patch.object(agent, "_take_stop") as stop:
                channel.take.reset_mock()
                channel.chat.return_value = "another-chat"
                edited = [Message("%d-%d" % (group, i), CHAT, group * 4 + i + 1, text=body, mine=mine,
                                  at_me=not mine, edited=True, at=at) for i, (body, mine) in enumerate(cases)]
                self.app.ingest(edited, live=True)
                if fresh:
                    wait_until(lambda: start.called, what="edited agent request")
                    auto.assert_called_once()
                    stop.assert_called_once()
                    self.assertIn("channel message", [call.args[1] for call in channel.take.call_args_list])
                else:
                    start.assert_not_called()
                    auto.assert_not_called()
                    stop.assert_not_called()
                    channel.take.assert_not_called()
        self.assertEqual(self.store.run_count(), 2)

    def test_autoreply_recognizes_an_ai_mark_on_a_missing_quote(self):
        quote = Message("501", CHAT, 1, text="answer\n\n🤖 AI 代答，仅供参考", mine=True)
        row = {"chat_id": CHAT, "parent_id": quote.id}
        with patch.object(self.app.backend, "quoted_message", return_value=quote) as lookup:
            self.assertTrue(self.app.agent._answers_ours(row))
        lookup.assert_called_once_with(CHAT, quote.id)
        self.assertIsNone(self.store.message(CHAT, quote.id))

    def test_quote_lookup_failure_leaves_auto_reply_to_the_user(self):
        self.app.people = People(self.app)
        agent = self.app.agent
        asker = "user_example_b"
        self.store.set_people_kinds({asker: "user"})
        request = Message("502", CHAT, 2, sender_id=asker, text="@我 进度怎样？", at_me=True, parent_id="501", at=self.now)
        row = self.store.add_messages([request], from_history=False)[0]
        for response in (BackendError("down", "unreachable"), None, Message("501", CHAT, 1, text="hello")):
            with self.subTest(response=response), patch.object(agent, "_start_run") as start, \
                    patch.object(self.app.backend, "quoted_message", side_effect=[response]) as lookup:
                agent._auto_start(row, row["text"], self.now)
                lookup.assert_called_once_with(CHAT, "501")
                if isinstance(response, Message):
                    start.assert_called_once()
                    self.assertEqual(self.store.run_count(), 1)
                else:
                    start.assert_not_called()
                    self.assertEqual(self.store.run_count(), 0)

    def test_bot_mention_starts_auto_reply_without_checking_the_missing_quote(self):
        self.app.people = People(self.app)
        bot = "bot_example"
        self.store.set_people_kinds({bot: "bot"})
        request = Message("602", CHAT, 2, sender_id=bot, sender_name="Fixture Bot", text="@我 请确认是否继续？",
                          at_me=True, parent_id="601", at=self.now)
        row = self.store.add_messages([request], from_history=False)[0]
        agent = self.app.agent
        with patch.object(agent, "_start_run") as start, \
                patch.object(agent, "_answers_ours", wraps=agent._answers_ours) as check, \
                patch.object(self.app.backend, "quoted_message", side_effect=BackendError("down", "unreachable")) as lookup:
            agent._auto_start(row, row["text"], self.now)
        lookup.assert_not_called()
        check.assert_not_called()
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0]["asker_kind"], "bot")

    def test_maybe_auto_never_fetches_a_missing_quote_on_the_listener(self):
        agent = self.app.agent
        agent.auto = True
        self.store.autoreply_set(CHAT, True)
        request = Message("502", CHAT, 2, text="@我 进度怎样？", sender_id="user_example_b", at_me=True,
                          parent_id="501", at=self.now)
        with patch.object(self.app.backend, "quoted_message") as lookup, \
                patch("openmate_core.agent.threading.Thread") as worker:
            self.app.ingest([request], live=True)
            lookup.assert_not_called()
            self.assertEqual(worker.call_args.kwargs["target"], agent._auto_start)
            worker.return_value.start.assert_called_once()

    def test_wechat_missing_quote_is_not_ours_and_never_asks_the_service(self):
        self.app.platform = openmate_wechat.platform()
        with patch.object(self.app.backend, "quoted_message") as lookup:
            self.assertIsNone(self.app.read_quoted_message(CHAT, "501"))
            self.assertIs(self.app.agent._answers_ours({"chat_id": CHAT, "parent_id": "501"}), False)
        lookup.assert_not_called()

    def test_outbound_handles_quote_lookup_failure(self):
        params = {"channel": "lark", "target": self.chat.open_id, "text": "fixture answer", "reply_to": "501"}
        with patch.object(self.app.backend, "quoted_message", side_effect=BackendError("down", "unreachable")):
            option = self.app.outbound.prepare(params)["options"][0]
        self.assertTrue(option["disabled"])
        self.assertIn("稍后再试", option["unavailable_reason"])

    def test_outbound_places_a_reply_to_a_missing_message_only_in_the_same_chat(self):
        params = {"channel": "lark", "target": self.chat.open_id, "text": "fixture answer",
                  "reply_to": "501", "reply_in_thread": True}
        quote = Message("501", CHAT, 2, root_id="500")
        with patch.object(self.app.backend, "quoted_message", return_value=quote):
            option = self.app.outbound.prepare(params)["options"][0]
            self.assertFalse(option.get("disabled"), option)
            with patch.object(self.app, "send_as_user", return_value="511") as send:
                out = self.app.outbound.send(dict(params, option_key=option["option_key"], request_key="retention"))
                self.assertEqual(out["outcome"], "sent")
                self.assertEqual(send.call_args.args[:4], (CHAT, params["text"], quote.id, quote.root_id))
        with patch.object(self.app.backend, "quoted_message", return_value=replace(quote, chat_id="different")):
            self.assertTrue(self.app.outbound.prepare(params)["options"][0]["disabled"])
        self.assertIsNone(self.store.message(CHAT, quote.id))

    def test_inbox_topics_and_needs_keep_recent_questions_when_an_old_reply_is_filled(self):
        msgs = self.history()
        self.store.meta_set("inbox_topics_at", str(self.now - DAY))
        dm = Chat("retention-dm", "dm", "Fixture DM")
        self.world.add_chat(dm)
        self.store.upsert_chat(dm)
        self.history(chat=dm.id)
        main = self.world.make(CHAT, "user_example_b", "recent main question", at_me=True, at=self.now - 300)
        topic = self.world.make(CHAT, "user_example_a", "recent thread question", at_me=True,
                                root_id=msgs[0].id, thread_id=msgs[0].id, at=self.now - 200)
        direct = self.world.make(dm.id, "user_example_a", "recent DM question?", at=self.now - 200)
        self.store.add_messages([topic, main, direct], from_history=False)
        self.acknowledge(self.store.message(dm.id, direct.id)["seq"])

        def need_ids():
            return {item["last"] for item in ChatsToday(self.app).needs()}

        def inbox():
            return self.app.m_inbox_collect({})["things"]

        self.assertEqual(need_ids(), {topic.id, direct.id})
        before = inbox()
        self.assertIn(CHAT + ":" + msgs[0].id, {item["thread"] for item in before})
        self.assertEqual(self.app.prune_messages(now=self.now), 23)
        self.assertEqual(need_ids(), {topic.id, direct.id})
        self.assertEqual({item["thread"]: item.get("done") for item in inbox()},
                         {item["thread"]: item.get("done") for item in before})

        old_reply = Message("old-reply", CHAT, 0, mine=True, root_id=msgs[0].id,
                            text="old own reply", at=self.now - 19 * DAY)
        self.world.thread_only[(CHAT, msgs[0].id)] = [old_reply]
        self.assertEqual(self.app.fill_thread(CHAT, msgs[0].id), 1)
        self.assertLess(self.store.message(CHAT, old_reply.id)["position"], topic.position)
        self.assertEqual(need_ids(), {topic.id, direct.id})
        self.assertEqual({item["thread"]: item.get("done") for item in inbox()},
                         {item["thread"]: item.get("done") for item in before})

    def test_recent_topic_replies_win_an_inbox_limit_when_positions_are_tied(self):
        root = self.history()[-1]
        recent = [Message("recent-%d" % i, CHAT, root.position, root_id=root.id, at=self.now + i,
                          at_me=True, text="recent question") for i in range(2)]
        self.store.add_messages(recent, from_history=False)
        self.world.thread_only[(CHAT, root.id)] = [
            Message("old-%d" % i, CHAT, 0, root_id=root.id, at=root.at + i, text="old reply", mine=True)
            for i in range(2)
        ]
        self.assertEqual(self.app.fill_thread(CHAT, root.id), 2)
        self.assertEqual(self.store.message(CHAT, "old-0")["position"], root.position)
        self.assertEqual([r["id"] for r in self.store.inbox_rows(CHAT, limit=2)], [m.id for m in recent])

    def test_thread_reply_without_position_is_placed_by_its_time(self):
        rows = self.history(5)
        self.world.thread_only[(CHAT, rows[0].id)] = [
            Message("between", CHAT, 0, at=rows[2].at + 0.5, text="reply", root_id=rows[0].id),
            Message("earliest", CHAT, 0, at=rows[0].at - 1, text="reply", root_id=rows[0].id),
        ]
        self.assertEqual(self.app.fill_thread(CHAT, rows[0].id), 2)
        self.assertEqual(self.store.message(CHAT, "between")["position"], rows[2].position)
        self.assertEqual(self.store.message(CHAT, "earliest")["position"], rows[0].position)


class StartupRetentionTest(unittest.TestCase):
    def test_startup_is_ready_before_first_prune_and_only_opted_in_feishu_repeats(self):
        cases = ((openmate_feishu, 14, True), (openmate_feishu, 0, False), (openmate_wechat, 14, False))
        for service, days, expected in cases:
            with self.subTest(service=service.__name__, days=days), tempfile.TemporaryDirectory() as tmp:
                backend = FixtureBackend(FixtureWorld())
                backend.done_marks = not expected
                platform = replace(service.platform(), start_services=None, ui_pages=None)
                app = ConnectorApp(platform, timing=fast(prune_first=0.01, prune_every=0.03), env={},
                                   backend_factory=lambda cfg, path: backend)
                app.config["message_retention_days"] = days
                app.data_dir = tmp
                ready, release = [], threading.Event()
                if service is openmate_feishu and not days:
                    prior = Store(os.path.join(tmp, "openmate.db"))
                    prior.meta_set("message_retention_started_at", str(time.time() - 8 * DAY))
                    prior.close()

                def prune(retention_days, *, now, stopping):
                    ready.append((app.ready.is_set(), retention_days))
                    release.wait(5)
                    return 1

                try:
                    with patch.object(app, "_load_credentials", return_value=None), \
                            patch.object(Store, "prune_messages", side_effect=prune), \
                            patch.object(app.closing, "wait", wraps=app.closing.wait) as wait_close, \
                            patch.object(app, "mark_changed") as changed:
                        app._startup()
                        self.assertTrue(app.ready.is_set())
                        self.assertEqual(bool(app.store.meta_get("message_retention_started_at")), expected)
                        if expected:
                            wait_until(lambda: len(ready) == 1, what="first scheduled prune")
                            self.assertEqual(ready, [(True, 14)])
                            wait_close.assert_called_once_with(app.timing.prune_first)
                            release.set()
                            wait_until(lambda: len(ready) >= 2, what="later scheduled prune")
                            self.assertEqual(wait_close.call_args_list[1].args, (app.timing.prune_every,))
                        else:
                            self.assertFalse(app.closing.wait(0.08))
                            self.assertEqual(ready, [])
                        changed.assert_not_called()
                        app.shutdown()
                finally:
                    release.set()
                    if not app.closing.is_set():
                        app.shutdown()
