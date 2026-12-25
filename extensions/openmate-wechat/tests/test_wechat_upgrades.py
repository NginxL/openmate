"""Comprehensive unit and integration tests for the 5 WeChat architecture upgrades:

1. Core safety foundation in Hub mode: forbids_account_switch account locking, sharded write_journal
   with deterministic Idempotency-Key & needs_review -> uncertain (0 resend across restarts), and
   single-use confirm_scopes verification (100% compatible with native mode and existing flows).
2. Independent recalled-message archive (recalled_archive) & explicit read-only query
   (matewechat_messages recalled_only=True), strictly isolated from auto-reply, /agent, inbox, and KB.
3. Bounded spill-to-disk (0700/0600, neutral filename) + <=40-line outline for oversized group chats
   and merged forwards, leaving short messages 100% verbatim.
4. Append-only sanitized raw_frames cold archive (age + row + byte caps) & local reproject_messages()
   repairing historical parsing without corrupting handled/archived/tombstone states.
5. Three-segment link health probe (matewechat_status) + macOS sleep/wake self-check (/health +
   account binding verified before allowing writes or catch-up).
"""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest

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
    IdentityProof,
    SendRejected,
    UncertainWriteError,
)
from openmate_core.store import deterministic_client_id  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402
from openmate_wechat import backend as wb  # noqa: E402
from openmate_wechat import hub as wh  # noqa: E402
from openmate_wechat import platform  # noqa: E402


