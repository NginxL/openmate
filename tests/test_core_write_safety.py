"""Core Phase 2B controlled-write safety tests:
1. Unified per-part write_journal: deterministic UUIDv5 client_id, pending->uncertain on restart,
   local:* / empty message_id forced to uncertain, zero resend across restarts and backend switches,
   sharded create_dm + send_text, passive echo reconciliation, and definite failure recovery.
2. Signed confirm_scopes: cross-account, cross-tenant, cross-backend (backend_id), cross-generation
   (backend_gen), expired, and missing scope invalidation; read-only describe refusal.
3. Pilot-stage auto-write lockouts in external confirm_only mode:
   auto_reply=True downgrades to draft-only (0 calls to send/react/edit/recall),
   implicit agent ack/end reactions and progress edits blocked,
   channel take-back recall uncertain NEVER downgrades to edit or resets to open.
"""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from openmate_core import tools as toolmod
from openmate_core import write_gate
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from openmate_core.backend import (
    Account,
    Backend,
    BackendError,
    Chat,
    IdentityProof,
    Message,
    SendRejected,
    UncertainWriteError,
)
from openmate_core.channel import ChannelBridge
from openmate_core.people import People
from openmate_core.platform import Platform, Timing
from openmate_core.store import Store, deterministic_client_id
from openmate_core.wire import RPCError


class _NullPeer:
    def call(self, method, params=None, timeout=None):
        return {}

    def notify(self, method, params=None):
        pass


class _StubBackend(Backend):
    supports_client_id = True

    def __init__(self, *, backend_id="external", tenant_id="tenant_a", policy=None, readonly=False,
                 forbids_switch=True, strict_origin=True):
        self.backend_id = backend_id
        self._tenant_id = tenant_id
        self._policy = policy
        self.readonly_mode = readonly
        self.forbids_account_switch = forbids_switch
        self.strict_origin = strict_origin
        self.can_recall = True
        self.can_send_images = True
        self.image_threads = False
        self.send_calls = []
        self.send_image_calls = []
        self.create_dm_calls = []
        self.react_calls = []
        self.unreact_calls = []
        self.edit_calls = []
        self.recall_calls = []
        self.send_behavior = None
        self.send_image_behavior = None
        self.create_dm_behavior = None
        self.recall_behavior = None
        self.edit_behavior = None

    @property
    def bound_tenant_id(self) -> str:
        return self._tenant_id

    def write_policy(self):
        return self._policy

    def login_start(self):
        raise NotImplementedError

    def login_poll(self, state):
        raise NotImplementedError

    def login_finish(self, state):
        raise NotImplementedError

    def restore(self, credentials):
        return Account(id="U100", name="Alice")

    def logout(self):
        pass

    def listen(self, on_message, on_link, stop):
        pass

    def recent_chats(self, limit):
        return []

    def chat_info(self, chat_id):
        return Chat(id=chat_id, kind="group", name="Test Group")

    def history(self, chat_id, before_position=None, limit=50):
        return []

    def search(self, query, limit=20):
        return []

    def user_name(self, user_id, chat_id=None):
        return user_id

    def media(self, ref, max_bytes):
        raise BackendError("no media", "not_found")

    def create_chat(self, user_id, *, client_id="", expected_user="", expected_tenant="", **kwargs):
        self.create_dm_calls.append({
            "user_id": user_id, "client_id": client_id,
            "expected_user": expected_user, "expected_tenant": expected_tenant,
        })
        if self.create_dm_behavior is not None:
            return self.create_dm_behavior(user_id, client_id)
        return "DM_" + user_id

    def send(self, chat_id, text, reply_to=None, root=None, to_chat=False, *,
             client_id="", expected_user="", expected_tenant="", **kwargs):
        self.send_calls.append({
            "chat_id": chat_id, "text": text, "reply_to": reply_to, "root": root,
            "to_chat": to_chat, "client_id": client_id,
            "expected_user": expected_user, "expected_tenant": expected_tenant,
        })
        if self.send_behavior is not None:
            return self.send_behavior(chat_id, text, reply_to, root, client_id)
        return "M_OK_%d" % len(self.send_calls)

    def react(self, chat_id, message_id, reaction):
        self.react_calls.append((chat_id, message_id, reaction))

    def unreact(self, chat_id, message_id, reaction):
        self.unreact_calls.append((chat_id, message_id, reaction))

    def edit(self, chat_id, message_id, text):
        self.edit_calls.append((chat_id, message_id, text))
        if self.edit_behavior is not None:
            self.edit_behavior(chat_id, message_id, text)

    def recall(self, chat_id, message_id, **kwargs):
        self.recall_calls.append((chat_id, message_id, dict(kwargs)))
        if self.recall_behavior is not None:
            self.recall_behavior(chat_id, message_id)

    def send_image(self, chat_id, path, reply_to=None, root=None, to_chat=False, *,
                   client_id="", expected_user="", expected_tenant="", **kwargs):
        self.send_image_calls.append({
            "chat_id": chat_id, "path": path, "reply_to": reply_to, "root": root,
            "to_chat": to_chat, "client_id": client_id,
            "expected_user": expected_user, "expected_tenant": expected_tenant,
        })
        if self.send_image_behavior is not None:
            return self.send_image_behavior(chat_id, path, reply_to, root, client_id)
        return "M_IMG_%d" % len(self.send_image_calls)


