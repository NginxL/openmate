"""Core Phase 2D regression tests (omkl-origin + omkl-read + omkl-consent):

1. Late live push after history backfill NEVER flips from_history 1->0 -> 0 bang/auto triggers, 0 inbox settle.
2. Edited old messages (including editing an ordinary message into '！xxx' or '@me') -> edit_update, 0 triggers, 0 settle.
3. Own message echo vs manual vs live_new:
   - write_journal client_id reconciliation marks agent_echo (0 self-trigger, 0 false settle, survives restarts);
   - phone/official live_new and messaging_manual own replies settle ONLY when settle_own_reply=True;
   - history_backfill, edit_update, local_placeholder NEVER settle.
4. Conservative recall check in controlled_auto:
   - message_gone() is None (strict_recall_check=True) -> pauses reply (recall_unverified), 0 outbound sends;
   - message_gone() is True -> stops run and persists irreversible recall tombstone, 0 outbound sends;
   - message_gone() is False -> sends via write_journal with deterministic client_id.
5. Four-dimension settle switches (all off by default on strict backends; each takes effect strictly when enabled;
   timestamp-less own reactions NEVER auto-settle even when enabled; legacy backends remain 100% unchanged).
6. Three-tier hub_write_mode (read_only -> confirm_only -> controlled_auto) with autoreply allowlist enforcement
   and cross-account / cross-backend / cross-generation confirm card rejection.
"""

from __future__ import annotations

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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from openmate_core import tools as toolmod
from openmate_core import views
from openmate_core import write_gate
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from openmate_core.backend import (
    Account,
    Backend,
    Chat,
    Message,
    SendRejected,
)
from openmate_core.people import People
from openmate_core.platform import Platform, Timing
from openmate_core.store import Store, deterministic_client_id
from openmate_core.ui import ChatsToday
from openmate_core.wire import RPCError


class _NullPeer:
    def call(self, method, params=None, timeout=None):
        return {}

    def notify(self, method, params=None):
        pass


class _Reacted(dict):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.types = {}
        self.unasked = set()


class _Phase2DBackend(Backend):
    supports_client_id = True
    reports_recalls = True
    has_mute = True

    def __init__(
        self,
        *,
        backend_id="external",
        tenant_id="T1",
        policy=None,
        readonly=False,
        strict_origin=True,
        strict_recall_check=True,
        forbids_switch=True,
        settle_remote_read=False,
        settle_own_reply=False,
        settle_done_mark=False,
        settle_own_reaction=False,
        require_reaction_timestamp=True,
    ):
        self.backend_id = backend_id
        self._tenant_id = tenant_id
        self._policy = policy if policy is not None else write_gate.READ_ONLY_POLICY
        self.readonly_mode = readonly
        self.strict_origin = strict_origin
        self.strict_recall_check = strict_recall_check
        self.forbids_account_switch = forbids_switch
        self.settle_remote_read = settle_remote_read
        self.settle_own_reply = settle_own_reply
        self.settle_done_mark = settle_done_mark
        self.settle_own_reaction = settle_own_reaction
        self.require_reaction_timestamp = require_reaction_timestamp
        self.read_states = bool(settle_remote_read)
        self.read_states_enabled = bool(settle_remote_read or settle_done_mark)
        self.done_marks = bool(settle_done_mark or settle_own_reaction)
        self.auto_settle_by_own_msg = not strict_origin
        self.can_mention = True
        self.can_recall = True
        self.can_send_images = True
        self.image_threads = True

        self.send_calls = []
        self.react_calls = []
        self.edit_calls = []
        self.recall_calls = []
        self.gone_result = False
        self.read_state_map = {}
        self.done_state_map = {}
        self.reactions_map = _Reacted()
        self.send_behavior = None

    @property
    def bound_tenant_id(self) -> str:
        return self._tenant_id

    def write_policy(self):
        return self._policy

    def set_settle(self, *, remote_read=False, own_reply=False, done_mark=False, own_reaction=False):
        self.settle_remote_read = bool(remote_read)
        self.settle_own_reply = bool(own_reply)
        self.settle_done_mark = bool(done_mark)
        self.settle_own_reaction = bool(own_reaction)
        self.read_states = bool(remote_read)
        self.read_states_enabled = bool(remote_read or done_mark)
        self.done_marks = bool(done_mark or own_reaction)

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
        return Chat(id=chat_id, kind="group", name="Group " + chat_id)

    def history(self, chat_id, before_position=None, limit=50):
        return []

    def user_name(self, user_id, chat_id=None):
        return "User-" + user_id

    def people_kinds(self, ids):
        return {str(i): "user" for i in ids}

    def message_gone(self, chat_id, message_id):
        if callable(self.gone_result):
            return self.gone_result(chat_id, message_id)
        return self.gone_result

    def chat_read_states(self, chat_ids):
        return {cid: dict(self.read_state_map[cid]) for cid in chat_ids if cid in self.read_state_map}

    def chat_done_states(self, chat_ids):
        return {cid: self.done_state_map[cid] for cid in chat_ids if cid in self.done_state_map}

    def my_reactions(self, message_ids, ignore=()):
        out = _Reacted()
        for mid in message_ids:
            if mid in self.reactions_map:
                out[mid] = self.reactions_map[mid]
                if mid in self.reactions_map.types:
                    out.types[mid] = self.reactions_map.types[mid]
        return out

    def send(self, chat_id, text, reply_to=None, root=None, to_chat=False, **kwargs):
        if to_chat:
            raise SendRejected("外部后端拒绝 to_chat=True", status=400, code="TO_CHAT_UNSUPPORTED")
        self.send_calls.append({
            "chat_id": chat_id,
            "text": text,
            "reply_to": reply_to,
            "root": root,
            "to_chat": to_chat,
            "kwargs": dict(kwargs),
        })
        if self.send_behavior is not None:
            return self.send_behavior(chat_id, text, reply_to, root, kwargs)
        return "srv_msg_%d" % len(self.send_calls)

    def react(self, chat_id, message_id, reaction):
        self.react_calls.append((chat_id, message_id, reaction))

    def edit(self, chat_id, message_id, text):
        self.edit_calls.append((chat_id, message_id, text))

    def recall(self, chat_id, message_id):
        self.recall_calls.append((chat_id, message_id))

    def create_chat(self, user_id, **kwargs):
        return "dm_" + str(user_id)

    def media(self, ref, max_bytes):
        return b"", "application/octet-stream"

    def search(self, query, limit=20):
        return []