class _HubHarnessBase(unittest.TestCase):
    def setUp(self):
        self.hub = FakeHub()
        self.addCleanup(self.hub.close)
        self.dir = tempfile.mkdtemp(prefix="om-wx-upg-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def make_harness(self, config=None, retention_days=None):
        cfg = dict(config or {})
        h = Harness(
            self,
            platform=platform(),
            config=cfg,
            initialize=False,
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


class SafetyFoundationUpgradeTest(_HubHarnessBase):
    """Upgrade 1: forbids_account_switch, sharded write_journal, deterministic Idempotency-Key, confirm_scopes."""

    def test_hub_forbids_account_switch_locks_account_and_refuses_silent_wipe(self):
        h = self.make_harness()
        b = h.app.backend
        self.assertTrue(b.forbids_account_switch)
        self.assertTrue(b.supports_client_id)
        self.assertEqual(b.backend_id, "hub")
        self.assertIsNotNone(b.write_policy())
        self.assertTrue(b.write_policy().require_confirm_scope)

        # Account lock recorded in core store.
        lock = h.app.store.account_lock_get("hub")
        self.assertIsNotNone(lock)
        self.assertEqual(lock["core_account_id"], "wxid_me")
        self.assertEqual(lock["remote_user_id"], "wxid_me")
        self.assertEqual(lock["hub_slot"], self.hub.account)
        self.assertEqual(lock["strict_no_wipe"], 1)

        # Store a real message in both core and wechat DBs.
        m = self.hub.message("wxid_friend", "本地宝贵聊天记录")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None))
        self.assertIsNotNone(b.store.message(m["serverId"]))

        # Another account signed in on AgentWechat: core _bind_account & _verify_external_identity MUST refuse
        # without wiping openmate.db or wechat.db.
        with self.assertRaises(BackendError):
            h.app._bind_account(Account(id="wxid_wrong", name="陌生号"))
        self.assertIsNotNone(h.app.store.message("wxid_friend", m["serverId"]))
        self.assertIsNotNone(b.store.message(m["serverId"]))

        # Wrong hub_slot proof must also be refused by four-tuple account_locks check.
        bad_slot_proof = IdentityProof(
            user_id="wxid_me", tenant_id="", account_slot="account-other",
            session_user_id="wxid_me", bootstrapped=True, display_name="我",
        )
        with self.assertRaises(BackendError):
            h.app._verify_external_identity(Account(id="wxid_me", name="我"), bad_slot_proof)

        # Restart with wrong account on hub: prepare_restore refuses, ZERO wipe.
        self.hub.me = "wxid_wrong"
        with self.assertRaises(BackendError):
            b.prepare_restore({"v": 1, "hub": True, "account": "wxid_me"})
        self.assertEqual(b.store.get("account"), "wxid_me")
        self.assertIsNotNone(b.store.message(m["serverId"]))
        self.assertIsNotNone(h.app.store.message("wxid_friend", m["serverId"]))

        # Restore back to bound account and confirm m_logout cleans WeChat secrets normally.
        self.hub.me = "wxid_me"
        h.app.m_logout({})
        self.assertEqual(h.app.creds, "none")

        # Native mode keeps legacy account switch on fresh un-locked dirs, while still enforcing confirm_scopes.
        nb = wb.WeChatBackend(None, os.path.join(self.dir, "native_only"))
        self.addCleanup(nb.close)
        self.assertFalse(nb.forbids_account_switch)
        self.assertFalse(nb.supports_client_id)
        self.assertEqual(nb.backend_id, "default")
        self.assertIsNotNone(nb.write_policy())
        self.assertTrue(nb.write_policy().require_confirm_scope)

    def test_hub_write_journal_deterministic_key_needs_review_uncertain_zero_resend_and_echo_reconcile(self):
        h = self.make_harness()
        m = self.hub.message("wxid_friend", "你好")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None))

        args = {"chat": "wxid_friend", "text": "重要转账确认"}
        card = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})

        self.hub.send_outcome = "needs_review"
        req_id = "req-nr-1"
        op_key = "action:" + req_id
        expected_cid = deterministic_client_id("wxid_me", op_key, 0)
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(h.app, {
                "name": "matewechat_send", "args": args, "request_id": req_id,
                "confirm_id": card["confirm_id"],
            })
        self.assertEqual(ctx.exception.code, "uncertain")

        posts = self.send_posts()
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][3].get("Idempotency-Key"), "om-" + expected_cid)

        row = h.app.store.write_journal_get(op_key, 0)
        self.assertIsNotNone(row)
        self.assertEqual(row["state"], "uncertain")
        self.assertEqual(row["error_code"], "NEEDS_REVIEW")
        self.assertEqual(row["client_id"], expected_cid)

        # Retry same request_id immediately -> 0 resend.
        with self.assertRaises(RPCError):
            toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": req_id})
        self.assertEqual(len(self.send_posts()), 1)

        # Restart Harness and retry same request_id -> STILL 0 resend across restart!
        self.hub.send_outcome = "accepted"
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
            toolmod.do(h2.app, {"name": "matewechat_send", "args": args, "request_id": req_id})
        self.assertEqual(len(self.send_posts()), 1)

        # Simulate hub settling that uncertain send later and echoing it: write_journal converges to confirmed.
        job = [s for s in self.hub.sends.values() if s["_key"] == "om-" + expected_cid][0]
        echo_msg = self.hub.message(
            "wxid_friend", "重要转账确认", direction="outgoing", origin="local_send", server="88001", commit=False
        )
        job.update(state="accepted", serverId="88001", localMessageId=echo_msg["id"])
        self.hub.push("message.committed", {
            "messageId": echo_msg["id"], "threadId": "wxid_friend", "origin": "local_send", "direction": "outgoing",
        })
        self.assertTrue(
            wait_until(lambda: (h2.app.store.write_journal_get(op_key, 0) or {}).get("state") == "confirmed", timeout=8)
        )
        settled = h2.app.store.write_journal_get(op_key, 0)
        self.assertEqual(settled["result_message_id"], "88001")
        # Retrying request_id now returns the confirmed result without sending again.
        again = toolmod.do(h2.app, {"name": "matewechat_send", "args": args, "request_id": req_id})
        self.assertEqual(again["message_ref"], "88001")
        self.assertEqual(len(self.send_posts()), 1)

    def test_hub_sharded_send_dm_write_journal_and_timeout_uncertain(self):
        saved_wait = wh.SEND_WAIT
        wh.SEND_WAIT = 0.5
        self.addCleanup(setattr, wh, "SEND_WAIT", saved_wait)

        h = self.make_harness()
        args = {"user": "wxid_friend", "text": "私聊超时不重发"}
        card_dm = toolmod.describe(h.app, {"name": "matewechat_send_dm", "args": args})
        self.hub.send_outcome = "silent"
        req_id = "req-dm-timeout-1"
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(h.app, {
                "name": "matewechat_send_dm", "args": args, "request_id": req_id,
                "confirm_id": card_dm["confirm_id"],
            })
        self.assertEqual(ctx.exception.code, "uncertain")

        op_key = "action:" + req_id
        p0 = h.app.store.write_journal_get(op_key, 0)
        p1 = h.app.store.write_journal_get(op_key, 1)
        self.assertEqual((p0["op_kind"], p0["state"]), ("create_dm", "confirmed"))
        self.assertEqual((p1["op_kind"], p1["state"], p1["error_code"]), ("send_text", "uncertain", "HUB_TIMEOUT"))
        self.assertEqual(len(self.send_posts()), 1)

        # Retry same request_id -> 0 extra POST /sends.
        with self.assertRaises(RPCError):
            toolmod.do(h.app, {"name": "matewechat_send_dm", "args": args, "request_id": req_id})
        self.assertEqual(len(self.send_posts()), 1)

    def test_hub_single_use_confirm_scopes_enforced_and_agent_still_works(self):
        h = self.make_harness(config={"agent": True})
        m = self.hub.message("wxid_friend", "先打个招呼")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None))

        args = {"chat": "wxid_friend", "text": "确认发送内容"}
        # 1. Missing describe -> refused with confirm_scope_missing.
        with self.assertRaises(RPCError) as e_miss:
            toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "req-no-card"})
        self.assertEqual(e_miss.exception.code, "confirm_scope_missing")
        self.assertEqual(len(self.send_posts()), 0)

        # 2. Describe once -> missing confirm_id is strictly refused; exact confirm_id succeeds once.
        card = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        self.assertIn("确认发送内容", card["summary"])
        with self.assertRaises(RPCError) as e_nocid:
            toolmod.do(h.app, {"name": "matewechat_send", "args": args, "request_id": "req-no-cid"})
        self.assertEqual(e_nocid.exception.code, "confirm_scope_missing")
        res = toolmod.do(h.app, {
            "name": "matewechat_send", "args": args, "request_id": "req-once-1",
            "confirm_id": card["confirm_id"],
        })
        self.assertTrue(res.get("message_ref"))
        self.assertEqual(len(self.send_posts()), 1)

        # 3. Replaying same card with a DIFFERENT request_id -> refused with confirm_scope_consumed.
        with self.assertRaises(RPCError) as e_replay:
            toolmod.do(h.app, {
                "name": "matewechat_send", "args": args, "request_id": "req-once-2",
                "confirm_id": card["confirm_id"],
            })
        self.assertEqual(e_replay.exception.code, "confirm_scope_consumed")
        self.assertEqual(len(self.send_posts()), 1)

        # 4. Modified text after describe -> refused with confirm_scope_mismatch on that card.
        card2 = toolmod.describe(h.app, {"name": "matewechat_send", "args": args})
        with self.assertRaises(RPCError) as e_tamper:
            toolmod.do(h.app, {
                "name": "matewechat_send",
                "args": {"chat": "wxid_friend", "text": "篡改后的内容"},
                "request_id": "req-tamper",
                "confirm_id": card2["confirm_id"],
            })
        self.assertEqual(e_tamper.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(self.send_posts()), 1)

        # 5. Bumped backend_gen invalidates previously described card.
        h.app.store.meta_set("backend_gen", "9")
        with self.assertRaises(RPCError) as e_gen:
            toolmod.do(h.app, {
                "name": "matewechat_send", "args": args, "request_id": "req-stale-gen",
                "confirm_id": card2["confirm_id"],
            })
        self.assertEqual(e_gen.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(self.send_posts()), 1)

        # 6. Existing /agent flow still works through write_journal without regression.
        req = self.hub.message("wxid_friend", "/agent 测试一下", direction="outgoing")
        self.assertTrue(wait_until(lambda: h.app.store.runs_for_request("wxid_friend", req["serverId"]), timeout=8))
        run = h.app.store.runs_for_request("wxid_friend", req["serverId"])[0]
        reply_out = toolmod.call_tool(h.app, {
            "name": "matewechat_agent_reply",
            "args": {"request": run["id"], "text": "收到测试结果"},
        })["text"]
        self.assertIn("已回复", reply_out)
        self.assertTrue(any("收到测试结果" in r[2].get("text", "") for r in self.send_posts()))


