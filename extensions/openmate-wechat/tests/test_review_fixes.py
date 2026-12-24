"""Comprehensive reproduction and negative tests covering all 23 Codex first-round review fixes.

P0 (10):
  1. wx-mode-lock      - cross-mode switch back to native refuses silent account-switch wipe
  2. wx-direct-slot    - refused direct login destroys candidate link & blocks subsequent sends
  3. wx-confirm-card   - unique card_id binding prevents cross-card stealing; native enforces single-use
  4. wx-post-timeout   - HTTP 408 enters uncertain (not definite fail) on both send and send_dm across restart
  5. wx-archive-access - recalled_archive blocked from all agent_tools / auto-reply / !; controlled list_recalled only
  6. wx-native-recall  - production wire_type=10002 + recalled_id (empty content) stops auto-reply, tombstones & archives
  7. wx-tombstone      - early recall persisted, stale snapshot stripped, content/quote/media cleared in both stores
  8. wx-owner-race     - stale (account_id, auth_generation) writes dropped atomically during account switch
  9. wx-reproject-race - concurrent recall during reprojection never resurrects tombstone in either store
 10. wx-wake-gate      - HTTP 200 unhealthy / upstream disconnected / post-upload switch or wake / recall preflight

P1 (11, with spill-privacy & spill-remote also tested in tests/test_spill.py):
  1. wx-channel-journal - channel text & image pre-journaled with stable keys; uncertain survives 30d prune
  2. wx-echo-proof      - suppression separated from confirmation; synthetic/unaccepted/incoming/wrong-chat rejected
  3. wx-secret-redaction- field whitelist + full inline credential/XML CDN redaction in recalled_archive & raw_frames
  4. wx-retention       - unified manifest config, default 30d vs explicit 0d, startup prune & query/reproject cutoff
  5. wx-frame-cap       - transactional exact stats, incremental hard row/byte cap, dedup, batched reads
  6. wx-projection-seq  - empty-body media enrichment & reprojection update in-place without moving archive seq
  7. wx-projection-loss - lossy/truncated frame never overwrites longer text, preserves quotes & local SYSTEM notices
  8. wx-forward-cut     - single oversized merged forward preserved & spills standalone; upstream truncation annotated
  9. wx-spill-privacy   - recalled list_recalled never creates any temp/spill file (+ tests/test_spill.py)
 10. wx-spill-remote    - remote spill_id paging verified in tests/test_spill.py for Feishu & WeChat
 11. wx-wake-metrics    - empty poll never resets silence timer, NTP step-back no false alarm, failed wake keeps backoff,
                          coalesced per-generation probe, persisted cursor not ahead & log reset re-baselines head

P2 (2, with wx-outline-lines in tests/test_spill.py):
  2. wx-native-record   - native media.items & legacy record_xml reproject via wm.record_text(); error frame isolated
"""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import base64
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
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "tests"), EXT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from harness import Harness  # noqa: E402
from fake_hub import FakeHub  # noqa: E402
from test_hub import GROUP, wait_until  # noqa: E402
from openmate_core import spill  # noqa: E402
from openmate_core import tools as toolmod  # noqa: E402
from openmate_core.backend import (  # noqa: E402
    Account,
    BackendError,
    Chat,
    IdentityProof,
    Message,
    SendRejected,
    UncertainWriteError,
)
from openmate_core.store import deterministic_client_id  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402
from openmate_wechat import backend as wb  # noqa: E402
from openmate_wechat import hub as wh  # noqa: E402
from openmate_wechat import media as wm  # noqa: E402
from openmate_wechat import make_backend, platform  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4


