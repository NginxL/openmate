"""Round-2 Codex code-review reproduction & negative tests covering all WeChat/Core findings (#1-#20, #22-#23).

#21 (feishu-thread-tombstone) is tested in extensions/openmate-feishu/tests/test_external_backend.py,
and Rust native tests for #6, #11, #17 live in native/matewechat-native/src/{main,message}.rs.

Pure Python 3.9+ standard library.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import sqlite3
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
from openmate_core.channel import _picture_keys  # noqa: E402
from openmate_core.store import Store as CoreStore  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402
from openmate_wechat import backend as wb, hub as wh, media as wm, platform  # noqa: E402

GROUP = "1001@chatroom"
PNG_A = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)
PNG_B = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _Round2Base(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="om-wx-r2-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.hub.contacts.update({
            "wxid_me": {"id": "wxid_me", "nickname": "我"},
            "wxid_friend": {"id": "wxid_friend", "nickname": "老友"},
            "wxid_chan": {"id": "wxid_chan", "nickname": "渠道好友"},
            "wxid_bob": {"id": "wxid_bob", "nickname": "Bob"},
            GROUP: {"id": GROUP, "nickname": "核心测试群"},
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

    def send_posts(self):
        return [r for r in self.hub.sent("/sends") if r[0] == "POST"]


class Round2P0FixesTest(_Round2Base):
    """P0 #1 - #11 reproduction and negative tests."""

    # 1. wx-mode-lock: core lock query exception MUST fail-closed (never return [] and allow native wipe)
    def test_01_wx_mode_lock_core_query_error_fail_closed_and_tx_recheck(self):
        d = os.path.join(self.dir, "mode_lock_err")
        os.makedirs(d, exist_ok=True)

        # Establish strict lock ONLY in core openmate.db (NOT in local wechat.db kv).
        cs = CoreStore(os.path.join(d, "openmate.db"))
        cs.meta_set("account_id", "wxid_A")
        cs.account_lock_set("hub", "wxid_A", "wxid_A", hub_slot="slot-1", strict_no_wipe=True)
        cs.close()

        nb = wb.WeChatBackend(None, d, hub_url="")
        self.addCleanup(nb.close)
        nb.store.put("account", "wxid_A")
        nb.store.add_message({"id": "keep-1", "chat": "wxid_friend", "type": "TEXT", "text": "核心锁保护的数据", "at": 1700000000})
        self.assertIsNone(nb.store.strict_lock_info(), "local kv must have no strict lock in this scenario")

        # (a) When querying core openmate.db raises sqlite3.OperationalError -> MUST fail-closed (refuse _adopt & wipe)!
        with mock.patch.object(wb.sqlite3, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertTrue(nb.forbids_account_switch, "forbids_account_switch must fail-closed on query error")
            with self.assertRaises(BackendError) as ctx_adopt:
                nb._adopt({"id": "wxid_B", "name": "B"})
            self.assertEqual(ctx_adopt.exception.kind, "config")
            with self.assertRaises(BackendError) as ctx_wipe:
                nb.store.wipe()
            self.assertEqual(ctx_wipe.exception.kind, "config")

        # Data MUST still be intact!
        self.assertIsNotNone(nb.store.message("keep-1"))
        self.assertEqual(nb.store.get("account"), "wxid_A")

        # (b) Even with a corrupted openmate.db file on disk -> fail-closed!
        with open(os.path.join(d, "openmate.db"), "wb") as f:
            f.write(b"NOT_A_VALID_SQLITE_FILE_CORRUPTED")
        with self.assertRaises(BackendError) as ctx_corrupt:
            nb._adopt({"id": "wxid_B", "name": "B"})
        self.assertEqual(ctx_corrupt.exception.kind, "config")
        with self.assertRaises(BackendError):
            nb.store.wipe()
        self.assertIsNotNone(nb.store.message("keep-1"))

    # 2. wx-direct-slot: detail slot overrides list slot; conflict/missing rejects login & rolls back ready state
    def test_02_wx_direct_slot_detail_conflict_missing_and_take_rollback(self):
        h = self.make_hub_harness(subdir="direct_slot")
        b = h.app.backend
        orig_link = b._native
        orig_ready = b._ready_for
        self.assertIsNotNone(orig_link)
        self.assertIs(orig_ready, orig_link)

        # (a) Detail endpoint returns a DIFFERENT slot id ("account-evil") than list-selected "account-1".
        real_obj = self.hub.account_obj

        def conflict_detail():
            obj = real_obj()
            obj["id"] = "account-evil"
            return obj

        with mock.patch.object(self.hub, "account_obj", side_effect=conflict_detail):
            with self.assertRaises(BackendError) as ctx_c:
                b.prepare_login_direct()
            self.assertEqual(ctx_c.exception.kind, "config")
        self.assertIs(b._native, orig_link, "original link must remain untouched on conflict")
        self.assertIs(b._ready_for, orig_ready, "original ready state must remain untouched on conflict")

        # (b) Detail endpoint OMITS slot id ("id": "") -> MUST NOT fall back to list-selected slot!
        def missing_detail():
            obj = real_obj()
            obj.pop("id", None)
            return obj

        with mock.patch.object(self.hub, "account_obj", side_effect=missing_detail):
            with self.assertRaises(BackendError) as ctx_m:
                b.prepare_login_direct()
            self.assertEqual(ctx_m.exception.kind, "config")
        self.assertIs(b._native, orig_link)
        self.assertIs(b._ready_for, orig_ready)

        # (c) Exception inside take() MUST restore BOTH _native and _ready_for (original ready state) & close candidate.
        done = b.prepare_login_direct()
        self.assertIsNotNone(done)
        with mock.patch.object(b, "_adopt", side_effect=RuntimeError("boom_in_adopt")):
            with self.assertRaises(RuntimeError):
                done.take()
        self.assertIs(b._native, orig_link, "take() rollback must restore _native")
        self.assertIs(b._ready_for, orig_ready, "take() rollback must restore _ready_for")

    # 3. wx-confirm-card: late untagged request (no card_id) MUST NEVER steal a newer same-args card (Hub + Native)
    def test_03_wx_confirm_card_late_untagged_request_cannot_steal_new_card_hub_and_native(self):
        # (a) Hub mode
        h = self.make_hub_harness(subdir="confirm_hub")
        m = self.hub.message("wxid_friend", "测试确认卡")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None, timeout=8))
        args = {"chat": "wxid_friend", "text": "完全相同参数"}

        card_a = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        res_a = toolmod.do(h.app, {
            "name": "matewechat_send", "args": args, "request_id": "hub-req-a",
            "confirm_id": card_a["confirm_id"],
        })
        self.assertTrue(res_a.get("message_ref"))
        self.assertEqual(len(self.send_posts()), 1)

        # Issue a brand-new card B with identical args.
        card_b = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        self.assertNotEqual(card_a["confirm_id"], card_b["confirm_id"])

        # A late old request WITHOUT confirm_id arrives -> MUST be strictly refused & MUST NOT consume card B!
        with self.assertRaises(RPCError) as ctx_late:
            toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "hub-late-no-card"})
        self.assertEqual(ctx_late.exception.code, "confirm_scope_missing")
        self.assertEqual(len(self.send_posts()), 1)

        # Card B is still completely unconsumed and works exactly once with its own confirm_id.
        res_b = toolmod.do(h.app, {
            "name": "matewechat_send", "args": args, "request_id": "hub-req-b",
            "confirm_id": card_b["confirm_id"],
        })
        self.assertTrue(res_b.get("message_ref"))
        self.assertEqual(len(self.send_posts()), 2)

        # (b) Native mode
        nd = os.path.join(self.dir, "confirm_native")
        os.makedirs(nd, exist_ok=True)
        fake_path = str(_HERE / "fake_native.py")
        sent_native = []

        def _make_native(_cfg, data):
            b = wb.WeChatBackend(fake_path, data, hub_url="")
            b._adopt({"id": "wxid_me", "name": "我"})
            b.send = lambda cid, text, *a, **kw: (sent_native.append((cid, text)) or ("nm_%d" % len(sent_native)))
            return b

        hn = Harness(self, platform=platform(), config={}, initialize=False, data_dir=nd, backend_factory=_make_native)
        self.addCleanup(hn.close)
        hn.initialize()
        hn.app.store.meta_set("account_id", "wxid_me")
        hn.app.account = Account(id="wxid_me", name="我")
        hn.app._owner = "wxid_me"
        hn.app.creds = "present"
        hn.app.link = "up"
        hn.app.store.upsert_chat(Chat(id="wxid_friend", kind="dm", name="老友", peer_id="wxid_friend"))

        n_args = {"chat": "wxid_friend", "text": "原生同参消息"}
        ncard_a = toolmod.describe(hn.app, {"name": "matewechat_send", "args": n_args})
        toolmod.do(hn.app, {
            "name": "matewechat_send", "args": n_args, "request_id": "nat-req-a",
            "confirm_id": ncard_a["confirm_id"],
        })
        self.assertEqual(len(sent_native), 1)

        ncard_b = toolmod.describe(hn.app, {"name": "matewechat_send", "args": n_args})
        with self.assertRaises(RPCError) as ctx_nlate:
            toolmod.do(hn.app, {"name": "matewechat_send", "args": n_args, "request_id": "nat-late-no-card"})
        self.assertEqual(ctx_nlate.exception.code, "confirm_scope_missing")
        self.assertEqual(len(sent_native), 1)

        # Native card B still unconsumed and succeeds once with its exact confirm_id.
        toolmod.do(hn.app, {
            "name": "matewechat_send", "args": n_args, "request_id": "nat-req-b",
            "confirm_id": ncard_b["confirm_id"],
        })
        self.assertEqual(len(sent_native), 2)

    # 4. wx-post-timeout: HTTP 408 + mention_member_unavailable -> uncertain directly, 0 degraded -no-at retry
    def test_04_wx_post_timeout_408_with_mention_member_unavailable_zero_degraded_retry(self):
        client = mock.Mock(spec=wh.HubClient)
        link = wh.HubLink(client)
        link.account = "account-1"
        link.me = link.expect = "wxid_me"
        link._alive = True

        online_acct = {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "online"}
        post_keys = []

        def fake_call(method, path, body=None, timeout=30.0, headers=None):
            if method == "GET" and path == "/v1/accounts/account-1":
                return online_acct
            if method == "POST" and path.endswith("/sends"):
                post_keys.append((headers or {}).get("Idempotency-Key", ""))
                # HTTP 408 Timeout WITH mention_member_unavailable code!
                raise wh.HubError(408, "mention_member_unavailable")
            if method == "GET" and "/sends/by-idempotency-key" in path:
                raise wh.HubError(404, "not_found")
            return {}

        client.call.side_effect = fake_call
        r = link._op_send(
            10.0, chat=GROUP, text="测试超时不降级", key="om-408-key",
            mentions=[{"id": "wxid_bob", "name": "Bob"}],
        )
        self.assertEqual(r["status"], "unknown")
        self.assertEqual(r["http_status"], 408)
        self.assertEqual(post_keys, ["om-408-key"], "HTTP 408 MUST trigger 0 degraded -no-at retries!")

        # Positive contrast: definite HTTP 400 + mention_member_unavailable DOES allow degraded -no-at retry.
        post_keys.clear()

        def fake_call_400(method, path, body=None, timeout=30.0, headers=None):
            if method == "GET" and path == "/v1/accounts/account-1":
                return online_acct
            if method == "POST" and path.endswith("/sends"):
                k = (headers or {}).get("Idempotency-Key", "")
                post_keys.append(k)
                if not k.endswith("-no-at"):
                    raise wh.HubError(400, "mention_member_unavailable")
                return {
                    "id": "s_ok", "state": "accepted", "serverId": "90001",
                    "localMessageId": "h_ok", "accountId": "account-1",
                    "destination": GROUP, "direction": "outgoing",
                }
            return {}

        client.call.side_effect = fake_call_400
        r2 = link._op_send(
            10.0, chat=GROUP, text="400允许降级", key="om-400-key",
            mentions=[{"id": "wxid_bob", "name": "Bob"}],
        )
        self.assertEqual(r2["status"], "sent")
        self.assertEqual(post_keys, ["om-400-key", "om-400-key-no-at"])

    # 5. wx-archive-access: recall invalidates & deletes spill file; server-side recheck refuses & deletes
    def test_05_wx_archive_access_spill_invalidated_on_recall_and_server_recheck_refuses(self):
        h = self.make_hub_harness(subdir="spill_recall")
        m1 = self.hub.message("wxid_friend", "秘密撤回内容_" + ("A" * 16000), server="55001")
        m2 = self.hub.message("wxid_friend", "普通较长内容_" + ("B" * 16000), server="55002")
        self.assertTrue(wait_until(
            lambda: h.app.store.message("wxid_friend", "55001") is not None
            and h.app.store.message("wxid_friend", "55002") is not None,
            timeout=8,
        ))

        out = toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": "wxid_friend", "limit": 20}})["text"]
        sid_m = re.search(r"spill_id=(msg-\d+-[0-9a-f]{16})", out)
        path_m = re.search(r"完整文件：(.+)", out)
        self.assertIsNotNone(sid_m, "oversized listing must spill")
        self.assertIsNotNone(path_m)
        sid = sid_m.group(1)
        spill_path = path_m.group(1).strip()
        meta_path = spill._meta_path_for(spill_path)
        self.assertTrue(os.path.isfile(spill_path))
        self.assertTrue(os.path.isfile(meta_path))

        # Keep a backup copy of txt+meta so we can ALSO test server-side recheck if a stale copy somehow existed.
        with open(spill_path, "rb") as f:
            bak_txt = f.read()
        with open(meta_path, "rb") as f:
            bak_meta = f.read()

        # Recall message 55001 -> spill file & meta MUST be invalidated and deleted immediately!
        self.hub.recall(m1)
        self.assertTrue(wait_until(lambda: not os.path.exists(spill_path), timeout=8),
                        "recalling a message MUST immediately delete affected spill files")
        self.assertFalse(os.path.exists(meta_path))

        # Reading via generic tool now fails (not_found).
        with self.assertRaises(RPCError):
            toolmod.call_tool(h.app, {
                "name": "matewechat_messages",
                "args": {"chat": "wxid_friend", "spill_id": sid, "start_line": 1, "line_count": 20},
            })

        # Even if a stale copy remained on disk, server-side recheck MUST delete it and refuse with 'forbidden'!
        with open(spill_path, "wb") as f:
            f.write(bak_txt)
        with open(meta_path, "wb") as f:
            f.write(bak_meta)
        with self.assertRaises(RPCError) as ctx_forb:
            toolmod.call_tool(h.app, {
                "name": "matewechat_messages",
                "args": {"chat": "wxid_friend", "spill_id": sid, "start_line": 1, "line_count": 20},
            })
        self.assertEqual(ctx_forb.exception.code, "forbidden")
        self.assertFalse(os.path.exists(spill_path), "server-side recall recheck must delete stale spill txt")
        self.assertFalse(os.path.exists(meta_path), "server-side recall recheck must delete stale spill meta")

    # 6. wx-native-recall: native wire_type=10002 with notification id="" + recalled_id -> archive, dual tombstone & stop auto-reply
    def test_06_wx_native_recall_empty_notification_id_with_recalled_id(self):
        nd = os.path.join(self.dir, "native_empty_id_recall")
        os.makedirs(nd, exist_ok=True)
        b = wb.WeChatBackend(None, nd, hub_url="")
        self.addCleanup(b.close)
        cs = CoreStore(os.path.join(nd, "openmate.db"))
        self.addCleanup(cs.close)
        cs.meta_set("account_id", "wxid_me")
        b._adopt({"id": "wxid_me", "name": "我"})

        def _to_core(msgs, acct=""):
            cs.add_messages(msgs, from_history=True, account_id=acct or "wxid_me")

        b.on_history_for = _to_core
        orig_ev = {
            "event": "message", "origin": "live", "id": "66001", "chat": "wxid_bob",
            "group": False, "sender": "wxid_bob", "mine": False, "type": "TEXT",
            "wire_type": 1, "text": "原生将被撤回的原话", "at": int(time.time()),
        }
        b._on_event(dict(orig_ev), lambda m: cs.add_messages([m], from_history=False, account_id="wxid_me"),
                    "wxid_me", auth_gen=b._auth_generation)
        self.assertEqual(cs.message("wxid_bob", "66001")["text"], "原生将被撤回的原话")

        # Push native wire_type=10002 recall notification with EMPTY own id="" and recalled_id="66001" through listen_with_recall!
        recalled_cb = []
        stop = threading.Event()
        fake_q = mock.MagicMock()

        class _FakeNativeLink:
            def __init__(self):
                import queue as _q
                self.q = _q.Queue()

            def alive(self):
                return True

            def subscribe(self, gen):
                return self.q

            def unsubscribe(self, gen):
                pass

            def call(self, op, timeout=10, **kw):
                return {}

            def close(self):
                pass

        fl = _FakeNativeLink()
        b._native = fl
        b._ready_for = fl
        done_cb = threading.Event()

        def on_rec(chat, mid):
            recalled_cb.append((chat, mid))
            done_cb.set()

        t = threading.Thread(
            target=b.listen_with_recall,
            args=(lambda m: None, lambda *a: None, stop, on_rec),
            daemon=True,
        )
        t.start()
        self.assertTrue(wait_until(lambda: b._gen >= 1, timeout=3))
        fl.q.put({
            "event": "message",
            "gen": b._gen,
            "origin": "live",
            "id": "",  # <-- empty notification own server_id!
            "chat": "wxid_bob",
            "group": False,
            "sender": "wxid_bob",
            "mine": False,
            "type": "SYSTEM",
            "wire_type": 10002,
            "text": "[撤回了一条消息]",
            "recalled_id": "66001",
            "at": int(time.time()),
        })
        self.assertTrue(done_cb.wait(timeout=4), "on_recalled MUST fire to stop auto-reply even when notification id==''")
        stop.set()
        t.join(timeout=3)

        self.assertEqual(recalled_cb, [("wxid_bob", "66001")])
        # 1) Local recalled_archive kept sanitized original
        rec_rows = b.list_recalled("wxid_bob", caller="owner_manual")
        self.assertEqual(len(rec_rows), 1)
        self.assertEqual(rec_rows[0]["message_id"], "66001")
        self.assertEqual(rec_rows[0]["original_text"], "原生将被撤回的原话")
        # 2) Local WeChat store tombstoned
        self.assertIsNotNone(b.store.get_tombstone("wxid_bob", "66001", account_id="wxid_me"))
        self.assertEqual(b.store.message("66001")[0]["text"], "[撤回了一条消息]")
        # 3) Core store tombstoned
        self.assertIsNotNone(cs.is_tombstoned("wxid_me", "wxid_bob", "66001"))
        self.assertEqual(cs.message("wxid_bob", "66001")["text"], "[撤回了一条消息]")
        self.assertTrue(cs.message("wxid_bob", "66001")["blocked"])

    # 7. wx-tombstone: recall arrives first with ONLY Hub local id, original arrives later with serverId -> blocked in both DBs
    def test_07_wx_tombstone_early_hub_id_recall_blocks_late_server_id_original(self):
        h = self.make_hub_harness(subdir="dual_id_tombstone")
        b = h.app.backend

        # Step 1: Early recall arrives carrying ONLY Hub messageId ("hub_local_99"), NO serverId!
        self.hub.push("message.recalled", {
            "messageId": "hub_local_99",
            "threadId": "wxid_friend",
            "replacementText": "[撤回了一条消息]",
            "observedAt": "2026-12-24T08:00:00Z",
        })
        syn_id = "hub-" + hashlib.sha256(b"hub_local_99").hexdigest()[:32]
        self.assertTrue(wait_until(
            lambda: b.store.get_tombstone("wxid_friend", syn_id, account_id="wxid_me") is not None,
            timeout=8,
        ))

        # Step 2: Late original arrives carrying BOTH serverId="77889900" AND id="hub_local_99"!
        late_msg = {
            "id": "hub_local_99",
            "serverId": "77889900",
            "threadId": "wxid_friend",
            "senderId": "wxid_friend",
            "direction": "incoming",
            "type": 1,
            "body": "绝不能进入双库的已撤回原文",
            "createdAt": "2026-12-24T07:59:55Z",
        }
        self.hub.messages["hub_local_99"] = late_msg
        self.hub.push("message.committed", {
            "messageId": "hub_local_99", "threadId": "wxid_friend", "origin": "live", "direction": "incoming",
        })
        self.assertTrue(wait_until(
            lambda: (
                b.store.get_tombstone("wxid_friend", "77889900", account_id="wxid_me") is not None
                and h.app.store.message("wxid_friend", "77889900") is not None
            ),
            timeout=8,
        ))

        # Verify BOTH WeChat DB and Core DB hold ONLY tombstone notice (zero plaintext leak) & dual-key tombstones!
        wx_ev = b.store.message("77889900")
        self.assertIsNotNone(wx_ev)
        self.assertTrue(wx_ev[0].get("recalled"))
        self.assertEqual(wx_ev[0]["text"], "[撤回了一条消息]")
        self.assertNotIn("绝不能进入双库", wx_ev[0]["text"])

        core_row = h.app.store.message("wxid_friend", "77889900")
        self.assertIsNotNone(core_row)
        self.assertTrue(core_row["blocked"])
        self.assertEqual(core_row["text"], "[撤回了一条消息]")
        self.assertNotIn("绝不能进入双库", core_row["text"])
        self.assertIsNotNone(h.app.store.is_tombstoned("wxid_me", "wxid_friend", "77889900"))

    # 8. wx-owner-race: account switches from A to B mid-media-enrichment -> A's message NEVER projected under B
    def test_08_wx_owner_race_media_enrichment_switch_mid_flight_dropped(self):
        d = os.path.join(self.dir, "owner_race_media")
        os.makedirs(d, exist_ok=True)
        b = wb.WeChatBackend(None, d, hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_A", "name": "A"})
        gen_a = b._auth_generation

        ev_a = {
            "id": "m_a_voice", "chat": "wxid_peer", "type": "AUDIO", "text": "[语音]",
            "sender": "wxid_peer", "mine": False, "at": int(time.time()),
            "media": {"kind": "voice", "ms": 3000},
        }
        b.store.add_message(ev_a, delivered=True, expected_account="wxid_A", expected_gen=gen_a)

        projected = []
        b.on_projection_update = lambda msgs, owner="", **kw: projected.append((owner, [m.id for m in msgs], kw))

        # Switch account to B BEFORE _media_fetched delivers A's callback with stale (owner="wxid_A", auth_gen=gen_a).
        b._adopt({"id": "wxid_B", "name": "B"})
        b._media_fetched("m_a_voice", owner="wxid_A", auth_gen=gen_a)
        self.assertEqual(projected, [], "stale (wxid_A, gen_a) callback MUST be dropped after switching to B")

        # Even if account switches right between reading A's row and calling on_projection_update -> STILL dropped!
        b2 = wb.WeChatBackend(None, os.path.join(self.dir, "owner_race_mid"), hub_url="")
        self.addCleanup(b2.close)
        b2._adopt({"id": "wxid_A", "name": "A"})
        g_a2 = b2._auth_generation
        b2.store.add_message(ev_a, delivered=True, expected_account="wxid_A", expected_gen=g_a2)
        projected2 = []
        b2.on_projection_update = lambda msgs, owner="", **kw: projected2.append((owner, [m.id for m in msgs]))

        orig_bump = b2.store.bump_message_version

        def switch_during_bump(*a, **kw):
            # Simulate account switch to B right after reading A's message!
            b2._adopt({"id": "wxid_B", "name": "B"})
            return orig_bump(*a, **kw)

        with mock.patch.object(b2.store, "bump_message_version", side_effect=switch_during_bump):
            b2._media_fetched("m_a_voice", owner="wxid_A", auth_gen=g_a2)
        self.assertEqual(projected2, [], "mid-flight switch to B MUST abort bump & drop projection")

        # Stale cursor update from old generation must also be rejected atomically.
        self.assertFalse(b2.store.put_if_owner("cursor", "stale_cursor_A", expected_account="wxid_A", expected_gen=g_a2))
        self.assertNotEqual(b2.store.get("cursor"), "stale_cursor_A")

    # 9. wx-reproject-race: core rejects late/out-of-order older non-tombstone projection overwriting newer text
    def test_09_wx_reproject_race_core_rejects_late_older_non_tombstone_projection(self):
        d = os.path.join(self.dir, "reproject_race_core")
        os.makedirs(d, exist_ok=True)
        cs = CoreStore(os.path.join(d, "openmate.db"))
        self.addCleanup(cs.close)
        cs.meta_set("account_id", "wxid_me")

        orig = Message(id="m_race", chat_id=GROUP, position=100, sender_id="wxid_bob", text="[语音]", at=1700000000)
        cs.add_messages([orig], from_history=False, account_id="wxid_me")
        seq0 = cs.message(GROUP, "m_race")["seq"]

        # Newer non-tombstone projection (version 3) arrives first -> succeeds.
        newer = Message(
            id="m_race", chat_id=GROUP, position=100, sender_id="wxid_bob",
            text="[语音] 最新转写完整正文V3", at=1700000000, in_place_projection=True, projection_version=3,
        )
        self.assertEqual(cs.reproject_messages_in_place([newer], account_id="wxid_me"), 1)
        self.assertEqual(cs.message(GROUP, "m_race")["text"], "[语音] 最新转写完整正文V3")

        # Late/out-of-order older non-tombstone projection (version 2) arrives afterwards -> MUST be rejected!
        older = Message(
            id="m_race", chat_id=GROUP, position=100, sender_id="wxid_bob",
            text="[语音] 迟到的旧版正文V2", at=1700000000, in_place_projection=True, projection_version=2,
        )
        self.assertEqual(cs.reproject_messages_in_place([older], account_id="wxid_me"), 0)
        self.assertEqual(cs.message(GROUP, "m_race")["text"], "[语音] 最新转写完整正文V3")
        self.assertEqual(cs.message(GROUP, "m_race")["seq"], seq0, "seq must remain unchanged")

        # Stale expected_versions also rejected atomically.
        stale_ev = Message(
            id="m_race", chat_id=GROUP, position=100, sender_id="wxid_bob",
            text="过时row_version覆盖", at=1700000000, in_place_projection=True, projection_version=4,
        )
        self.assertEqual(
            cs.reproject_messages_in_place([stale_ev], account_id="wxid_me", expected_versions={(GROUP, "m_race"): 1}),
            0,
        )
        self.assertEqual(cs.message(GROUP, "m_race")["text"], "[语音] 最新转写完整正文V3")

    # 10. wx-wake-gate: missing/empty slot refuses write; re-wake during final probe refuses submission
    def test_10_wx_wake_gate_missing_slot_and_rewake_during_final_probe_refuse_write(self):
        clock = {"wall": 1000.0, "mono": 100.0}
        client = mock.Mock(spec=wh.HubClient)
        client.health.return_value = {"ok": True, "status": "ok"}
        link = wh.HubLink(client)
        link.account = "account-1"
        link.me = link.expect = "wxid_me"
        link._alive = True
        link.wake = wh.WakeDetector(wall_clock=lambda: clock["wall"], mono_clock=lambda: clock["mono"])

        # (a) Detail endpoint omits 'id' (missing/empty slot) -> MUST refuse write with 0 POST /sends!
        post_calls = []

        def call_missing_slot(method, path, body=None, timeout=30.0, headers=None):
            if method == "GET" and path == "/v1/accounts/account-1":
                return {"authenticated": True, "ownUsername": "wxid_me", "connection": "online"}  # missing 'id'!
            if method == "POST" and path.endswith("/sends"):
                post_calls.append(body)
            return {}

        client.call.side_effect = call_missing_slot
        r_miss = link._op_send(10.0, chat="wxid_friend", text="缺槽位禁发", key="om-noslot")
        self.assertEqual(r_miss["status"], "rejected")
        self.assertEqual(post_calls, [], "missing slot MUST strictly refuse write (0 POST /sends)")

        # (b) Re-wake occurs DURING the final write preflight GET check -> MUST refuse submission (0 POST /sends)!
        def call_rewake_during_probe(method, path, body=None, timeout=30.0, headers=None):
            if method == "GET" and path == "/v1/accounts/account-1":
                # Simulate another host sleep/wake clock jump occurring mid-flight during the final GET!
                clock["wall"] += 120.0
                clock["mono"] += 1.0
                return {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "online"}
            if method == "POST" and path.endswith("/sends"):
                post_calls.append(body)
            return {}

        client.call.side_effect = call_rewake_during_probe
        r_rewake = link._op_send(10.0, chat="wxid_friend", text="探测中再唤醒禁发", key="om-rewake")
        self.assertEqual(r_rewake["status"], "rejected")
        self.assertIn("唤醒", r_rewake["message"])
        self.assertEqual(post_calls, [], "re-wake during final probe MUST refuse submission (0 POST /sends)")

    # 11. wx-native-rejected-session: QR login as conflicting account B rejected -> B destroyed, send as A blocked with 0 calls to B
    def test_11_wx_native_rejected_session_conflict_account_b_destroyed_zero_send(self):
        d = os.path.join(self.dir, "native_rejected_b")
        os.makedirs(d, exist_ok=True)
        # Lock directory strictly to wxid_A in core openmate.db.
        cs = CoreStore(os.path.join(d, "openmate.db"))
        cs.meta_set("account_id", "wxid_A")
        cs.account_lock_set("hub", "wxid_A", "wxid_A", hub_slot="slot-A", strict_no_wipe=True)
        cs.close()

        class _StubNativeB:
            def __init__(self):
                self._alive = True
                self.epoch = 0
                self.calls = []
                self.sends_to_b = []
                self.logged_out = False
                self.closed = False

            def start(self):
                self._alive = True

            def alive(self):
                return self._alive

            def call(self, op, timeout=10, **kw):
                self.calls.append((op, kw))
                if op == "login_start":
                    return {"qr": "https://login.weixin.qq.com/l/b", "device": {"d": 1}}
                if op == "login_poll":
                    return {"status": "confirmed"}
                if op == "login_finish":
                    # Simulate even an older native binary that ignores expected_account and returns B!
                    return {"state": {"k": "B_secret"}, "account": {"id": "wxid_B", "name": "账号B"}}
                if op == "logout":
                    self.logged_out = True
                    return {}
                if op == "send":
                    self.sends_to_b.append(kw)
                    return {"status": "sent", "message_id": "99999"}
                return {}

            def close(self):
                self._alive = False
                self.closed = True

        created = []

        def _fake_native_ctor(*a, **kw):
            inst = _StubNativeB()
            created.append(inst)
            return inst

        nb = wb.WeChatBackend("/fake/matewechat-native", d, hub_url="")
        self.addCleanup(nb.close)
        nb.store.put("account", "wxid_A")
        nb.me = "wxid_A"

        with mock.patch.object(wb, "Native", side_effect=_fake_native_ctor), \
                mock.patch.object(nb, "_path", return_value="/fake/matewechat-native"):
            qr = nb.login_start()
            self.assertEqual(nb.login_poll(qr.state), "confirmed")
            # During QR scan, writes MUST be frozen!
            with self.assertRaises(SendRejected):
                nb.send("wxid_friend", "扫码中禁发", expected_user="wxid_A")
            # Finishing QR scan with conflicting account B MUST fail AND immediately destroy candidate session B!
            with self.assertRaises(BackendError) as ctx:
                nb.login_finish(qr.state)
            self.assertEqual(ctx.exception.kind, "config")

        self.assertEqual(len(created), 1)
        cand_b = created[0]
        self.assertTrue(cand_b.logged_out, "rejected native candidate B MUST be logged out immediately")
        self.assertTrue(cand_b.closed, "rejected native candidate B MUST be closed/destroyed immediately")
        self.assertIsNone(nb._ready_for)
        self.assertIsNone(nb._native)
        self.assertIsNone(nb._state)

        # Attempting to send as expected_user="wxid_A" afterwards MUST be strictly refused with 0 sends reaching B!
        with mock.patch.object(wb, "Native", side_effect=_fake_native_ctor), \
                mock.patch.object(nb, "_path", return_value="/fake/matewechat-native"):
            with self.assertRaises(SendRejected):
                nb.send("wxid_friend", "绝不能落到B发出的消息", expected_user="wxid_A")
        self.assertEqual(cand_b.sends_to_b, [], "ZERO send requests may ever reach rejected native session B")
        self.assertTrue(all(len(c.sends_to_b) == 0 for c in created))


class Round2P1AndP2FixesTest(_Round2Base):
    """P1 #12 - #20 and P2 #22 - #23 reproduction and negative tests."""

    # 12. wx-channel-journal: same ref sends imgA then supplements imgB, and reorders [imgB, imgA] -> B truly sent!
    def test_12_wx_channel_journal_picture_content_hash_add_and_reorder(self):
        h = self.make_hub_harness(config={"channel_chat": "wxid_chan"}, subdir="chan_img_hash")
        h.app.channel.item = dict(
            h.app.channel.item,
            capabilities=dict(h.app.channel.item["capabilities"], images_out=True),
        )
        m = self.hub.message("wxid_chan", "频道开始")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_chan", m["serverId"]) is not None, timeout=8))

        b64_a = base64.b64encode(PNG_A).decode("ascii")
        b64_b = base64.b64encode(PNG_B).decode("ascii")

        # 1) Send picture A under ref="ref-pic-1"
        r1 = h.app.channel.send({
            "ref": "ref-pic-1", "kind": "answer", "text": "",
            "images": [{"mime": "image/png", "data": b64_a}],
        })
        self.assertTrue(r1.get("message_id"))
        self.assertEqual(len(self.send_posts()), 1)

        # 2) Same ref supplements picture B ONLY (at positional index 1!) -> MUST truly send B, NOT reuse A's receipt!
        r2 = h.app.channel.send({
            "ref": "ref-pic-1", "kind": "answer", "text": "",
            "images": [{"mime": "image/png", "data": b64_b}],
        })
        self.assertTrue(r2.get("message_id"))
        self.assertNotEqual(r2["message_id"], r1["message_id"])
        self.assertEqual(len(self.send_posts()), 2, "picture B MUST be truly sent, never mis-reusing picture A's receipt")

        # 3) Reorder test on a new ref: first [imgA], then reordered [imgB, imgA] -> only B is newly sent, A reused!
        h.app.channel.send({
            "ref": "ref-reorder", "kind": "answer", "text": "",
            "images": [{"mime": "image/png", "data": b64_a}],
        })
        self.assertEqual(len(self.send_posts()), 3)
        h.app.channel.send({
            "ref": "ref-reorder", "kind": "answer", "text": "",
            "images": [{"mime": "image/png", "data": b64_b}, {"mime": "image/png", "data": b64_a}],
        })
        self.assertEqual(len(self.send_posts()), 4, "reordered [B, A] must send B once and reuse A")

        # 4) Duplicate identical picture [imgA, imgA] under one ref sends twice (occurrence 1 & 2).
        h.app.channel.send({
            "ref": "ref-dup2", "kind": "answer", "text": "",
            "images": [{"mime": "image/png", "data": b64_a}, {"mime": "image/png", "data": b64_a}],
        })
        self.assertEqual(len(self.send_posts()), 6)

    # 13. wx-echo-proof: receipt with wrong account/chat/direction stays uncertain; echo suppression never aborts reconciliation
    def test_13_wx_echo_proof_wrong_account_or_chat_stays_uncertain_and_suppress_keeps_reconcile(self):
        client = mock.Mock(spec=wh.HubClient)
        link = wh.HubLink(client)
        link.account = "account-1"
        link.me = link.expect = "wxid_me"
        link._alive = True
        online_acct = {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "online"}

        # (a) Sync receipt returns OTHER accountId / OTHER threadId / incoming direction -> MUST stay unknown (uncertain)!
        bad_receipts = [
            {"id": "s1", "state": "accepted", "serverId": "70001", "accountId": "account-OTHER", "destination": "wxid_friend", "direction": "outgoing"},
            {"id": "s2", "state": "accepted", "serverId": "70002", "accountId": "account-1", "destination": "wxid_OTHER_CHAT", "direction": "outgoing"},
            {"id": "s3", "state": "accepted", "serverId": "70003", "accountId": "account-1", "destination": "wxid_friend", "direction": "incoming"},
        ]
        for idx, bad_rec in enumerate(bad_receipts):
            def _mk_call(rec):
                def _call(method, path, body=None, timeout=30.0, headers=None):
                    if method == "GET" and path == "/v1/accounts/account-1":
                        return online_acct
                    if method == "POST" and path.endswith("/sends"):
                        return rec
                    return {}
                return _call

            client.call.side_effect = _mk_call(bad_rec)
            out = link._op_send(5.0, chat="wxid_friend", text="错回执测试", key="om-bad-%d" % idx)
            self.assertEqual(out["status"], "unknown", "mismatched receipt MUST stay uncertain: %r" % bad_rec)
            self.assertEqual(out.get("code"), "RECEIPT_MISMATCH")

        # (b) Echo suppression vs ledger reconciliation separation:
        # Even if hub_id was already recorded in _own_hub (suppressed for display), when the real server_id echo
        # arrives while the send is still pending, _own() MUST STILL reconcile and bind _confirmed_client_by_server!
        cid = "11111111-2222-3333-4444-555555555555"
        link._keep_own("hub_msg_1", "")  # suppressed early by hub_id alone
        link.remember_pending("wxid_bob", time.time(), "om-" + cid)
        client.call.side_effect = lambda method, path, **kw: (
            {
                "id": "s_ok", "state": "accepted", "localMessageId": "hub_msg_1", "serverId": "880099",
                "accountId": "account-1", "destination": "wxid_bob", "direction": "outgoing",
            }
            if ("key=om-" + cid) in path else (_ for _ in ()).throw(wh.HubError(404, "not_found"))
        )
        self.assertTrue(link._own("wxid_bob", "hub_msg_1", "880099", "hello"))
        self.assertEqual(
            link._confirmed_client_id_of("wxid_bob", "880099"),
            cid,
            "display echo suppression MUST NOT abort pending ledger reconciliation",
        )

    # 14. wx-secret-redaction: quoted tokens/cookies/secrets, nested JSON/XML, short auth values, unsafe object drop
    def test_14_wx_secret_redaction_quoted_nested_json_xml_and_short_auth(self):
        samples = [
            ('token="my_dbl_tok"', "my_dbl_tok"),
            ("token='my_sgl_tok'", "my_sgl_tok"),
            ('cookie="sid=abc123; csrf=xyz"', "abc123"),
            ("secret='s_tiny_1'", "s_tiny_1"),
            ('{"nested": "{\\"access_token\\": \\"json_tok_9\\", \\"cookie\\": \\"c_val_8\\"}"}', "json_tok_9"),
            ("<root><token>xml_tok_7</token><cookie>xml_ck_6</cookie></root>", "xml_tok_7"),
            ("Authorization: Bearer ab1", "ab1"),
            ("Basic YWJj", "YWJj"),
            ("Bearer x9", "x9"),
        ]
        for raw, leaked in samples:
            cleaned = wb.sanitize_text(raw)
            self.assertNotIn(leaked, cleaned, "secret leaked in sanitize_text: %r -> %r" % (raw, cleaned))

        # Verify recalled_archive & raw_frames persist only redacted values and drop unredactable objects.
        b = wb.WeChatBackend(None, os.path.join(self.dir, "redact_db"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        b.store.add_recalled(
            "wxid_bob", "m_sec", account_id="wxid_me",
            original_text='token="secret_a" cookie=\'ck_b\' Bearer short1 <secret>xml_s</secret>',
        )
        rows = b.list_recalled("wxid_bob", caller="owner_manual")
        for needle in ("secret_a", "ck_b", "short1", "xml_s"):
            self.assertNotIn(needle, rows[0]["original_text"])

        class _OpaqueSecret:
            def __str__(self):
                return "OPAQUE_SHOULD_BE_DROPPED"

        b.store.append_raw_frame("native", "wxid_bob", "m_sec", {
            "id": "m_sec", "chat": "wxid_bob", "type": "TEXT",
            "text": 'cookie="ck_frame" Basic z1',
            "summary": _OpaqueSecret(),
        }, account_id="wxid_me")
        frs = b.store.raw_frames(chat_id="wxid_bob", account_id="wxid_me")
        blob = json.dumps(frs, ensure_ascii=False)
        for needle in ("ck_frame", "z1", "OPAQUE_SHOULD_BE_DROPPED"):
            self.assertNotIn(needle, blob)

    # 15. wx-projection-seq: history backfill enriching blank-text media keeps seq unchanged & old archive cursor 0 hits
    def test_15_wx_projection_seq_history_backfill_blank_media_keeps_seq_and_zero_archive_hit(self):
        h = self.make_hub_harness(subdir="backfill_seq")
        b = h.app.backend
        now = int(time.time())

        # Store a blank-text media message in Core first and advance archive cursor past it.
        blank_msg = Message(
            id="m_blank_media", chat_id="wxid_friend", position=now * 1000,
            sender_id="wxid_friend", type="AUDIO", text="", at=now,
        )
        h.app.store.add_messages([blank_msg], from_history=True, account_id="wxid_me")
        before_row = h.app.store.message("wxid_friend", "m_blank_media")
        before_seq = before_row["seq"]
        archive_cursor = before_seq

        # WeChat local store holds the same media message now enriched with transcript text.
        b.store.add_message({
            "id": "m_blank_media", "chat": "wxid_friend", "sender": "wxid_friend", "mine": False,
            "type": "AUDIO", "text": "[语音 3 秒] 历史回填补字正文", "at": now,
        }, pos=now * 1000)

        # Trigger Core history backfill (fill_older -> backend.history() -> app.ingest(live=False)).
        h.app.fill_older("wxid_friend", None, 20, epoch=h.app.account_epoch())
        after_row = h.app.store.message("wxid_friend", "m_blank_media")
        self.assertEqual(after_row["text"], "[语音 3 秒] 历史回填补字正文")
        self.assertEqual(after_row["seq"], before_seq, "history backfill MUST update in-place without advancing seq")
        re_scanned = [r for r in h.app.store.archive_rows(archive_cursor, 100) if r["id"] == "m_blank_media"]
        self.assertEqual(re_scanned, [], "old archive cursor MUST get 0 hits after in-place history backfill")

    # 16. wx-projection-loss: cold frame with bodyTruncated=True / is_truncated / clipped never overwrites text or quote
    def test_16_wx_projection_loss_body_truncated_cold_frame_preserves_text_and_quote(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "proj_loss"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        now = time.time()

        long_text = "这是一段完整且很长的原始正文内容，绝不能被带截断标记的冷帧覆盖掉！" * 3
        b.store.add_message({
            "id": "m_loss_1", "chat": GROUP, "type": "TEXT", "text": long_text,
            "parent": "orig_parent_99", "quoted_sender": "原始引用人", "quoted_text": "原始完整引用内容",
            "at": int(now),
        })
        # Append a Hub cold frame carrying bodyTruncated=True with shorter body & degraded quote.
        b.store.append_raw_frame("hub", GROUP, "m_loss_1", {
            "source": "hub",
            "msg": {
                "id": "h1", "serverId": "m_loss_1", "threadId": GROUP, "senderId": "wxid_bob",
                "direction": "incoming", "type": 1, "body": "截短正文",
                "bodyTruncated": True,
                "quote": {"serverId": "", "senderName": "短", "embeddedText": "残"},
                "createdAt": "2026-12-24T08:00:00Z",
            },
        }, account_id="wxid_me", received_at=now)

        # Also test custom parser returning degraded patch against a frame with is_truncated=True / clipped=True.
        b.store.add_message({
            "id": "m_loss_2", "chat": GROUP, "type": "TEXT", "text": long_text,
            "parent": "p2", "quoted_sender": "引用者2", "quoted_text": "完整引用2",
            "at": int(now + 1),
        })
        b.store.append_raw_frame("native", GROUP, "m_loss_2", {
            "id": "m_loss_2", "chat": GROUP, "type": "TEXT", "text": "短", "clipped": True,
        }, account_id="wxid_me", received_at=now + 1)

        stats = b.reproject_messages(chat_id=GROUP, push_to_core=False)
        self.assertEqual(stats["updated"], 0)
        self.assertGreaterEqual(stats["skipped_lossy"], 2)

        kept1 = b.store.message("m_loss_1")[0]
        self.assertEqual(kept1["text"], long_text)
        self.assertEqual((kept1["parent"], kept1["quoted_sender"], kept1["quoted_text"]),
                         ("orig_parent_99", "原始引用人", "原始完整引用内容"))

        # Even if a custom parser forces a patch on a lossy frame, text & quote MUST still be protected.
        stats_p = b.reproject_messages(
            chat_id=GROUP,
            parser=lambda s, p, o: {"type": "TEXT", "text": "强改短文", "parent": "", "quoted_text": "短"},
            push_to_core=False,
        )
        self.assertEqual(stats_p["updated"], 0)
        self.assertEqual(b.store.message("m_loss_1")[0]["text"], long_text)
        self.assertEqual(b.store.message("m_loss_1")[0]["quoted_text"], "原始完整引用内容")

    # 17. wx-forward-cut (Python side; Rust side tested in N/message.rs): native & Hub truncation flags annotated
    def test_17_wx_forward_cut_python_native_and_hub_truncation_annotation(self):
        # Native record with media["truncated"]=True (emitted by updated Rust message.rs)
        rec_text = wm.record_text({
            "kind": "record", "title": "超长转发记录",
            "items": [{"type": "1", "who": "Bob", "text": "第一条内容"}],
            "truncated": True,
        }, full=True)
        self.assertIn("第一条内容", rec_text)
        self.assertIn("上游截断", rec_text)

        # Hub record with bodyTruncated=True / is_truncated=True
        for flag_key in ("bodyTruncated", "is_truncated", "content_truncated", "clipped"):
            ev = wh.parse_hub_message({
                "id": "hf1", "serverId": "77001", "threadId": GROUP, "senderId": "wxid_bob",
                "direction": "incoming", "type": 49, "appMessageType": 19,
                "body": "[Chat History] Bob: 会议记录正文",
                flag_key: True,
                "createdAt": "2026-12-24T08:00:00Z",
            }, me="wxid_me")
            self.assertIsNotNone(ev)
            self.assertIn("会议记录正文", ev["text"])
            self.assertIn("上游截断", ev["text"], "Hub flag %s must annotate upstream truncation" % flag_key)

    # 18. wx-spill-privacy: account switch mid-spill deletes temp file; TTL expiry deletes & refuses on read
    def test_18_wx_spill_privacy_account_switch_deletes_temp_and_ttl_expiry_refuses(self):
        # (a) Account switch between reading messages and returning spill reference -> temp file deleted & refused!
        h = self.make_hub_harness(subdir="spill_switch")
        self.hub.message("wxid_friend", "大文本_" + ("X" * 30000), server="61001")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", "61001") is not None, timeout=8))

        written_paths = []
        orig_write = spill.write_spill_file

        def _spy_write(*a, **kw):
            p = orig_write(*a, **kw)
            written_paths.append(p)
            # Simulate account switch to wxid_B right after temp file is written to disk!
            h.app._account_epoch += 1
            h.app.account = Account(id="wxid_B", name="B")
            h.app._owner = "wxid_B"
            return p

        with mock.patch.object(spill, "write_spill_file", side_effect=_spy_write):
            with self.assertRaises(RPCError):
                toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": "wxid_friend", "limit": 20}})
        self.assertEqual(len(written_paths), 1)
        self.assertFalse(os.path.exists(written_paths[0]), "temp spill txt MUST be deleted on mid-flight account switch")
        self.assertFalse(os.path.exists(spill._meta_path_for(written_paths[0])), "temp spill meta MUST be deleted")

        # (b) TTL expiry on read_spill_lines -> deletes txt + meta and refuses with FileNotFoundError!
        sdir = os.path.join(self.dir, "spill_ttl")
        os.makedirs(sdir, exist_ok=True)
        p = spill.write_spill_file(
            "line1\nline2", spill_dir=sdir, account_id="wxid_A", chat_id="wxid_friend", ttl=60.0
        )
        sid = spill.spill_id_from_path(p)
        mp = spill._meta_path_for(p)
        # Valid right now
        ok_page = spill.read_spill_lines(sid, account_id="wxid_A", chat_id="wxid_friend", spill_dir=sdir, ttl=60.0)
        self.assertIn("L1: line1", ok_page["text"])
        # Expired after 120s -> immediately deleted and refused!
        with self.assertRaises(FileNotFoundError):
            spill.read_spill_lines(
                sid, account_id="wxid_A", chat_id="wxid_friend",
                spill_dir=sdir, ttl=60.0, now=time.time() + 120.0,
            )
        self.assertFalse(os.path.exists(p), "expired spill txt MUST be deleted on read")
        self.assertFalse(os.path.exists(mp), "expired spill meta MUST be deleted on read")

    # 19. wx-spill-remote: 30KB single line losslessly reassembled via line_offset; short messages verbatim
    def test_19_wx_spill_remote_30kb_single_line_lossless_reassembly_and_short_verbatim(self):
        h = self.make_hub_harness(subdir="spill_30kb")
        # Short message stays verbatim (no spill).
        self.hub.message("wxid_bob", "短消息原样直出", server="62000")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_bob", "62000") is not None, timeout=8))
        short_out = toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": "wxid_bob", "limit": 5}})["text"]
        self.assertIn("短消息原样直出", short_out)
        self.assertNotIn("spill_id=", short_out)

        # 30KB single line (mixed ASCII + multi-byte Chinese, zero embedded newlines).
        unit = "超长单行段ABC123-"
        long_single = (unit * 1600) + "END_MARKER_30KB"
        self.assertGreater(len(long_single.encode("utf-8")), 30_000)
        self.hub.message("wxid_friend", long_single, server="62001")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", "62001") is not None, timeout=8))

        spilled = toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": "wxid_friend", "limit": 5}})["text"]
        sid_m = re.search(r"spill_id=(msg-\d+-[0-9a-f]{16})", spilled)
        self.assertIsNotNone(sid_m)
        sid = sid_m.group(1)

        # Reassemble line 2 (the 30KB message line) via start_line=2 + line_offset pagination through tool!
        chunks = []
        start_line = 2
        line_offset = 0
        steps = 0
        while True:
            steps += 1
            self.assertLess(steps, 10, "30KB line should reassemble in a few pages")
            page_txt = toolmod.call_tool(h.app, {
                "name": "matewechat_messages",
                "args": {
                    "chat": "wxid_friend", "spill_id": sid,
                    "start_line": start_line, "line_offset": line_offset, "line_count": 5,
                },
            })["text"]
            lines = page_txt.split("\n")
            l2_lines = [ln for ln in lines if ln.startswith("L2: ")]
            self.assertEqual(len(l2_lines), 1)
            chunks.append(l2_lines[0][len("L2: "):])
            cont = re.search(r"start_line=(\d+),\s*line_offset=(\d+)", page_txt)
            if cont:
                start_line = int(cont.group(1))
                line_offset = int(cont.group(2))
            else:
                break

        self.assertGreaterEqual(steps, 2, "30KB line must span at least 2 remote pages")
        reassembled = "".join(chunks)
        self.assertIn(long_single, reassembled, "30KB single line MUST be losslessly reassembled byte-for-byte!")
        self.assertNotIn("单行过长已截断", reassembled)

    # 20. wx-wake-metrics: catchup/expired-reset waits for ack_cursor; KEEPALIVE never marks upstream online; force probes coalesce
    def test_20_wx_wake_metrics_cursor_ack_keepalive_no_online_and_force_coalesce(self):
        # (a) Concurrent force=True verify_after_wake for same generation coalesces into strictly 1 /health probe!
        client = mock.Mock(spec=wh.HubClient)
        health_started = threading.Event()
        release_health = threading.Event()
        health_calls = [0]

        def slow_health(timeout=5.0):
            health_calls[0] += 1
            health_started.set()
            release_health.wait(timeout=3.0)
            return {"ok": True, "status": "ok"}

        client.health.side_effect = slow_health
        client.call.return_value = {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "online"}

        link = wh.HubLink(client)
        link.account = "account-1"
        link.me = link.expect = "wxid_me"
        link._alive = True

        results = []
        t1 = threading.Thread(target=lambda: results.append(link.verify_after_wake(force=True)))
        t2 = threading.Thread(target=lambda: results.append(link.verify_after_wake(force=True)))
        t1.start()
        self.assertTrue(health_started.wait(timeout=3.0))
        t2.start()
        time.sleep(0.1)
        release_health.set()
        t1.join(timeout=3.0)
        t2.join(timeout=3.0)
        self.assertEqual(health_calls[0], 1, "concurrent same-generation force=True probes MUST coalesce into 1 call")
        self.assertEqual(results, [(True, ""), (True, "")])

        # (b) Initial catch-up does NOT advance _cursor_current before ack_cursor(), and KEEPALIVE NEVER marks upstream online!
        client2 = mock.Mock(spec=wh.HubClient)
        client2.health.return_value = {"ok": True, "status": "ok"}
        client2.call.side_effect = lambda method, path, **kw: (
            {"id": "account-1", "authenticated": True, "ownUsername": "wxid_me", "connection": "connection_unavailable"}
            if path == "/v1/accounts/account-1"
            else {"asOfEventCursor": "42", "items": []}
        )
        link2 = wh.HubLink(client2)
        link2.account = "account-1"
        link2.me = link2.expect = "wxid_me"
        link2._alive = True
        link2._upstream_state = "connection_unavailable"

        stream_done = threading.Event()
        orig_soft = wh.SOFT_DOWN_RETRY
        wh.SOFT_DOWN_RETRY = 0.01
        self.addCleanup(setattr, wh, "SOFT_DOWN_RETRY", orig_soft)

        def fake_events(path, stop, hold, keepalives=True):
            yield wh.OPEN, ""
            # Emit connection_unavailable, wait > SOFT_DOWN_RETRY, then send KEEPALIVE!
            yield "43", json.dumps({"cursor": 43, "kind": "account.connection", "data": {"state": "connection_unavailable"}, "createdAt": "2026-12-24T08:00:00Z"})
            time.sleep(0.05)
            yield wh.KEEPALIVE, ""
            stream_done.set()
            stop.set()

        client2.events.side_effect = fake_events
        q = link2.subscribe(1)
        li = wh._Listen()
        t = threading.Thread(target=link2._listen, args=(1, "", li), daemon=True)
        t.start()
        self.assertTrue(stream_done.wait(timeout=5.0))
        t.join(timeout=3.0)

        snap = link2.health_snapshot()
        self.assertEqual(snap["hub_to_wechat"]["cursor_head"], 43)
        self.assertEqual(snap["hub_to_wechat"]["cursor_current"], -1,
                         "initial catch-up MUST NOT advance _cursor_current before ack_cursor()")
        self.assertNotEqual(snap["hub_to_wechat"]["upstream_state"], "online",
                            "SSE KEEPALIVE MUST NEVER mark upstream WeChat connection as online")
        # Once persisted via ack_cursor(), _cursor_current advances!
        link2.ack_cursor("account-1:43")
        self.assertEqual(link2.health_snapshot()["hub_to_wechat"]["cursor_current"], 43)

    # 22. wx-outline-lines: text with bare '\r' produces identical line count in outline, meta, and read_spill_lines
    def test_22_wx_outline_lines_bare_cr_consistency(self):
        sdir = os.path.join(self.dir, "spill_cr")
        os.makedirs(sdir, exist_ok=True)
        # 5 physical LF lines, where lines 2 and 4 contain bare '\r' (carriage returns).
        raw_lines = [
            "Line1标题",
            "Line2含独立回车\r同一行后半段\r末尾" + ("A" * 200),
            "Line3普通行",
            "Line4多回车\r第二段\r第三段" + ("B" * 200),
            "Line5结尾",
        ]
        content = "\n".join(raw_lines)
        out = spill.spill_if_large(
            content, header="CR测试", threshold_bytes=100,
            spill_dir=sdir, account_id="wxid_me", chat_id="wxid_friend",
        )
        sid = re.search(r"spill_id=(msg-\d+-[0-9a-f]{16})", out).group(1)
        self.assertIn("共 5 行", out)

        page = spill.read_spill_lines(
            sid, account_id="wxid_me", chat_id="wxid_friend",
            start_line=1, line_count=20, spill_dir=sdir,
        )
        self.assertEqual(page["total_lines"], 5, "bare '\\r' MUST NOT split physical LF lines on read")
        self.assertEqual(page["end_line"], 5)
        read_lines = page["text"].split("\n")
        self.assertEqual(len(read_lines), 5)
        self.assertEqual(read_lines[1], "L2: " + raw_lines[1])
        self.assertEqual(read_lines[3], "L4: " + raw_lines[3])

    # 23. wx-frame-byte-eviction: 490B cap with ~94B/frame writing 6th frame evicts ONLY oldest 1 frame, keeping 5 frames
    def test_23_wx_frame_byte_eviction_minimal_prefix_490b_94b(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "frame_evict"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})

        # Construct 6 frames each encoding to ~94 UTF-8 bytes so 5 frames = ~470B <= 490B and 6 frames = ~564B > 490B.
        sizes = []
        for i in range(1, 7):
            payload = {"id": "f%d" % i, "chat": GROUP, "type": "TEXT", "text": ("msg_%d_" % i) + ("x" * 24)}
            clean, _ = wb.sanitize_frame_checked(payload, source="native")
            sz = len(json.dumps(clean, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            sizes.append(sz)
            b.store.append_raw_frame(
                "native", GROUP, "f%d" % i, payload,
                account_id="wxid_me", max_rows=100, max_bytes=490,
            )

        # Verify each frame is ~94 bytes (between 85 and 98 bytes so 5 fit in 490B and 6 exceed 490B).
        self.assertTrue(all(85 <= s <= 98 for s in sizes), "unexpected frame sizes: %r" % sizes)
        self.assertLessEqual(sum(sizes[:5]), 490)
        self.assertGreater(sum(sizes), 490)

        # After inserting the 6th frame: MUST have evicted ONLY f1 (oldest 1 frame) and kept f2..f6 (5 frames)!
        self.assertEqual(b.store.raw_frames_count(), 5, "must evict only minimal prefix (1 oldest frame), keeping 5")
        self.assertLessEqual(b.store.raw_frames_bytes(), 490)
        kept_ids = [fr["message_id"] for fr in b.store.raw_frames(chat_id=GROUP, account_id="wxid_me")]
        self.assertEqual(kept_ids, ["f2", "f3", "f4", "f5", "f6"], "latest frame f6 and f2..f5 must all be retained")


if __name__ == "__main__":
    unittest.main()