class _LegacyBackend(Backend):
    backend_id = "larkagentx"
    read_states = True
    done_marks = True
    has_mute = True

    def __init__(self):
        self.read_state_map = {}
        self.done_state_map = {}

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
        return Chat(id=chat_id, kind="dm", name="Bob", peer_id="U200")

    def history(self, chat_id, before_position=None, limit=50):
        return []

    def user_name(self, user_id, chat_id=None):
        return "Bob"

    def chat_read_states(self, chat_ids):
        return {c: self.read_state_map[c] for c in chat_ids if c in self.read_state_map}

    def chat_done_states(self, chat_ids):
        return {c: self.done_state_map[c] for c in chat_ids if c in self.done_state_map}

    def send(self, chat_id, text, reply_to=None, root=None, to_chat=False, **kwargs):
        return "legacy_msg_1"

    def create_chat(self, user_id, **kwargs):
        return "dm_" + str(user_id)

    def media(self, ref, max_bytes):
        return b"", "application/octet-stream"

    def search(self, query, limit=20):
        return []


def _make_app(tmp_dir: str, backend: Backend, *, account_id="U100", config=None) -> ConnectorApp:
    plat = Platform(
        extension_id="openmate-feishu",
        connector_id="matefeishu",
        name="飞书",
        manifest_path=os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"),
        make_backend=lambda cfg, d: backend,
        read_states=True,
        owner_response=True,
        self_mention=True,
        inbox_topics=False,
    )
    app = ConnectorApp(plat, timing=Timing(agent_fresh=600.0, inbox_window=86400.0))
    app.data_dir = tmp_dir
    app.config = dict(config or {})
    app.peer = _NullPeer()
    app.backend = backend
    app.store = Store(os.path.join(tmp_dir, "store.sqlite"))
    app.store.meta_set("account_id", account_id)
    app.store.meta_set("active_backend", getattr(backend, "backend_id", "default"))
    app.store.meta_set("backend_gen", "1")
    app.account = Account(id=account_id, name="Alice")
    app._owner = account_id
    app.creds = "present"
    app.link = "up"
    app.people = People(app)
    app.agent = AgentRunner(app)
    app.agent.enabled = True
    app.agent.auto = True
    return app


