"""Core Phase 2A safety tests: four-tuple account lock (zero wipe on mismatch), per-backend credential vault
and bidirectional rollback, three-chain reconcile without swallowed history errors, message_origins (no 1->0 flip),
irreversible recall tombstones, disabled read auto-settle, fail-closed mute archive gate, and switch freeze."""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from openmate_core.app import ConnectorApp
from openmate_core.backend import (
    Account,
    Backend,
    BackendError,
    Chat,
    DocMention,
    IdentityProof,
    Media,
    Message,
    Person,
    RecentChatsPage,
    RestoreReady,
    SendRejected,
)
from openmate_core.platform import Platform, Timing
from openmate_core.store import Store
from openmate_core.wire import RPCError


class _StubPeer:
    """In-memory hub peer recording connector.secrets.* calls."""

    def __init__(self, initial_raw=None):
        self.saved = None
        if initial_raw is not None:
            self.saved = base64.b64encode(json.dumps(initial_raw).encode("utf-8")).decode("ascii")
        self.calls = []

    def call(self, method, params, timeout=None):
        self.calls.append((method, dict(params or {})))
        if method == "connector.secrets.load":
            return {"data": self.saved} if self.saved else {}
        if method == "connector.secrets.save":
            self.saved = params.get("data")
            return {}
        if method == "connector.secrets.delete":
            self.saved = None
            return {}
        return {}

    def notify(self, method, params=None):
        self.calls.append(("notify:" + method, dict(params or {})))

    def decoded_secret(self):
        if not self.saved:
            return None
        return json.loads(base64.b64decode(self.saved).decode("utf-8"))


class _FakeExternalBackend(Backend):
    backend_id = "external"
    forbids_account_switch = True
    readonly_mode = True
    signs_in_elsewhere = True
    feed_positions = False
    reconcile_provider = True
    strict_origin = True
    strict_recall_check = True
    read_states = False
    read_states_enabled = False
    done_marks = False
    auto_settle_by_own_msg = False
    has_mute = True
    archive_mute_fail_closed = True
    reports_recalls = True
    doc_auto_reply_supported = False

    def __init__(self):
        self.proof = IdentityProof(
            user_id="U100", tenant_id="T100", account_slot="primary",
            session_user_id="U100", bootstrapped=True, display_name="Alice",
        )
        self.chats = []
        self.history_pages = {}
        self.thread_pages = {}
        self.details = {}
        self.mute_map = {}
        self.logout_calls = 0
        self.gone_result = None

    def verify_identity(self, *, for_write: bool = False):
        return self.proof

    def login_start(self):
        raise BackendError("no qr", "config")

    def login_poll(self, state: str) -> str:
        return "expired"

    def login_finish(self, state: str):
        raise BackendError("no qr", "config")

    def login_direct(self):
        from openmate_core.backend import LoginDone

        return LoginDone(
            credentials={"account_id": self.proof.user_id, "tenant_id": self.proof.tenant_id,
                         "hub_slot": self.proof.account_slot},
            account=Account(self.proof.user_id, self.proof.display_name),
        )

    def prepare_restore(self, credentials):
        acct = Account(self.proof.user_id, self.proof.display_name)
        return RestoreReady(acct, proof=self.proof)

    def restore(self, credentials):
        return Account(self.proof.user_id, self.proof.display_name)

    def logout(self):
        self.logout_calls += 1

    def listen(self, on_message, on_link, stop):
        on_link("up", "")
        stop.wait(5)

    def history(self, chat_id, before_position=None, limit=50):
        return []

    def history_page(self, chat_id, *, before_position=None, around_position=None, tail=False, limit=100):
        pages = self.history_pages.get(chat_id, [])
        if callable(pages):
            return pages(before_position=before_position, tail=tail, limit=limit)
        if not pages:
            return {"items": [], "sync_state": "ready", "has_older": False}
        if before_position is None:
            return pages[0]
        for p in pages[1:]:
            if p.get("items") and max(m.position for m in p["items"]) < before_position:
                return p
        return {"items": [], "sync_state": "ready", "has_older": False}

    def thread_history_page(self, chat_id, root_id, *, before_thread_position=None, limit=100):
        return self.thread_pages.get((chat_id, root_id), {"root": None, "items": [], "has_older": False})

    def message_detail(self, chat_id, message_id):
        return self.details.get((chat_id, message_id))

    def message_gone(self, chat_id, message_id):
        return self.gone_result

    def recent_chats(self, limit):
        return list(self.chats)[:limit]

    def recent_chats_page(self, limit, cursor=None):
        return RecentChatsPage(chats=list(self.chats)[:limit], cursor=None, card_types={"chat": len(self.chats)})

    def search(self, query, limit=20):
        return []

    def chat_info(self, chat_id):
        for c in self.chats:
            if c.id == chat_id:
                return c
        return Chat(id=chat_id, kind="group", name="Group", muted=False, muted_known=True)

    def chat_mute(self, chat_id):
        return self.mute_map.get(chat_id, None)

    def user_name(self, user_id, chat_id=None):
        return "User-" + user_id

    def media(self, ref, max_bytes):
        return "image/png", b"png"

    def send(self, chat_id, text, reply_to=None, root=None, to_chat=False, **kw):
        raise SendRejected("readonly", status=403)

    def create_chat(self, user_id):
        raise SendRejected("readonly", status=403)