class RecalledArchiveUpgradeTest(_HubHarnessBase):
    """Upgrade 2: independent recalled_archive with sanitization, hard AI/inbox/KB isolation, and read-only query."""

    def test_hub_recall_archives_sanitized_original_and_hard_isolates_from_ai_inbox_kb(self):
        h = self.make_harness(config={"agent": True, "auto_reply": True})
        self.hub.contacts["wxid_alice"] = {
            "id": "wxid_alice", "username": "wxid_alice", "nickname": "爱丽丝", "remark": None,
            "classification": {"category": "person"},
        }
        secret_text = "明天价格改成 998，Authorization: Bearer supersecret_tok_12345\nCookie: sid=mycookie99"
        m = self.hub.message("wxid_alice", secret_text, sender="wxid_alice", at=time.time() - 30)
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_alice", m["serverId"]) is not None))

        # Recall the message on AgentWechat.
        self.hub.recall(m)
        self.assertTrue(
            wait_until(
                lambda: (h.app.store.message("wxid_alice", m["serverId"]) or {}).get("text") == "[撤回了一条消息]",
                timeout=8,
            )
        )

        # 1. Independent recalled_archive holds the sanitized original (accessible ONLY via controlled list_recalled).
        recs = h.app.backend.list_recalled("wxid_alice", account_id="wxid_me", caller="owner_manual")
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["chat_id"], "wxid_alice")
        self.assertEqual(rec["message_id"], m["serverId"])
        self.assertEqual(rec["sender_id"], "wxid_alice")
        self.assertIn("明天价格改成 998", rec["original_text"])
        self.assertNotIn("supersecret_tok_12345", rec["original_text"])
        self.assertNotIn("mycookie99", rec["original_text"])
        self.assertIn("Bearer [REDACTED]", rec["original_text"])
        self.assertIn("Cookie: [REDACTED]", rec["original_text"])
        self.assertGreater(rec["recalled_at"], 0)
        self.assertGreater(rec["original_at"], 0)

        # 2. Hard isolation: main messages, history(), normal matewechat_messages, Inbox, and KB archive
        # MUST NOT contain the recalled original text.
        self.assertNotIn("明天价格改成 998", h.app.backend.history("wxid_alice")[0].text)
        normal_out = toolmod.call_tool(h.app, {
            "name": "matewechat_messages", "args": {"chat": "wxid_alice"},
        })["text"]
        self.assertIn("[撤回了一条消息]", normal_out)
        self.assertNotIn("明天价格改成 998", normal_out)

        inbox = h.app.m_inbox_collect({})
        self.assertNotIn("明天价格改成 998", json.dumps(inbox, ensure_ascii=False))
        kb = h.app.m_archive_changes({"after": ""})
        self.assertNotIn("明天价格改成 998", json.dumps(kb, ensure_ascii=False))
        self.assertEqual(h.app.store.runs_in_state(["running", "answered"]), [])

        # 3. Generic matewechat_messages tool MUST NOT expose recalled_only and MUST reject any attempt to read it.
        schemas = {t["name"]: t for t in toolmod.read_tools(h.app)}
        self.assertNotIn("recalled_only", schemas["matewechat_messages"]["input_schema"]["properties"])
        with self.assertRaises(RPCError) as e_forbid:
            toolmod.call_tool(h.app, {
                "name": "matewechat_messages",
                "args": {"chat": "wxid_alice", "recalled_only": True, "query": "998"},
            })
        self.assertEqual(e_forbid.exception.code, "forbidden")

        # Non-matching query via controlled owner_manual method returns empty list.
        self.assertEqual(
            h.app.backend.list_recalled("wxid_alice", account_id="wxid_me", caller="owner_manual", query="不存在的词"),
            [],
        )

        # Non-owner caller is rejected.
        with self.assertRaises(BackendError):
            h.app.backend.list_recalled("wxid_alice", account_id="wxid_me", caller="agent")

    def test_native_recall_xml_archives_original_and_retention_prunes(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "native_rec"))
        self.addCleanup(b.close)
        b.store.put("account", "wxid_me")
        b.me = "wxid_me"
        b.me_name = "我"
        b.store.set_name(b._name_key("wxid_bob", GROUP), "鲍勃", "鲍勃")

        got = []
        now_i = int(time.time())
        b._on_event({
            "event": "message", "origin": "live", "id": "5001", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "TEXT", "wire_type": 1,
            "text": "原生模式发错的一句话", "at": now_i - 20, "quotable": True,
            "content": "原生模式发错的一句话",
        }, got.append, "wxid_me")
        self.assertEqual(len(got), 1)

        # Production native wire_type=10002 recall event shape: empty content + explicit recalled_id from Rust.
        b._on_event({
            "event": "message", "origin": "live", "id": "5002", "chat": GROUP, "group": True,
            "sender": "wxid_bob", "mine": False, "type": "SYSTEM", "wire_type": 10002,
            "text": "[撤回了一条消息]", "at": now_i - 5, "content": "", "recalled_id": "5001",
        }, got.append, "wxid_me")

        # Main message tombstoned (with content cleared); original archived in recalled_archive.
        row_5001, _ = b.store.message("5001")
        self.assertEqual(row_5001["type"], "SYSTEM")
        self.assertEqual(row_5001["text"], "[撤回了一条消息]")
        self.assertEqual(row_5001.get("content", ""), "")
        self.assertTrue(row_5001.get("recalled"))

        recs = b.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["message_id"], "5001")
        self.assertEqual(recs[0]["sender_name"], "鲍勃")
        self.assertEqual(recs[0]["original_text"], "原生模式发错的一句话")

        # Retention pruning deletes expired records while keeping fresh ones.
        b.store.add_recalled(
            GROUP, "4000", account_id="wxid_me", sender_id="wxid_bob", sender_name="鲍勃",
            original_text="40天前的撤回", original_at=now_i - 40 * 86400, recalled_at=now_i - 40 * 86400,
        )
        # Unified cutoff already hides the 40-day-old record even before pruning runs!
        self.assertEqual([r["message_id"] for r in b.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual")], ["5001"])
        pruned = b.prune_retention(retention_days=30, now=float(now_i))
        self.assertGreaterEqual(pruned, 1)
        remaining = [r["message_id"] for r in b.list_recalled(GROUP, account_id="wxid_me", caller="owner_manual")]
        self.assertEqual(remaining, ["5001"])


class WeChatSpillUpgradeTest(_HubHarnessBase):
    """Upgrade 3: oversized WeChat group chat & merged forwards spill to 0700/0600 temp file + <=40-line outline."""

    def test_wechat_messages_short_verbatim_and_oversized_group_and_forward_spills(self):
        h = self.make_harness()
        # Short message stays verbatim.
        m_short = self.hub.message("wxid_short", "简短问候")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_short", m_short["serverId"]) is not None))
        out_short = toolmod.call_tool(h.app, {"name": "matewechat_messages", "args": {"chat": "wxid_short"}})["text"]
        self.assertIn("简短问候", out_short)
        self.assertNotIn("完整文件：", out_short)

        # Oversized group chat with long messages + merged forward record (>26,000 UTF-8 bytes).
        now = time.time()
        fwd = "[Chat History] 项目群历史\n" + "\n".join(
            "同事%d: 合并转发详细讨论 %s" % (k, "内容片段" * 20) for k in range(25)
        )
        self.hub.message(GROUP, fwd, sender="wxid_a", wire=49, app=19, at=now - 2000)
        for idx in range(29):
            self.hub.message(
                GROUP,
                "第%d条超长群聊讨论：%s" % (idx, "这是一段非常详细的方案说明" * 35),
                sender="wxid_u%d" % (idx % 4),
                at=now - 1800 + idx * 30,
            )
        self.assertTrue(wait_until(lambda: len(h.app.store.messages_before(GROUP, None, 50)) >= 30, timeout=10))

        out_long = toolmod.call_tool(h.app, {
            "name": "matewechat_messages",
            "args": {"chat": GROUP, "limit": 30},
        })["text"]
        self.assertIn("完整文件：", out_long)
        self.assertIn("30 条消息", out_long)
        self.assertIn("合并转发", out_long)
        self.assertIn("更早的消息：before=", out_long)

        m = re.search(r"完整文件：(\S+)", out_long)
        self.assertIsNotNone(m)
        fpath = m.group(1)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(fpath)).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(fpath).st_mode), 0o600)
        self.assertNotIn("方案说明", os.path.basename(fpath))
        self.assertNotIn("chatroom", os.path.basename(fpath))

        outline = [ln for ln in out_long.splitlines() if ln.startswith("- L")]
        self.assertGreater(len(outline), 0)
        self.assertLessEqual(len(outline), spill.OUTLINE_MAX_LINES)

        with open(fpath, encoding="utf-8") as f:
            spilled = f.read()
        self.assertIn("[聊天记录] 项目群历史", spilled)
        self.assertIn("第0条超长群聊讨论：", spilled)
        self.assertIn("第28条超长群聊讨论：", spilled)