class CorePhase2DTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om2d_core_")
        self.apps = []

    def tearDown(self):
        for app in self.apps:
            if app.store is not None:
                app.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _app(self, backend: Backend, **kw) -> ConnectorApp:
        sub = tempfile.mkdtemp(dir=self.tmp)
        app = _make_app(sub, backend, **kw)
        self.apps.append(app)
        return app

    # ------------------------------------------------------------------ 1. History backfill + late live push

    def test_history_backfill_then_late_live_push_no_flip_no_trigger_no_settle(self):
        b = _Phase2DBackend(
            policy=write_gate.CONTROLLED_AUTO_POLICY,
            settle_own_reply=True,  # even with own_reply settlement ON, history_backfill must NEVER settle
        )
        app = self._app(b)
        app.timing.agent_fresh = 5.0  # everything below is older: past the time a late push may still be taken once
        now = time.time()
        app.store.upsert_chat(Chat(id="G1", kind="group", name="Team"))
        app.store.upsert_chat(Chat(id="DM1", kind="dm", name="Bob", peer_id="U200"))
        app.store.autoreply_set("G1", True)

        bang_claims = []
        auto_starts = []
        app.agent._claim = lambda *a, **kw: bang_claims.append((a, kw))
        app.agent._maybe_auto = lambda *a, **kw: auto_starts.append((a, kw))

        # Step 1: Other person sends a DM asking a question (live)
        app.ingest([Message(id="dm_q1", chat_id="DM1", position=1, sender_id="U200", sender_name="Bob",
                            mine=False, type="TEXT", text="在吗？帮我确认一下", at=now - 30)], live=True)
        bang_claims.clear()
        auto_starts.clear()

        # Step 2: History backfill stores (a) own '！' command, (b) group @me, and (c) own DM reply
        hist_bang = Message(id="g_bang_1", chat_id="G1", position=10, sender_id="U100", sender_name="Alice",
                            mine=True, type="TEXT", text="！查一下今天的安排", at=now - 20)
        hist_at = Message(id="g_at_1", chat_id="G1", position=11, sender_id="U200", sender_name="Bob",
                          mine=False, type="TEXT", text="@Alice 明天几点开会？", at=now - 15, at_me=True)
        hist_reply = Message(id="dm_r1", chat_id="DM1", position=2, sender_id="U100", sender_name="Alice",
                             mine=True, type="TEXT", text="好的我马上看", at=now - 10)
        app.ingest([hist_bang, hist_at, hist_reply], live=False, origin="history_backfill")

        # Step 3: Late live pushes arrive for the exact same three messages
        new_rows = app.ingest([hist_bang, hist_at, hist_reply], live=True)
        self.assertEqual(new_rows, [])
        self.assertEqual(bang_claims, [], "history_backfill late push must NEVER trigger '！'")
        self.assertEqual(auto_starts, [], "history_backfill late push must NEVER trigger auto_reply")

        for cid, mid in (("G1", "g_bang_1"), ("G1", "g_at_1"), ("DM1", "dm_r1")):
            row = app.store.message(cid, mid)
            self.assertEqual(row["from_history"], 1)
            orig = app.store.message_origin_get("U100", cid, mid)
            self.assertEqual(orig["first_origin"], "history_backfill")

        # Even with settle_own_reply=True, history_backfill own reply MUST NOT settle Inbox or ChatsToday.needs()
        things = {t["thread"]: t for t in app.m_inbox_collect({})["things"]}
        self.assertIn("DM1", things)
        self.assertFalse(things["DM1"].get("done"), "history_backfill own reply must NOT settle inbox")
        self.assertEqual(app.m_inbox_settle({"threads": ["DM1"]})["settled"], {})
        needs = ChatsToday(app).needs()
        self.assertIn("DM1", [n["_chat"]["id"] for n in needs])

    # ------------------------------------------------------------------ 2. Edited old messages & local placeholder

    def test_edited_old_message_to_bang_and_at_me_zero_trigger_and_zero_settle(self):
        b = _Phase2DBackend(policy=write_gate.CONTROLLED_AUTO_POLICY, settle_own_reply=True)
        app = self._app(b)
        now = time.time()
        app.store.upsert_chat(Chat(id="G1", kind="group", name="Team"))
        app.store.upsert_chat(Chat(id="DM1", kind="dm", name="Bob", peer_id="U200"))
        app.store.autoreply_set("G1", True)

        bang_claims = []
        auto_starts = []
        app.agent._claim = lambda *a, **kw: bang_claims.append((a, kw))
        app.agent._maybe_auto = lambda *a, **kw: auto_starts.append((a, kw))

        # (a) Existing ordinary message edited into '！xxx' within agent_fresh
        app.ingest([Message(id="old_1", chat_id="G1", position=1, sender_id="U100", sender_name="Alice",
                            mine=True, type="TEXT", text="普通消息", at=now - 10)], live=True)
        edited_existing = Message(id="old_1", chat_id="G1", position=1, sender_id="U100", sender_name="Alice",
                                  mine=True, type="TEXT", text="！立刻帮我执行", at=now - 10, edited=True)
        self.assertEqual(app.ingest([edited_existing], live=True), [])

        # (b) First-seen message that arrives already edited (within agent_fresh)
        edited_first = Message(id="edit_2", chat_id="G1", position=2, sender_id="U100", sender_name="Alice",
                               mine=True, type="TEXT", text="！编辑出来的指令", at=now - 5, edited=True)
        edited_at = Message(id="edit_3", chat_id="G1", position=3, sender_id="U200", sender_name="Bob",
                            mine=False, type="TEXT", text="@Alice 编辑出来的提问", at=now - 4, at_me=True, edited=True)
        app.ingest([edited_first, edited_at], live=True)
        self.assertEqual(bang_claims, [])
        self.assertEqual(auto_starts, [])
        self.assertEqual(app.store.message_origin_get("U100", "G1", "edit_2")["first_origin"], "edit_update")
        self.assertEqual(app.store.message_origin_get("U100", "G1", "edit_3")["first_origin"], "edit_update")

        # (c) Edited own reply and local_placeholder own reply NEVER settle Inbox
        app.ingest([Message(id="dm_q", chat_id="DM1", position=1, sender_id="U200", sender_name="Bob",
                            mine=False, type="TEXT", text="请确认方案", at=now - 20)], live=True)
        app.ingest([
            Message(id="dm_edit_own", chat_id="DM1", position=2, sender_id="U100", sender_name="Alice",
                    mine=True, type="TEXT", text="好的收到", at=now - 10, edited=True),
            Message(id="local:pending_1", chat_id="DM1", position=3, sender_id="U100", sender_name="Alice",
                    mine=True, type="TEXT", text="本地占位", at=now - 5, is_local_placeholder=True),
        ], live=True)
        self.assertIsNone(app.store.message("DM1", "local:pending_1"))
        self.assertEqual(app.store.message_origin_get("U100", "DM1", "local:pending_1")["first_origin"], "local_placeholder")
        self.assertEqual(app.store.message_origin_get("U100", "DM1", "dm_edit_own")["first_origin"], "edit_update")

        things = {t["thread"]: t for t in app.m_inbox_collect({})["things"]}
        self.assertFalse(things["DM1"].get("done"))
        self.assertEqual(app.m_inbox_settle({"threads": ["DM1"]})["settled"], {})

    # ------------------------------------------------------------------ 3. Echo reconciliation vs live_new vs messaging_manual

    def test_agent_echo_via_write_journal_client_id_vs_live_new_and_messaging_manual(self):
        b = _Phase2DBackend(policy=write_gate.CONTROLLED_AUTO_POLICY, settle_own_reply=True)
        app = self._app(b)
        now = time.time()
        app.store.upsert_chat(Chat(id="DM1", kind="dm", name="Bob", peer_id="U200"))
        app.store.upsert_chat(Chat(id="DM2", kind="dm", name="Carol", peer_id="U300"))
        app.store.upsert_chat(Chat(id="DM3", kind="dm", name="Dave", peer_id="U400"))

        bang_claims = []
        app.agent._claim = lambda *a, **kw: bang_claims.append((a, kw))

        for cid, uid, name in (("DM1", "U200", "Bob"), ("DM2", "U300", "Carol"), ("DM3", "U400", "Dave")):
            app.ingest([Message(id=cid + "_q", chat_id=cid, position=1, sender_id=uid, sender_name=name,
                                mine=False, type="TEXT", text="帮我看下这个问题？", at=now - 30)], live=True)

        # DM1: Agent/tool wrote an uncertain record into write_journal with deterministic client_id;
        # even if memory echo cache is empty (post-restart) and echo carries '！' + explicit origin="live_new",
        # write_journal client_id reconciliation MUST classify it as agent_echo -> 0 self-trigger, 0 settle!
        cid_agent = deterministic_client_id("U100", "agent:run99:reply", 0)
        app.store.write_journal_claim(
            "agent:run99:reply", 0,
            account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="agent_auto", chat_id="DM1", client_id=cid_agent,
        )
        app.store.write_journal_finish("agent:run99:reply", 0, "uncertain", error_code="TIMEOUT")

        app.ingest([Message(
            id="srv_echo_dm1", chat_id="DM1", position=2, sender_id="U100", sender_name="Alice",
            mine=True, type="TEXT", text="！这是自动发出的内容，绝不能自激", at=now - 10,
            client_id=cid_agent,
        )], live=True, origin="live_new")

        self.assertEqual(bang_claims, [], "agent_echo must NEVER self-trigger '！'")
        self.assertEqual(app.store.message_origin_get("U100", "DM1", "srv_echo_dm1")["first_origin"], "agent_echo")
        wj = app.store.write_journal_get("agent:run99:reply", 0)
        self.assertEqual(wj["state"], "confirmed")
        self.assertEqual(wj["result_message_id"], "srv_echo_dm1")

        # DM2: User manually sent from mobile / official client (live_new, NOT in write_journal)
        app.ingest([Message(
            id="phone_reply_dm2", chat_id="DM2", position=2, sender_id="U100", sender_name="Alice",
            mine=True, type="TEXT", text="我用手机回复了，已处理", at=now - 8,
            client_id="mobile-client-random-uuid",
        )], live=True)
        self.assertEqual(app.store.message_origin_get("U100", "DM2", "phone_reply_dm2")["first_origin"], "live_new")

        # DM3: User manually sent from Messages UI (write_journal source='messaging_ui' -> messaging_manual)
        cid_ui = deterministic_client_id("U100", "messaging:U100:ui-1", 0)
        app.store.write_journal_claim(
            "messaging:U100:ui-1", 0,
            account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="messaging_ui", chat_id="DM3", client_id=cid_ui,
        )
        app.store.write_journal_finish("messaging:U100:ui-1", 0, "confirmed", result_message_id="ui_reply_dm3")
        app.ingest([Message(
            id="ui_reply_dm3", chat_id="DM3", position=2, sender_id="U100", sender_name="Alice",
            mine=True, type="TEXT", text="消息页手发回复", at=now - 6, client_id=cid_ui,
        )], live=True)
        self.assertEqual(app.store.message_origin_get("U100", "DM3", "ui_reply_dm3")["first_origin"], "messaging_manual")

        # Verify settlement outcomes with settle_own_reply=True:
        # DM1 (agent_echo) -> NOT settled; DM2 (live_new) & DM3 (messaging_manual) -> SETTLED!
        things = {t["thread"]: t for t in app.m_inbox_collect({})["things"]}
        self.assertFalse(things["DM1"].get("done"), "agent_echo MUST NOT settle DM1")
        self.assertEqual(things["DM2"].get("done"), "replied", "live_new own reply must settle DM2")
        self.assertEqual(things["DM3"].get("done"), "replied", "messaging_manual own reply must settle DM3")
        self.assertEqual(app.m_inbox_settle({"threads": ["DM1", "DM2", "DM3"]})["settled"], {
            "DM2": "replied",
            "DM3": "replied",
        })
        need_chats = [n["_chat"]["id"] for n in ChatsToday(app).needs()]
        self.assertIn("DM1", need_chats)
        self.assertNotIn("DM2", need_chats)
        self.assertNotIn("DM3", need_chats)

    # ------------------------------------------------------------------ 4. Recall verification None pause & True tombstone

    def test_controlled_auto_recall_check_none_pauses_and_true_stops_with_tombstone(self):
        b = _Phase2DBackend(policy=write_gate.CONTROLLED_AUTO_POLICY, strict_recall_check=True)
        app = self._app(b)
        now = time.time()
        app.store.upsert_chat(Chat(id="G_AUTO", kind="group", name="AutoGroup"))
        app.store.autoreply_set("G_AUTO", True)
        app.ingest([Message(
            id="req_1", chat_id="G_AUTO", position=10, sender_id="U200", sender_name="Bob",
            mine=False, type="TEXT", text="@Alice 请查一下接口状态", at=now - 5, at_me=True,
        )], live=True)

        run = {
            "id": "run_auto_1",
            "kind": "auto",
            "chat_id": "G_AUTO",
            "request_id": "req_1",
            "root_id": "",
            "thread_key": "req_1",
            "state": "running",
            "created": now - 4,
            "replies": 0,
            "guest": True,
        }
        app.store.run_put(run)

        # (a) message_gone() returns None -> conservatively pause reply, 0 outbound sends
        b.gone_result = None
        with self.assertRaises(RPCError) as ctx_none:
            app.agent._send(run, "agent:run_auto_1:final:1", "自动回复正文", "req_1", "", final=True)
        self.assertEqual(ctx_none.exception.code, "recall_unverified")
        self.assertEqual(len(b.send_calls), 0)
        self.assertIsNone(app.store.write_journal_get("agent:run_auto_1:final:1", 0))

        # (b) message_gone() returns True -> stop run, persist irreversible recall tombstone, clear original text, 0 sends
        b.gone_result = True
        with self.assertRaises(RPCError) as ctx_true:
            app.agent._send(run, "agent:run_auto_1:final:1", "自动回复正文", "req_1", "", final=True)
        self.assertEqual(ctx_true.exception.code, "request_recalled")
        self.assertEqual(len(b.send_calls), 0)
        tomb = app.store.is_tombstoned("U100", "G_AUTO", "req_1")
        self.assertIsNotNone(tomb)
        self.assertEqual(tomb["state"], "recalled")
        cleared = app.store.message("G_AUTO", "req_1")
        self.assertEqual(cleared["blocked"], 1)
        self.assertNotIn("接口状态", cleared["text"])

        # Subsequent catchup cannot resurrect recalled text
        app.ingest([Message(
            id="req_1", chat_id="G_AUTO", position=10, sender_id="U200", sender_name="Bob",
            mine=False, type="TEXT", text="被复活的旧原文", at=now - 5, at_me=True,
        )], live=False)
        self.assertNotIn("被复活的旧原文", app.store.message("G_AUTO", "req_1")["text"])

        # (c) Fresh non-recalled request (message_gone() returns False) -> succeeds via write_journal + deterministic client_id
        app.ingest([Message(
            id="req_2", chat_id="G_AUTO", position=11, sender_id="U200", sender_name="Bob",
            mine=False, type="TEXT", text="@Alice 第二个问题", at=now - 2, at_me=True,
        )], live=True)
        run2 = dict(run, id="run_auto_2", request_id="req_2", thread_key="req_2")
        app.store.run_put(run2)
        b.gone_result = False

        res = app.agent._send(run2, "agent:run_auto_2:final:1", "受控自动回复内容", "req_2", "", final=True)
        self.assertEqual(res["message_ref"], "srv_msg_1")
        self.assertEqual(len(b.send_calls), 1)
        expected_cid = deterministic_client_id("U100", "agent:run_auto_2:final:1", 0)
        self.assertEqual(b.send_calls[0]["kwargs"].get("client_id"), expected_cid)
        wj = app.store.write_journal_get("agent:run_auto_2:final:1", 0)
        self.assertEqual(wj["state"], "confirmed")
        self.assertEqual(wj["source"], "agent_auto")
        self.assertEqual(wj["client_id"], expected_cid)
        self.assertEqual(wj["result_message_id"], "srv_msg_1")

    # ------------------------------------------------------------------ 5. Four-dimension settle switches & legacy compatibility

    def test_four_dimension_settle_switches_core_matrix(self):
        b = _Phase2DBackend(policy=write_gate.CONFIRM_ONLY_2C_POLICY)  # all 4 settle dims default False
        app = self._app(b)
        now = time.time()
        app.store.upsert_chat(Chat(id="C_READ", kind="dm", name="D1", peer_id="U201"))
        app.store.upsert_chat(Chat(id="C_REPLY", kind="dm", name="D2", peer_id="U202"))
        app.store.upsert_chat(Chat(id="C_DONE", kind="dm", name="D3", peer_id="U203"))
        app.store.upsert_chat(Chat(id="C_REACT", kind="dm", name="D4", peer_id="U204"))

        app.ingest([
            Message(id="m_read", chat_id="C_READ", position=10, sender_id="U201", sender_name="D1",
                    mine=False, type="TEXT", text="请查收", at=now - 50),
            Message(id="m_reply_q", chat_id="C_REPLY", position=10, sender_id="U202", sender_name="D2",
                    mine=False, type="TEXT", text="确认一下？", at=now - 50),
            Message(id="m_reply_a", chat_id="C_REPLY", position=11, sender_id="U100", sender_name="Alice",
                    mine=True, type="TEXT", text="已确认", at=now - 40),
            Message(id="m_done", chat_id="C_DONE", position=10, sender_id="U203", sender_name="D3",
                    mine=False, type="TEXT", text="待完成任务", at=now - 50),
            Message(id="m_react", chat_id="C_REACT", position=10, sender_id="U204", sender_name="D4",
                    mine=False, type="TEXT", text="请点个赞确认", at=now - 50),
        ], live=True)

        # Pre-seed remote read_position, done_at, and reaction data
        app.store.note_read_states({"C_READ": {"read_position": 10}, "C_DONE": {"done_at": now - 10}}, "U100")
        b.read_state_map["C_READ"] = {"read_position": 10, "last_position": 10, "unreadable": False}
        b.done_state_map["C_DONE"] = now - 10
        b.reactions_map = _Reacted({"m_react": 0.0})  # timestamp-less initially!
        b.reactions_map.types["m_react"] = "THUMBSUP"

        # (0) All 4 dimensions OFF (default): ZERO automatic settlement across all 4 chats!
        self.assertEqual(app.m_inbox_settle({"threads": ["C_READ", "C_REPLY", "C_DONE", "C_REACT"]})["settled"], {})
        self.assertEqual(app._done_round(None), 0)
        self.assertEqual(len(ChatsToday(app).needs()), 4)
        # chats tool unread helper & unread_only=True MUST also respect disabled remote-read / done-mark switches
        self.assertEqual(toolmod._unread(app, [{"id": "C_READ"}, {"id": "C_DONE"}]), {})
        self.assertNotIn("飞书里未读", toolmod._chats(app, {}))
        self.assertIn("没有找到有未读消息的会话", toolmod._chats(app, {"unread_only": True}))

        # (1) Enable ONLY settle_remote_read=True -> ONLY C_READ settles
        b.set_settle(remote_read=True)
        self.assertEqual(
            app.m_inbox_settle({"threads": ["C_READ", "C_REPLY", "C_DONE", "C_REACT"]})["settled"],
            {"C_READ": "read"},
        )
        # With settle_remote_read=True, C_READ has 0 unread (covered by read_position=10) while C_DONE has 1 unread
        self.assertEqual(toolmod._unread(app, [{"id": "C_READ"}, {"id": "C_DONE"}]), {"C_READ": 0, "C_DONE": 1})
        self.assertIn("C_DONE", toolmod._chats(app, {"unread_only": True}))
        self.assertNotIn("C_READ", toolmod._chats(app, {"unread_only": True}))
        # Manual mark-unread vetoes remote read_position and resets stored position
        b.read_state_map["C_READ"] = {"marked_unread": True, "unreadable": False}
        self.assertEqual(app.m_inbox_settle({"threads": ["C_READ"]})["settled"], {})
        self.assertEqual(app.store.read_states(["C_READ"], "U100")["C_READ"]["read_position"], 0)

        # (2) Enable ONLY settle_own_reply=True -> ONLY C_REPLY (live_new) settles
        b.set_settle(own_reply=True)
        self.assertEqual(
            app.m_inbox_settle({"threads": ["C_READ", "C_REPLY", "C_DONE", "C_REACT"]})["settled"],
            {"C_REPLY": "replied"},
        )
        need_ids = {n["_chat"]["id"] for n in ChatsToday(app).needs()}
        self.assertNotIn("C_REPLY", need_ids)
        self.assertIn("C_DONE", need_ids)

        # (3) Enable ONLY settle_done_mark=True -> ONLY C_DONE settles (positive timestamp required)
        b.set_settle(done_mark=True)
        self.assertEqual(
            app.m_inbox_settle({"threads": ["C_READ", "C_REPLY", "C_DONE", "C_REACT"]})["settled"],
            {"C_DONE": "read"},
        )
        self.assertEqual(app._done_round(None), 1)
        self.assertNotIn("C_DONE", {n["_chat"]["id"] for n in ChatsToday(app).needs()})

        # Marked unread after done_at MUST atomically clear done_at=0.0 even when settle_remote_read=False!
        b.read_state_map["C_DONE"] = {"marked_unread": True, "unreadable": False}
        self.assertEqual(app.m_inbox_settle({"threads": ["C_DONE"]})["settled"], {})
        self.assertEqual(app.store.read_states(["C_DONE"], "U100")["C_DONE"]["done_at"], 0.0)
        self.assertEqual(app.store.read_states(["C_DONE"], "U100")["C_DONE"]["read_position"], 0)

        # (4) Enable ONLY settle_own_reaction=True ->
        #     (a) timestamp-less reaction (0.0) MUST BE REFUSED even with switch ON
        b.set_settle(own_reaction=True)
        self.assertEqual(app._done_round(None), 0)
        self.assertIn("C_REACT", {n["_chat"]["id"] for n in ChatsToday(app).needs()})
        self.assertEqual(app.store.owner_reactions(["C_REACT"]), {})

        #     (b) valid positive timestamp (>= message time) settles cleanly
        b.reactions_map = _Reacted({"m_react": now - 10})
        b.reactions_map.types["m_react"] = "THUMBSUP"
        self.assertEqual(app._done_round(None), 1)
        self.assertNotIn("C_REACT", {n["_chat"]["id"] for n in ChatsToday(app).needs()})
        self.assertEqual(app.store.owner_reactions(["C_REACT"]).get("C_REACT"), {"m_react": "THUMBSUP"})

    def test_uncertain_echo_without_client_id_matches_persisted_body_hash(self):
        b = _Phase2DBackend(policy=write_gate.CONTROLLED_AUTO_POLICY, settle_own_reply=True)
        b.send_behavior = lambda *_a: (_ for _ in ()).throw(RuntimeError("network timeout"))
        app = self._app(b)
        now = time.time()
        app.store.upsert_chat(Chat(id="G_AUTO", kind="group", name="AutoGroup"))
        app.store.upsert_chat(Chat(id="DM1", kind="dm", name="Bob", peer_id="U200"))
        app.store.autoreply_set("G_AUTO", True)

        bang_claims = []
        app.agent._claim = lambda *a, **kw: bang_claims.append((a, kw))

        app.ingest([Message(id="dm_q", chat_id="DM1", position=1, sender_id="U200", sender_name="Bob",
                            mine=False, type="TEXT", text="请确认？", at=now - 20)], live=True)

        # Agent sends a message whose HTTP response times out -> write_journal turns 'uncertain' while preserving _body_hash
        run = {
            "id": "r_no_cid", "kind": "auto", "chat_id": "G_AUTO", "request_id": "req_0",
            "root_id": "", "thread_key": "req_0", "state": "running", "created": now - 5,
            "replies": 0, "guest": True,
        }
        app.store.run_put(run)
        app.ingest([Message(id="req_0", chat_id="G_AUTO", position=1, sender_id="U200", sender_name="Bob",
                            mine=False, type="TEXT", text="@Alice 查下状态", at=now - 6, at_me=True)], live=True)
        b.gone_result = False
        with self.assertRaises(RPCError) as ctx_unc:
            app.agent._send(run, "agent:r_no_cid:final:1", "！这是一条超时丢了 client_id 的自动发出", "req_0", "", final=True)
        self.assertEqual(ctx_unc.exception.code, "uncertain")
        wj = app.store.write_journal_get("agent:r_no_cid:final:1", 0)
        self.assertEqual(wj["state"], "uncertain")
        self.assertTrue(wj["body_hash"])
        self.assertNotIn("_body_hash", wj["result"])

        # Same chat receives a client_id-less echo of that exact body (even with extra whitespace) -> unconfirmed, 0 trigger!
        app.ingest([Message(
            id="srv_no_cid_echo", chat_id="G_AUTO", position=2, sender_id="U100", sender_name="Alice",
            mine=True, type="TEXT", text="！这是一条超时丢了  client_id 的自动发出 ", at=now - 1, client_id="",
        )], live=True)
        self.assertEqual(bang_claims, [], "client_id-less uncertain echo MUST NOT self-trigger '！'")
        self.assertEqual(app.store.message_origin_get("U100", "G_AUTO", "srv_no_cid_echo")["first_origin"], "unconfirmed")

        # Also verify in DM1: an uncertain tool write with matching body_hash does NOT settle Inbox,
        # while a genuinely different phone reply in DM1 DOES settle as live_new!
        app.store.write_journal_claim(
            "tool:dm1:unc", 0,
            account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="tool", chat_id="DM1", body_text="自动待确认回复",
        )
        app.store.write_journal_finish("tool:dm1:unc", 0, "uncertain", error_code="TIMEOUT")
        app.ingest([Message(
            id="dm_unc_echo", chat_id="DM1", position=2, sender_id="U100", sender_name="Alice",
            mine=True, type="TEXT", text="自动待确认回复", at=now - 2, client_id="",
        )], live=True)
        self.assertEqual(app.store.message_origin_get("U100", "DM1", "dm_unc_echo")["first_origin"], "unconfirmed")
        self.assertEqual(app.m_inbox_settle({"threads": ["DM1"]})["settled"], {})

        # A distinct genuine mobile reply in DM1 still classifies as live_new and settles cleanly
        app.ingest([Message(
            id="dm_phone_real", chat_id="DM1", position=3, sender_id="U100", sender_name="Alice",
            mine=True, type="TEXT", text="我用手机回你：已确认", at=now - 1, client_id="",
        )], live=True)
        self.assertEqual(app.store.message_origin_get("U100", "DM1", "dm_phone_real")["first_origin"], "live_new")
        self.assertEqual(app.m_inbox_settle({"threads": ["DM1"]})["settled"], {"DM1": "replied"})

    def test_wechat_style_legacy_backend_done_marks_do_not_settle_inbox(self):
        """Regression test for P1 #2: WeChat has Platform.read_states=False and Backend.done_marks=True.
        Its done_marks must continue to settle ChatsToday.service_done ONLY and NEVER write read_states
        or settle Inbox / snapshot.get."""
        wc = _LegacyBackend()
        wc.backend_id = "wechat"
        wc.read_states = False
        wc.done_marks = True

        sub = tempfile.mkdtemp(dir=self.tmp)
        plat = Platform(
            extension_id="openmate-wechat",
            connector_id="matewechat",
            name="微信",
            manifest_path=os.path.join(ROOT, "extensions", "openmate-wechat", "persona-extension.json"),
            make_backend=lambda cfg, d: wc,
            read_states=False,
            owner_response=False,
            self_mention=False,
            inbox_topics=False,
        )
        app = ConnectorApp(plat, timing=Timing(agent_fresh=600.0, inbox_window=86400.0))
        app.data_dir = sub
        app.peer = _NullPeer()
        app.backend = wc
        app.store = Store(os.path.join(sub, "store.sqlite"))
        app.store.meta_set("account_id", "WX1")
        app.account = Account(id="WX1", name="WeChatUser")
        app._owner = "WX1"
        app.creds = "present"
        app.link = "up"
        app.people = People(app)
        self.apps.append(app)

        now = time.time()
        app.store.upsert_chat(Chat(id="WDM1", kind="dm", name="Friend", peer_id="WX2"))
        app.ingest([Message(
            id="wm1", chat_id="WDM1", position=1, sender_id="WX2", sender_name="Friend",
            mine=False, type="TEXT", text="在不在？", at=now - 30,
        )], live=True)

        wc.done_state_map["WDM1"] = now - 5
        # _done_round still marks ChatsToday.needs() done via service_done...
        self.assertEqual(app._done_round(None), 1)
        self.assertEqual(ChatsToday(app).needs(), [])
        # ...but MUST NOT write read_states or settle Inbox / snapshot!
        self.assertEqual(app.store.read_states(["WDM1"], "WX1"), {})
        things = {t["thread"]: t for t in app.m_inbox_collect({})["things"]}
        self.assertFalse(things["WDM1"].get("done"))
        self.assertEqual(app.m_inbox_settle({"threads": ["WDM1"]})["settled"], {})
        snap = app.m_snapshot_get({})
        self.assertEqual(len(snap["chats"]["at_me"]), 1)

        # Even if a stale done_at row existed in read_states, Platform.read_states=False still ignores it
        app.store.note_read_states({"WDM1": {"done_at": now - 1}}, "WX1")
        things2 = {t["thread"]: t for t in app.m_inbox_collect({})["things"]}
        self.assertFalse(things2["WDM1"].get("done"))
        self.assertEqual(app.m_inbox_settle({"threads": ["WDM1"]})["settled"], {})

    def test_legacy_backend_settle_behavior_unchanged(self):
        legacy = _LegacyBackend()
        app = self._app(legacy)
        now = time.time()
        app.store.upsert_chat(Chat(id="DM1", kind="dm", name="Bob", peer_id="U200"))
        app.ingest([
            Message(id="m1", chat_id="DM1", position=1, sender_id="U200", sender_name="Bob",
                    mine=False, type="TEXT", text="你好", at=now - 20),
            Message(id="m2", chat_id="DM1", position=2, sender_id="U100", sender_name="Alice",
                    mine=True, type="TEXT", text="你好呀", at=now - 10),
        ], live=True)
        # Legacy backend still automatically notes read_position from own main-stream message and settles as replied
        self.assertEqual(app.store.read_states(["DM1"], "U100")["DM1"]["read_position"], 2)
        self.assertEqual(app.m_inbox_settle({"threads": ["DM1"]})["settled"], {"DM1": "replied"})
        self.assertEqual(ChatsToday(app).needs(), [])

    # ------------------------------------------------------------------ 6. Three-tier modes, allowlist & confirm scope

    def test_three_tier_modes_autoreply_allowlist_and_cross_scope_card_rejection(self):
        b = _Phase2DBackend(policy=write_gate.READ_ONLY_POLICY, readonly=True)
        app = self._app(b)
        now = time.time()
        app.store.upsert_chat(Chat(id="G_ALLOW", kind="group", name="Allow"))
        app.store.upsert_chat(Chat(id="G_DENY", kind="group", name="Deny"))
        app.store.autoreply_set("G_ALLOW", True)

        # Tier 1: read_only -> all writes & describe rejected
        with self.assertRaises(RPCError) as ctx_ro:
            toolmod.describe(app, {"name": "matefeishu_send", "args": {"chat": "G_ALLOW", "text": "hi"}})
        self.assertEqual(ctx_ro.exception.code, "read_only")
        with self.assertRaises(SendRejected):
            app.send_as_user("G_ALLOW", "hi", source="agent_auto")

        # Tier 2: confirm_only -> tool describe/do works with confirm scope, auto_reply forced draft_only, implicit blocked
        b._policy = write_gate.CONFIRM_ONLY_2C_POLICY
        b.readonly_mode = False
        self.assertFalse(write_gate.allows_auto_reply_direct(app))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "react"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "edit"))
        with self.assertRaises(SendRejected):
            app.send_as_user("G_ALLOW", "auto", source="agent_auto")

        # Describe a card under confirm_only (backend_gen=1)
        toolmod.describe(app, {"name": "matefeishu_send", "args": {"chat": "G_ALLOW", "text": "confirmed msg"}})

        # Tier 3: controlled_auto -> allowlisted group permitted, non-allowlisted group REJECTED
        b._policy = write_gate.CONTROLLED_AUTO_POLICY
        self.assertTrue(write_gate.allows_auto_reply_chat(app, "G_ALLOW"))
        self.assertFalse(write_gate.allows_auto_reply_chat(app, "G_DENY"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "react"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "edit"))
        self.assertFalse(write_gate.allows_channel_write(app, "send_text"))
        self.assertFalse(write_gate.allows_doc_auto_reply(app))

        # Non-allowlisted group rejected by write_gate (0 sends)
        with self.assertRaises(SendRejected) as ctx_deny:
            app.send_as_user("G_DENY", "unauthorized auto", source="agent_auto")
        self.assertEqual(ctx_deny.exception.code, "AUTOREPLY_CHAT_NOT_ALLOWED")
        self.assertEqual(len(b.send_calls), 0)

        # Allowlisted group passes through write_gate + write_guard (to_chat=True still rejected)
        with self.assertRaises(SendRejected) as ctx_tc:
            app.send_as_user("G_ALLOW", "bad to_chat", root="r1", to_chat=True, source="agent_auto")
        self.assertEqual(ctx_tc.exception.code, "TO_CHAT_UNSUPPORTED")
        self.assertEqual(len(b.send_calls), 0)

        mid = app.send_as_user("G_ALLOW", "allowed auto reply", source="agent_auto")
        self.assertEqual(mid, "srv_msg_1")

        # In controlled_auto, unconfirmed tool calls without user confirmation are STILL rejected
        with self.assertRaises(SendRejected):
            write_gate.WriteGate.check_execute(
                app, op_kinds="send_text", source="tool", has_user_confirmation=False, verify_scope=False
            )

        # Cross-account / cross-backend / cross-gen old confirm card MUST STILL be rejected in controlled_auto!
        app.store.meta_set("backend_gen", "2")
        with self.assertRaises(RPCError) as ctx_gen:
            toolmod.do(app, {"name": "matefeishu_send", "args": {"chat": "G_ALLOW", "text": "confirmed msg"},
                             "request_id": "req_old_card_1"})
        self.assertEqual(ctx_gen.exception.code, "confirm_scope_mismatch")

        # Describe fresh card on backend_gen=2, then change account -> rejected
        toolmod.describe(app, {"name": "matefeishu_send", "args": {"chat": "G_ALLOW", "text": "acct scoped"}})
        app.account = Account(id="U999", name="Mallory")
        app._owner = "U999"
        app.store.meta_set("account_id", "U999")
        with self.assertRaises(RPCError) as ctx_acct:
            toolmod.do(app, {"name": "matefeishu_send", "args": {"chat": "G_ALLOW", "text": "acct scoped"},
                             "request_id": "req_old_card_2"})
        self.assertEqual(ctx_acct.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(b.send_calls), 1)


if __name__ == "__main__":
    unittest.main()