class _FakeLegacyBackend(_FakeExternalBackend):
    backend_id = "larkagentx"
    forbids_account_switch = False
    readonly_mode = False
    strict_origin = False
    read_states_enabled = None
    auto_settle_by_own_msg = True
    archive_mute_fail_closed = False


def _make_app(tmp_dir, backend, peer=None, *, read_states=True, archive_mutes=True):
    manifest = os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json")
    plat = Platform(
        extension_id="openmate-feishu",
        connector_id="matefeishu",
        name="飞书",
        manifest_path=manifest,
        make_backend=lambda cfg, d: backend,
        read_states=read_states,
        archive_mutes=archive_mutes,
        message_retention=True,
    )
    app = ConnectorApp(plat, timing=Timing(warm_pages=False, tail_sweep=0, done_check=3600), env={})
    app.peer = peer if peer is not None else _StubPeer()
    app.data_dir = tmp_dir
    app.store = Store(os.path.join(tmp_dir, "openmate.db"))
    app.backend = backend
    app.account = Account("U100", "Alice")
    app._owner = "U100"
    app.creds = "present"
    app.link = "up"
    return app


class CoreExternalSafetyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om-core-2a-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_account_lock_forbids_wipe_on_mismatch(self):
        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        app.store.upsert_chat(Chat(id="C1", kind="group", name="Prod Group"))
        app.store.add_messages([Message(id="M1", chat_id="C1", position=1, text="keep me", at=1000.0)],
                               from_history=False, strict_origin=True, account_id="U100")
        app.store.account_lock_set("external", "U100", "U100", hub_slot="primary", remote_tenant_id="T100")

        wiped = []
        orig_wipe = app.store.wipe_account_data

        def track_wipe(*a, **kw):
            wiped.append((a, kw))
            return orig_wipe(*a, **kw)

        app.store.wipe_account_data = track_wipe

        # Wrong user_id -> raises BackendError, zero wipe, data untouched
        with self.assertRaises(BackendError) as ctx:
            app._bind_account(Account("U999", "Other"))
        self.assertEqual(ctx.exception.kind, "config")
        self.assertEqual(len(wiped), 0)
        self.assertIsNotNone(app.store.message("C1", "M1"))

        # Wrong tenant_id on verify_identity -> rejected before takeover
        backend.proof = IdentityProof(
            user_id="U100", tenant_id="T999", account_slot="primary",
            session_user_id="U100", bootstrapped=True, display_name="Alice",
        )
        with self.assertRaises(BackendError) as ctx2:
            app._verify_external_identity(Account("U100", "Alice"))
        self.assertEqual(ctx2.exception.kind, "config")
        self.assertEqual(len(wiped), 0)

        # Wrong account_slot -> rejected
        backend.proof = IdentityProof(
            user_id="U100", tenant_id="T100", account_slot="slot2",
            session_user_id="U100", bootstrapped=True, display_name="Alice",
        )
        with self.assertRaises(BackendError):
            app._verify_external_identity(Account("U100", "Alice"))

        # Unbootstrapped -> rejected with unreachable (backoff, no wipe)
        backend.proof = IdentityProof(
            user_id="U100", tenant_id="T100", account_slot="primary",
            session_user_id="U100", bootstrapped=False, display_name="Alice",
        )
        with self.assertRaises(BackendError) as ctx3:
            app._verify_external_identity(Account("U100", "Alice"))
        self.assertEqual(ctx3.exception.kind, "unreachable")

        # session_user_id != user_id lag window -> rejected
        backend.proof = IdentityProof(
            user_id="U100", tenant_id="T100", account_slot="primary",
            session_user_id="U200", bootstrapped=True, display_name="Alice",
        )
        with self.assertRaises(BackendError):
            app._verify_external_identity(Account("U100", "Alice"))

        # Store-level hard guard also refuses wipe when forbid_wipe=True
        with self.assertRaises(RuntimeError):
            orig_wipe("U999", forbid_wipe=True)
        self.assertIsNotNone(app.store.message("C1", "M1"))

    def test_credential_vault_roundtrip_and_local_logout_preserves_legacy(self):
        legacy_creds = {"cookies": {"session": "secret_cookie"}, "user_id": "U100", "region": "feishu", "csrf_token": "abc"}
        peer = _StubPeer(initial_raw=legacy_creds)

        # 1. Switch to external: loading legacy bare creds seals them under backends["larkagentx"]
        ext_backend = _FakeExternalBackend()
        app_ext = _make_app(self.tmp, ext_backend, peer=peer)
        self.addCleanup(app_ext.store.close)
        loaded_ext = app_ext._load_credentials()
        self.assertIsNone(loaded_ext)
        self.assertEqual(app_ext._cred_vault["backends"]["larkagentx"], legacy_creds)

        # 2. Save external creds -> v2 vault holds BOTH buckets intact
        ext_creds = {"account_id": "U100", "tenant_id": "T100", "hub_slot": "primary"}
        app_ext._save_credentials(ext_creds)
        raw_vault = peer.decoded_secret()
        self.assertEqual(raw_vault["_vault_version"], 2)
        self.assertEqual(raw_vault["backends"]["larkagentx"], legacy_creds)
        self.assertEqual(raw_vault["backends"]["external"], ext_creds)

        # 3. Logout in external mode -> clears only external bucket, preserves larkagentx, no secrets.delete!
        app_ext.m_logout({})
        self.assertEqual(ext_backend.logout_calls, 1)
        delete_calls = [c for c in peer.calls if c[0] == "connector.secrets.delete"]
        self.assertEqual(len(delete_calls), 0)
        vault_after = peer.decoded_secret()
        self.assertNotIn("external", vault_after["backends"])
        self.assertEqual(vault_after["backends"]["larkagentx"], legacy_creds)

        # 4. Rollback to LarkAgentX -> retrieves original legacy credentials untouched (no QR rescan)
        leg_backend = _FakeLegacyBackend()
        app_leg = _make_app(self.tmp, leg_backend, peer=peer)
        self.addCleanup(app_leg.store.close)
        restored_legacy = app_leg._load_credentials()
        self.assertEqual(restored_legacy, legacy_creds)

    def test_strict_origin_forbids_from_history_flip_and_keeps_recall_tombstone(self):
        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")

        triggered = []

        class _SpyAgent:
            def on_message(self, row, epoch=None):
                triggered.append(row["id"])

            def on_recalled(self, cid, mid, epoch):
                pass

        app.agent = _SpyAgent()

        # 1. History backfill arrives first with a ! command, long enough ago to be no news (agent_fresh)
        m_hist = Message(id="M10", chat_id="C1", position=10, sender_id="U100", mine=True, text="！执行指令",
                         at=time.time() - app.timing.agent_fresh - 60)
        app.ingest([m_hist], live=False)
        orig = app.store.message_origin_get("U100", "C1", "M10")
        self.assertEqual(orig["first_origin"], "history_backfill")
        self.assertEqual(triggered, [])

        # 2. Late live delivery for same M10 -> MUST NOT flip from_history 1->0 or trigger agent!
        new_live = app.ingest([m_hist], live=True)
        self.assertEqual(new_live, [])
        self.assertEqual(triggered, [])
        row = app.store.message("C1", "M10")
        self.assertTrue(row["from_history"])

        # 3. Local placeholder is never written to messages table
        m_local = Message(id="local:temp-1", chat_id="C1", position=11, text="draft", is_local_placeholder=True)
        app.ingest([m_local], live=True)
        self.assertIsNone(app.store.message("C1", "local:temp-1"))

        # 4. Recall tombstone is irreversible: subsequent history backfill cannot restore text or media
        m_sec = Message(id="M20", chat_id="C1", position=20, sender_id="U2", text="敏感原文",
                        media=[Media(kind="image", ref="ext1:image:C1:M20:k1")], at=time.time())
        app.ingest([m_sec], live=False)
        app.store.mark_tombstone("U100", "C1", "M20", state="recalled", reason="live")
        row_recalled = app.store.message("C1", "M20")
        self.assertEqual(row_recalled["text"], "[这条消息已撤回]")
        self.assertEqual(row_recalled["media"], [])
        self.assertTrue(row_recalled["blocked"])

        # Re-ingest original un-recalled message via backfill -> MUST NOT restore!
        app.ingest([m_sec], live=False)
        row_after = app.store.message("C1", "M20")
        self.assertEqual(row_after["text"], "[这条消息已撤回]")
        self.assertEqual(row_after["media"], [])
        self.assertTrue(row_after["blocked"])

    def test_three_chain_reconcile_and_no_swallowed_errors(self):
        backend = _FakeExternalBackend()
        now = time.time()
        backend.chats = [Chat(id="C1", kind="group", name="Dev", muted=False, muted_known=True)]
        backend.history_pages["C1"] = [{
            "items": [
                Message(id="M1", chat_id="C1", position=101, text="root msg", at=now - 120),
                Message(id="M2", chat_id="C1", position=102, text="second msg", at=now - 60),
            ],
            "sync_state": "ready",
            "has_older": False,
        }]
        backend.thread_pages[("C1", "M1")] = {
            "root": Message(id="M1", chat_id="C1", position=101, text="root msg", at=now - 120),
            "items": [
                Message(id="MR1", chat_id="C1", position=-1, root_id="M1", thread_id="M1",
                        thread_position=3, text="thread reply", at=now - 30),
            ],
            "has_older": False,
        }
        backend.details[("C1", "M2")] = Message(
            id="M2", chat_id="C1", position=102, text="[这条消息已撤回]", type="SYSTEM",
            at=now - 60, blocked=True, security_state="recalled",
        )
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        backend.active_thread_targets = lambda: [("C1", "M1")]

        stats = app.reconcile_now(include_audit=True)
        self.assertEqual(stats["chats"], 1)
        self.assertEqual(stats["threads"], 1)
        self.assertEqual(stats["recalled"], 1)

        # Verify backend-namespaced sync watermarks
        main_wm = app.store.sync_state_get("external", "U100", "chat_main", "C1")
        self.assertEqual(main_wm["watermark_pos"], 102)
        thread_wm = app.store.sync_state_get("external", "U100", "chat_thread", "C1:M1")
        self.assertEqual(thread_wm["watermark_pos"], 3)
        audit_wm = app.store.sync_state_get("external", "U100", "audit", "global")
        self.assertIsNotNone(audit_wm)
        # Audit recalled M2 into tombstone
        self.assertTrue(app.store.message("C1", "M2")["blocked"])
        self.assertEqual(app.store.message("C1", "M2")["text"], "[这条消息已撤回]")

        # sync_state != 'ready' must NOT advance watermark
        backend.history_pages["C1"] = [{
            "items": [Message(id="M3", chat_id="C1", position=105, text="partial", at=now - 10)],
            "sync_state": "partial",
            "has_older": True,
        }]
        app.reconcile_now(include_audit=False)
        main_wm_partial = app.store.sync_state_get("external", "U100", "chat_main", "C1")
        self.assertEqual(main_wm_partial["watermark_pos"], 102)
        self.assertTrue(main_wm_partial["cursor"].get("owed"))

        # DB error during ingest_checked must propagate (never swallowed) and watermark must not advance
        orig_add = app.store.add_messages

        def boom(*a, **kw):
            raise sqlite3.OperationalError("database is locked")

        app.store.add_messages = boom
        try:
            with self.assertRaises(sqlite3.OperationalError):
                app.ingest_checked([Message(id="M4", chat_id="C1", position=110, text="x", at=now)])
            self.assertEqual(app.store.sync_state_get("external", "U100", "chat_main", "C1")["watermark_pos"], 102)
        finally:
            app.store.add_messages = orig_add

    def test_a_thread_that_failed_is_read_again_though_others_are_more_recent(self):
        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        now = time.time()

        def reply(root, at):
            return Message(id="R" + root, chat_id="C1", position=-3, root_id=root, thread_id=root, thread_position=1,
                           text="r", at=at)

        def owe(root, at):
            app.store.sync_state_set("external", "U100", "chat_thread", "C1:" + root,
                                     cursor={"owed": True, "reason": "fetch_failed"}, now=at)
        roots = ["N%d" % i for i in range(3)] + ["OLD", "QUIET"]
        app.store.add_messages([reply(r, now - 60 - i) for i, r in enumerate(roots[:3])]
                               + [reply("OLD", now - 86400), reply("QUIET", now - 9 * 86400)], from_history=True)
        owe("OLD", now - 80000)
        owe("QUIET", now - 90000)
        asked = []
        failing = {"OLD"}

        def page(chat_id, root_id, *, before_thread_position=None, limit=100):
            asked.append(root_id)
            if root_id in failing:
                raise BackendError("not there", "not_found")
            return {"root": None, "items": [reply(root_id, now - 60)], "has_older": False}
        backend.thread_history_page = page

        app.reconcile_now(include_audit=False, thread_limit=2)
        self.assertEqual(asked, ["OLD", "N0", "N1"])  # beside the most recent ones, and not in their place
        self.assertTrue(app.store.sync_state_get("external", "U100", "chat_thread", "C1:OLD")["cursor"]["owed"])
        failing.clear()
        asked.clear()
        app.reconcile_now(include_audit=False, thread_limit=2)
        self.assertEqual(asked[0], "OLD")
        self.assertFalse(app.store.sync_state_get("external", "U100", "chat_thread", "C1:OLD")["cursor"]["owed"])
        asked.clear()
        app.reconcile_now(include_audit=False, thread_limit=2)
        self.assertNotIn("OLD", asked)  # (nor the one quiet for more than a week, ever)
        self.assertNotIn("QUIET", asked)

    def test_the_threads_that_failed_take_turns(self):
        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        now = time.time()
        roots = ["T%d" % i for i in range(12)]
        app.store.add_messages([Message(id="R" + r, chat_id="C:1", position=-3, root_id=r, text="r", at=now - 3600)
                                for r in roots]
                               + [Message(id="RNEW", chat_id="C:1", position=-3, root_id="NEW", text="r", at=now)],
                               from_history=True)
        for i, r in enumerate(roots):  # T11 waits longest; T0 was only read as far as a round goes
            app.store.sync_state_set("external", "U100", "chat_thread", "C:1:" + r, now=now - 100 - i,
                                     cursor={"owed": True, "reason": "fetch_failed" if i else "incomplete"})
        asked = []

        def page(chat_id, root_id, *, before_thread_position=None, limit=100):
            asked.append((chat_id, root_id))
            raise BackendError("down", "unreachable")
        backend.thread_history_page = page
        backend.active_thread_targets = lambda: [("C:1", "QUIET")]

        app.reconcile_now(include_audit=False, thread_limit=1)  # (ten of them, and the one place of the others)
        self.assertEqual(asked, [("C:1", "T%d" % i) for i in range(11, 1, -1)] + [("C:1", "NEW")])
        asked.clear()
        app.reconcile_now(include_audit=False, thread_limit=1)
        self.assertEqual(asked[0], ("C:1", "T1"))
        self.assertNotIn(("C:1", "T0"), asked)
        self.assertEqual(app.store.owed_threads("external", "U200", now - 7200), [])

    def test_external_disables_own_msg_read_state_and_auto_settle(self):
        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend, read_states=True)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        app.store.upsert_chat(Chat(id="C1", kind="group", name="G"))
        app.ingest([Message(id="M1", chat_id="C1", position=10, sender_id="U100", mine=True, text="hi", at=time.time())],
                   live=True)
        # External backend disables auto_settle_by_own_msg and read_states_enabled -> zero rows in read_states
        self.assertEqual(app.store.read_states(["C1"], "U100"), {})
        self.assertFalse(app._read_states_active())

    def test_archive_mute_fail_closed_blocks_ordinary_group_when_unknown(self):
        backend = _FakeExternalBackend()
        backend.chats = [Chat(id="G_UNK", kind="group", name="UnknownMute", muted=False, muted_known=False)]
        backend.mute_map = {"G_UNK": None}  # muted_known=False -> chat_mute returns None
        app = _make_app(self.tmp, backend, archive_mutes=True)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        app.store.upsert_chat(backend.chats[0])
        app.store.add_messages([Message(id="M1", chat_id="G_UNK", position=1, text="hello group", at=time.time())],
                               from_history=False)

        res = app.m_archive_changes({"cursor": "0", "limit": 10})
        # Blocked in waiting -> zero batches emitted for unknown-mute group
        self.assertEqual(res["batches"], [])

        # Even if has_mute flips to False, archive_mute_fail_closed still blocks!
        backend.has_mute = False
        res2 = app.m_archive_changes({"cursor": "0", "limit": 10})
        self.assertEqual(res2["batches"], [])

        # Once muted_known becomes True and muted=False, group is allowed through
        backend.has_mute = True
        backend.mute_map = {"G_UNK": False}
        app.store.set_mute("G_UNK", "normal", "U100")
        res3 = app.m_archive_changes({"cursor": "0", "limit": 10})
        self.assertEqual(len(res3["batches"]), 1)
        self.assertIs(res3["batches"][0]["chat"]["muted"], False)

    def test_switch_freeze_readonly_and_strict_recall_check(self):
        from openmate_core.agent import AgentRunner

        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")

        # Readonly blocks send_as_user and send_image_as_user
        with self.assertRaises(SendRejected):
            app.send_as_user("C1", "hello")
        with self.assertRaises(SendRejected):
            app.send_image_as_user("C1", "/tmp/x.png")

        # Switch freeze blocks writes even if readonly_mode were False
        backend.readonly_mode = False
        gen = app.begin_backend_switch()
        self.assertEqual(gen, 1)
        with self.assertRaises(SendRejected):
            app.send_as_user("C1", "during switch")
        app.finish_backend_switch()

        # Agent strict_recall_check: message_gone() returning None pauses reply
        backend.readonly_mode = True
        backend.gone_result = None
        agent = AgentRunner(app)
        with self.assertRaises(RPCError) as ctx:
            agent._check_final_request("C1", "M1", app.account_epoch())
        self.assertEqual(ctx.exception.code, "recall_unverified")

        # Doc auto-reply disabled when doc_auto_reply_supported is False
        agent.enabled = True
        agent.auto_docs = True
        agent.on_doc_mention(DocMention(id="D1", doc_url="https://feishu.cn/docx/abc", text="@me"), app.account_epoch())
        self.assertTrue(app.store.seen_add("doc:D1"), "doc mention must be ignored before claiming seen")

    def test_codex_review_regressions_tombstone_proof_logout_watermarks_and_mutes(self):
        # 1. DLP & restricted tombstones MUST NOT be overwritten by later normal message text
        backend = _FakeExternalBackend()
        app = _make_app(self.tmp, backend)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "U100")
        app.ingest([Message(id="MDLP", chat_id="C1", position=1, text="secret", security_state="dlp_blocked", blocked=True)],
                   live=False)
        app.ingest([Message(id="MDLP", chat_id="C1", position=1, text="leaked normal text", security_state="normal")],
                   live=False)
        self.assertEqual(app.store.message("C1", "MDLP")["text"], "[飞书的安全策略拦下了这条消息，内容看不到]")

        # 2. Missing tenant_id / account_slot rejected when lock holds non-empty values
        app.store.account_lock_set("external", "U100", "U100", hub_slot="primary", remote_tenant_id="T100")
        backend.proof = IdentityProof(user_id="U100", tenant_id="", account_slot="primary", bootstrapped=True)
        with self.assertRaises(BackendError):
            app._verify_external_identity(Account("U100", "Alice"))
        backend.proof = IdentityProof(user_id="U100", tenant_id="T100", account_slot="", bootstrapped=True)
        with self.assertRaises(BackendError):
            app._verify_external_identity(Account("U100", "Alice"))

        # 3. Direct login preserves verified proof into account_locks (tenant_id + slot + session_fingerprint)
        tmp2 = tempfile.mkdtemp(prefix="om-core-2a-login-")
        self.addCleanup(shutil.rmtree, tmp2, True)
        b2 = _FakeExternalBackend()
        b2.proof = IdentityProof(user_id="U200", tenant_id="T200", account_slot="slot7",
                                 session_user_id="U200", bootstrapped=True, display_name="Bob")
        app2 = _make_app(tmp2, b2)
        self.addCleanup(app2.store.close)
        app2._owner = ""
        done = app2._login_direct()
        self.assertIsNotNone(done.proof)
        app2._take_in(done)
        lock2 = app2.store.account_lock_get("external")
        self.assertEqual(lock2["remote_tenant_id"], "T200")
        self.assertEqual(lock2["hub_slot"], "slot7")
        self.assertEqual(lock2["session_fingerprint"], "U200")

        # 4. External m_logout when _cred_vault is None never deletes legacy bare credentials
        legacy = {"cookies": {"sid": "keep"}, "user_id": "U200", "region": "feishu"}
        peer_keep = _StubPeer(initial_raw=legacy)
        app2.peer = peer_keep
        app2._cred_vault = None
        app2.m_logout({})
        self.assertEqual(peer_keep.decoded_secret(), legacy)
        self.assertEqual([c for c in peer_keep.calls if c[0] == "connector.secrets.delete"], [])

        # 5. External m_logout with corrupted shared secret refuses deletion instead of wiping
        peer_corrupt = _StubPeer()
        peer_corrupt.saved = base64.b64encode(b"{not-json").decode("ascii")
        app2.peer = peer_corrupt
        app2._cred_vault = None
        with self.assertRaises(RPCError):
            app2.m_logout({})
        self.assertIsNotNone(peer_corrupt.saved)

        # 6. Empty/missing sync_state, incomplete thread paging, and audit failure do NOT advance watermarks
        now = time.time()
        backend.chats = [Chat(id="C1", kind="group", name="G", muted=False, muted_known=True)]
        backend.history_pages["C1"] = [{
            "items": [Message(id="M50", chat_id="C1", position=50, text="x", at=now)],
            "sync_state": "",
            "has_older": False,
        }]
        backend.thread_pages[("C1", "M50")] = {
            "root": None,
            "items": [Message(id="TR1", chat_id="C1", position=-1, root_id="M50", thread_position=10, text="r", at=now)],
            "has_older": True,  # stalls on same oldest_tp across pages -> incomplete
        }
        backend.active_thread_targets = lambda: [("C1", "M50")]
        backend.message_detail = lambda cid, mid: (_ for _ in ()).throw(BackendError("down", "unreachable"))
        app.reconcile_now(include_audit=True)
        self.assertEqual(app.store.sync_state_get("external", "U100", "chat_main", "C1")["watermark_pos"], 0)
        self.assertTrue(app.store.sync_state_get("external", "U100", "chat_main", "C1")["cursor"].get("owed"))
        self.assertEqual(app.store.sync_state_get("external", "U100", "chat_thread", "C1:M50")["watermark_pos"], 0)
        self.assertTrue(app.store.sync_state_get("external", "U100", "chat_thread", "C1:M50")["cursor"].get("owed"))
        self.assertEqual(app.store.sync_state_get("external", "U100", "audit", "global")["watermark_at"], 0.0)
        self.assertTrue(app.store.sync_state_get("external", "U100", "audit", "global")["cursor"].get("owed"))

        # 7. Switching backend clears stale mute cache (including first-time upgrade with no active_backend meta!)
        app.store.meta_delete("active_backend")
        app.store.set_mute("G_FIRST_UPGRADE", "normal", "U100")
        app._note_backend_generation()
        self.assertEqual(app.store.mutes(["G_FIRST_UPGRADE"], "U100"), {})

        # 8. Legacy blocked=1 POST row (without prior tombstone) resists markdown & media restoration + gets backfilled
        app.store.add_messages([Message(id="M_LEG_BLK", chat_id="C1", position=60, type="POST",
                                        text="[blocked]", blocked=True, at=now)], from_history=True, strict_origin=False)
        app.ingest([Message(id="M_LEG_BLK", chat_id="C1", position=60, type="POST", text="replayed body",
                            markdown="**replayed**", media=[Media(kind="image", ref="ext1:image:C1:M_LEG_BLK:k9")],
                            blocked=False, at=now)], live=False)
        blk_row = app.store.message("C1", "M_LEG_BLK")
        self.assertTrue(blk_row["blocked"])
        self.assertEqual(blk_row["media"], [])
        self.assertEqual(app.store.markdowns("C1", ["M_LEG_BLK"]), {})
        self.assertIsNotNone(app.store.is_tombstoned("U100", "C1", "M_LEG_BLK"))

        # Backfill helper promotes untouched legacy blocked=1 rows too
        app.store.add_messages([Message(id="M_LEG_BLK2", chat_id="C1", position=61, type="TEXT",
                                        text="[blocked2]", blocked=True, at=now)], from_history=True, strict_origin=False)
        self.assertIsNone(app.store.is_tombstoned("U100", "C1", "M_LEG_BLK2"))
        self.assertGreaterEqual(app.store.backfill_blocked_tombstones("U100"), 1)
        self.assertIsNotNone(app.store.is_tombstoned("U100", "C1", "M_LEG_BLK2"))

        # 9. Empty usable page with has_older=True must NOT mark main or thread reconcile complete
        backend.history_pages["C1"] = [{
            "items": [],
            "sync_state": "ready",
            "has_older": True,
        }]
        thread_call = [0]

        def two_page_thread(cid, rid, *, before_thread_position=None, limit=100):
            thread_call[0] += 1
            if thread_call[0] == 1:
                return {"root": None, "items": [Message(id="TR_EMPTY_1", chat_id=cid, position=-1, root_id=rid,
                                                        thread_position=10, text="r1", at=now)], "has_older": True}
            return {"root": None, "items": [], "has_older": True}

        backend.thread_history_page = two_page_thread
        backend.active_thread_targets = lambda: [("C1", "M_EMPTY_ROOT")]
        app.reconcile_now(include_audit=False)
        self.assertEqual(app.store.sync_state_get("external", "U100", "chat_main", "C1")["watermark_pos"], 0)
        self.assertTrue(app.store.sync_state_get("external", "U100", "chat_main", "C1")["cursor"].get("owed"))
        self.assertEqual(app.store.sync_state_get("external", "U100", "chat_thread", "C1:M_EMPTY_ROOT")["watermark_pos"], 0)
        self.assertTrue(app.store.sync_state_get("external", "U100", "chat_thread", "C1:M_EMPTY_ROOT")["cursor"].get("owed"))


if __name__ == "__main__":
    unittest.main()