class RawFramesAndReprojectUpgradeTest(_HubHarnessBase):
    """Upgrade 4: append-only sanitized raw_frames cold archive + local reproject_messages."""

    def test_raw_frames_append_only_sanitized_and_bounded_prune(self):
        b = wb.WeChatBackend(None, os.path.join(self.dir, "raw_frames_db"))
        self.addCleanup(b.close)
        b.store.put("account", "wxid_me")
        b.me = "wxid_me"

        now = time.time()
        seq1 = b.store.append_raw_frame("hub", GROUP, "m1", {
            "source": "hub",
            "token": "top-secret-token",
            "cookie": "session=abc",
            "authorization": "Bearer xyz987654321",
            "inline": "BASE64_BINARY_BLOB",
            "msg": {
                "id": "hub_1",
                "threadId": GROUP,
                "aes_key": "deadbeef",
                "body": "正文含 Bearer secretToken888888 与 ?access_token=abc123def",
            },
        }, received_at=now - 10)
        seq2 = b.store.append_raw_frame("native", GROUP, "m1", {
            "id": "m1", "chat": GROUP, "text": "二次帧", "hub_token": "never_store",
        }, received_at=now - 5)
        self.assertGreater(seq2, seq1)
        frames = b.store.raw_frames(chat_id=GROUP)
        self.assertEqual(len(frames), 2)
        raw_dump = json.dumps(frames, ensure_ascii=False)
        for leaked in ("top-secret-token", "session=abc", "xyz987654321", "BASE64_BINARY_BLOB",
                       "deadbeef", "secretToken888888", "abc123def", "never_store"):
            self.assertNotIn(leaked, raw_dump)
        self.assertIn("Bearer [REDACTED]", raw_dump)

        # Age retention prune.
        b.store.append_raw_frame("hub", GROUP, "m_old", {"body": "old"}, received_at=now - 45 * 86400)
        gone_age = b.store.prune_raw_frames(retention_days=30, max_rows=100, max_bytes=10 << 20, now=now)
        self.assertEqual(gone_age, 1)
        self.assertEqual(b.store.raw_frames_count(), 2)

        # Row cap prune.
        for i in range(6):
            b.store.append_raw_frame("hub", GROUP, "cap_%d" % i, {"body": "x" * 100}, received_at=now)
        gone_rows = b.store.prune_raw_frames(retention_days=30, max_rows=3, max_bytes=10 << 20, now=now)
        self.assertGreaterEqual(gone_rows, 5)
        self.assertEqual(b.store.raw_frames_count(), 3)

        # Byte cap prune.
        for i in range(4):
            b.store.append_raw_frame("hub", GROUP, "byte_%d" % i, {"body": "Y" * 2000}, received_at=now)
        gone_bytes = b.store.prune_raw_frames(retention_days=30, max_rows=100, max_bytes=2500, now=now)
        self.assertGreater(gone_bytes, 0)
        self.assertLessEqual(b.store.raw_frames_count(), 2)

    def test_reproject_messages_repairs_historical_parsing_and_preserves_tombstones_and_handled(self):
        h = self.make_harness()
        b = h.app.backend

        # 1. Group note (接龙)
        m_note2 = self.hub.message(GROUP, "", sender="wxid_a", wire=49, app=53, commit=False)
        m_note2["summary"] = {
            "kind": "group_note", "title": "#接龙 周末爬山",
            "entries": [{"text": "张三"}, {"text": "李四"}],
        }
        self.hub.push("message.committed", {
            "messageId": m_note2["id"], "threadId": GROUP, "origin": "live", "direction": "incoming",
        })

        # 2. Quoted reply (引用)
        m_quote = self.hub.message(GROUP, "同意这个方案", sender="wxid_b", wire=49, app=57, commit=False)
        m_quote["quote"] = {"serverId": "7001", "senderName": "小A", "embeddedText": "原始提案"}
        self.hub.push("message.committed", {
            "messageId": m_quote["id"], "threadId": GROUP, "origin": "live", "direction": "incoming",
        })

        # 3. Merged forward (合并转发)
        m_fwd = self.hub.message(
            GROUP, "[Chat History] 会议纪要\n小王: 明天发布", sender="wxid_c", wire=49, app=19,
        )

        # 4. Voice message (语音转写)
        m_voice = self.hub.message(GROUP, "", sender="wxid_d", wire=34)

        # 5. A message that gets recalled (tombstone MUST survive reprojection!)
        m_rec = self.hub.message(GROUP, "绝不能复活的撤回消息", sender="wxid_e", wire=1)

        all_ids = [m_note2["serverId"], m_quote["serverId"], m_fwd["serverId"], m_voice["serverId"], m_rec["serverId"]]
        self.assertTrue(
            wait_until(lambda: all(h.app.store.message(GROUP, mid) is not None for mid in all_ids), timeout=10)
        )

        # Recall message 5 so it becomes a tombstone.
        self.hub.recall(m_rec)
        self.assertTrue(
            wait_until(
                lambda: (h.app.store.message(GROUP, m_rec["serverId"]) or {}).get("text") == "[撤回了一条消息]",
                timeout=8,
            )
        )

        # Simulate local fetched voice transcript in media table.
        b.store.db(
            "INSERT OR REPLACE INTO media (id, state, files, note, at) VALUES (?, 'done', ?, '', ?)",
            (m_voice["serverId"], json.dumps({"audio": "/tmp/v.wav", "transcript": "这是语音转写出的正文"}), time.time()),
            fetch=False,
        )

        # Corrupt old stored display text in wechat.db & openmate.db to simulate an old buggy parser,
        # while recording original positions, delivered=1, and archive seq.
        before_seqs = {}
        for mid in (m_note2["serverId"], m_quote["serverId"], m_fwd["serverId"], m_voice["serverId"]):
            old_ev, pos = b.store.message(mid)
            corrupt = dict(old_ev, type="CARD", text="[旧版未解析卡片]", parent="", quoted_text="")
            b.store.replace(mid, corrupt)
            h.app.store._db.execute(
                "UPDATE messages SET text = ?, type = 'CARD' WHERE chat_id = ? AND id = ?",
                ("[旧版未解析卡片]", GROUP, mid),
            )
            h.app.store._db.commit()
            before_seqs[mid] = h.app.store.message(GROUP, mid)["seq"]

        # Run reprojection with latest built-in parser!
        stats = b.reproject_messages(chat_id=GROUP)
        self.assertGreaterEqual(stats["updated"], 4)
        self.assertEqual(stats["skipped_tombstone"], 1)

        # Verify all 4 messages repaired in wechat.db AND propagated to openmate.db without changing seq/delivered!
        note_ev, _ = b.store.message(m_note2["serverId"])
        self.assertIn("[接龙] 共 2 条", note_ev["text"])
        self.assertIn("周末爬山", note_ev["text"])

        quote_ev, _ = b.store.message(m_quote["serverId"])
        self.assertEqual(quote_ev["text"], "同意这个方案")
        self.assertEqual(quote_ev["parent"], "7001")
        self.assertEqual(quote_ev["quoted_text"], "原始提案")

        fwd_ev, _ = b.store.message(m_fwd["serverId"])
        self.assertIn("[聊天记录] 会议纪要", fwd_ev["text"])

        voice_ev, _ = b.store.message(m_voice["serverId"])
        self.assertIn("这是语音转写出的正文", voice_ev["text"])

        # Core store updated in-place preserving seq & never resurrecting tombstone.
        for mid, expected_sub in (
            (m_note2["serverId"], "[接龙] 共 2 条"),
            (m_fwd["serverId"], "[聊天记录] 会议纪要"),
            (m_voice["serverId"], "这是语音转写出的正文"),
        ):
            core_row = h.app.store.message(GROUP, mid)
            self.assertIn(expected_sub, core_row["text"])
            self.assertEqual(core_row["seq"], before_seqs[mid])
            self.assertEqual(b.store.seen(mid)[1], True)

        # Recalled tombstone MUST NOT be resurrected!
        rec_ev, _ = b.store.message(m_rec["serverId"])
        self.assertEqual(rec_ev["text"], "[撤回了一条消息]")
        self.assertEqual(h.app.store.message(GROUP, m_rec["serverId"])["text"], "[撤回了一条消息]")

        # Simulate upgrading parser rules with a custom parser function -> repairs historical frame cleanly.
        def upgraded_parser(source, payload, old):
            if source == "hub" and isinstance(payload.get("msg"), dict):
                msg = payload["msg"]
                if msg.get("appMessageType") == 53:
                    return {"type": "CARD", "text": "[接龙V2] 升级解析成功"}
            return None

        stats2 = b.reproject_messages(chat_id=GROUP, parser=upgraded_parser)
        self.assertGreaterEqual(stats2["updated"], 1)
        self.assertEqual(stats2["skipped_tombstone"], 1)
        self.assertEqual(b.store.message(m_note2["serverId"])[0]["text"], "[接龙V2] 升级解析成功")
        self.assertEqual(h.app.store.message(GROUP, m_note2["serverId"])["text"], "[接龙V2] 升级解析成功")


