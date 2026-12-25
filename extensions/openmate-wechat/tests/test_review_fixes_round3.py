"""Round-3 Codex code-review closing tests covering all 17 findings (#1-#17).

Rust boundary tests for #12 (wx-forward-cut whitespace/newline/CDATA/node-limit) live in
native/matewechat-native/src/message.rs::tests::oversized_forward_handles_whitespace_newlines_cdata_and_node_limit,
paired with Python rendering verification here.

Pure Python 3.9+ standard library.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[2]
for _p in (str(_HERE), str(_ROOT / "core"), str(_ROOT / "tests"), str(_HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from fake_hub import FakeHub  # noqa: E402
from harness import Harness  # noqa: E402
from test_hub import wait_until  # noqa: E402
from openmate_core import spill, tools as toolmod  # noqa: E402
from openmate_core.backend import Account, BackendError, Chat, Message, SendRejected, UncertainWriteError  # noqa: E402
from openmate_core.store import Store as CoreStore, cross_db_lock  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402
from openmate_wechat import backend as wb, hub as wh, media as wm, native as wn, platform  # noqa: E402

GROUP = "1001@chatroom"
FAKE_NATIVE = str(_HERE / "fake_native.py")
PNG_1PX = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _OwnedLock:
    """A plain (non-reentrant) lock that also says whether the CALLING thread holds it. threading.Lock cannot: a failed
    acquire(blocking=False) only says that some thread does."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held = threading.local()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        got = self._lock.acquire(blocking, timeout)
        if got:
            self._held.mine = True
        return got

    def release(self) -> None:
        self._held.mine = False
        self._lock.release()

    def locked(self) -> bool:  # threading.Condition takes it over from its lock since Python 3.14
        return self._lock.locked()

    def mine(self) -> bool:
        return getattr(self._held, "mine", False)

    _is_owned = mine  # what threading.Condition asks before wait() and notify()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


class _Round3Base(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="om-wx-r3-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.hub.contacts.update({
            "wxid_me": {"id": "wxid_me", "nickname": "我"},
            "wxid_friend": {"id": "wxid_friend", "nickname": "老友"},
            "wxid_bob": {"id": "wxid_bob", "nickname": "Bob"},
            GROUP: {"id": GROUP, "nickname": "三轮收口测试群"},
        })
        self.hub.members[GROUP] = [
            {"username": "wxid_me", "nickname": "我", "displayName": "我"},
            {"username": "wxid_bob", "nickname": "Bob", "displayName": "Bob"},
        ]

    def make_hub_harness(self, config=None, subdir="app", **backend_kw) -> Harness:
        d = os.path.join(self.dir, subdir)
        os.makedirs(d, exist_ok=True)
        h = Harness(
            self,
            platform=platform(),
            config=dict(config or {}),
            initialize=False,
            data_dir=d,
            backend_factory=lambda c, data: wb.WeChatBackend(None, data, hub_url=self.hub.url, **backend_kw),
        )
        self.addCleanup(h.close)
        h.initialize(secrets={"hub_token": self.hub.token})
        h.sign_in()
        self.assertTrue(wait_until(h.app._catchup_done.is_set, timeout=8))
        return h

    def make_native_backend(self, subdir="native", native_path=FAKE_NATIVE, **kw) -> wb.WeChatBackend:
        d = os.path.join(self.dir, subdir)
        os.makedirs(d, exist_ok=True)
        b = wb.WeChatBackend(native_path, d, hub_url="", **kw)
        self.addCleanup(b.close)
        return b