class _ReviewBase(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.dir = tempfile.mkdtemp(prefix="om-wx-rev23-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def make_hub_harness(self, config=None, retention_days=None, data_dir=None):
        cfg = dict(config or {})
        h = Harness(
            self,
            platform=platform(),
            config=cfg,
            initialize=False,
            data_dir=data_dir,
            backend_factory=lambda c, data: wb.WeChatBackend(
                None, data,
                ack_text=str(c.get("agent_ack_reaction") or ""),
                hub_url=self.hub.url,
                retention_days=retention_days,
            ),
        )
        h.initialize(secrets={"hub_token": self.hub.token})
        h.sign_in()
        self.assertTrue(wait_until(h.app._catchup_done.is_set, timeout=8))
        return h

    def send_posts(self):
        return [r for r in self.hub.sent("/sends") if r[0] == "POST"]


class P0FixesTest(_ReviewBase):
    """Reproduction & negative tests for all 10 P0 blocking issues."""

    def test_p0_01_wx_mode_lock_cross_mode_native_switch_refuses_wipe(self):
        # 1. Establish strict lock in Hub mode and populate data + media file.
        h = self.make_hub_harness()
        shared_dir = h.data_dir
        m = self.hub.message("wxid_friend", "Hub模式下宝贵记录")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None, timeout=8))
        media_marker = os.path.join(shared_dir, "media", "keep_me.jpg")
        os.makedirs(os.path.dirname(media_marker), exist_ok=True)
        with open(media_marker, "wb") as f:
            f.write(b"\xff\xd8\xffkeep")
        h.close()

        # 2. Switch back to NATIVE mode (hub_url="") on the same shared data directory.
        nb = wb.WeChatBackend(None, shared_dir, hub_url="")
        self.addCleanup(nb.close)
        self.assertTrue(nb.forbids_account_switch)
        # Attempting to adopt a different account in native mode MUST fail without wiping anything!
        with self.assertRaises(BackendError) as e_adopt:
            nb._adopt({"id": "wxid_other", "name": "陌生号"})
        self.assertEqual(e_adopt.exception.kind, "config")
        # Direct Store.wipe() MUST also refuse when strict_account_lock exists.
        with self.assertRaises(BackendError):
            nb.store.wipe()
        # Data and media remain 100% intact.
        self.assertIsNotNone(nb.store.message(m["serverId"]))
        self.assertTrue(os.path.isfile(media_marker))

        # 3. Core store & ConnectorApp in native mode MUST also refuse implicit wipe for wxid_other.
        h_native = Harness(
            self,
            platform=platform(),
            config={},
            initialize=False,
            data_dir=shared_dir,
            backend_factory=lambda c, data: wb.WeChatBackend(None, data, hub_url=""),
        )
        h_native.initialize()
        with self.assertRaises(BackendError):
            h_native.app._bind_account(Account(id="wxid_other", name="陌生号"))
        with self.assertRaises(RuntimeError):
            h_native.app.store.wipe_account_data("wxid_other")
        self.assertIsNotNone(h_native.app.store.message("wxid_friend", m["serverId"]))
        self.assertTrue(os.path.isfile(media_marker))

        # 4. Pure native directory that NEVER had a strict lock keeps legacy wipe compatibility.
        fresh_dir = os.path.join(self.dir, "pure_native")
        pb = wb.WeChatBackend(None, fresh_dir, hub_url="")
        self.addCleanup(pb.close)
        pb._adopt({"id": "wxid_one", "name": "一号"})
        pb.store.add_message({"id": "101", "chat": "wxid_bob", "at": 100, "text": "旧消息"})
        pb._adopt({"id": "wxid_two", "name": "二号"})
        self.assertEqual(pb.history("wxid_bob"), [])

    def test_p0_02_wx_direct_slot_refused_login_destroys_candidate_and_blocks_send(self):
        # 1. Sign in and lock slot account-1 for wxid_me.
        h = self.make_hub_harness()
        shared_dir = h.data_dir
        self.assertEqual(h.app.store.account_lock_get("hub")["hub_slot"], "account-1")
        h.app.m_logout({})
        self.assertFalse(h.app.signed_in)
        self.assertIsNone(h.app.backend._ready_for)

        # 2. Remote hub now serves a DIFFERENT slot (account-2) even for same wxid_me.
        hub2 = FakeHub(token=self.hub.token, account="account-2", me="wxid_me")
        self.addCleanup(hub2.close)
        h.app.backend.hub_url = hub2.url

        # 3. Direct login via m_login_step MUST be refused on slot mismatch AND must destroy candidate link.
        with self.assertRaises(RPCError):
            h.app.m_login_step({})
        b = h.app.backend
        self.assertIsNone(b._ready_for)
        self.assertIsNone(b._native)
        self.assertFalse(h.app.signed_in)
        self.assertEqual(b.store.get("hub_account"), "account-1")

        # 4. Sending through backend OR core MUST fail with 0 POST /sends to hub2!
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "验槽失败绝不能发出去")
        with self.assertRaises(SendRejected):
            h.app.send_as_user("wxid_friend", "验槽失败绝不能发出去")
        self.assertEqual([r for r in hub2.sent("/sends") if r[0] == "POST"], [])

        # 5. Also verify core-only slot refusal (when backend's local kv lacks hub_account but core account_locks has it).
        b.store.drop(wb.STRICT_LOCK_KV_KEY)
        b.store.drop("hub_account")
        with self.assertRaises(RPCError):
            h.app.m_login_step({})
        self.assertIsNone(b._ready_for)
        self.assertIsNone(b._native)
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "核心拒登录后候选连接已销毁")
        self.assertEqual([r for r in hub2.sent("/sends") if r[0] == "POST"], [])
        self.assertEqual(shared_dir, h.data_dir)

    def test_p0_03_wx_confirm_card_exact_binding_cross_cards_and_native_single_use(self):
        # Part A: Hub mode — two cards with IDENTICAL args; consuming card A then replaying card A MUST NOT steal card B.
        h = self.make_hub_harness()
        m = self.hub.message("wxid_friend", "测试双卡")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None, timeout=8))
        args = {"chat": "wxid_friend", "text": "同样内容的双卡"}

        card_a = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        card_b = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        cid_a = card_a["confirm_id"]
        cid_b = card_b["confirm_id"]
        self.assertTrue(cid_a and cid_b and cid_a != cid_b)
        self.assertEqual(set(card_a["action"].keys()), {"name", "visible"})

        # Consume card A once.
        res_a = toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "req-a1", "confirm_id": cid_a})
        self.assertTrue(res_a.get("message_ref"))
        self.assertEqual(len(self.send_posts()), 1)

        # Replay card A with a NEW request_id -> MUST be rejected (consumed), MUST NOT steal unconsumed card B!
        with self.assertRaises(RPCError) as e_steal:
            toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "req-a2", "confirm_id": cid_a})
        self.assertEqual(e_steal.exception.code, "confirm_scope_consumed")
        self.assertEqual(len(self.send_posts()), 1)

        # Card B is still untouched and succeeds once on its own confirm_id.
        res_b = toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "req-b1", "confirm_id": cid_b})
        self.assertTrue(res_b.get("message_ref"))
        self.assertEqual(len(self.send_posts()), 2)

        # Card B cannot be replayed either.
        with self.assertRaises(RPCError) as e_b2:
            toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "req-b2", "confirm_id": cid_b})
        self.assertEqual(e_b2.exception.code, "confirm_scope_consumed")
        self.assertEqual(len(self.send_posts()), 2)

        # Part B: Native WeChat mode MUST strictly enforce single-use confirm cards (cannot bypass missing or consumed).
        sent_native = []

        class _NativeStubWeChat(wb.WeChatBackend):
            def send(self, chat_id, text, *a, **kw):
                sent_native.append((chat_id, text))
                return "7700%d" % len(sent_native)

        hn = Harness(
            self,
            platform=platform(),
            config={},
            initialize=False,
            backend_factory=lambda c, data: _NativeStubWeChat(None, data, hub_url=""),
        )
        hn.initialize()
        hn.app.account = Account(id="wxid_native", name="原生号")
        hn.app._owner = "wxid_native"
        hn.app.creds = "present"
        hn.app.link = "up"
        hn.app.store.meta_set("account_id", "wxid_native")
        hn.app.store.upsert_chat(Chat(id="wxid_peer", kind="dm", name="好友"))
        n_args = {"chat": "wxid_peer", "text": "原生单卡测试"}

        # Missing card -> rejected!
        with self.assertRaises(RPCError) as e_nm:
            toolmod.do(hn.app, {"name": "matewechat_send", "args": n_args, "request_id": "n-no-card"})
        self.assertEqual(e_nm.exception.code, "confirm_scope_missing")
        self.assertEqual(sent_native, [])

        # One describe -> first request succeeds, second request on same card MUST be rejected!
        ncard = toolmod.describe(hn.app, {"name": "matewechat_send", "args": n_args})
        toolmod.do(hn.app, {
            "name": "matewechat_send", "args": n_args, "request_id": "n-req-1", "confirm_id": ncard["confirm_id"],
        })
        self.assertEqual(len(sent_native), 1)
        with self.assertRaises(RPCError) as e_n2:
            toolmod.do(hn.app, {
                "name": "matewechat_send", "args": n_args, "request_id": "n-req-2", "confirm_id": ncard["confirm_id"],
            })
        self.assertEqual(e_n2.exception.code, "confirm_scope_consumed")
        self.assertEqual(len(sent_native), 1)

    def test_p0_04_wx_post_timeout_http_408_normal_and_dm_zero_resend_across_restart(self):
        h = self.make_hub_harness()
        m = self.hub.message("wxid_friend", "在吗")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None, timeout=8))

        # 1. Normal matewechat_send hits HTTP 408 -> uncertain (NOT failed_definite).
        self.hub.send_http_status = 408
        send_args = {"chat": "wxid_friend", "text": "408超时普通消息"}
        card1 = toolmod.describe(h.app, {"name": "matewechat_send", "args": send_args})
        with self.assertRaises(RPCError) as e1:
            toolmod.do(h.app, {
                "name": "matewechat_send", "args": send_args, "request_id": "req-408-send",
                "confirm_id": card1["confirm_id"],
            })
        self.assertEqual(e1.exception.code, "uncertain")
        self.assertEqual(h.app.store.write_journal_get("action:req-408-send", 0)["state"], "uncertain")
        self.assertEqual(len(self.send_posts()), 1)

        # 2. Private matewechat_send_dm hits HTTP 408 -> part 1 uncertain (NOT failed_definite).
        dm_args = {"user": "wxid_friend", "text": "408超时私聊消息"}
        card2 = toolmod.describe(h.app, {"name": "matewechat_send_dm", "args": dm_args})
        with self.assertRaises(RPCError) as e2:
            toolmod.do(h.app, {
                "name": "matewechat_send_dm", "args": dm_args, "request_id": "req-408-dm",
                "confirm_id": card2["confirm_id"],
            })
        self.assertEqual(e2.exception.code, "uncertain")
        self.assertEqual(h.app.store.write_journal_get("action:req-408-dm", 1)["state"], "uncertain")
        self.assertEqual(len(self.send_posts()), 2)  # 1 for send + 1 for send_dm

        # 3. Restart Harness with Hub recovered (200/202) and replay BOTH request_ids -> ZERO resends!
        self.hub.send_http_status = 0
        h.close()
        h2 = h.restart(
            platform=platform(),
            config={},
            initialize=False,
            backend_factory=lambda c, data: wb.WeChatBackend(None, data, hub_url=self.hub.url),
        )
        h2.initialize(secrets={"hub_token": self.hub.token})
        self.assertTrue(wait_until(h2.app._catchup_done.is_set, timeout=8))

        with self.assertRaises(RPCError):
            toolmod.do(h2.app, {"name": "matewechat_send", "args": send_args, "request_id": "req-408-send"})
        with self.assertRaises(RPCError):
            toolmod.do(h2.app, {"name": "matewechat_send_dm", "args": dm_args, "request_id": "req-408-dm"})
        # Cumulative POST /sends count MUST remain exactly 1 per entry (2 total)!
        self.assertEqual(len(self.send_posts()), 2)

    def test_p0_05_wx_archive_access_blocked_from_all_agent_tools_and_controlled_list_recalled(self):
        h = self.make_hub_harness(config={"agent": True, "auto_reply": True, "auto_reply_full": True})
        m = self.hub.message("wxid_alice", "撤回密文ABC123", sender="wxid_alice")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_alice", m["serverId"]) is not None, timeout=8))
        self.hub.recall(m)
        self.assertTrue(
            wait_until(lambda: (h.app.store.message("wxid_alice", m["serverId"]) or {}).get("text") == "[撤回了一条消息]", timeout=8)
        )

        # 1. Manifest & read_tools MUST NOT expose any recalled-archive tool or recalled_only parameter.
        with open(os.path.join(EXT, "persona-extension.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        agent_tools = manifest["contributes"]["connectors"][0]["agent_tools"]
        self.assertFalse(any("recall" in t for t in agent_tools))
        schemas = {t["name"]: t for t in toolmod.read_tools(h.app)}
        self.assertNotIn("recalled_only", schemas["matewechat_messages"]["input_schema"]["properties"])

        # 2. Generic matewechat_messages (used by normal Agent, "!" requests, and full auto-reply) MUST reject recalled_only.
        for bad_args in (
            {"chat": "wxid_alice", "recalled_only": True},
            {"chat": "wxid_alice", "recalled_only": False},
            {"chat": "wxid_alice", "include_recalled": True},
            {"chat": "wxid_alice", "recalled_archive": True},
        ):
            with self.assertRaises(RPCError) as ctx:
                toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": bad_args})
            self.assertEqual(ctx.exception.code, "forbidden")

        # Normal matewechat_messages, search, and auto-reply/! contexts NEVER contain the recalled original text.
        msg_out = toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": "wxid_alice"}})["text"]
        self.assertNotIn("撤回密文ABC123", msg_out)

        # 3. Controlled backend.list_recalled rejects non-owner callers and wrong accounts.
        for bad_caller in ("", "agent", "auto_reply", "tool", "bang"):
            with self.assertRaises(BackendError) as eb:
                h.app.backend.list_recalled("wxid_alice", account_id="wxid_me", caller=bad_caller)
            self.assertEqual(eb.exception.kind, "forbidden")
        with self.assertRaises(BackendError) as ea:
            h.app.backend.list_recalled("wxid_alice", account_id="wxid_other", caller="owner_manual")
        self.assertEqual(ea.exception.kind, "forbidden")

        # 4. Authorized owner_manual call succeeds read-only without creating any spill/temp files.
        before_spill = set()
        top_spill = spill._existing_spill_root()
        if top_spill and os.path.isdir(top_spill):
            for r, _, fs in os.walk(top_spill):
                before_spill.update(os.path.join(r, x) for x in fs)
        rows = h.app.backend.list_recalled("wxid_alice", account_id="wxid_me", caller="owner_manual")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["original_text"], "撤回密文ABC123")
        after_spill = set()
        if top_spill and os.path.isdir(top_spill):
            for r, _, fs in os.walk(top_spill):
                after_spill.update(os.path.join(r, x) for x in fs)
        self.assertEqual(after_spill - before_spill, set(), "list_recalled MUST NEVER create temporary spill files")

    def test_p0_06_wx_native_recall_production_shape_without_content_stops_autoreply_tombstones_and_archives(self):
        # Simulate real matewechat-native output (wire_type=10002, content="", recalled_id="6001") end-to-end.
        b = wb.WeChatBackend(None, os.path.join(self.dir, "native_prod_recall"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        b.store.set_name(b._name_key("wxid_bob", GROUP), "鲍勃", "鲍勃")

        class _FakeNativeLink:
            def __init__(self):
                self.q = None
                self._alive = True
                self.epoch = 1

            def alive(self):
                return self._alive

            def subscribe(self, gen):
                import queue
                self.q = queue.Queue()
                return self.q

            def unsubscribe(self, gen):
                pass

            def call(self, op, timeout=10, **params):
                return {}

            def close(self):
                self._alive = False

        fake = _FakeNativeLink()
        b._native = b._ready_for = fake
        got_msgs, recalls = [], []
        stop = threading.Event()
        t = threading.Thread(
            target=b.listen_with_recall,
            args=(got_msgs.append, lambda s, r: None, stop, lambda c, m: recalls.append((c, m))),
            daemon=True,
        )
        t.start()
        self.assertTrue(wait_until(lambda: fake.q is not None, timeout=5))
        gen = b._gen
        now_i = int(time.time())
        # 1. Original live @me message arrives.
        fake.q.put({
            "gen": gen, "event": "message", "origin": "live", "id": "6001", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "TEXT", "wire_type": 1, "at_me": True,
            "text": "@我 生产环境撤回原文", "content": "@我 生产环境撤回原文", "at": now_i - 10, "quotable": True,
        })
        self.assertTrue(wait_until(lambda: len(got_msgs) == 1, timeout=5))

        # 2. Production native recall arrives: wire_type=10002, content="" (NO XML!), recalled_id="6001".
        fake.q.put({
            "gen": gen, "event": "message", "origin": "live", "id": "6002", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "SYSTEM", "wire_type": 10002,
            "text": "[撤回了一条消息]", "content": "", "recalled_id": "6001", "at": now_i - 2, "quotable": False,
        })
        self.assertTrue(wait_until(lambda: (GROUP, "6001") in recalls, timeout=5))
        stop.set()
        fake.q.put(None)
        t.join(timeout=5)

        # Verify on_recalled fired (stops auto-reply), tombstone cleared content, and original archived.
        self.assertIn((GROUP, "6001"), recalls)
        ev_6001, _ = b.store.message("6001")
        self.assertEqual(ev_6001["type"], "SYSTEM")
        self.assertEqual(ev_6001["text"], "[撤回了一条消息]")
        self.assertEqual(ev_6001["content"], "")
        self.assertFalse(ev_6001["quotable"])
        self.assertTrue(ev_6001["recalled"])
        archived = b.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual")
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["message_id"], "6001")
        self.assertEqual(archived[0]["original_text"], "@我 生产环境撤回原文")

    def test_p0_07_wx_tombstone_early_recall_stale_snapshot_and_clears_content_quote_media(self):
        # Case A: Early recall arrives BEFORE original message (native & core tombstones).
        h = self.make_hub_harness()
        b = h.app.backend
        now_i = int(time.time())
        b._on_event({
            "event": "message", "origin": "live", "id": "7002", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "SYSTEM", "wire_type": 10002,
            "text": "[撤回了一条消息]", "content": "", "recalled_id": "7001", "at": now_i - 5,
        }, lambda m: None, "wxid_me", auth_gen=b._auth_generation)
        self.assertIsNotNone(b.store.get_tombstone(GROUP, "7001", account_id="wxid_me"))
        self.assertIsNotNone(h.app.store.is_tombstoned("wxid_me", GROUP, "7001"))

        # Late original with content, quote fields, and media arrives AFTER recall -> MUST NOT revive!
        b._on_event({
            "event": "message", "origin": "catchup", "id": "7001", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "TEXT", "wire_type": 1,
            "text": "绝不能复活的迟到原文", "content": "绝不能复活的迟到原文",
            "parent": "6999", "quoted_sender": "小王", "quoted_text": "被引用的话",
            "media": {"kind": "image", "mid": "m1"}, "at": now_i - 10, "quotable": True,
        }, lambda m: None, "wxid_me", auth_gen=b._auth_generation)
        ev_7001, _ = b.store.message("7001")
        self.assertEqual(ev_7001["type"], "SYSTEM")
        self.assertEqual(ev_7001["text"], "[撤回了一条消息]")
        self.assertEqual(ev_7001["content"], "")
        self.assertEqual(ev_7001["parent"], "")
        self.assertEqual(ev_7001["quoted_sender"], "")
        self.assertEqual(ev_7001["quoted_text"], "")
        self.assertNotIn("media", ev_7001)
        self.assertFalse(ev_7001["quotable"])
        self.assertTrue(ev_7001["recalled"])

        # Core store also rejects late original recovery.
        h.app.store.add_messages([
            Message(id="7001", chat_id=GROUP, position=1, sender_id="wxid_bob",
                    text="核心库绝不能复活", parent_id="6999", at=now_i - 10),
        ], from_history=True, account_id="wxid_me")
        core_7001 = h.app.store.message(GROUP, "7001")
        self.assertEqual(core_7001["type"], "SYSTEM")
        self.assertEqual(core_7001["text"], "[撤回了一条消息]")
        self.assertEqual(core_7001["parent_id"], "")
        self.assertEqual(core_7001["media"], [])

        # Case B: Hub message.recalled where GET /messages/{id} still returns a STALE pre-recall snapshot!
        m_stale = self.hub.message(GROUP, "旧快照不能泄露正文", sender="wxid_c", commit=True)
        m_stale["quote"] = {"serverId": "111", "senderName": "张三", "embeddedText": "旧引用"}
        self.assertTrue(wait_until(lambda: h.app.store.message(GROUP, m_stale["serverId"]) is not None, timeout=8))
        # Push message.recalled WITHOUT mutating self.hub.messages[id] (simulating stale read snapshot!).
        self.hub.push("message.recalled", {
            "threadId": GROUP, "serverId": m_stale["serverId"], "messageId": m_stale["id"],
            "observedAt": "2026-12-24T05:00:00Z", "origin": "live",
        })
        self.assertTrue(
            wait_until(lambda: (b.store.message(m_stale["serverId"]) or ({}, 0))[0].get("recalled"), timeout=8)
        )
        ev_s, _ = b.store.message(m_stale["serverId"])
        self.assertEqual(ev_s["type"], "SYSTEM")
        self.assertEqual(ev_s["text"], "[撤回了一条消息]")
        self.assertEqual(ev_s["content"], "")
        self.assertEqual(ev_s["parent"], "")
        self.assertEqual(ev_s["quoted_sender"], "")
        self.assertEqual(ev_s["quoted_text"], "")
        self.assertNotIn("media", ev_s)
        self.assertTrue(wait_until(
            lambda: (h.app.store.message(GROUP, m_stale["serverId"]) or {}).get("text") == "[撤回了一条消息]", timeout=8
        ))

    def test_p0_08_wx_owner_race_stale_generation_writes_dropped_on_account_switch(self):
        # Pure native directory switching account A -> account B while stale A callbacks attempt writes.
        b = wb.WeChatBackend(None, os.path.join(self.dir, "owner_race"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_A", "name": "账号A"})
        stale_gen = b._auth_generation

        # Account switches to wxid_B (bumps auth_generation & sets active owner atomically).
        b._adopt({"id": "wxid_B", "name": "账号B"})
        self.assertGreater(b._auth_generation, stale_gen)

        # Concurrent/late callbacks carrying stale (wxid_A, stale_gen) MUST be silently dropped across all tables!
        b._on_event({
            "event": "message", "origin": "live", "id": "8001", "chat": "wxid_friend_a", "group": False,
            "sender": "wxid_friend_a", "mine": False, "type": "TEXT", "wire_type": 1,
            "text": "旧账号A残留消息", "at": int(time.time()),
        }, lambda m: None, "wxid_A", auth_gen=stale_gen)
        b.store.append_raw_frame("native", "wxid_friend_a", "8001", {"text": "旧帧"},
                                 account_id="wxid_A", expected_account="wxid_A", expected_gen=stale_gen)
        b.store.add_recalled("wxid_friend_a", "8001", account_id="wxid_A", original_text="旧留底",
                             expected_account="wxid_A", expected_gen=stale_gen)
        b.store.add_tombstone("wxid_friend_a", "8001", account_id="wxid_A",
                              expected_account="wxid_A", expected_gen=stale_gen)

        self.assertIsNone(b.store.message("8001"))
        self.assertEqual(b.store.raw_frames_count(), 0)
        self.assertEqual(b.list_recalled("wxid_friend_a", account_id="wxid_B", caller="owner_manual"), [])
        self.assertIsNone(b.store.get_tombstone("wxid_friend_a", "8001", account_id="wxid_B"))

    def test_p0_09_wx_reproject_race_concurrent_recall_never_resurrects_tombstone(self):
        h = self.make_hub_harness()
        b = h.app.backend
        m = self.hub.message(GROUP, "重投影竞态原文", sender="wxid_bob")
        mid = m["serverId"]
        self.assertTrue(wait_until(lambda: h.app.store.message(GROUP, mid) is not None, timeout=8))

        # Corrupt stored text so reprojection attempts to write back repaired text.
        old_ev, _ = b.store.message(mid)
        b.store.replace(mid, dict(old_ev, text="[旧占位符]"))

        # Custom parser simulates: reprojection read row BEFORE recall -> recall completes mid-parse -> stale parse returns!
        recalled_midway = [False]

        def racing_parser(source, payload, existing):
            if not recalled_midway[0]:
                recalled_midway[0] = True
                # Recall arrives concurrently while parser is running!
                b._handle_native_recall(GROUP, mid, {"recalled_at": int(time.time())}, "wxid_me", auth_gen=b._auth_generation)
                h.app.store.mark_tombstone("wxid_me", GROUP, mid, state="recalled", reason="race", notice="[撤回了一条消息]")
            return {"type": "TEXT", "text": "旧解析试图复活的正文"}

        stats = b.reproject_messages(chat_id=GROUP, parser=racing_parser)
        self.assertEqual(stats["updated"], 0)
        self.assertGreaterEqual(stats["skipped_tombstone"] + stats["skipped_race"], 1)

        # BOTH wechat.db and openmate.db MUST remain tombstoned!
        ev_after, _ = b.store.message(mid)
        self.assertEqual(ev_after["type"], "SYSTEM")
        self.assertEqual(ev_after["text"], "[撤回了一条消息]")
        self.assertTrue(ev_after["recalled"])
        core_after = h.app.store.message(GROUP, mid)
        self.assertEqual(core_after["type"], "SYSTEM")
        self.assertEqual(core_after["text"], "[撤回了一条消息]")

    def test_p0_10_wx_wake_gate_200_unhealthy_upstream_disconnected_and_post_upload_switch_refused(self):
        h = self.make_hub_harness()
        b = h.app.backend
        link = b._native
        clock = {"wall": 1_766_541_600.0, "mono": 1000.0}
        link.wake = wh.WakeDetector(wall_clock=lambda: clock["wall"], mono_clock=lambda: clock["mono"])

        # 1. HTTP 200 with unhealthy / non-dict / empty / ok=false payloads -> MUST block writes!
        for bad_body in ({"status": "unhealthy"}, {"ok": False, "status": "ok"}, {}, ["ok"]):
            clock["wall"] += 120.0
            clock["mono"] += 1.0
            self.hub.health_body = bad_body
            with self.assertRaises(SendRejected):
                b.send("wxid_friend", "200不健康绝不能发")
        self.assertEqual(self.send_posts(), [])
        self.hub.health_body = None

        # 2. Upstream WeChat disconnected / reconnecting / missing connection field -> MUST block writes!
        for bad_conn in ("disconnected", "reconnecting", "connection_unavailable"):
            self.hub.connection = bad_conn
            with self.assertRaises(SendRejected):
                b.send("wxid_friend", "上游断开不能发")
        self.hub.connection = None
        self.hub.connection_omit = True
        with self.assertRaises(SendRejected):
            b.send("wxid_friend", "缺connection字段不能发")
        self.hub.connection_omit = False
        self.assertEqual(self.send_posts(), [])

        # 3. Post-upload check: account hijacks OR host sleeps AFTER /uploads succeeds -> POST /sends MUST be blocked!
        pic = os.path.join(self.dir, "pic.png")
        with open(pic, "wb") as f:
            f.write(PNG)

        # 3a. Account switch right after upload finishes.
        def hijack_after_upload():
            self.hub.me = "wxid_hijack"

        self.hub.on_upload_done = hijack_after_upload
        with self.assertRaises(SendRejected):
            b.send_image("wxid_friend", pic)
        self.assertEqual(self.send_posts(), [])
        self.hub.on_upload_done = None
        self.hub.me = "wxid_me"
        link.foreign = False

        # 3b. Sleep/wake + unhealthy /health right after upload finishes.
        def sleep_after_upload():
            clock["wall"] += 200.0
            clock["mono"] += 1.0
            self.hub.health_body = {"status": "unhealthy"}

        self.hub.on_upload_done = sleep_after_upload
        with self.assertRaises(SendRejected):
            b.send_image("wxid_friend", pic)
        self.assertEqual(self.send_posts(), [])
        self.hub.on_upload_done = None
        self.hub.health_body = None

        # 4. Recall preflight: upstream disconnected -> refuses recall (0 POST .../recall)!
        mid_ok = b.send("wxid_friend", "先发一条正常消息")
        self.assertTrue(mid_ok)
        self.hub.connection = "disconnected"
        with self.assertRaises(BackendError):
            b.recall("wxid_friend", mid_ok)
        self.assertEqual([r for r in self.hub.requests if r[0] == "POST" and "/recall" in r[1]], [])
        self.hub.connection = None


class P1AndP2FixesTest(_ReviewBase):
    """Reproduction & negative tests for P1 (1-8, 11) and P2 (2) review fixes."""

    def test_p1_01_wx_channel_journal_text_and_image_crash_and_post_30d_prune_no_resend(self):
        h = self.make_hub_harness(config={"channel_chat": "wxid_chan"})
        # Enable in-memory channel images_out capability for this test without modifying manifest.
        h.app.channel.item = dict(h.app.channel.item, capabilities=dict(h.app.channel.item["capabilities"], images_out=True))
        m = self.hub.message("wxid_chan", "开启渠道会话")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_chan", m["serverId"]) is not None, timeout=8))

        # 1. Channel text + image send records write_journal under stable content-hash keys with deterministic Idempotency-Keys.
        from openmate_core.channel import _picture_keys
        img_b64 = base64.b64encode(PNG).decode("ascii")
        res = h.app.channel.send({
            "ref": "chan-ref-1", "kind": "answer", "text": "渠道文本",
            "images": [{"mime": "image/png", "data": img_b64}],
        })
        self.assertTrue(res.get("message_id"))
        op_key = "channel:matewechat:chan-ref-1"
        img_op_key = _picture_keys("matewechat", "chan-ref-1", [PNG])[0]
        p0 = h.app.store.write_journal_get(op_key, 0)
        p1 = h.app.store.write_journal_get(img_op_key, 0)
        self.assertEqual((p0["state"], p0["op_kind"]), ("confirmed", "send_text"))
        self.assertEqual((p1["state"], p1["op_kind"]), ("confirmed", "send_image"))
        posts = self.send_posts()
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[0][3].get("Idempotency-Key"), "om-" + p0["client_id"])
        self.assertEqual(posts[1][3].get("Idempotency-Key"), "om-" + p1["client_id"])

        # 2. Simulate crash mid-send (HTTP 408 -> uncertain) on a new ref (text + image), then run 45-day sends_prune!
        self.hub.send_http_status = 408
        with self.assertRaises(RPCError):
            h.app.channel.send({"ref": "chan-ref-crash", "kind": "answer", "text": "崩溃不重发"})
        with self.assertRaises(RPCError):
            h.app.channel.send({
                "ref": "chan-img-crash", "kind": "answer", "text": "",
                "images": [{"mime": "image/png", "data": img_b64}],
            })
        self.assertEqual(len(self.send_posts()), 4)

        # Prune sends older than 30 days in the future: BOTH uncertain entries MUST survive!
        h.app.store.sends_prune(time.time() + 45 * 86400)
        self.assertEqual(h.app.store.send_get("channel:matewechat:chan-ref-crash")["state"], "uncertain")
        img_pkey = _picture_keys("matewechat", "chan-img-crash", [PNG])[0]
        self.assertEqual(h.app.store.send_get(img_pkey)["state"], "uncertain")
        self.assertEqual(h.app.store.write_journal_get(img_pkey, 0)["state"], "uncertain")

        # Replaying BOTH refs after 45d prune + Hub recovery -> ZERO resends!
        self.hub.send_http_status = 0
        with self.assertRaises(RPCError):
            h.app.channel.send({"ref": "chan-ref-crash", "kind": "answer", "text": "崩溃不重发"})
        with self.assertRaises(RPCError):
            h.app.channel.send({
                "ref": "chan-img-crash", "kind": "answer", "text": "",
                "images": [{"mime": "image/png", "data": img_b64}],
            })
        self.assertEqual(len(self.send_posts()), 4)

    def test_p1_02_wx_echo_proof_separates_suppression_from_confirmation_and_rejects_synthetic_ids(self):
        saved_wait = wh.SEND_WAIT
        wh.SEND_WAIT = 0.4
        self.addCleanup(setattr, wh, "SEND_WAIT", saved_wait)

        h = self.make_hub_harness()
        m = self.hub.message("wxid_friend", "hi")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None, timeout=8))

        # 1. Hub accepts send WITHOUT a real serverId -> MUST become uncertain (NEVER synthesize hub-* as confirmed!).
        self.hub.send_no_server_id = True
        args = {"chat": "wxid_friend", "text": "无正式ID不判成功"}
        card = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(h.app, {
                "name": "matewechat_send", "args": args, "request_id": "req-nosrv", "confirm_id": card["confirm_id"],
            })
        self.assertEqual(ctx.exception.code, "uncertain")
        wj = h.app.store.write_journal_get("action:req-nosrv", 0)
        self.assertEqual(wj["state"], "uncertain")
        cid = wj["client_id"]
        self.hub.send_no_server_id = False

        # 2. Synthetic ID, incoming direction, or wrong chat carrying client_id MUST NOT converge uncertain -> confirmed!
        for bad_msg in (
            Message(id="hub-deadbeef", chat_id="wxid_friend", position=10, mine=True, text="x", client_id=cid),
            Message(id="991001", chat_id="wxid_friend", position=11, mine=False, text="x", client_id=cid),
            Message(id="991002", chat_id="wxid_other_chat", position=12, mine=True, text="x", client_id=cid),
        ):
            h.app.store.add_messages([bad_msg], from_history=True, account_id="wxid_me")
            self.assertEqual(h.app.store.write_journal_get("action:req-nosrv", 0)["state"], "uncertain")

        # 3. Same account + same chat + outgoing + authoritative real server ID DOES converge to confirmed!
        good_msg = Message(id="991003", chat_id="wxid_friend", position=13, mine=True, text="无正式ID不判成功", client_id=cid)
        h.app.store.add_messages([good_msg], from_history=True, account_id="wxid_me")
        final_wj = h.app.store.write_journal_get("action:req-nosrv", 0)
        self.assertEqual(final_wj["state"], "confirmed")
        self.assertEqual(final_wj["result_message_id"], "991003")

    def test_p1_03_wx_secret_redaction_whitelist_and_inline_credentials_in_recalled_and_raw_frames(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "redaction"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})

        dirty_text = (
            "链接 token=tok_plain_111 access_token=acc_222 "
            "Cookie: sid=ck_hdr_333\n"
            "cookie=ck_kv_444 "
            "Authorization: Basic dXNlcjpwYXNzNTU1 "
            "Authorization: Bearer br_666666666 "
            "https://alice:pw777@example.com/path "
            "<img aeskey=\"deadbeef8888\" cdnurl=\"https://cdn.example/secret999\" cdnthumbaeskey=\"cafe0000\"/>"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE_SECRET_KEY\n-----END RSA PRIVATE KEY-----"
        )
        b.store.add_recalled(
            GROUP, "r1", account_id="wxid_me", sender_id="wxid_bob", sender_name="Bob",
            original_text=dirty_text, original_at=int(time.time()), recalled_at=int(time.time()),
        )
        b.store.append_raw_frame("hub", GROUP, "r1", {
            "source": "hub",
            "unexpected_top_field": "TOP_LEAK_AAA",
            "headers": {"X-Secret": "HDR_LEAK_BBB"},
            "msg": {
                "id": "hub_r1", "threadId": GROUP, "serverId": "r1", "type": 1,
                "body": dirty_text,
                "unknown_nested_secret": "NESTED_LEAK_CCC",
                "aes_key": "AES_LEAK_DDD",
            },
        }, account_id="wxid_me")

        recs = b.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual")
        frames = b.store.raw_frames(chat_id=GROUP, account_id="wxid_me")
        combined = json.dumps({"rec": recs, "frames": frames}, ensure_ascii=False)
        for secret in (
            "tok_plain_111", "acc_222", "ck_hdr_333", "ck_kv_444", "dXNlcjpwYXNzNTU1",
            "br_666666666", "pw777", "deadbeef8888", "secret999", "cafe0000", "MIIE_SECRET_KEY",
            "TOP_LEAK_AAA", "HDR_LEAK_BBB", "NESTED_LEAK_CCC", "AES_LEAK_DDD",
        ):
            self.assertNotIn(secret, combined, "leaked secret: " + secret)

    def test_p1_04_wx_retention_unified_default_30d_zero_disables_startup_prune_and_query_cutoff(self):
        # 1. Manifest declares archive_retention_days with default 30 (separate from Feishu's message_retention_days)
        #    and ZERO new permissions/UI/tools.
        with open(os.path.join(EXT, "persona-extension.json"), encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertNotIn("message_retention_days", manifest["configuration"]["properties"])
        prop = manifest["configuration"]["properties"]["archive_retention_days"]
        self.assertEqual(prop["default"], 30)
        self.assertEqual(prop["minimum"], 0)

        # 2. Default (omitted) -> 30 days; explicit 0 -> 0 days (disables retention & clears existing).
        d_def = os.path.join(self.dir, "ret_def")
        b_def = make_backend({}, d_def)
        self.addCleanup(b_def.close)
        self.assertEqual(b_def._retention_days, 30)

        d_zero = os.path.join(self.dir, "ret_zero")
        # Seed pre-existing records first under 30d, then reopen with archive_retention_days=0 -> startup clears immediately!
        b_seed = wb.WeChatBackend(None, d_zero, retention_days=30)
        b_seed._adopt({"id": "wxid_me", "name": "我"})
        now = time.time()
        b_seed.store.add_recalled(GROUP, "rec1", account_id="wxid_me", original_text="旧撤回", recalled_at=int(now))
        b_seed.store.append_raw_frame("native", GROUP, "f1", {"id": "f1", "chat": GROUP, "text": "旧帧"},
                                      account_id="wxid_me", received_at=now)
        b_seed.close()

        b_zero = make_backend({"archive_retention_days": 0}, d_zero)
        self.addCleanup(b_zero.close)
        self.assertEqual(b_zero._retention_days, 0)
        self.assertEqual(b_zero.store.raw_frames_count(), 0)
        self.assertEqual(b_zero.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual"), [])

        # Writing new events under retention_days=0 stores 0 recalled_archive & 0 raw_frames.
        b_zero._adopt({"id": "wxid_me", "name": "我"})
        b_zero._on_event({
            "event": "message", "origin": "live", "id": "z1", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "TEXT", "wire_type": 1, "text": "零保留正文", "at": int(now),
        }, lambda m: None, "wxid_me")
        b_zero._handle_native_recall(GROUP, "z1", {"recalled_at": int(now)}, "wxid_me")
        self.assertEqual(b_zero.store.raw_frames_count(), 0)
        self.assertEqual(b_zero.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual"), [])

        # 3. Query & reprojection enforce exact retention cutoff even before periodic prune runs.
        d_cut = os.path.join(self.dir, "ret_cut")
        b_cut = wb.WeChatBackend(None, d_cut, retention_days=7)
        self.addCleanup(b_cut.close)
        b_cut._adopt({"id": "wxid_me", "name": "我"})
        b_cut.store.add_recalled(GROUP, "old_r", account_id="wxid_me", original_text="十天前", recalled_at=int(now - 10 * 86400))
        b_cut.store.add_recalled(GROUP, "new_r", account_id="wxid_me", original_text="两天前", recalled_at=int(now - 2 * 86400))
        res_rec = b_cut.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual", now=now)
        self.assertEqual([r["message_id"] for r in res_rec], ["new_r"])

        b_cut.store.add_message({"id": "old_f", "chat": GROUP, "text": "[旧]", "type": "CARD", "at": int(now - 10 * 86400)})
        b_cut.store.append_raw_frame("native", GROUP, "old_f", {"id": "old_f", "chat": GROUP, "text": "过期帧", "type": "TEXT"},
                                     account_id="wxid_me", received_at=now - 10 * 86400)
        st = b_cut.reproject_messages(chat_id=GROUP, push_to_core=False, now=now)
        self.assertEqual(st["scanned"], 0)

    def test_p1_05_wx_frame_cap_incremental_hard_cap_dedup_and_batched_reads(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "frame_cap"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        now = time.time()

        # 1. Deduplication returns original seq without increasing row_count.
        s1 = b.store.append_raw_frame("native", GROUP, "dup1", {"id": "dup1", "chat": GROUP, "text": "相同内容"},
                                      account_id="wxid_me", received_at=now)
        s2 = b.store.append_raw_frame("native", GROUP, "dup1", {"id": "dup1", "chat": GROUP, "text": "相同内容"},
                                      account_id="wxid_me", received_at=now + 1)
        self.assertEqual(s1, s2)
        self.assertEqual(b.store.raw_frames_count(), 1)

        # 2. Incremental hard row cap enforced AT INSERT TIME (never exceeds max_rows even for 1 moment).
        for i in range(15):
            b.store.append_raw_frame(
                "native", GROUP, "r_%d" % i, {"id": "r_%d" % i, "chat": GROUP, "text": "msg_%d" % i},
                account_id="wxid_me", received_at=now + i, max_rows=5, max_bytes=1 << 20,
            )
            self.assertLessEqual(b.store.raw_frames_count(), 5)
        self.assertEqual(b.store.raw_frames_count(), 5)

        # 3. Incremental hard byte cap enforced AT INSERT TIME.
        for i in range(10):
            b.store.append_raw_frame(
                "native", GROUP, "b_%d" % i, {"id": "b_%d" % i, "chat": GROUP, "text": "Z" * 300},
                account_id="wxid_me", received_at=now + 100 + i, max_rows=50, max_bytes=900,
            )
            self.assertLessEqual(b.store.raw_frames_bytes(), 900)

        # 4. Batched iterator reads all rows cleanly across multiple batches.
        b2 = wb.WeChatBackend(None, os.path.join(self.dir, "frame_batch"), hub_url="")
        self.addCleanup(b2.close)
        b2._adopt({"id": "wxid_me", "name": "我"})
        for i in range(55):
            b2.store.append_raw_frame("native", GROUP, "bt_%d" % i, {"id": "bt_%d" % i, "chat": GROUP, "text": "t%d" % i},
                                      account_id="wxid_me", received_at=now + i)
        got_ids = [fr["message_id"] for fr in b2.store.iter_raw_frames(chat_id=GROUP, account_id="wxid_me", batch_size=20)]
        self.assertEqual(len(got_ids), 55)
        self.assertEqual(got_ids[0], "bt_0")
        self.assertEqual(got_ids[-1], "bt_54")

    def test_p1_06_wx_projection_seq_empty_media_enrichment_and_reproject_preserve_seq_and_cursor(self):
        h = self.make_hub_harness()
        b = h.app.backend
        # Insert an empty-body media message directly into both stores & archive it past cursor_1.
        now_i = int(time.time())
        ev = {
            "event": "message", "origin": "catchup", "id": "9101", "chat": "wxid_alice", "group": False,
            "sender": "wxid_alice", "mine": False, "type": "AUDIO", "wire_type": 34, "text": "",
            "at": now_i - 30, "media": {"kind": "voice", "length": 1, "ref": "h_v1", "hub": True},
        }
        b.store.add_message(ev, delivered=True)
        b.store.append_raw_frame("hub", "wxid_alice", "9101", {
            "source": "hub", "msg": {"id": "h_v1", "threadId": "wxid_alice", "serverId": "9101",
                                     "senderId": "wxid_alice", "direction": "incoming", "type": 34, "body": ""},
        }, account_id="wxid_me")
        h.app.store.upsert_chat(Chat(id="wxid_alice", kind="dm", name="爱丽丝"))
        h.app.store.add_messages([
            Message(id="9101", chat_id="wxid_alice", position=10, sender_id="wxid_alice",
                    type="AUDIO", text="", at=now_i - 30),
        ], from_history=True, account_id="wxid_me")

        # Advance archive cursor past 9101.
        kb1 = h.app.m_archive_changes({"cursor": ""})
        cursor_1 = kb1["next"]
        seq_before = h.app.store.message("wxid_alice", "9101")["seq"]
        from_hist_before = h.app.store.message("wxid_alice", "9101")["from_history"]

        # Enrich with voice transcript -> _media_fetched MUST update in-place WITHOUT changing seq or re-triggering archive!
        b.store.db(
            "INSERT OR REPLACE INTO media (id, state, files, note, at) VALUES (?, 'done', ?, '', ?)",
            ("9101", json.dumps({"audio": "/tmp/a.wav", "transcript": "补字后的语音转写"}), time.time()),
            fetch=False,
        )
        b._media_fetched("9101")
        row_after = h.app.store.message("wxid_alice", "9101")
        self.assertIn("补字后的语音转写", row_after["text"])
        self.assertEqual(row_after["seq"], seq_before, "archive seq MUST NOT move on media enrichment")
        self.assertEqual(row_after["from_history"], from_hist_before)

        # Old archive cursor MUST NOT re-scan message 9101!
        kb2 = h.app.m_archive_changes({"cursor": cursor_1})
        self.assertNotIn("补字后的语音转写", json.dumps(kb2, ensure_ascii=False))

    def test_p1_07_wx_projection_loss_protects_longer_text_quote_payload_and_local_notice(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "proj_loss"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        now = time.time()

        # 1. Truncated/lossy raw frame MUST NOT overwrite longer stored text.
        long_orig = "完整正文内容" * 100
        b.store.add_message({"id": "loss1", "chat": GROUP, "type": "TEXT", "text": long_orig, "at": int(now)})
        b.store.append_raw_frame("native", GROUP, "loss1", {
            "id": "loss1", "chat": GROUP, "type": "TEXT", "text": "X" * 70_000,  # sanitized & truncated -> lossy=1
        }, account_id="wxid_me", received_at=now)
        # Also force a shorter lossy frame directly.
        b.store.db(
            "UPDATE raw_frames SET payload_json=?, lossy=1 WHERE message_id='loss1'",
            (json.dumps({"id": "loss1", "chat": GROUP, "type": "TEXT", "text": "短截断…"}),),
            fetch=False,
        )

        # 2. Frame missing quote fields MUST NOT wipe existing parent / quoted_sender / quoted_text.
        b.store.add_message({
            "id": "q1", "chat": GROUP, "type": "TEXT", "text": "[旧占位]",
            "parent": "555", "quoted_sender": "张三", "quoted_text": "原问题", "at": int(now),
        })
        b.store.append_raw_frame("native", GROUP, "q1", {
            "id": "q1", "chat": GROUP, "type": "TEXT", "text": "修复后的回复正文",
            "parent": "", "quoted_sender": "", "quoted_text": "",
        }, account_id="wxid_me", received_at=now)

        # 3. Local "处理中..." SYSTEM notice MUST NOT be flipped back to TEXT by reprojection!
        b._keep_own_send(GROUP, "ack1", "🤖 处理中...", {}, sent_at=int(now), notice=True, me="wxid_me",
                         auth_gen=b._auth_generation)
        b.store.append_raw_frame("hub", GROUP, "ack1", {
            "source": "hub", "msg": {"id": "h_ack1", "threadId": GROUP, "serverId": "ack1",
                                     "senderId": "wxid_me", "direction": "outgoing", "type": 1, "body": "🤖 处理中..."},
        }, account_id="wxid_me", received_at=now)

        stats = b.reproject_messages(chat_id=GROUP, push_to_core=False)
        self.assertGreaterEqual(stats["skipped_lossy"], 1)
        self.assertEqual(b.store.message("loss1")[0]["text"], long_orig)

        q1_after = b.store.message("q1")[0]
        self.assertEqual(q1_after["text"], "修复后的回复正文")
        self.assertEqual((q1_after["parent"], q1_after["quoted_sender"], q1_after["quoted_text"]), ("555", "张三", "原问题"))

        ack_after = b.store.message("ack1")[0]
        self.assertEqual(ack_after["type"], "SYSTEM", "local processing notice MUST remain SYSTEM")

    def test_p1_08_wx_forward_cut_single_oversized_merged_forward_preserved_and_spills(self):
        # 1. Single oversized merged forward (>26,000 UTF-8 bytes) via Hub -> preserved losslessly & spills standalone!
        h = self.make_hub_harness()
        big_lines = ["同事%03d: 讨论超长合并转发细节 %s" % (i, "关键结论内容" * 12) for i in range(180)]
        raw_fwd = "[Chat History] 超长合并转发会议纪要\n" + "\n".join(big_lines)
        self.assertGreater(len(raw_fwd.encode("utf-8")), spill.SPILL_THRESHOLD_BYTES)
        m = self.hub.message(GROUP, raw_fwd, sender="wxid_a", wire=49, app=19)
        self.assertTrue(wait_until(lambda: h.app.store.message(GROUP, m["serverId"]) is not None, timeout=8))

        # Single message alone triggers spill in matewechat_messages!
        out = toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": GROUP, "limit": 5}})["text"]
        self.assertIn("完整文件：", out)
        self.assertIn("spill_id=", out)
        self.assertIn("合并转发", out)
        m_path = re.search(r"完整文件：(\S+)", out)
        self.assertIsNotNone(m_path)
        with open(m_path.group(1), encoding="utf-8") as f:
            spilled = f.read()
        self.assertIn("同事000:", spilled)
        self.assertIn("同事179:", spilled, "tail of single oversized merged forward MUST NOT be cut at 4000 chars")

        # 2. Native media.items oversized record + upstream truncation annotation.
        items = [{"type": "1", "who": "成员%d" % i, "text": "原生合并转发第%d条 %s" % (i, "详述" * 40)} for i in range(120)]
        full_text = wm.record_text({"title": "原生转发", "items": items, "truncated": True}, full=True)
        self.assertIn("原生合并转发第0条", full_text)
        self.assertIn("原生合并转发第119条", full_text)
        self.assertIn("已被上游截断", full_text)
        self.assertGreater(len(full_text.encode("utf-8")), spill.SPILL_THRESHOLD_BYTES)

    def test_p1_11_wx_wake_metrics_separates_clock_silence_backoff_cursor_and_log_reset(self):
        # 1. Empty idle polls NEVER reset stream silence timer; NTP step-back NEVER triggers false wake.
        clock = {"wall": 1_766_541_600.0, "mono": 1000.0}
        wd = wh.WakeDetector(wall_clock=lambda: clock["wall"], mono_clock=lambda: clock["mono"])
        wd.record_stream_activity()

        # Simulate 85 one-second empty queue polls -> no false wake yet.
        for _ in range(85):
            clock["wall"] += 1.0
            clock["mono"] += 1.0
            self.assertIsNone(wd.observe())
        # 10 more seconds (total 95s since last real SSE frame) -> triggers stream_silence!
        clock["wall"] += 10.0
        clock["mono"] += 10.0
        ev_sil = wd.observe()
        self.assertIsNotNone(ev_sil)
        self.assertEqual(ev_sil["kind"], "stream_silence")

        # NTP backward clock step (-120s wall, +1s mono) -> re-baselines with 0 new wake_events!
        before_cnt = wd.wake_events
        wd.record_stream_activity()
        clock["wall"] -= 120.0
        clock["mono"] += 1.0
        self.assertIsNone(wd.observe())
        self.assertEqual(wd.wake_events, before_cnt)
        self.assertGreaterEqual(wd.clock_adjustments, 1)

        # 2. Failed wake probe does NOT reset backoff (reset_backoff=False), coalesced probe & log reset re-baseline.
        client = mock.Mock(spec=wh.HubClient)
        link = wh.HubLink(client)
        link.account = "account-1"
        link.me = link.expect = "wxid_me"
        link._alive = True
        link.wake = wh.WakeDetector(wall_clock=lambda: clock["wall"], mono_clock=lambda: clock["mono"])
        li = wh._Listen()
        link._listens[1] = li
        link._stream_open = True
        link.wake.record_stream_activity()

        # Trigger clock jump + /health 503 failure -> abort_stream called with reset_backoff=False so li._kicked stays False!
        client.health.side_effect = wh.HubError(503, "unhealthy")
        clock["wall"] += 120.0
        clock["mono"] += 1.0
        res = link.check_wake_idle()
        self.assertEqual(res[0], False)
        self.assertFalse(li.consume_kick(), "failed wake check MUST NOT reset reconnect backoff")

        # Persisted cursor stays behind emitted until ack_cursor() is called, and log reset re-baselines _cursor_head.
        link._cursor_head = 500
        link._cursor_current = 490
        client.call.return_value = {"asOfEventCursor": "12", "items": []}
        head_val, _ = link._head()
        self.assertEqual(head_val, 12)
        self.assertEqual(link.health_snapshot()["hub_to_wechat"]["cursor_head"], 12,
                         "log reset MUST re-baseline cursor_head instead of sticking at old high watermark 500")
        link.ack_cursor("account-1:10")
        self.assertEqual(link.health_snapshot()["hub_to_wechat"]["cursor_current"], 10)
        self.assertEqual(link.health_snapshot()["hub_to_wechat"]["cursor_lag"], 2)

    def test_p2_02_wx_native_record_media_items_legacy_xml_and_error_isolation(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "native_rec_fix"), hub_url="")
        self.addCleanup(b.close)
        b._adopt({"id": "wxid_me", "name": "我"})
        now = time.time()

        # 1. Real native forwarded record frame with media.items (never calls nonexistent wm.chat_record).
        b.store.add_message({"id": "nr1", "chat": GROUP, "type": "CARD", "text": "[旧转发占位]", "at": int(now)})
        b.store.append_raw_frame("native", GROUP, "nr1", {
            "id": "nr1", "chat": GROUP, "type": "CARD", "wire_type": 49, "app_type": 19,
            "media": {
                "kind": "record", "title": "项目同步记录",
                "items": [
                    {"type": "1", "who": "小王", "when": "10:00", "text": "后端接口完成"},
                    {"type": "8", "who": "小李", "when": "10:02", "title": "设计文档.pdf"},
                ],
            },
        }, account_id="wxid_me", received_at=now)

        # 2. Legacy native frame with record_xml (also parsed safely via stdlib XML + wm.record_text).
        b.store.add_message({"id": "nr2", "chat": GROUP, "type": "CARD", "text": "[旧XML占位]", "at": int(now + 1)})
        legacy_xml = (
            "<recordinfo><title>旧版XML转发</title><datalist>"
            "<dataitem datatype=\"1\"><sourcename>老张</sourcename><datadesc>历史记录内容</datadesc></dataitem>"
            "</datalist></recordinfo>"
        )
        # Insert directly into raw_frames to simulate pre-existing legacy frame on disk.
        b.store.db(
            "INSERT INTO raw_frames (account_id, source, chat_id, message_id, received_at, payload_json, payload_bytes, payload_hash, lossy) "
            "VALUES (?, 'native', ?, 'nr2', ?, ?, ?, 'legacy_h', 0)",
            ("wxid_me", GROUP, now + 1,
             json.dumps({"id": "nr2", "chat": GROUP, "wire_type": 49, "app_type": 19, "record_xml": legacy_xml}),
             len(legacy_xml)),
            fetch=False,
        )

        # 3. Normal text frame + one malformed frame that raises inside parser -> error isolated, rest succeed!
        b.store.add_message({"id": "nr3_bad", "chat": GROUP, "type": "CARD", "text": "[坏帧]", "at": int(now + 2)})
        b.store.append_raw_frame("native", GROUP, "nr3_bad", {
            "id": "nr3_bad", "chat": GROUP, "type": "TEXT", "text": "trigger_boom",
        }, account_id="wxid_me", received_at=now + 2)

        real_parse = wb.parse_raw_frame

        def flaky_parse(source, payload, old):
            if payload.get("text") == "trigger_boom":
                raise RuntimeError("malformed frame boom")
            return real_parse(source, payload, me="wxid_me", existing=old)

        stats = b.reproject_messages(chat_id=GROUP, parser=flaky_parse, push_to_core=False)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(stats["updated"], 2)
        nr1_txt = b.store.message("nr1")[0]["text"]
        self.assertIn("[聊天记录] 项目同步记录（2 条）：", nr1_txt)
        self.assertIn("小王（10:00）：后端接口完成", nr1_txt)
        self.assertIn("[文件] 设计文档.pdf", nr1_txt)
        nr2_txt = b.store.message("nr2")[0]["text"]
        self.assertIn("旧版XML转发", nr2_txt)
        self.assertIn("老张：历史记录内容", nr2_txt)


if __name__ == "__main__":
    unittest.main()