class HealthAndWakeUpgradeTest(_HubHarnessBase):
    """Upgrade 5: three-segment link health metrics (matewechat_status) + macOS sleep/wake self-check."""

    def test_three_segment_health_probe_and_matewechat_status_output(self):
        h = self.make_harness()
        b = h.app.backend

        m = self.hub.message("wxid_friend", "链路健康测试")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m["serverId"]) is not None))

        # Trigger one SSE disconnect & reconnect so sse_reconnects >= 1.
        before_streams = self.hub.streams
        self.hub.drop += 1
        self.assertTrue(wait_until(lambda: self.hub.streams > before_streams, timeout=10))
        m2 = self.hub.message("wxid_friend", "重连后的消息")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", m2["serverId"]) is not None))
        # The cursor moves after its message is kept: a "cursor" event of its own, saved, then acknowledged.
        self.assertTrue(wait_until(lambda: b.health_snapshot()["hub_to_wechat"]["cursor_current"] >= 2),
                        "the cursor never followed the second message")

        snap = b.health_snapshot(probe=True)
        self.assertEqual(snap["mode"], "hub")
        self.assertEqual(snap["openmate_to_hub"]["state"], "connected")
        self.assertTrue(snap["openmate_to_hub"]["stream_open"])
        self.assertGreater(snap["openmate_to_hub"]["last_event_at"], 0)
        self.assertGreaterEqual(snap["openmate_to_hub"]["sse_reconnects"], 1)
        self.assertGreater(snap["openmate_to_hub"]["last_health_ok_at"], 0)

        self.assertEqual(snap["hub_to_wechat"]["upstream_state"], "online")
        self.assertGreaterEqual(snap["hub_to_wechat"]["cursor_current"], 2)
        self.assertFalse(snap["hub_to_wechat"]["cursor_expired"])

        self.assertEqual(snap["account_sync"]["bound_account"], "wxid_me")
        self.assertEqual(snap["account_sync"]["hub_account"], self.hub.account)
        self.assertTrue(snap["account_sync"]["consistent"])
        self.assertGreater(snap["account_sync"]["last_sync_at"], 0)

        status_text = toolmod.call_tool(h.app, {"name": "matewechat_status", "args": {}})["text"]
        self.assertIn("OpenMate ↔ AgentWechat", status_text)
        self.assertIn("SSE 重连", status_text)
        self.assertIn("AgentWechat ↔ 微信上游", status_text)
        self.assertIn("游标积压", status_text)
        self.assertIn("账号绑定与同步", status_text)
        self.assertIn("wxid_me", status_text)
        self.assertIn("已锁定一致", status_text)

    def test_sleep_wake_triggers_health_and_account_check_before_writes_and_catchup(self):
        h = self.make_harness()
        b = h.app.backend
        link = b._native
        self.assertIsInstance(link, wh.HubLink)

        # Install deterministic injectable clocks on WakeDetector.
        clock = {"wall": 1_766_541_600.0, "mono": 1000.0}
        link.wake = wh.WakeDetector(
            wall_clock=lambda: clock["wall"],
            mono_clock=lambda: clock["mono"],
        )

        # Simulate Mac sleep/wake: wall jumps +180s while monotonic advances only +1s.
        clock["wall"] += 180.0
        clock["mono"] += 1.0

        # Case A: /health fails (503) after wake -> write MUST be blocked before POST /sends!
        self.hub.health_fail = 503
        health_before = len([r for r in self.hub.requests if r[1] == "/health"])
        with self.assertRaises(SendRejected) as e_unhealthy:
            b.send("wxid_friend", "休眠唤醒探活失败时不该发出")
        self.assertIn("休眠唤醒自检未通过", e_unhealthy.exception.message)
        self.assertGreater(len([r for r in self.hub.requests if r[1] == "/health"]), health_before)
        self.assertEqual(self.send_posts(), [])
        self.assertTrue(link.wake.pending)

        # Case B: /health recovers, but account switched during sleep -> write STILL blocked!
        self.hub.health_fail = 0
        self.hub.me = "wxid_hijack"
        with self.assertRaises(SendRejected) as e_other:
            b.send("wxid_friend", "错号时绝不发出")
        self.assertIn("另一个微信号", e_other.exception.message)
        self.assertEqual(self.send_posts(), [])
        self.assertTrue(link.wake.pending)

        # Case C: /health ok & bound account consistent -> self-check passes, write succeeds!
        self.hub.me = "wxid_me"
        mid = b.send("wxid_friend", "唤醒探活通过后正常发送")
        self.assertTrue(mid)
        self.assertEqual(len(self.send_posts()), 1)
        self.assertFalse(link.wake.pending)
        self.assertTrue(link.wake.snapshot()["last_wake_check_ok"])

        status_text = toolmod.call_tool(h.app, {"name": "matewechat_status", "args": {}})["text"]
        self.assertIn("休眠唤醒自检", status_text)
        self.assertIn("探活通过", status_text)

        # Case D: Long silent gap (both clocks +120s) detected by idle check_wake_idle -> recycles SSE & catches up!
        link.wake.record_stream_activity()
        streams_before = self.hub.streams
        clock["wall"] += 120.0
        clock["mono"] += 120.0
        res = link.check_wake_idle()
        self.assertEqual(res, (True, ""))
        self.assertTrue(wait_until(lambda: self.hub.streams > streams_before, timeout=8))
        post_wake = self.hub.message("wxid_friend", "唤醒重建流后的新消息")
        self.assertTrue(wait_until(lambda: h.app.store.message("wxid_friend", post_wake["serverId"]) is not None, timeout=8))


if __name__ == "__main__":
    unittest.main()