class Round3ClosingFixesTest(_Round3Base):
    """Comprehensive tests for all 17 Codex Round-3 findings."""

    # 1. wx-mode-lock: concurrent CoreStore.account_lock_set AND raw sqlite3 writer block WeChatStore.wipe until commit
    def test_01_wx_mode_lock_concurrent_core_lock_blocks_wechat_wipe(self):
        # (a) CoreStore.account_lock_set serialized with WeChatStore.wipe via cross_db_lock
        d1 = os.path.join(self.dir, "mode_lock_concurrent_1")
        os.makedirs(d1, exist_ok=True)
        cs = CoreStore(os.path.join(d1, "openmate.db"))
        self.addCleanup(cs.close)
        ws = wb.Store(os.path.join(d1, "wechat.db"))
        self.addCleanup(ws.close)
        ws.put("account", "wxid_A")
        ws.add_message({"id": "m_keep_a", "chat": "wxid_friend", "type": "TEXT", "text": "旧号数据", "at": 1700000000})

        lock_entered = threading.Event()
        release_writer = threading.Event()
        wipe_err = []
        wipe_done = threading.Event()

        orig_tx = cs._tx

        def delayed_tx(fn, **kw):
            lock_entered.set()
            release_writer.wait(timeout=5.0)
            return orig_tx(fn, **kw)

        def do_lock():
            with mock.patch.object(cs, "_tx", side_effect=delayed_tx):
                cs.account_lock_set("hub", "wxid_A", "wxid_A", hub_slot="slot-A", strict_no_wipe=True)

        def do_wipe():
            try:
                ws.wipe()
            except Exception as e:
                wipe_err.append(e)
            finally:
                wipe_done.set()

        t_lock = threading.Thread(target=do_lock, daemon=True)
        t_lock.start()
        self.assertTrue(lock_entered.wait(timeout=5.0))

        t_wipe = threading.Thread(target=do_wipe, daemon=True)
        t_wipe.start()
        # While core account_lock_set holds cross_db_lock, WeChatStore.wipe MUST block (never proceed early!).
        self.assertFalse(wipe_done.wait(timeout=0.15), "wipe must block while core lock creation is in flight")
        release_writer.set()
        t_lock.join(timeout=5.0)
        t_wipe.join(timeout=5.0)
        self.assertTrue(wipe_done.is_set())
        self.assertEqual(len(wipe_err), 1)
        self.assertIsInstance(wipe_err[0], BackendError)
        self.assertEqual(wipe_err[0].kind, "config")
        self.assertIsNotNone(ws.message("m_keep_a"), "concurrent core lock must block WeChat wipe")

        # (b) Independent raw sqlite3 writer (bypassing cross_db_lock) holding BEGIN IMMEDIATE on openmate.db
        d2 = os.path.join(self.dir, "mode_lock_concurrent_2")
        os.makedirs(d2, exist_ok=True)
        cs2 = CoreStore(os.path.join(d2, "openmate.db"))
        cs2.close()
        ws2 = wb.Store(os.path.join(d2, "wechat.db"))
        self.addCleanup(ws2.close)
        ws2.put("account", "wxid_A")
        ws2.add_message({"id": "m_keep_raw", "chat": "wxid_friend", "type": "TEXT", "text": "原生并发保护", "at": 1700000001})

        raw_conn = sqlite3.connect(os.path.join(d2, "openmate.db"), isolation_level=None, timeout=5.0)
        self.addCleanup(raw_conn.close)
        raw_conn.execute("BEGIN IMMEDIATE")
        raw_conn.execute(
            "INSERT INTO account_locks (backend_id, core_account_id, hub_slot, remote_user_id, "
            "remote_tenant_id, remote_account_id, session_fingerprint, strict_no_wipe, locked_at, verified_at) "
            "VALUES ('hub', 'wxid_A', 'slot-raw', 'wxid_A', '', '', '', 1, 1700000000, 1700000000)"
        )

        wipe2_err = []
        wipe2_done = threading.Event()

        def do_wipe2():
            try:
                ws2.wipe()
            except Exception as e:
                wipe2_err.append(e)
            finally:
                wipe2_done.set()

        t_wipe2 = threading.Thread(target=do_wipe2, daemon=True)
        t_wipe2.start()
        # Because wipe() opens openmate.db with BEGIN IMMEDIATE, it waits for the raw writer to commit!
        self.assertFalse(wipe2_done.wait(timeout=0.15), "wipe must wait on openmate.db IMMEDIATE lock")
        raw_conn.execute("COMMIT")
        t_wipe2.join(timeout=5.0)
        self.assertTrue(wipe2_done.is_set())
        self.assertEqual(len(wipe2_err), 1)
        self.assertIsInstance(wipe2_err[0], BackendError)
        self.assertEqual(wipe2_err[0].kind, "config")
        self.assertIsNotNone(ws2.message("m_keep_raw"), "raw sqlite3 concurrent lock must block wipe")

    # 2. wx-archive-access: old spill refused after recall; new post-recall safe spill readable; mid-read new recall refuses
    def test_02_wx_archive_access_recalled_new_safe_spill_readable_old_and_midread_denied(self):
        h = self.make_hub_harness(subdir="archive_access")
        app = h.app
        acct = app.store.meta_get("account_id") or "wxid_me"
        app.store.upsert_chat(Chat(id=GROUP, kind="group", name="超长撤回群"))

        # Populate an oversized listing (>26 KiB) with 25 messages.
        msgs = []
        for i in range(1, 26):
            mid = "m_long_%02d" % i
            secret = ("TOP_SECRET_ALPHA_%02d_" % i) + ("内容" * 420)
            msgs.append(Message(
                id=mid, chat_id=GROUP, position=100 + i, sender_id="wxid_bob", sender_name="Bob",
                mine=False, type="TEXT", text=secret, at=1700000000 + i,
            ))
        app.store.add_messages(msgs, from_history=True, account_id=acct)

        # Stage 1: query BEFORE recall -> spill_id_1 generated; then recall m_long_05 -> old spill_id_1 MUST be refused & deleted!
        out1 = toolmod.call_tool(app, {"name": "matewechat_messages", "args": {"chat": GROUP, "limit": 30}})["text"]
        m_sid1 = re.search(r"spill_id='(msg-[^']+)'", out1)
        self.assertIsNotNone(m_sid1, out1)
        sid1 = m_sid1.group(1)

        # Verify old spill works before recall.
        page1_before = toolmod.call_tool(app, {
            "name": "matewechat_messages",
            "args": {"chat": GROUP, "spill_id": sid1, "start_line": 1, "line_count": 10},
        })["text"]
        self.assertIn("TOP_SECRET_ALPHA_05_", page1_before)

        # Now recall m_long_05!
        app.store.mark_tombstone(acct, GROUP, "m_long_05", state="recalled", notice="[撤回了一条消息]")

        # Reading old spill_id_1 MUST be refused (destroyed either proactively or on check).
        with self.assertRaises(RPCError):
            toolmod.call_tool(app, {
                "name": "matewechat_messages",
                "args": {"chat": GROUP, "spill_id": sid1, "start_line": 1, "line_count": 10},
            })

        # Stage 2: re-query AFTER recall -> generates NEW safe spill_id_2 containing only safe recall notice for m_long_05!
        out2 = toolmod.call_tool(app, {"name": "matewechat_messages", "args": {"chat": GROUP, "limit": 30}})["text"]
        m_sid2 = re.search(r"spill_id='(msg-[^']+)'", out2)
        self.assertIsNotNone(m_sid2, out2)
        sid2 = m_sid2.group(1)
        self.assertNotEqual(sid2, sid1)

        # Idempotent duplicate mark_tombstone for already-recalled m_long_05 must NOT invalidate safe spill_id_2!
        app.store.mark_tombstone(acct, GROUP, "m_long_05", state="recalled", notice="[撤回了一条消息]")

        # Read multiple pages from safe spill_id_2: MUST succeed and show safe recall notice with ZERO original text!
        p2_a = toolmod.call_tool(app, {
            "name": "matewechat_messages",
            "args": {"chat": GROUP, "spill_id": sid2, "start_line": 1, "line_count": 8},
        })["text"]
        self.assertIn("[撤回了一条消息]", p2_a)
        self.assertNotIn("TOP_SECRET_ALPHA_05_", p2_a)
        self.assertIn("TOP_SECRET_ALPHA_06_", p2_a)

        # Stage 3: while reading spill_id_2, a PREVIOUSLY UNRECALLED message (m_long_12) is newly recalled ->
        # subsequent page read of spill_id_2 MUST immediately refuse & destroy the file!
        app.store.mark_tombstone(acct, GROUP, "m_long_12", state="recalled", notice="[撤回了一条消息]")
        with self.assertRaises(RPCError):
            toolmod.call_tool(app, {
                "name": "matewechat_messages",
                "args": {"chat": GROUP, "spill_id": sid2, "start_line": 9, "line_count": 8},
            })

    # 3. wx-tombstone: message stored under BOTH synthetic hub-* ID and official server ID -> both scrubbed in both DBs
    def test_03_wx_tombstone_both_synthetic_and_official_rows_scrubbed_in_both_dbs(self):
        h = self.make_hub_harness(subdir="tombstone_dual_rows")
        b = h.app.backend
        cs = h.app.store
        acct = cs.meta_get("account_id") or "wxid_me"
        cs.upsert_chat(Chat(id=GROUP, kind="group", name="双号墓碑群"))

        hub_local = "hub_msg_dual_88"
        syn_id = wb._hub_synthetic_id(hub_local)
        srv_id = "900888"
        secret = "绝密双编号消息内容_MUST_BE_SCRUBBED"

        # 1) First stored under synthetic hub-* ID (before serverId arrived)
        ev_syn = {
            "event": "message", "origin": "live", "id": syn_id, "hub_id": hub_local, "local_id": hub_local,
            "chat": GROUP, "group": True, "sender": "wxid_bob", "mine": False,
            "type": "TEXT", "text": secret, "at": 1700000100,
        }
        b._on_event(dict(ev_syn), lambda m: cs.add_messages([m], from_history=False, account_id=acct), "wxid_me", auth_gen=b._auth_generation)

        # 2) Then stored AGAIN under official serverId (sharing the same hub_id)
        ev_srv = dict(ev_syn, id=srv_id)
        b._on_event(dict(ev_srv), lambda m: cs.add_messages([m], from_history=False, account_id=acct), "wxid_me", auth_gen=b._auth_generation)

        # Confirm BOTH rows exist with plaintext in BOTH DBs before recall.
        self.assertIn(secret, b.store.message(syn_id)[0]["text"])
        self.assertIn(secret, b.store.message(srv_id)[0]["text"])
        self.assertIn(secret, cs.message(GROUP, syn_id)["text"])
        self.assertIn(secret, cs.message(GROUP, srv_id)["text"])

        # Create a spill referencing syn_id to ensure recall via srv_id invalidates it too.
        sp_path = spill.write_spill_file("L1\n" + secret, account_id=acct, chat_id=GROUP, message_ids=[syn_id])
        self.assertTrue(os.path.exists(sp_path))

        # 3) Recall arrives referencing ONLY the official serverId!
        ev_recall = {
            "event": "message", "origin": "live", "id": srv_id, "hub_id": hub_local, "local_id": hub_local,
            "chat": GROUP, "group": True, "sender": "wxid_bob", "mine": False,
            "type": "SYSTEM", "text": "[撤回了一条消息]", "at": 1700000120,
            "update": True, "recalled": True, "recalled_at": 1700000120,
        }
        b._on_event(ev_recall, lambda m: cs.add_messages([m], from_history=False, account_id=acct), "wxid_me", auth_gen=b._auth_generation)

        # BOTH rows in wechat.db MUST be scrubbed to safe recall notice with ZERO plaintext!
        for mid in (syn_id, srv_id):
            w_row = b.store.message(mid)
            self.assertIsNotNone(w_row, f"wechat.db row {mid} should remain as tombstone")
            self.assertTrue(w_row[0].get("recalled"), f"wechat.db row {mid} must be marked recalled")
            self.assertEqual(w_row[0].get("text"), "[撤回了一条消息]")
            self.assertNotIn(secret, json.dumps(w_row[0], ensure_ascii=False))

            c_row = cs.message(GROUP, mid)
            self.assertIsNotNone(c_row, f"openmate.db row {mid} should remain as tombstone")
            self.assertTrue(c_row["blocked"], f"openmate.db row {mid} must be blocked=True")
            self.assertEqual(c_row["type"], "SYSTEM")
            self.assertEqual(c_row["text"], "[撤回了一条消息]")
            self.assertNotIn(secret, c_row["text"])

        # Spill covering syn_id MUST be invalidated even though recall carried srv_id!
        self.assertFalse(os.path.exists(sp_path), "old spill covering synthetic ID must be deleted on server-ID recall")

        # 4) Reverse order: store BOTH synthetic & official rows, then recall by SYNTHETIC ID -> BOTH scrubbed in BOTH DBs!
        hub_local2 = "hub_msg_dual_99"
        syn_id2 = wb._hub_synthetic_id(hub_local2)
        srv_id2 = "900999"
        secret2 = "反向合成号撤回绝密正文_REV"
        ev_syn2 = {
            "event": "message", "origin": "live", "id": syn_id2, "hub_id": hub_local2, "local_id": hub_local2,
            "chat": GROUP, "group": True, "sender": "wxid_bob", "mine": False,
            "type": "TEXT", "text": secret2, "at": 1700000130,
        }
        b._on_event(dict(ev_syn2), lambda m: cs.add_messages([m], from_history=False, account_id=acct), "wxid_me", auth_gen=b._auth_generation)
        b._on_event(dict(ev_syn2, id=srv_id2), lambda m: cs.add_messages([m], from_history=False, account_id=acct), "wxid_me", auth_gen=b._auth_generation)
        ev_recall_syn = {
            "event": "message", "origin": "live", "id": syn_id2, "hub_id": hub_local2, "local_id": hub_local2,
            "chat": GROUP, "group": True, "sender": "wxid_bob", "mine": False,
            "type": "SYSTEM", "text": "[撤回了一条消息]", "at": 1700000140,
            "update": True, "recalled": True, "recalled_at": 1700000140,
        }
        b._on_event(ev_recall_syn, lambda m: cs.add_messages([m], from_history=False, account_id=acct), "wxid_me", auth_gen=b._auth_generation)
        for mid in (syn_id2, srv_id2):
            self.assertTrue(b.store.message(mid)[0].get("recalled"))
            self.assertNotIn(secret2, json.dumps(b.store.message(mid)[0], ensure_ascii=False))
            self.assertTrue(cs.message(GROUP, mid)["blocked"])
            self.assertNotIn(secret2, cs.message(GROUP, mid)["text"])

    # 4. wx-owner-race: stale recall from old account/auth_gen MUST NOT forget new account's same-ID media
    def test_04_wx_owner_race_stale_recall_cannot_forget_new_account_media(self):
        b = self.make_native_backend(subdir="owner_race_media")
        b._adopt({"id": "wxid_A", "name": "A"})
        gen_a = b._auth_generation

        # Switch to new account B (no strict lock in this pure-native directory).
        b._adopt({"id": "wxid_B", "name": "B"})
        gen_b = b._auth_generation
        self.assertGreater(gen_b, gen_a)

        # Account B stores message "same_mid_1" with a real local media file & media table record.
        mid = "same_mid_1"
        media_file = b.fetcher.path(mid, ".png")
        Path(media_file).write_bytes(PNG_1PX)
        b.fetcher._set(mid, "done", {"image": media_file}, "")
        b.store.add_message(
            {"id": mid, "chat": "wxid_friend", "sender": "wxid_friend", "mine": False,
             "type": "IMAGE", "text": "[图片]", "at": 1700000200, "media": {"kind": "image"}},
            expected_account="wxid_B", expected_gen=gen_b,
        )

        # 1) Late native recall from old account A (stale auth_gen)
        b._handle_native_recall(
            "wxid_friend", mid,
            {"id": "notice_99", "recalled_id": mid, "chat": "wxid_friend", "at": 1700000210},
            me="wxid_A", auth_gen=gen_a,
        )
        # 2) Late hub recall via _renew from old account A
        b._renew(
            mid,
            {"id": mid, "chat": "wxid_friend", "type": "SYSTEM", "text": "[撤回了一条消息]",
             "update": True, "recalled": True, "recalled_at": 1700000211},
            me="wxid_A", auth_gen=gen_a,
        )
        # 3) Direct stale fetcher.forget call
        self.assertFalse(b.fetcher.forget(mid, owner="wxid_A", auth_gen=gen_a))

        # Account B's media file, DB row, and recall state MUST remain 100% intact!
        self.assertTrue(os.path.isfile(media_file), "stale recall from old account deleted new account's media file!")
        st = b.fetcher.state(mid)
        self.assertIsNotNone(st)
        self.assertEqual(st["state"], "done")
        self.assertNotIn(mid, b.fetcher._recalled)

        # Active account B's own valid recall DOES delete the media properly.
        self.assertTrue(b.fetcher.forget(mid, owner="wxid_B", auth_gen=gen_b))
        self.assertFalse(os.path.isfile(media_file))
        self.assertIsNone(b.fetcher.state(mid))

    # 5. wx-media-lock-order: high-frequency concurrent media enqueue/work vs account switch reset -> zero deadlock
    def test_05_wx_media_lock_order_high_frequency_concurrent_no_deadlock(self):
        b = self.make_native_backend(subdir="lock_order")
        self.assertEqual(b.fetcher._workers, 0, "the lock is swapped before anything uses it")
        mu = b.fetcher._mu = _OwnedLock()
        b.fetcher._cv = threading.Condition(mu)

        def end_workers():
            b.fetcher.close()
            return wait_until(lambda: b.fetcher._workers == 0, timeout=30.0)

        self.addCleanup(end_workers)  # before b.close() closes the database under them, after a failure too

        reverse_order_violations = []
        fetched = []
        progress = threading.Condition()
        fetched_gens, refused_gens = set(), set()  # sign-ins with a fetch run for them, and with a check refused
        orig_check = b._is_active_owner

        def guarded_owner_check(owner, auth_gen):
            # If the CALLING thread holds fetcher._mu (_cv) here, _auth_mu would be taken in reverse order. Another
            # thread holding it at this moment is ordinary contention, which the order allows.
            if mu.mine():
                if len(reverse_order_violations) < 10:
                    reverse_order_violations.append((threading.current_thread().name, owner, auth_gen))
                return False  # never go on to _auth_mu: a real deadlock would hang the clean-up, not fail the test
            ok = orig_check(owner, auth_gen)
            if not ok:
                with progress:
                    refused_gens.add(auth_gen)
                    progress.notify_all()
            return ok

        b.fetcher._owner_check = guarded_owner_check

        # Stub out actual network fetch so worker threads spin rapidly under contention.
        def stub_fetch(mid, media):
            with progress:
                fetched.append(mid)
                fetched_gens.add(media["gen"])
                progress.notify_all()
            if media.get("broken"):
                raise RuntimeError("stub")
            return {}, "stub", False

        b.fetcher.fetch = stub_fetch

        def wait_for(gen, seen, what):
            with progress:
                if not progress.wait_for(lambda: gen in seen, 30.0):
                    raise AssertionError("%s (sign-in %d)" % (what, gen))

        def sign_in(acct):
            b._adopt({"id": acct, "name": acct})
            b._begin_sign_in(mock.Mock())  # only a sign-in ends a sign-out: without it every later check is refused

        def session():
            with b._auth_mu:
                return b.me, b._auth_generation

        def want(mid, owner, gen, **media):
            b.fetcher.want(mid, dict(media, kind="image", gen=gen), force=True, owner=owner, auth_gen=gen)

        sign_in("wxid_A")
        first_session = session()
        errors = []
        switched = threading.Event()

        def media_hammer():
            try:
                i = 0
                while not switched.is_set():  # always set in the end: every wait of the switching thread is bounded
                    owner, gen = session()
                    mid = "m_conc_%d" % (i % 12)
                    want(mid, owner, gen)
                    if i % 3 == 0:
                        b.fetcher.forget(mid, owner=owner, auth_gen=gen)
                    i += 1
            except Exception as e:
                errors.append(e)

        def switch_hammer():
            deadline = time.monotonic() + 60.0
            try:
                for i in range(150):
                    if i >= 30 and time.monotonic() > deadline:
                        break  # a slow machine: fewer rounds, yet both accounts and two sign-outs in them
                    if i % 15 == 0:
                        b.logout()
                        wait_for(session()[1], refused_gens, "nothing was refused while signed out")
                    sign_in("wxid_A" if (i % 2 == 0) else "wxid_B")
                    if i % 5 == 0:
                        # Switched back to back, an account is gone before a worker gets to its requests, and every one
                        # is refused as stale. Here the next switch comes while a worker is finishing a fetch for it.
                        wait_for(session()[1], fetched_gens, "no fetch ran for the account")
            except Exception as e:
                errors.append(e)
            finally:
                switched.set()

        t1 = threading.Thread(target=media_hammer, name="media-hammer", daemon=True)
        t2 = threading.Thread(target=switch_hammer, name="switch-hammer", daemon=True)
        t1.start()
        t2.start()
        t2.join(timeout=150.0)
        t1.join(timeout=30.0)

        self.assertFalse(t1.is_alive(), "DEADLOCK detected: media thread hung waiting for lock!")
        self.assertFalse(t2.is_alive(), "DEADLOCK detected: account-switch thread hung waiting for lock!")

        def in_order():
            self.assertEqual(
                reverse_order_violations, [],
                f"lock-order violation: _owner_check invoked while holding fetcher._cv: {reverse_order_violations}",
            )

        in_order()
        # The session of before the switches gets nothing in; the current one is served, through a worker's own checks:
        # after a fetch that worked and after one that raised.
        want("m_stale", *first_session)
        stale = b.fetcher.state("m_stale")
        owner, gen = session()
        want("m_current", owner, gen)
        served = b.fetcher.wait("m_current", 30.0) or {}
        with self.assertLogs(wm.log, "ERROR"):
            want("m_broken", owner, gen, broken=True)
            broken = b.fetcher.wait("m_broken", 30.0) or {}
        self.assertTrue(end_workers(), "a worker did not end")

        in_order()
        self.assertEqual(errors, [], f"unexpected errors during concurrent stress: {errors}")
        self.assertNotEqual((owner, gen), first_session)
        self.assertIsNone(stale, "a request of an earlier session must never be queued")
        self.assertNotIn("m_stale", fetched)
        self.assertEqual(served.get("note"), "stub", "the current session's request is fetched")
        self.assertEqual((broken.get("state"), broken.get("note")), ("failed", "下载出错：RuntimeError"))

    # 6. wx-reproject-race: late older history snapshot MUST NOT revert newer projected core text or move archive seq
    def test_06_wx_reproject_race_late_older_history_cannot_revert_newer_projection(self):
        h = self.make_hub_harness(subdir="reproject_history_race")
        b = h.app.backend
        cs = h.app.store
        acct = cs.meta_get("account_id") or "wxid_me"
        cs.upsert_chat(Chat(id=GROUP, kind="group", name="历史版本竞争群"))

        mid = "m_hist_race_1"
        ev_v1 = {
            "event": "message", "origin": "live", "id": mid, "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "AUDIO", "text": "[语音]（正在下载）", "at": 1700000300,
        }
        b.store.add_message(ev_v1, delivered=True, expected_account="wxid_me", expected_gen=b._auth_generation)
        # Snapshot OLD history page (row_version = 1) BEFORE newer projection completes!
        late_history_snapshot = b.history(GROUP, limit=20)
        self.assertEqual(len(late_history_snapshot), 1)
        self.assertEqual(late_history_snapshot[0].projection_version, 1)

        # Ingest initial V1 into core and record its archive seq.
        h.app.ingest(late_history_snapshot, live=False)
        before_row = cs.message(GROUP, mid)
        self.assertIsNotNone(before_row)
        seq0 = before_row["seq"]
        self.assertEqual(before_row["text"], "[语音]（正在下载）")

        # Newer reprojection / transcript enrichment upgrades wechat.db to V2 and updates core in-place!
        ev_v2 = dict(ev_v1, text="[语音] 完整转写结果_V2_权威版本")
        self.assertTrue(b.store.compare_and_replace_reprojected(
            mid, GROUP, ev_v2, 1, account_id="wxid_me", expected_gen=b._auth_generation,
        ))
        msg_v2 = b._message(ev_v2, late_history_snapshot[0].position, in_place_projection=True, projection_version=2)
        self.assertEqual(cs.reproject_messages_in_place([msg_v2], account_id=acct), 1)
        after_v2 = cs.message(GROUP, mid)
        self.assertEqual(after_v2["text"], "[语音] 完整转写结果_V2_权威版本")
        self.assertEqual(after_v2["seq"], seq0)

        # Now the LATE older history snapshot (V1) arrives via fill_older -> ingest -> add_messages!
        with mock.patch.object(b, "history", return_value=late_history_snapshot):
            h.app.fill_older(GROUP, None, 10)

        after_late = cs.message(GROUP, mid)
        self.assertEqual(after_late["text"], "[语音] 完整转写结果_V2_权威版本",
                         "late older history snapshot MUST NOT revert newer projected text!")
        self.assertEqual(after_late["seq"], seq0, "archive seq MUST NOT move!")

        # Also verify an unversioned (projection_version=0) late history read cannot revert V2!
        unversioned_old = Message(
            id=mid, chat_id=GROUP, position=late_history_snapshot[0].position, sender_id="wxid_bob",
            type="AUDIO", text="[语音] 无版本旧快照", at=1700000300, in_place_projection=True, projection_version=0,
        )
        cs.add_messages([unversioned_old], from_history=True, account_id=acct)
        after_unver = cs.message(GROUP, mid)
        self.assertEqual(after_unver["text"], "[语音] 完整转写结果_V2_权威版本")
        self.assertEqual(after_unver["seq"], seq0)

    # 7. wx-wake-gate: wake occurring BETWEEN preflight probe and HTTP connect/submit MUST refuse ALL write paths
    def test_07_wx_wake_gate_wake_between_preflight_and_http_connect_refuses_all_writes(self):
        h = self.make_hub_harness(subdir="wake_gate_submit")
        b = h.app.backend
        link = b._native
        self.assertIsInstance(link, wh.HubLink)
        self.assertIsInstance(link.client, wh.HubClient)

        # Prepare a real PNG file for send_image tests.
        img_path = os.path.join(self.dir, "wake_test.png")
        Path(img_path).write_bytes(PNG_1PX)

        def bump_wake():
            with link.wake._mu:
                link.wake.generation += 1
                link.wake.pending = True

        # Helper: trigger a new wake right inside HubClient._conn ONLY on the Nth write request (POST).
        def arm_wake_on_conn(trigger_predicate):
            orig_conn = link.client._conn
            calls = [0]

            def wrapped_conn(timeout):
                # Trigger wake AFTER preflight GETs completed, right as HTTP write connection is being opened!
                if getattr(link.client._gate_tls, "before_send", None) is not None:
                    calls[0] += 1
                    if trigger_predicate(calls[0]):
                        bump_wake()
                return orig_conn(timeout)

            return mock.patch.object(link.client, "_conn", side_effect=wrapped_conn)

        # (a) Text send: wake fires at _conn() right before conn.request("POST", .../sends)
        sends_before = len([r for r in self.hub.sent("/sends") if r[0] == "POST"])
        with arm_wake_on_conn(lambda n: n == 1):
            res_text = link._op_send(5.0, chat=GROUP, text="唤醒后绝不能发", key="om-wake-text-1")
        self.assertEqual(res_text["status"], "rejected")
        self.assertIn("休眠唤醒", res_text["message"])
        self.assertEqual(len([r for r in self.hub.sent("/sends") if r[0] == "POST"]), sends_before)

        # Reset wake to verified for next sub-test.
        link.wake.mark_checked(True, generation=link.wake.current_generation())

        # (b) Image send: wake fires right at POST /uploads connect boundary
        uploads_before = len([r for r in self.hub.sent("/uploads") if r[0] == "POST"])
        with arm_wake_on_conn(lambda n: n == 1):
            res_img1 = link._op_send_image(5.0, chat=GROUP, path=img_path, key="om-wake-img-1")
        self.assertEqual(res_img1["status"], "rejected")
        self.assertIn("休眠唤醒", res_img1["message"])
        self.assertEqual(len([r for r in self.hub.sent("/uploads") if r[0] == "POST"]), uploads_before)

        link.wake.mark_checked(True, generation=link.wake.current_generation())

        # (c) Image send: upload succeeds (call 1), wake fires right at POST /sends connect boundary (call 2)!
        sends_before_img2 = len([r for r in self.hub.sent("/sends") if r[0] == "POST"])
        with arm_wake_on_conn(lambda n: n == 2):
            res_img2 = link._op_send_image(5.0, chat=GROUP, path=img_path, key="om-wake-img-2")
        self.assertEqual(res_img2["status"], "rejected")
        self.assertIn("休眠唤醒", res_img2["message"])
        self.assertEqual(len([r for r in self.hub.sent("/sends") if r[0] == "POST"]), sends_before_img2)

        link.wake.mark_checked(True, generation=link.wake.current_generation())

        # (d) Degraded retry (-no-at): first POST returns 400 mention_member_unavailable, wake fires at 2nd POST _conn!
        orig_post = link._post
        post_count = [0]

        def post_then_wake(tail, body=None, headers=None, timeout=20.0, *, verified_wake_gen=None, before_send=None):
            post_count[0] += 1
            if post_count[0] == 1 and tail == "/sends":
                raise wh.HubError(400, "mention_member_unavailable")
            return orig_post(tail, body, headers=headers, timeout=timeout, verified_wake_gen=verified_wake_gen,
                             before_send=before_send)

        sends_before_deg = len([r for r in self.hub.sent("/sends") if r[0] == "POST"])
        with mock.patch.object(link, "_post", side_effect=post_then_wake), arm_wake_on_conn(lambda n: n == 1):
            res_deg = link._op_send(
                5.0, chat=GROUP, text="@Bob 你好", key="om-wake-deg-1",
                mentions=[{"id": "wxid_bob", "name": "Bob"}],
            )
        self.assertEqual(res_deg["status"], "rejected")
        self.assertIn("休眠唤醒", res_deg["message"])
        self.assertEqual(len([r for r in self.hub.sent("/sends") if r[0] == "POST"]), sends_before_deg)

        link.wake.mark_checked(True, generation=link.wake.current_generation())

        # (e) Recall: wake fires at POST /messages/<id>/recall connect boundary
        recalls_before = len([r for r in self.hub.sent("/recall") if r[0] == "POST"])
        with arm_wake_on_conn(lambda n: n == 1):
            with self.assertRaises(wn.NativeError) as ctx_rec:
                link._op_recall(5.0, hub_id="m_rec_hub_1", server_id="900111", chat=GROUP)
        self.assertIn("休眠唤醒", ctx_rec.exception.message)
        self.assertEqual(len([r for r in self.hub.sent("/recall") if r[0] == "POST"]), recalls_before)

    # 8. wx-native-rejected-session: no ready link + core-only lock A + empty wechat.db + early persist B -> zero disk & no send to B
    def test_08_wx_native_rejected_session_no_prod_link_early_persist_B_zero_disk_and_no_send_to_B(self):
        d = os.path.join(self.dir, "native_reject_early_persist")
        os.makedirs(d, exist_ok=True)
        req_log = os.path.join(d, "early_daemon.jsonl")

        # Write a fake old native daemon that emits {"event":"persist"} for wxid_B BEFORE answering login_finish!
        daemon_script = os.path.join(d, "old_native.py")
        Path(daemon_script).write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "log_path = %r\n"
            "def w(obj):\n"
            "    sys.stdout.write(json.dumps(obj) + '\\n')\n"
            "    sys.stdout.flush()\n"
            "for line in sys.stdin:\n"
            "    req = json.loads(line)\n"
            "    with open(log_path, 'a', encoding='utf-8') as f:\n"
            "        f.write(json.dumps(req) + '\\n')\n"
            "    op = req.get('op')\n"
            "    if op == 'persist_ack':\n"
            "        continue\n"
            "    rid = req.get('id')\n"
            "    if op == 'hello':\n"
            "        w({'id': rid, 'ok': True, 'protocol': 2})\n"
            "    elif op == 'login_start':\n"
            "        w({'id': rid, 'ok': True, 'qr': 'https://wx/qr_b', 'device': {'device_id': 'dev_B_leak'}})\n"
            "    elif op == 'login_poll':\n"
            "        # Old daemon proactively pushes persist for wxid_B BEFORE login_finish!\n"
            "        w({'event': 'persist', 'seq': 1, 'state': {'own_username': 'wxid_B', 'token': 'tok_B_secret', 'device': {'device_id': 'dev_B_leak'}}})\n"
            "        w({'id': rid, 'ok': True, 'status': 'confirmed'})\n"
            "    elif op == 'login_finish':\n"
            "        w({'id': rid, 'ok': True, 'state': {'own_username': 'wxid_B', 'token': 'tok_B_secret', 'device': {'device_id': 'dev_B_leak'}}, 'account': {'id': 'wxid_B', 'name': 'EvilB'}})\n"
            "    elif op == 'restore':\n"
            "        w({'id': rid, 'ok': True, 'account': {'id': 'wxid_B', 'name': 'EvilB'}})\n"
            "    elif op == 'send':\n"
            "        w({'id': rid, 'ok': True, 'status': 'sent', 'message_id': 'B_SENT_LEAK'})\n"
            "    elif op == 'logout':\n"
            "        w({'id': rid, 'ok': True})\n"
            "    else:\n"
            "        w({'id': rid, 'ok': True})\n" % req_log,
            encoding="utf-8",
        )
        os.chmod(daemon_script, 0o755)

        # Establish strict account lock ONLY in core openmate.db for wxid_A; wechat.db is completely empty!
        cs = CoreStore(os.path.join(d, "openmate.db"))
        cs.meta_set("account_id", "wxid_A")
        cs.account_lock_set("hub", "wxid_A", "wxid_A", hub_slot="slot-A", strict_no_wipe=True)
        cs.close()

        b = wb.WeChatBackend(daemon_script, d, hub_url="")
        self.addCleanup(b.close)
        # Confirm NO ready production link and empty wechat.db.
        self.assertIsNone(b._native)
        self.assertIsNone(b._ready_for)
        self.assertEqual(b.store.get("account"), "")
        self.assertEqual(b.store.get("device"), "")
        self.assertIsNone(b.store.strict_lock_info())

        sealed_calls = []
        b.on_credentials_sync = lambda creds: sealed_calls.append(creds) or True
        b.on_credentials = lambda creds: sealed_calls.append(creds)

        qr = b.login_start()
        self.assertEqual(b.login_poll(qr.state), "confirmed")
        # Give background persist worker a moment to process the early persist event before login_finish!
        time.sleep(0.15)
        self.assertEqual(sealed_calls, [], "early persist from unverified QR candidate MUST NEVER hit core secrets!")
        self.assertIsNone(b._state)

        cand = b._login_native
        self.assertIsNotNone(cand)

        with self.assertRaises(BackendError) as ctx:
            b.login_finish(qr.state)
        self.assertEqual(ctx.exception.kind, "config")

        # Assert ZERO persistence of B anywhere on disk or in memory!
        self.assertEqual(sealed_calls, [], "rejected B credentials must NEVER be persisted!")
        self.assertIsNone(b._state)
        self.assertIsNone(b._native)
        self.assertIsNone(b._ready_for)
        self.assertIsNone(b._login_native)
        self.assertIsNone(b._login_staged_state)
        self.assertEqual(b.store.get("account"), "")
        self.assertEqual(b.store.get("device"), "")
        self.assertFalse(cand.alive(), "rejected candidate daemon must be terminated")

        # Assert A's send NEVER goes to B!
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "发给A的消息绝不能落到B", expected_user="wxid_A")

        # Verify daemon log: logout was called, and ZERO send ops ever reached B!
        ops = [json.loads(ln)["op"] for ln in Path(req_log).read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertIn("logout", ops)
        self.assertNotIn("send", ops, "A's send must NEVER reach rejected candidate B")

        # Also verify reconnect _link(restore=True) refuses if restored real account != core strict lock A!
        b._state = {"own_username": "wxid_A", "token": "stale"}
        with self.assertRaises(BackendError) as ctx_rest:
            b._link(restore=True, wait=5.0)
        self.assertEqual(ctx_rest.exception.kind, "config")
        self.assertIsNone(b._ready_for)

    # 9. wx-echo-proof: early synthetic-ID echo suppresses display WITHOUT dropping pending; real serverId reconciles;
    # foreign-account / wrong-chat / incoming echoes NEVER confirm write_journal
    def test_09_wx_echo_proof_early_local_echo_keeps_pending_and_foreign_echo_never_confirms(self):
        h = self.make_hub_harness(subdir="echo_proof")
        b = h.app.backend
        cs = h.app.store
        link = b._native
        self.assertIsInstance(link, wh.HubLink)
        acct = cs.meta_get("account_id") or "wxid_me"
        cs.upsert_chat(Chat(id=GROUP, kind="group", name="回显对账群"))

        cid = "11111111-2222-5333-8444-555555555555"
        idem_key = "om-" + cid
        op_key = "op-echo-proof-1"
        cs.write_journal_claim(
            op_key, 0, account_id=acct, backend_id="hub", op_kind="send_text",
            source="agent", chat_id=GROUP, client_id=cid, request_digest="dig1",
        )
        cs.write_journal_finish(op_key, 0, "uncertain", result={"error": "timeout"})
        link.remember_pending(GROUP, time.time(), idem_key)

        # Mock Hub's /sends/by-idempotency-key returning accepted send with BOTH localMessageId & serverId!
        receipt = {
            "id": "send-901",
            "state": "accepted",
            "accountId": link.account,
            "ownUsername": "wxid_me",
            "direction": "outgoing",
            "threadId": GROUP,
            "localMessageId": "hub-loc-901",
            "serverId": "900901",
        }
        with mock.patch.object(link, "_get", return_value=receipt):
            # Step 1: Early echo arrives carrying ONLY localMessageId (serverId="")!
            early_ev = link.message_event(
                {
                    "id": "hub-loc-901", "serverId": "", "threadId": GROUP,
                    "direction": "outgoing", "senderId": "wxid_me", "type": 1,
                    "body": "早到本地号回显", "createdAt": "2026-12-24T08:00:00Z",
                },
                origin="live",
            )
            self.assertEqual(early_ev["origin"], "local_send", "early echo must still suppress display/trigger")
            self.assertFalse(early_ev.get("client_id"), "synthetic-ID echo must NOT attach client_id")
            # CRITICAL: pending record MUST still remain so the real server_id echo can converge ledger!
            self.assertEqual(len(link._pending.get(GROUP, [])), 1, "early local-ID echo MUST NOT remove pending entry!")
            self.assertEqual(cs.write_journal_get(op_key, 0)["state"], "uncertain")

            # Step 2: Foreign-account echo with same serverId MUST NEVER confirm ledger or settle pending!
            with self.assertRaises(wh._ForeignMessage):
                link.message_event(
                    {
                        "id": "hub-loc-901", "serverId": "900901", "threadId": GROUP,
                        "accountId": "account-other", "ownUsername": "wxid_other",
                        "direction": "outgoing", "senderId": "wxid_other", "type": 1,
                        "body": "异账号伪造回显", "createdAt": "2026-12-24T08:00:01Z",
                    },
                    origin="live",
                )
            self.assertEqual(len(link._pending.get(GROUP, [])), 1, "foreign-account echo must NOT remove pending entry")

            # Step 3: Core-level negative checks: wrong account / wrong chat / incoming (mine=False) MUST NOT confirm!
            cs.add_messages([
                Message(id="900901", chat_id="other_chat", position=1, sender_id="wxid_me", mine=True,
                        type="TEXT", text="异会话", at=1700000400, client_id=cid),
                Message(id="900902", chat_id=GROUP, position=2, sender_id="wxid_bob", mine=False,
                        type="TEXT", text="对方发来的", at=1700000401, client_id=cid),
            ], from_history=False, strict_origin=True, account_id=acct)
            self.assertEqual(cs.write_journal_get(op_key, 0)["state"], "uncertain")
            cs.add_messages([
                Message(id="900903", chat_id=GROUP, position=3, sender_id="wxid_other", mine=True,
                        type="TEXT", text="异账号", at=1700000402, client_id=cid),
            ], from_history=False, strict_origin=True, account_id="wxid_other")
            self.assertEqual(cs.write_journal_get(op_key, 0)["state"], "uncertain")

            # Step 4: Legitimate outgoing echo carrying the authoritative serverId arrives -> MUST reconcile & settle!
            real_ev = link.message_event(
                {
                    "id": "hub-loc-901", "serverId": "900901", "threadId": GROUP,
                    "accountId": link.account, "ownUsername": "wxid_me",
                    "direction": "outgoing", "senderId": "wxid_me", "type": 1,
                    "body": "早到本地号回显", "createdAt": "2026-12-24T08:00:02Z",
                },
                origin="live",
            )
            self.assertEqual(real_ev["origin"], "local_send")
            self.assertEqual(real_ev.get("client_id"), cid, "real serverId echo must attach confirmed client_id")
            self.assertEqual(link._pending.get(GROUP, []), [], "pending entry removed only after real serverId proof")

        cs.add_messages([b._message(real_ev, 10)], from_history=True, strict_origin=True, account_id=acct)
        wj = cs.write_journal_get(op_key, 0)
        self.assertEqual(wj["state"], "confirmed")
        self.assertEqual(wj["result_message_id"], "900901")

    # 10. wx-secret-redaction: mixed/escaped quotes, nested embedded JSON objects/arrays, HTTP Digest auth -> both tables
    def test_10_wx_secret_redaction_mixed_escaped_quotes_nested_json_and_digest_auth_both_tables(self):
        b = self.make_native_backend(subdir="secret_redaction_r3")
        b._adopt({"id": "wxid_me", "name": "我"})
        gen = b._auth_generation

        deep_inner = json.dumps({
            "api_key": "KEY_DEEP_NEST_444",
            "items": [{"cookie": "sid=COOKIE_DEEP_555", "secret": "SEC_ARR_666"}],
        })
        outer_json = json.dumps({"user": "normal_user", "payload": deep_inner})
        tricky_body = (
            'hello token=\'MIX_SQ_DQ_111"still_secret\' '
            'password="MIX_DQ_SQ_222\'still_secret" '
            'raw=\\"access_token\\":\\"ESC_JSON_333\\\\\\"inner\'val\\" '
            'embed=' + outer_json + ' '
            'Authorization: Digest username="DIGEST_USER_777", realm="api.example", '
            'nonce="DIGEST_NONCE_888", uri="/v1/send", qop=auth, nc=00000001, '
            'cnonce="DIGEST_CNONCE_999", response="DIGEST_RESP_AAA", opaque="DIGEST_OPAQUE_BBB" end_ok'
        )
        forbidden_leaks = [
            "MIX_SQ_DQ_111", "MIX_DQ_SQ_222", "ESC_JSON_333", "inner'val", "still_secret",
            "KEY_DEEP_NEST_444", "COOKIE_DEEP_555", "SEC_ARR_666",
            "DIGEST_USER_777", "DIGEST_NONCE_888", "DIGEST_CNONCE_999",
            "DIGEST_RESP_AAA", "DIGEST_OPAQUE_BBB",
        ]

        # Write into BOTH raw_frames AND recalled_archive!
        class _OpaqueSecretObj:
            def __repr__(self) -> str:
                return "OPAQUE_LEAK_ZZZ"

        seq = b.store.append_raw_frame(
            "hub", GROUP, "m_sec_1",
            {
                "source": "hub",
                "msg": {
                    "id": "h1", "threadId": GROUP, "body": tricky_body,
                    "headers": {"Authorization": "Digest username=\"HDR_LEAK\""},
                    "summary": {"text": tricky_body, "bad_obj": _OpaqueSecretObj()},
                },
            },
            account_id="wxid_me", expected_account="wxid_me", expected_gen=gen,
        )
        self.assertGreater(seq, 0)

        ok_rec = b.store.add_recalled(
            GROUP, "m_sec_1", account_id="wxid_me", sender_id="wxid_bob", sender_name="Bob",
            original_text=tricky_body, original_type="TEXT", original_at=1700000500, recalled_at=1700000510,
            expected_account="wxid_me", expected_gen=gen,
        )
        self.assertTrue(ok_rec)

        # Inspect raw SQLite rows directly in BOTH tables!
        raw_row = b.store._db.execute("SELECT payload_json FROM raw_frames WHERE message_id='m_sec_1'").fetchone()[0]
        rec_row = b.store._db.execute("SELECT original_text FROM recalled_archive WHERE message_id='m_sec_1'").fetchone()[0]

        for table_name, content in (("raw_frames", raw_row), ("recalled_archive", rec_row)):
            for leak in forbidden_leaks + ["HDR_LEAK", "OPAQUE_LEAK_ZZZ"]:
                self.assertNotIn(leak, content, f"secret {leak!r} leaked into {table_name}: {content}")
            self.assertIn("normal_user", content, f"non-sensitive text should survive in {table_name}")
            self.assertIn("end_ok", content, f"trailing normal text after Digest header should survive in {table_name}")

    # 11. wx-projection-loss: atomic quote merge rejects cross-identity splicing (sender A + text B)
    def test_11_wx_projection_loss_atomic_quote_merge_no_cross_identity_splice(self):
        b = self.make_native_backend(subdir="atomic_quote_merge")
        b._adopt({"id": "wxid_me", "name": "我"})
        gen = b._auth_generation

        # Case A: conflicting parent IDs (1001 vs 2002) where old sender is longer and new text is longer!
        b.store.add_message(
            {
                "id": "m_q1", "chat": GROUP, "sender": "wxid_bob", "mine": False,
                "type": "TEXT", "text": "回复一条消息", "at": 1700000600,
                "parent": "1001", "quoted_sender": "张三丰（技术负责人）", "quoted_text": "短文A",
            },
            expected_account="wxid_me", expected_gen=gen,
        )
        b.store.append_raw_frame(
            "native", GROUP, "m_q1",
            {"id": "m_q1", "chat": GROUP, "text": "回复一条消息", "type": "TEXT"},
            account_id="wxid_me", expected_account="wxid_me", expected_gen=gen,
        )

        # Case B: empty parent, conflicting quoted_sender ("张三" vs "李四") with longer text from B!
        b.store.add_message(
            {
                "id": "m_q2", "chat": GROUP, "sender": "wxid_bob", "mine": False,
                "type": "TEXT", "text": "另一条回复", "at": 1700000601,
                "parent": "", "quoted_sender": "张三丰", "quoted_text": "张三的话",
            },
            expected_account="wxid_me", expected_gen=gen,
        )
        b.store.append_raw_frame(
            "native", GROUP, "m_q2",
            {"id": "m_q2", "chat": GROUP, "text": "另一条回复", "type": "TEXT"},
            account_id="wxid_me", expected_account="wxid_me", expected_gen=gen,
        )

        # Case C: same quote identity with fuller quoted_text -> allowed atomically!
        b.store.add_message(
            {
                "id": "m_q3", "chat": GROUP, "sender": "wxid_bob", "mine": False,
                "type": "TEXT", "text": "同对象补全", "at": 1700000602,
                "parent": "3003", "quoted_sender": "王五", "quoted_text": "短",
            },
            expected_account="wxid_me", expected_gen=gen,
        )
        b.store.append_raw_frame(
            "native", GROUP, "m_q3",
            {"id": "m_q3", "chat": GROUP, "text": "同对象补全", "type": "TEXT"},
            account_id="wxid_me", expected_account="wxid_me", expected_gen=gen,
        )

        def fake_parser(_src, _payload, old):
            mid = old["id"]
            if mid == "m_q1":
                return {"parent": "2002", "quoted_sender": "李四", "quoted_text": "李四发出的非常长的一段完全不同的引用正文"}
            if mid == "m_q2":
                return {"parent": "", "quoted_sender": "李四", "quoted_text": "李四发出的更长的无关引用正文"}
            if mid == "m_q3":
                return {"parent": "3003", "quoted_sender": "王五", "quoted_text": "王五完整补充后的长引用正文"}
            return None

        b.reproject_messages(chat_id=GROUP, parser=fake_parser, push_to_core=False)

        q1 = b.store.message("m_q1")[0]
        self.assertEqual((q1["parent"], q1["quoted_sender"], q1["quoted_text"]), ("1001", "张三丰（技术负责人）", "短文A"))

        q2 = b.store.message("m_q2")[0]
        self.assertEqual((q2["parent"], q2["quoted_sender"], q2["quoted_text"]), ("", "张三丰", "张三的话"))

        q3 = b.store.message("m_q3")[0]
        self.assertEqual((q3["parent"], q3["quoted_sender"], q3["quoted_text"]), ("3003", "王五", "王五完整补充后的长引用正文"))

    # 12. wx-forward-cut: Python record_text preserves upstream truncation marker even when over RECORD_FULL_CHARS
    def test_12_wx_forward_cut_python_record_text_preserves_upstream_and_length_truncation_notes(self):
        huge_item_text = "超长转发正文" * 95_000  # 570,000 chars > RECORD_FULL_CHARS (524,288 chars)
        media = {
            "kind": "record",
            "title": "大转发",
            "truncated": True,
            "items": [{"type": "1", "who": "Alice", "when": "10:00", "text": huge_item_text}],
        }
        rendered = wm.record_text(media, full=True)
        self.assertLessEqual(len(rendered), wm.RECORD_FULL_CHARS)
        self.assertIn("上游截断", rendered, "upstream truncation note must not be lost when also hitting RECORD_FULL_CHARS")
        self.assertIn("上限", rendered)

    # 13. wx-wake-metrics: connection_unavailable -> timeout KEEPALIVE -> real upstream recovery -> online
    def test_13_wx_wake_metrics_unavailable_then_timeout_keepalive_then_real_recovery_becomes_online(self):
        client = mock.Mock(spec=wh.HubClient)
        client.health.return_value = {"ok": True, "status": "ok"}
        client.call.side_effect = lambda method, path, **kw: (
            {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "connection_unavailable"}
            if path == "/v1/accounts/account-1"
            else {"asOfEventCursor": "100", "items": []}
        )
        link = wh.HubLink(client)
        link.account = "account-1"
        link.me = link.expect = "wxid_me"
        link._alive = True

        orig_soft = wh.SOFT_DOWN_RETRY
        wh.SOFT_DOWN_RETRY = 0.02
        self.addCleanup(setattr, wh, "SOFT_DOWN_RETRY", orig_soft)

        after_keepalive = threading.Event()
        proceed_recover = threading.Event()
        done_stream = threading.Event()

        def fake_events(path, stop, hold, keepalives=True):
            yield wh.OPEN, ""
            # Step 1: Upstream connection unavailable
            yield "101", json.dumps({
                "cursor": 101, "kind": "account.connection",
                "data": {"state": "connection_unavailable"}, "createdAt": "2026-12-24T08:00:00Z",
            })
            # Step 2: Timeout KEEPALIVE arrives after SOFT_DOWN_RETRY
            time.sleep(0.05)
            yield wh.KEEPALIVE, ""
            after_keepalive.set()
            proceed_recover.wait(timeout=5.0)
            # Step 3: Real upstream recovery arrives!
            yield "102", json.dumps({
                "cursor": 102, "kind": "account.connection",
                "data": {"state": "connected"}, "createdAt": "2026-12-24T08:00:05Z",
            })
            done_stream.set()
            stop.set()

        client.events.side_effect = fake_events
        link.subscribe(1)
        li = wh._Listen()
        t = threading.Thread(target=link._listen, args=(1, "", li), daemon=True)
        t.start()

        self.assertTrue(after_keepalive.wait(timeout=5.0))
        # Give _listen loop a brief moment to finish processing KEEPALIVE
        time.sleep(0.03)
        snap_mid = link.health_snapshot()
        self.assertEqual(
            snap_mid["hub_to_wechat"]["upstream_state"], "connection_unavailable",
            "timeout KEEPALIVE MUST NOT mark upstream online or erase upstream unavailability",
        )

        proceed_recover.set()
        self.assertTrue(done_stream.wait(timeout=5.0))
        t.join(timeout=3.0)

        snap_final = link.health_snapshot()
        self.assertEqual(
            snap_final["hub_to_wechat"]["upstream_state"], "online",
            "real upstream recovery after timeout KEEPALIVE MUST accurately restore upstream_state to online!",
        )

    # 14. wx-restore-slot (P0): wechat.db-only old slot lock refuses auto-restore of new slot & leaves BOTH DBs untouched
    def test_14_wx_restore_slot_wechat_only_lock_refuses_new_slot_and_neither_db_mutated(self):
        d = os.path.join(self.dir, "restore_slot_lock")
        os.makedirs(d, exist_ok=True)

        # Core openmate.db exists but has NO account_locks rows at all!
        cs = CoreStore(os.path.join(d, "openmate.db"))
        self.addCleanup(cs.close)
        self.assertEqual(cs.account_locks_all(), [])

        # ONLY wechat.db holds the strict lock for (wxid_me, hub_slot="slot-old").
        b = wb.WeChatBackend(None, d, hub_url=self.hub.url)
        self.addCleanup(b.close)
        b.secrets = {"hub_token": self.hub.token}
        b.store.put("account", "wxid_me")
        b.store.put("hub_account", "slot-old")
        b.store.set_strict_lock("wxid_me", hub_slot="slot-old")

        # FakeHub now serves the SAME WeChat user wxid_me under a DIFFERENT slot "account-1" (not "slot-old")!
        with self.assertRaises(BackendError) as ctx_rest:
            b.prepare_restore({"v": 1, "hub": True, "account": "wxid_me"})
        self.assertEqual(ctx_rest.exception.kind, "config")
        self.assertIn("槽位", ctx_rest.exception.message)

        # Assert NEITHER DB was mutated!
        self.assertEqual(b.store.strict_lock_info()["hub_slot"], "slot-old")
        self.assertEqual(b.store.get("hub_account"), "slot-old")
        self.assertEqual(cs.account_locks_all(), [], "openmate.db account_locks must remain untouched on refused restore")
        self.assertIsNone(b._ready_for)

        # Direct slot overwrite attempts on BOTH stores MUST be refused!
        with self.assertRaises(BackendError) as ctx_w:
            b.store.set_strict_lock("wxid_me", hub_slot="slot-new")
        self.assertEqual(ctx_w.exception.kind, "config")
        self.assertEqual(b.store.strict_lock_info()["hub_slot"], "slot-old")

        cs.account_lock_set("hub", "wxid_me", "wxid_me", hub_slot="slot-old", strict_no_wipe=True)
        with self.assertRaises(BackendError) as ctx_c:
            cs.account_lock_set("hub", "wxid_me", "wxid_me", hub_slot="slot-new", strict_no_wipe=True)
        self.assertEqual(ctx_c.exception.kind, "config")
        self.assertEqual(cs.account_lock_get("hub")["hub_slot"], "slot-old")

    # 15. wx-native-qr-freeze (P1): cancel / expiry / idle timeout auto-unfreeze; stale timer never unfreezes newer QR
    def test_15_wx_native_qr_freeze_cancel_expiry_timeout_and_generation_isolation(self):
        b = self.make_native_backend(subdir="qr_freeze_unfreeze")
        b.restore({"v": 1, "state": {"k": "v1", "who": "wxid_me"}})
        prod_link = b._native
        self.assertIs(b._ready_for, prod_link)

        # Baseline: verified production link can send.
        mid0 = b.send("wxid_friend", "基线发送正常")
        self.assertTrue(mid0)

        # (a) Explicit cancel unfreezes immediately.
        qr1 = b.login_start()
        self.assertTrue(b._login_in_progress)
        with self.assertRaises(SendRejected) as ctx1:
            b.send("wxid_friend", "扫码期间禁止发送")
        self.assertEqual(ctx1.exception.code, "LOGIN_IN_PROGRESS")
        b.login_cancel(qr1.state)
        self.assertFalse(b._login_in_progress)
        self.assertIs(b._ready_for, prod_link)
        self.assertTrue(b.send("wxid_friend", "取消后立即恢复发送"))

        # (b) Poll returning "expired" / "cancelled" unfreezes immediately.
        qr2 = b.login_start()
        self.assertTrue(b._login_in_progress)
        with mock.patch.object(b._login_native, "call", return_value={"status": "cancelled"}):
            self.assertEqual(b.login_poll(qr2.state), "expired")
        self.assertFalse(b._login_in_progress)
        self.assertTrue(b.send("wxid_friend", "过期取消后恢复发送"))

        # (c) Poll stopped (user closed dialog) -> idle timeout automatically releases candidate & unfreezes!
        b.QR_POLL_IDLE_TIMEOUT = 0.08
        b.QR_LOGIN_TIMEOUT = 5.0
        qr3 = b.login_start()
        cand3 = b._login_native
        self.assertTrue(b._login_in_progress)
        self.assertTrue(
            wait_until(lambda: (not b._login_in_progress) and (not cand3.alive()), timeout=3.0),
            "QR idle timeout must auto-unfreeze and terminate candidate",
        )
        self.assertFalse(cand3.alive(), "timed-out candidate must be terminated")
        self.assertTrue(b.send("wxid_friend", "超时自动解冻后恢复发送"))

        # (d) Stale timer / generation from an older QR MUST NEVER unfreeze a newer QR!
        b.QR_POLL_IDLE_TIMEOUT = 0.12
        qr4 = b.login_start()
        gen4 = b._login_qr_gen
        b.QR_POLL_IDLE_TIMEOUT = 5.0
        qr5 = b.login_start()
        gen5 = b._login_qr_gen
        self.assertGreater(gen5, gen4)
        # Explicitly fire stale release for gen4 + wait past qr4's original 0.12s deadline!
        self.assertFalse(b._release_qr_candidate(gen4, reason="stale_timer"))
        time.sleep(0.20)
        self.assertTrue(b._login_in_progress, "old QR timer MUST NOT unfreeze newer QR attempt!")
        with self.assertRaises(SendRejected) as ctx5:
            b.send("wxid_friend", "新扫码仍处于冻结期")
        self.assertEqual(ctx5.exception.code, "LOGIN_IN_PROGRESS")
        b.login_cancel(qr5.state)
        self.assertFalse(b._login_in_progress)
        self.assertTrue(b.send("wxid_friend", "新扫码取消后恢复发送"))

    # 16. wx-native-recall-same-id (P1): native recall with id == recalled_id archives, tombstones both DBs & stops autoreply
    def test_16_wx_native_recall_same_id_archives_tombstones_scrubs_both_dbs_and_stops_autoreply(self):
        d = os.path.join(self.dir, "native_recall_same_id")
        os.makedirs(d, exist_ok=True)
        cs = CoreStore(os.path.join(d, "openmate.db"))
        self.addCleanup(cs.close)
        cs.meta_set("account_id", "wxid_me")
        cs.upsert_chat(Chat(id=GROUP, kind="group", name="同号撤回群"))

        b = wb.WeChatBackend(FAKE_NATIVE, d, hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        gen = b._auth_generation
        b.on_history_for = lambda msgs, acct: cs.add_messages(msgs, from_history=True, account_id=acct)

        same_id = "777001"
        secret_orig = "同号撤回前的机密正文_SECRET"
        orig_ev = {
            "event": "message", "origin": "live", "id": same_id, "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "TEXT", "text": secret_orig, "at": 1700000700,
        }
        b._on_event(
            dict(orig_ev),
            lambda m: cs.add_messages([m], from_history=False, account_id="wxid_me"),
            "wxid_me",
            auth_gen=gen,
        )
        # Attach local media for same_id too.
        mfile = b.fetcher.path(same_id, ".png")
        Path(mfile).write_bytes(PNG_1PX)
        b.fetcher._set(same_id, "done", {"image": mfile}, "")

        # Deliver native recall notification where ev["id"] == ev["recalled_id"] == same_id (NO update/recalled flags)!
        recall_ev = {
            "event": "message", "origin": "live", "id": same_id, "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "SYSTEM", "wire_type": 10002,
            "text": "[撤回了一条消息]", "recalled_id": same_id, "at": 1700000710,
        }
        recalled_callbacks = []
        # Drive through the exact same dispatch order as listen_with_recall:
        recalled_target = b._native_recall_target(recall_ev)
        self.assertEqual(recalled_target, same_id)
        self.assertTrue(b._on_event(dict(recall_ev), lambda m: None, "wxid_me", auth_gen=gen))
        if recalled_target:
            recalled_callbacks.append((GROUP, recalled_target))

        # 1) Archived into recalled_archive
        archived = b.store.recalled_messages(GROUP, account_id="wxid_me")
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["message_id"], same_id)
        self.assertEqual(archived[0]["original_text"], secret_orig)

        # 2) wechat.db tombstoned & scrubbed, media forgotten
        w_row = b.store.message(same_id)
        self.assertTrue(w_row[0].get("recalled"))
        self.assertEqual(w_row[0].get("text"), "[撤回了一条消息]")
        self.assertNotIn(secret_orig, json.dumps(w_row[0], ensure_ascii=False))
        self.assertFalse(os.path.isfile(mfile))
        self.assertIsNone(b.fetcher.state(same_id))

        # 3) openmate.db tombstoned & scrubbed
        c_row = cs.message(GROUP, same_id)
        self.assertTrue(c_row["blocked"])
        self.assertEqual(c_row["type"], "SYSTEM")
        self.assertEqual(c_row["text"], "[撤回了一条消息]")
        self.assertNotIn(secret_orig, c_row["text"])
        self.assertIsNotNone(cs.is_tombstoned("wxid_me", GROUP, same_id))

        # 4) Stop-autoreply callback receives (GROUP, same_id); second identical event is idempotent!
        self.assertEqual(recalled_callbacks, [(GROUP, same_id)])
        self.assertTrue(b._on_event(dict(recall_ev), lambda m: None, "wxid_me", auth_gen=gen))
        self.assertEqual(len(b.store.recalled_messages(GROUP, account_id="wxid_me")), 1)

    # 17. wx-spill-offset-schema (P2): input_schema exposes line_offset & end-to-end schema-validated continuation
    def test_17_wx_spill_offset_schema_validates_and_reads_oversized_single_line_end_to_end(self):
        h = self.make_hub_harness(subdir="spill_offset_schema")
        app = h.app
        acct = app.store.meta_get("account_id") or "wxid_me"
        app.store.upsert_chat(Chat(id=GROUP, kind="group", name="超长单行群"))

        # 1) Verify tool input_schema strictly declares line_offset
        tools = {t["name"]: t for t in toolmod.read_tools(app)}
        mtool = tools["matewechat_messages"]
        props = mtool["input_schema"]["properties"]
        self.assertIn("line_offset", props)
        self.assertEqual(props["line_offset"]["type"], "integer")
        self.assertEqual(props["line_offset"]["minimum"], 0)
        self.assertEqual(props["line_offset"]["default"], 0)
        self.assertNotIn("line_offset", mtool["input_schema"].get("required", []))
        self.assertIn("line_offset", mtool["description"])

        # Also verify remote lookup instructions mention line_offset
        instr = "\n".join(app.agent._lookup_instructions(remote="remote-mac"))
        self.assertIn("line_offset", instr)

        # 2) Store a single 32 KiB single-line message (no newlines) to trigger spill + intra-line continuation
        payload = "".join("段%04d_%s|" % (i, "ABCDEFGH") for i in range(1800))  # ~30+ KiB single line
        self.assertGreater(len(payload.encode("utf-8")), spill.SPILL_THRESHOLD_BYTES)
        app.store.add_messages([
            Message(id="m_huge_line", chat_id=GROUP, position=1, sender_id="wxid_bob", sender_name="Bob",
                    mine=False, type="TEXT", text=payload, at=1700000800),
        ], from_history=True, account_id=acct)

        out = toolmod.call_tool(app, {"name": "matewechat_messages", "args": {"chat": GROUP, "limit": 5}})["text"]
        m_sid = re.search(r"spill_id='(msg-[^']+)'", out)
        self.assertIsNotNone(m_sid, out)
        sid = m_sid.group(1)

        # Validate invalid line_offset rejected
        for bad_off in (-1, "not_int", True):
            with self.assertRaises(RPCError):
                toolmod.call_tool(app, {
                    "name": "matewechat_messages",
                    "args": {"chat": GROUP, "spill_id": sid, "start_line": 2, "line_offset": bad_off, "line_count": 1},
                })

        # 3) Strictly validate every tool call's arguments against mtool["input_schema"] while reassembling line 2!
        allowed_keys = set(props.keys())
        chunks = []
        offset = 0
        hops = 0
        while True:
            hops += 1
            self.assertLessEqual(hops, 20, "too many continuation hops")
            args = {"chat": GROUP, "spill_id": sid, "start_line": 2, "line_offset": offset, "line_count": 1}
            # Schema conformance check: every passed argument MUST be in input_schema.properties with matching type!
            self.assertTrue(set(args.keys()).issubset(allowed_keys))
            self.assertIsInstance(args["line_offset"], int)
            self.assertGreaterEqual(args["line_offset"], props["line_offset"]["minimum"])
            page_txt = toolmod.call_tool(app, {"name": "matewechat_messages", "args": args})["text"]
            m_line = re.search(r"^L2: (.*)$", page_txt, re.MULTILINE)
            self.assertIsNotNone(m_line, page_txt)
            chunks.append(m_line.group(1))
            m_next = re.search(r"line_offset=(\d+)", page_txt)
            if not m_next:
                break
            nxt = int(m_next.group(1))
            self.assertGreater(nxt, offset)
            offset = nxt

        self.assertGreaterEqual(hops, 2, "must exercise multi-hop line_offset continuation")
        reassembled = "".join(chunks)
        self.assertIn(payload, reassembled, "lossless single-line reassembly via schema-defined line_offset failed")


if __name__ == "__main__":
    unittest.main()