def _make_app(tmp_dir, backend, *, account_id="U100", account_name="Alice", config=None, store=None):
    plat = Platform(
        extension_id="openmate-feishu",
        connector_id="matefeishu",
        name="飞书",
        manifest_path=os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"),
        make_backend=lambda cfg, d: backend,
        auto_reply_full=True,
    )
    app = ConnectorApp(plat, timing=Timing(warm_pages=False, tail_sweep=0, done_check=3600), env={})
    app.peer = _NullPeer()
    app.data_dir = tmp_dir
    app.config = dict(config or {})
    app.store = store if store is not None else Store(os.path.join(tmp_dir, "openmate.db"))
    app.backend = backend
    app.account = Account(id=account_id, name=account_name)
    app._owner = account_id
    app.creds = "present"
    app.link = "up"
    app.restored.set()
    app.store.meta_set("account_id", account_id)
    app._note_backend_generation()
    app.people = People(app)
    app.agent = AgentRunner(app)
    app.channel = ChannelBridge(app)
    return app


class CoreWriteSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om-2b-core-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_deterministic_client_id_and_restart_pending_promotion(self):
        c1 = deterministic_client_id("U100", "action:req-1", 0)
        c2 = deterministic_client_id("U100", "action:req-1", 0)
        c3 = deterministic_client_id("U100", "action:req-1", 1)
        self.assertEqual(c1, c2)
        self.assertNotEqual(c1, c3)
        self.assertEqual(str(uuid.UUID(c1)), c1)

        db_path = os.path.join(self.tmp, "openmate.db")
        st = Store(db_path)
        outcome, row = st.write_journal_claim(
            "action:crash-1", 0,
            account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="tool", chat_id="C1",
        )
        self.assertEqual(outcome, "claimed")
        self.assertEqual(row["state"], "pending")
        st.close()

        # Simulate process restart: pending rows atomically become uncertain.
        st2 = Store(db_path)
        self.addCleanup(st2.close)
        promoted = st2.write_journal_interrupted()
        self.assertEqual(promoted, 1)
        after = st2.write_journal_get("action:crash-1", 0)
        self.assertEqual(after["state"], "uncertain")
        # Attempting to claim again MUST refuse with 'uncertain'.
        o2, _ = st2.write_journal_claim(
            "action:crash-1", 0,
            account_id="U100", tenant_id="T1", backend_id="larkagentx", backend_gen=2,
            op_kind="send_text", source="tool", chat_id="C1",
        )
        self.assertEqual(o2, "uncertain")

    def test_uncertain_blocks_retry_across_restart_and_switch_back_to_larkagentx(self):
        # 1. Timeout / UncertainWriteError on external backend
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        ext_b.send_behavior = lambda *a: (_ for _ in ()).throw(UncertainWriteError("timeout"))
        app1 = _make_app(self.tmp, ext_b)
        app1.store.upsert_chat(Chat(id="C1", kind="group", name="Team"))

        args = {"chat": "C1", "text": "重要通知"}
        toolmod.describe(app1, {"name": "matefeishu_send", "args": args})
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(app1, {"name": "matefeishu_send", "args": args, "request_id": "req-timeout"})
        self.assertIn("不确定", str(ctx.exception))
        self.assertEqual(len(ext_b.send_calls), 1)
        jrow = app1.store.write_journal_get("action:req-timeout", 0)
        self.assertEqual(jrow["state"], "uncertain")
        self.assertEqual(jrow["result_message_id"], "")
        self.assertEqual(jrow["client_id"], ext_b.send_calls[0]["client_id"])

        # Same process retry -> 0 additional sends
        with self.assertRaises(RPCError):
            toolmod.do(app1, {"name": "matefeishu_send", "args": args, "request_id": "req-timeout"})
        self.assertEqual(len(ext_b.send_calls), 1)
        app1.store.close()

        # 2. Restart process with external backend -> still 0 resends
        ext_b2 = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        app2 = _make_app(self.tmp, ext_b2)
        with self.assertRaises(RPCError):
            toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": "req-timeout"})
        self.assertEqual(len(ext_b2.send_calls), 0)
        app2.store.close()

        # 3. Switch back to legacy larkagentx backend -> STILL 0 resends!
        legacy_b = _StubBackend(backend_id="larkagentx", tenant_id="", policy=write_gate.LEGACY_POLICY,
                                forbids_switch=False, strict_origin=False)
        app3 = _make_app(self.tmp, legacy_b)
        self.addCleanup(app3.store.close)
        with self.assertRaises(RPCError):
            toolmod.do(app3, {"name": "matefeishu_send", "args": args, "request_id": "req-timeout"})
        self.assertEqual(len(legacy_b.send_calls), 0)

    def test_local_placeholder_message_id_forced_uncertain_and_echo_reconciles(self):
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        ext_b.send_behavior = lambda *a: "local:999"
        app = _make_app(self.tmp, ext_b)
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C1", kind="group", name="Team"))

        args = {"chat": "C1", "text": "占位符测试"}
        toolmod.describe(app, {"name": "matefeishu_send", "args": args})
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-local"})
        self.assertEqual(ctx.exception.code, "uncertain")
        jrow = app.store.write_journal_get("action:req-local", 0)
        self.assertEqual(jrow["state"], "uncertain")
        self.assertEqual(jrow["result_message_id"], "")

        # Retry refuses with 0 resends
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-local"})
        self.assertEqual(len(ext_b.send_calls), 1)

        # Passive echo arrival with exact client_id & real server id reconciles uncertain -> confirmed & agent_echo
        echo = Message(
            id="M_REAL_999", chat_id="C1", position=10, sender_id="U100", mine=True,
            text="占位符测试", at=time.time(), client_id=jrow["client_id"],
        )
        rows = app.store.add_messages([echo], from_history=False, strict_origin=True, account_id="U100")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["first_origin"], "agent_echo")
        reconciled = app.store.write_journal_get("action:req-local", 0)
        self.assertEqual(reconciled["state"], "confirmed")
        self.assertEqual(reconciled["result_message_id"], "M_REAL_999")
        self.assertTrue(app.store.sent_any("M_REAL_999"))
        # Legacy sends row is also converged in the same transaction so retrying the action returns the confirmed result.
        legacy_s = app.store.send_get("action:req-local")
        self.assertEqual(legacy_s["state"], "done")
        self.assertEqual(legacy_s["result"].get("message_ref"), "M_REAL_999")
        replayed = toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-local"})
        self.assertEqual(replayed["message_ref"], "M_REAL_999")
        self.assertEqual(len(ext_b.send_calls), 1)

    def test_early_echo_during_pending_reconciles_atomically_before_timeout(self):
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        app = _make_app(self.tmp, ext_b)
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C1", kind="group", name="Team"))

        def send_with_early_echo_then_timeout(chat_id, text, reply_to, root, client_id):
            # Exact live echo arrives while write_journal is still 'pending' (before socket timeout fires).
            echo = Message(
                id="M_EARLY_ECHO_1", chat_id=chat_id, position=20, sender_id="U100", mine=True,
                text=text, at=time.time(), client_id=client_id,
            )
            app.store.add_messages([echo], from_history=False, strict_origin=True, account_id="U100")
            raise UncertainWriteError("late socket timeout after echo already arrived")

        ext_b.send_behavior = send_with_early_echo_then_timeout
        args = {"chat": "C1", "text": "早到回声竞态测试"}
        toolmod.describe(app, {"name": "matefeishu_send", "args": args})
        res = toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-early-echo"})
        self.assertEqual(res["message_ref"], "M_EARLY_ECHO_1")
        # Both write_journal and legacy sends MUST stay confirmed/done (NEVER overwritten back to uncertain!).
        wj = app.store.write_journal_get("action:req-early-echo", 0)
        self.assertEqual(wj["state"], "confirmed")
        self.assertEqual(wj["result_message_id"], "M_EARLY_ECHO_1")
        legacy = app.store.send_get("action:req-early-echo")
        self.assertEqual(legacy["state"], "done")
        self.assertEqual(legacy["result"].get("message_ref"), "M_EARLY_ECHO_1")
        # Replaying same request_id returns confirmed result with 0 resends.
        again = toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-early-echo"})
        self.assertEqual(again["message_ref"], "M_EARLY_ECHO_1")
        self.assertEqual(len(ext_b.send_calls), 1)

    def test_sharded_send_dm_never_resends_part0_or_part1_on_uncertain(self):
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        ext_b.send_behavior = lambda *a: (_ for _ in ()).throw(UncertainWriteError("socket reset"))
        app = _make_app(self.tmp, ext_b)
        self.addCleanup(app.store.close)

        args = {"user": "U200", "text": "私聊你好"}
        toolmod.describe(app, {"name": "matefeishu_send_dm", "args": args})
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_send_dm", "args": args, "request_id": "dm-req-1"})
        self.assertEqual(len(ext_b.create_dm_calls), 1)
        self.assertEqual(len(ext_b.send_calls), 1)
        p0 = app.store.write_journal_get("action:dm-req-1", 0)
        p1 = app.store.write_journal_get("action:dm-req-1", 1)
        self.assertEqual(p0["state"], "confirmed")
        self.assertEqual(p0["chat_id"], "DM_U200")
        self.assertEqual(p1["state"], "uncertain")
        self.assertNotEqual(p0["client_id"], p1["client_id"])

        # Retry same request_id -> 0 create_dm calls, 0 send calls!
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_send_dm", "args": args, "request_id": "dm-req-1"})
        self.assertEqual(len(ext_b.create_dm_calls), 1)
        self.assertEqual(len(ext_b.send_calls), 1)

    def test_confirm_scopes_invalidation_across_backend_account_tenant_gen_and_readonly(self):
        # 1. Card described under legacy larkagentx fails after switching to external backend
        legacy_b = _StubBackend(backend_id="larkagentx", tenant_id="", policy=write_gate.LEGACY_POLICY,
                                forbids_switch=False, strict_origin=False)
        app1 = _make_app(self.tmp, legacy_b)
        app1.store.upsert_chat(Chat(id="C1", kind="group", name="Team"))
        args = {"chat": "C1", "text": "跨后端测试"}
        toolmod.describe(app1, {"name": "matefeishu_send", "args": args})
        app1.store.close()

        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        app2 = _make_app(self.tmp, ext_b)
        self.addCleanup(app2.store.close)
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": "cross-b-1"})
        self.assertEqual(ctx.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(ext_b.send_calls), 0)

        # 2. External mode without prior describe -> rejected (confirm_scope_missing)
        fresh_args = {"chat": "C1", "text": "无卡直接执行"}
        with self.assertRaises(RPCError) as ctx2:
            toolmod.do(app2, {"name": "matefeishu_send", "args": fresh_args, "request_id": "no-card-1"})
        self.assertEqual(ctx2.exception.code, "confirm_scope_missing")
        self.assertEqual(len(ext_b.send_calls), 0)

        # 3. Describe under external (T1, gen=1), then tenant changes to T2 -> rejected
        toolmod.describe(app2, {"name": "matefeishu_send", "args": args})
        ext_b._tenant_id = "T2"
        with self.assertRaises(RPCError) as ctx3:
            toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": "cross-tenant-1"})
        self.assertEqual(ctx3.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(ext_b.send_calls), 0)

        # 4. Restore tenant T1, bump backend_gen via begin_backend_switch -> rejected
        ext_b._tenant_id = "T1"
        app2.begin_backend_switch()
        app2.finish_backend_switch()
        with self.assertRaises(RPCError) as ctx4:
            toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": "cross-gen-1"})
        self.assertEqual(ctx4.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(ext_b.send_calls), 0)

        # 5. Re-describe under current (U100, T1, external, new gen) -> succeeds once!
        toolmod.describe(app2, {"name": "matefeishu_send", "args": args})
        res = toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": "valid-1"})
        self.assertEqual(len(ext_b.send_calls), 1)
        self.assertEqual(res["message_ref"], "M_OK_1")

        # 5b. Replaying the same single describe with a DIFFERENT request_id MUST be refused (single-use card).
        with self.assertRaises(RPCError) as ctx_dup:
            toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": "valid-2-replay"})
        self.assertEqual(ctx_dup.exception.code, "confirm_scope_consumed")
        self.assertEqual(len(ext_b.send_calls), 1)

        # 5c. Retrying the SAME request_id after a definite failure reuses its bound card cleanly.
        fail_args = {"chat": "C1", "text": "确定失败重试"}
        toolmod.describe(app2, {"name": "matefeishu_send", "args": fail_args})
        ext_b.send_behavior = lambda *a: (_ for _ in ()).throw(SendRejected("temporary bad param", status=400))
        with self.assertRaises(RPCError):
            toolmod.do(app2, {"name": "matefeishu_send", "args": fail_args, "request_id": "retry-def-1"})
        ext_b.send_behavior = None
        res_retry = toolmod.do(app2, {"name": "matefeishu_send", "args": fail_args, "request_id": "retry-def-1"})
        self.assertTrue(res_retry["message_ref"].startswith("M_OK_"))

        # 6. Read-only mode refuses describe immediately (no card issued)
        ext_b.readonly_mode = True
        with self.assertRaises(RPCError) as ctx5:
            toolmod.describe(app2, {"name": "matefeishu_send", "args": {"chat": "C1", "text": "只读"}})
        self.assertEqual(ctx5.exception.code, "read_only")

    def test_external_confirm_only_auto_reply_downgrades_to_draft_and_blocks_implicit_writes(self):
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        app = _make_app(self.tmp, ext_b, config={"auto_reply": True, "auto_reply_full": True, "agent": True})
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="G1", kind="group", name="Work Group"))
        app.store.autoreply_set("G1", True)
        app.store.set_people_kinds({"U_ASKER": "user"})

        # Capture started auto run instead of talking to a live hub.
        started_runs = []
        app.agent._start_run = lambda run, row, epoch=None: started_runs.append((dict(run), dict(row)))

        now = time.time()
        msg = Message(
            id="M_AT_1", chat_id="G1", position=1, sender_id="U_ASKER", sender_name="Bob",
            mine=False, text="@Alice 今天上线吗？", at=now, at_me=True,
        )
        rows = app.store.add_messages([msg], from_history=False, strict_origin=True, account_id="U100")
        app.agent._auto_start(rows[0], rows[0]["text"], now, app.account_epoch())
        self.assertEqual(len(started_runs), 1)
        run, _ = started_runs[0]
        self.assertTrue(run.get("draft_only"), "external confirm_only MUST force draft_only=True")
        self.assertFalse(run.get("guest"), "draft_only must keep guest=False so draft card tool is available")
        self.assertFalse(run.get("auto_thread", False), "Phase 2B must not open threads on auto drafts")

        # Instructions explicitly forbid direct auto-reply and instruct draft card only.
        instr = app.agent._instructions(run)
        self.assertIn("confirm_only", instr)
        self.assertIn("matefeishu_send", instr)

        # Even if something tries to invoke agent_reply directly, hard gate blocks it with 0 sends.
        with self.assertRaises(RPCError) as ctx:
            app.agent.reply_tool(run["id"], "直接发出回复")
        self.assertEqual(ctx.exception.code, "confirm_required")

        # Implicit agent writes (ack reaction, end reaction, recall ack, progress edit) all produce 0 calls.
        run_bound = dict(run, id="run-implicit", acked="THINKING", ack_id="M_ACK", stop_reason="recalled")
        app.store.run_put(run_bound)
        app.agent._ack_request(run_bound, app.account_epoch())
        app.agent._end_reaction(run_bound["id"], "done")
        app.agent._recall_ack(run_bound["id"], app.account_epoch())
        self.assertFalse(app.agent._can_edit())
        self.assertFalse(app.agent._edit(run_bound, "M_PROG", "进度更新", "progress"))

        # Drafting a confirmation card via actions.describe succeeds while keeping 0 remote writes!
        draft_args = {"chat": "G1", "reply_to": "M_AT_1", "text": "建议回复：今天按计划推进。"}
        card = toolmod.describe(app, {"name": "matefeishu_send", "args": draft_args})
        self.assertIn("建议回复", card["summary"])
        # Verify auto_reply_full=False STILL starts draft_only as non-guest so draft card tool is available!
        app_nf = _make_app(self.tmp, ext_b, config={"auto_reply": True, "auto_reply_full": False, "agent": True},
                           store=app.store)
        started_nf = []
        app_nf.agent._start_run = lambda run, row, epoch=None: started_nf.append(dict(run))
        msg2 = Message(
            id="M_AT_2", chat_id="G1", position=2, sender_id="U_ASKER", sender_name="Bob",
            mine=False, text="@Alice 明天评审吗？", at=now + 1, at_me=True,
        )
        rows2 = app_nf.store.add_messages([msg2], from_history=False, strict_origin=True, account_id="U100")
        app_nf.agent._auto_start(rows2[0], rows2[0]["text"], now + 1, app_nf.account_epoch())
        self.assertEqual(len(started_nf), 1)
        self.assertTrue(started_nf[0].get("draft_only"))
        self.assertFalse(app_nf.agent._guest(started_nf[0]), "draft_only must stay non-guest even when auto_reply_full=False")
        self.assertTrue(app_nf.agent._full_auto(started_nf[0]))
        self.assertEqual(len(ext_b.send_calls), 0)
        self.assertEqual(len(ext_b.react_calls), 0)
        self.assertEqual(len(ext_b.unreact_calls), 0)
        self.assertEqual(len(ext_b.edit_calls), 0)
        self.assertEqual(len(ext_b.recall_calls), 0)

    def test_channel_take_back_uncertain_never_downgrades_to_edit(self):
        # 1. Under legacy policy with UncertainWriteError -> refuses edit downgrade and returns "uncertain"
        legacy_b = _StubBackend(backend_id="larkagentx", tenant_id="", policy=write_gate.LEGACY_POLICY,
                                forbids_switch=False, strict_origin=False)
        legacy_b.recall_behavior = lambda c, m: (_ for _ in ()).throw(UncertainWriteError("recall timeout"))
        app = _make_app(self.tmp, legacy_b)
        self.addCleanup(app.store.close)
        how = app.channel._take_back("C_CHAN", "M_ASK_1", app.account_epoch())
        self.assertEqual(how, "uncertain")
        self.assertEqual(len(legacy_b.recall_calls), 1)
        self.assertEqual(len(legacy_b.edit_calls), 0, "uncertain recall MUST NEVER downgrade to edit")
        # Repeating take_back for the same message must not retry recall or edit
        how2 = app.channel._take_back("C_CHAN", "M_ASK_1", app.account_epoch())
        self.assertEqual(how2, "uncertain")
        self.assertEqual(len(legacy_b.recall_calls), 1)
        self.assertEqual(len(legacy_b.edit_calls), 0)

        # 2. Definite SendRejected on legacy policy allows edit downgrade
        legacy_b.recall_behavior = lambda c, m: (_ for _ in ()).throw(SendRejected("recall window expired", status=400))
        how3 = app.channel._take_back("C_CHAN", "M_ASK_2", app.account_epoch())
        self.assertEqual(how3, "edited")
        self.assertEqual(len(legacy_b.edit_calls), 1)

        # 3. External confirm_only blocks channel take_back altogether (0 recall, 0 edit)
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=write_gate.CONFIRM_ONLY_2B_POLICY)
        app2 = _make_app(self.tmp, ext_b, store=app.store)
        how4 = app2.channel._take_back("C_CHAN", "M_ASK_3", app2.account_epoch())
        self.assertEqual(how4, "ended")
        self.assertEqual(len(ext_b.recall_calls), 0)
        self.assertEqual(len(ext_b.edit_calls), 0)

        # 4. Successful channel recall immediately persists local recall tombstone
        ok_b = _StubBackend(backend_id="larkagentx", tenant_id="", policy=write_gate.LEGACY_POLICY,
                            forbids_switch=False, strict_origin=False)
        app3 = _make_app(self.tmp, ok_b, store=app.store)
        app3.store.upsert_chat(Chat(id="C_CHAN", kind="group", name="Chan"))
        app3.store.add_messages(
            [Message(id="M_ASK_OK", chat_id="C_CHAN", position=1, sender_id="U100", mine=True,
                     text="待撤回问题", at=time.time())],
            from_history=False, strict_origin=True, account_id="U100",
        )
        how5 = app3.channel._take_back("C_CHAN", "M_ASK_OK", app3.account_epoch())
        self.assertEqual(how5, "recalled")
        self.assertIsNotNone(app3.store.is_tombstoned("U100", "C_CHAN", "M_ASK_OK"))
        self.assertTrue(app3.store.seen_has("recalled:C_CHAN:M_ASK_OK"))
        stored_row = app3.store.message("C_CHAN", "M_ASK_OK")
        self.assertTrue(stored_row["blocked"])
        self.assertNotIn("待撤回问题", stored_row["text"])

    def test_send_image_as_user_refuses_downgrade_when_image_threads_false(self):
        png_path = os.path.join(self.tmp, "pic.png")
        with open(png_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

        # Both legacy/generic AND external backends with image_threads=False MUST refuse threaded/quoted images
        for backend_id, forbids_switch, pol in (
            ("default", False, write_gate.LEGACY_POLICY),
            ("external", True, write_gate.CONFIRM_ONLY_2C_POLICY),
        ):
            with self.subTest(backend_id=backend_id):
                b = _StubBackend(backend_id=backend_id, tenant_id="T1", policy=pol,
                                 forbids_switch=forbids_switch, strict_origin=forbids_switch)
                b.can_send_images = True
                b.image_threads = False
                app = _make_app(self.tmp, b)
                self.addCleanup(app.store.close)
                with self.assertRaises(SendRejected) as ctx1:
                    app.send_image_as_user("C1", png_path, reply_to="M_1", source="tool")
                self.assertEqual(ctx1.exception.code, "IMAGE_THREADS_UNSUPPORTED")
                with self.assertRaises(SendRejected) as ctx2:
                    app.send_image_as_user("C1", png_path, root="M_ROOT", source="tool")
                self.assertEqual(ctx2.exception.code, "IMAGE_THREADS_UNSUPPORTED")
                self.assertEqual(len(b.send_image_calls), 0, "MUST NEVER downgrade threaded image to main stream")

                # Plain main-stream image (empty reply_to and root) still succeeds
                mid = app.send_image_as_user("C1", png_path, source="tool")
                self.assertEqual(mid, "M_IMG_1")
                self.assertEqual(len(b.send_image_calls), 1)

    def test_send_image_as_user_passes_threads_and_sharded_journal_in_2c(self):
        png_path = os.path.join(self.tmp, "thread_pic.png")
        with open(png_path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 48)

        ext_b = _StubBackend(backend_id="external", tenant_id="T2C", policy=write_gate.CONFIRM_ONLY_2C_POLICY)
        ext_b.can_send_images = True
        ext_b.image_threads = True
        app = _make_app(self.tmp, ext_b)
        app.platform.send_tool_images = True
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C1", kind="group", name="测试群"))
        app.store.add_messages(
            [Message(id="M_ROOT", chat_id="C1", position=1, sender_id="U2", sender_name="Bob",
                     text="话题根", at=time.time())],
            from_history=True, strict_origin=True, account_id="U100",
        )
        app.store.add_messages(
            [Message(id="M_SUB", chat_id="C1", position=0, sender_id="U2", sender_name="Bob",
                     text="话题内消息", root_id="M_ROOT", at=time.time())],
            from_history=True, strict_origin=True, account_id="U100",
        )

        # Describe & do text + image into thread -> sharded part 0 (send_thread_reply) + part 1 (send_image)
        args = {"chat": "C1", "reply_to": "M_SUB", "text": "带图回复话题", "image": png_path}
        toolmod.describe(app, {"name": "matefeishu_send", "args": args})
        res = toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-2c-img-1"})
        self.assertIn("图片也发出了", res["text"])
        self.assertEqual(len(ext_b.send_calls), 1)
        self.assertEqual(len(ext_b.send_image_calls), 1)
        ic = ext_b.send_image_calls[0]
        self.assertEqual(ic["reply_to"], "M_SUB")
        self.assertEqual(ic["root"], "M_ROOT")
        self.assertEqual(ic["client_id"], deterministic_client_id("U100", "action:req-2c-img-1", 1))
        self.assertEqual(ic["expected_user"], "U100")
        self.assertEqual(ic["expected_tenant"], "T2C")
        j0 = app.store.write_journal_get("action:req-2c-img-1", 0)
        j1 = app.store.write_journal_get("action:req-2c-img-1", 1)
        self.assertEqual(j0["op_kind"], "send_thread_reply")
        self.assertEqual(j0["state"], "confirmed")
        self.assertEqual(j1["op_kind"], "send_image")
        self.assertEqual(j1["state"], "confirmed")

        # If image part returns local:* placeholder -> part 1 marked uncertain, retry resends 0 text and 0 image!
        ext_b.send_image_behavior = lambda c, p, r, rt, cid: "local:img99"
        args2 = {"chat": "C1", "reply_to": "M_SUB", "text": "带图不明", "image": png_path}
        toolmod.describe(app, {"name": "matefeishu_send", "args": args2})
        res2 = toolmod.do(app, {"name": "matefeishu_send", "args": args2, "request_id": "req-2c-img-unc"})
        self.assertIn("不确定", res2["text"])
        j1_unc = app.store.write_journal_get("action:req-2c-img-unc", 1)
        self.assertEqual(j1_unc["state"], "uncertain")
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_send", "args": args2, "request_id": "req-2c-img-unc"})
        self.assertEqual(len(ext_b.send_calls), 2)
        self.assertEqual(len(ext_b.send_image_calls), 2)

        # Verify confirm_scopes binds resolved root_id & mentions (drift between describe and do invalidates card!)
        app.store.add_messages(
            [Message(id="M_DRIFT", chat_id="C1", position=2, sender_id="U2", sender_name="Bob",
                     text="原主流消息", at=time.time())],
            from_history=True, strict_origin=True, account_id="U100",
        )
        drift_args = {"chat": "C1", "reply_to": "M_DRIFT", "text": "确认回复"}
        toolmod.describe(app, {"name": "matefeishu_send", "args": drift_args})
        # Simulate backfill updating M_DRIFT with a root_id after the card was shown
        app.store._db.execute("UPDATE messages SET root_id = ? WHERE chat_id = ? AND id = ?", ("M_ROOT", "C1", "M_DRIFT"))
        app.store._db.commit()
        before_d = len(ext_b.send_calls)
        with self.assertRaises(RPCError) as ctx_drift:
            toolmod.do(app, {"name": "matefeishu_send", "args": drift_args, "request_id": "req-drift-root"})
        self.assertEqual(ctx_drift.exception.code, "confirm_scope_missing")
        self.assertEqual(len(ext_b.send_calls), before_d, "drifted root_id MUST invalidate confirm card with 0 sends")

        # Legacy non-external backend with image_threads=False keeps historical chat-level image behavior in tools.py,
        # while direct app.send_image_as_user(..., reply_to=...) still strictly refuses downgrade!
        leg_b = _StubBackend(backend_id="default", tenant_id="", policy=write_gate.LEGACY_POLICY,
                             forbids_switch=False, strict_origin=False)
        leg_b.can_send_images = True
        leg_b.image_threads = False
        app_leg = _make_app(self.tmp, leg_b, store=app.store)
        app_leg.platform.send_tool_images = True
        leg_args = {"chat": "C1", "reply_to": "M_ROOT", "text": "旧后端回复带图", "image": png_path}
        toolmod.describe(app_leg, {"name": "matefeishu_send", "args": leg_args})
        leg_res = toolmod.do(app_leg, {"name": "matefeishu_send", "args": leg_args, "request_id": "req-leg-img"})
        self.assertIn("图片也发出了", leg_res["text"])
        self.assertEqual(len(leg_b.send_image_calls), 1)
        self.assertIsNone(leg_b.send_image_calls[0]["reply_to"])
        self.assertIsNone(leg_b.send_image_calls[0]["root"])
        with self.assertRaises(SendRejected) as ctx_direct_leg:
            app_leg.send_image_as_user("C1", png_path, reply_to="M_ROOT", source="tool")
        self.assertEqual(ctx_direct_leg.exception.code, "IMAGE_THREADS_UNSUPPORTED")

    def test_confirm_only_2c_policy_whitelist_and_pilot_auto_locks(self):
        pol = write_gate.CONFIRM_ONLY_2C_POLICY
        for op in ("create_dm", "send_text", "send_reply", "send_thread_reply",
                   "send_image", "send_file", "edit", "recall", "react", "unreact", "mark_read"):
            self.assertIn(op, pol.allowed_op_kinds)
        self.assertFalse(pol.allow_auto_reply)
        self.assertFalse(pol.allow_agent_implicit_writes)
        self.assertFalse(pol.allow_doc_auto_reply)
        self.assertFalse(pol.allow_channel_writes)
        self.assertFalse(pol.allow_outbound_writes)
        self.assertTrue(pol.require_confirm_scope)

        # im_tool_op_kind distinguishes react vs unreact
        ext_b = _StubBackend(backend_id="external", tenant_id="T1", policy=pol)
        app = _make_app(self.tmp, ext_b)
        self.addCleanup(app.store.close)
        self.assertEqual(write_gate.im_tool_op_kind(app, "matefeishu_react", {"active": True}), "react")
        self.assertEqual(write_gate.im_tool_op_kind(app, "matefeishu_react", {"active": False}), "unreact")
        self.assertFalse(write_gate.allows_auto_reply_direct(app))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "react"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "edit"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "recall"))

    def test_marks_apart_only_for_restricted_implicit_write_policies(self):
        from openmate_core.agent import AgentRunner

        wechat_like = write_gate.WritePolicy(
            mode="wechat_hub",
            allow_agent_implicit_writes=True,
            require_confirm_scope=True,
            require_exact_card_binding=True,
        )
        for pol, expect in (
            (write_gate.LEGACY_POLICY, False),
            (wechat_like, False),
            (write_gate.READ_ONLY_POLICY, True),
            (write_gate.CONFIRM_ONLY_2B_POLICY, True),
            (write_gate.CONFIRM_ONLY_2C_POLICY, True),
            (write_gate.CONTROLLED_AUTO_POLICY, True),
        ):
            with self.subTest(mode=pol.mode):
                b = _StubBackend(backend_id="hub" if pol.mode == "wechat_hub" else "external", tenant_id="T1", policy=pol)
                app = _make_app(self.tmp, b)
                self.addCleanup(app.store.close)
                runner = AgentRunner.__new__(AgentRunner)
                runner.app = app
                self.assertIs(runner._marks_apart(), expect)


if __name__ == "__main__":
    unittest.main()
