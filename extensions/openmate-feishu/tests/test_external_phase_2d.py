"""Phase 2D end-to-end regression tests for neutral ExternalBackend (omkl-origin + omkl-read + omkl-consent).

Runs against a local stdlib fake HTTP/1.1 + SSE protocol v1 server and verifies:
1. Manifest schema: hub_write_mode three-tier enum (default read_only) & 4 hub_settle_* booleans (all default false).
2. Three-tier mode switching (read_only -> confirm_only -> controlled_auto) and missing hub_write_token auto-degrade
   back to read_only; autoreply allowlist, to_chat=True & ambiguous @ rejection, four-tuple identity headers,
   and cross-account / cross-backend old confirm card rejection under controlled_auto.
3. Conservative recall check over HTTP under controlled_auto:
   - /v1/messages/:id returning 503 or 404 -> message_gone() is None -> pause reply (recall_unverified), 0 POST writes;
   - /v1/messages/:id returning recalled=true -> message_gone() is True -> stop run + irreversible tombstone, 0 POST writes;
   - /v1/messages/:id returning recalled=false -> succeeds with deterministic client_id in write_journal.
4. Real SSE stream anti-self-triggering & echo reconciliation:
   - Late live SSE push for history-backfilled message -> from_history stays 1, 0 '！'/auto trigger, 0 settle;
   - Edited old message turned into '！xxx' -> edit_update, 0 trigger, 0 settle;
   - write_journal client_id echo reconciliation -> agent_echo (0 self-trigger, 0 false settle even when
     hub_settle_own_reply=True), whereas official/mobile live_new own reply settles cleanly when enabled.
5. Four-dimension settle switches over HTTP:
   - All off by default (0 automatic settle);
   - hub_settle_remote_read: rejects unverified / local_read_polluted, vetoes & resets on is_marked_unread,
     settles only on remote_read_verified=True;
   - hub_settle_own_reply: strictly live_new / messaging_manual only;
   - hub_settle_done_mark: rejects unverified or timestamp-less done=True, settles only on done_verified + done_at > 0;
   - hub_settle_own_reaction: rejects timestamp-less mine=True even when enabled; settles only with precise timestamp.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "extensions", "openmate-feishu")):
    if p not in sys.path:
        sys.path.insert(0, p)

from openmate_core import tools as toolmod
from openmate_core import write_gate
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from openmate_core.backend import Account, Chat, Message, SendRejected
from openmate_core.people import People
from openmate_core.platform import Platform, Timing
from openmate_core.store import Store, deterministic_client_id
from openmate_core.ui import ChatsToday
from openmate_core.wire import RPCError

from openmate_feishu.external.backend import ExternalBackend


class _NullPeer:
    def call(self, method, params=None, timeout=None):
        return {}

    def notify(self, method, params=None):
        pass


class _FakeClock:
    def __init__(self, start: float):
        self.now = float(start)

    def __call__(self) -> float:
        return self.now


class FakeExternal2DServer:
    """Thread-safe local fake HTTP/1.1 + SSE protocol v1 server for Phase 2D verification."""

    def __init__(self, *, now: float):
        self.read_token = "read_tok_2d_secret"
        self.write_token = "write_tok_2d_secret"
        self.now = float(now)
        self.identity = {
            "authenticated": True,
            "synced": True,
            "account_slot": "primary",
            "user_id": "U100",
            "tenant_id": "T1",
            "name": "Alice",
            "open_id": "",
        }
        self.conversations = {}
        self.messages = {}
        self.message_status_override = {}  # mid -> (status_code, body_dict)
        self.members = {}
        self.reactions = {}  # mid -> list of reaction dicts
        self.write_requests = []
        self.read_requests = []
        self.sse_queue = queue.Queue()
        self.lock = threading.Lock()
        self._msg_seq = 0

        srv_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _send_json(self, status: int, body: dict):
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self, *, write: bool = False) -> bool:
                auth = self.headers.get("Authorization", "")
                expected = srv_ref.write_token if write else srv_ref.read_token
                if auth != ("Bearer " + expected):
                    self._send_json(403 if auth.startswith("Bearer ") else 401, {
                        "error": {"code": "READ_ONLY_FORBIDDEN" if write else "AUTH_REQUIRED", "message": "forbidden"}
                    })
                    return False
                exp_u = self.headers.get("X-OpenMate-Expected-User", "")
                exp_t = self.headers.get("X-OpenMate-Expected-Tenant", "")
                slot = self.headers.get("X-OpenMate-Account", "")
                if exp_u and exp_u != srv_ref.identity["user_id"]:
                    self._send_json(409, {"error": {"code": "IDENTITY_MISMATCH", "message": "user mismatch"}})
                    return False
                if exp_t and exp_t != srv_ref.identity["tenant_id"]:
                    self._send_json(409, {"error": {"code": "IDENTITY_MISMATCH", "message": "tenant mismatch"}})
                    return False
                if slot and slot != srv_ref.identity["account_slot"]:
                    self._send_json(409, {"error": {"code": "ACCOUNT_SLOT_MISMATCH", "message": "slot mismatch"}})
                    return False
                return True

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if not self._auth(write=False):
                    return
                with srv_ref.lock:
                    srv_ref.read_requests.append(path)
                if path == "/v1/health":
                    return self._send_json(200, {
                        "ok": True,
                        "protocol_version": 1,
                        "mode": "readwrite",
                        "capabilities": ["sse", "threads", "members", "reactions_read", "read_state_read"],
                        "upstream": {"state": "live", "mode": "frontier", "backlog": 0},
                    })
                if path == "/v1/identity":
                    with srv_ref.lock:
                        return self._send_json(200, dict(srv_ref.identity))
                if path == "/v1/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    ready = json.dumps({
                        "seq": 1,
                        "account_slot": srv_ref.identity["account_slot"],
                        "user_id": srv_ref.identity["user_id"],
                        "tenant_id": srv_ref.identity["tenant_id"],
                        "upstream_state": "live",
                    })
                    self.wfile.write(("id: 1\nevent: ready\ndata: %s\n\n" % ready).encode("utf-8"))
                    self.wfile.flush()
                    seq = 1
                    while True:
                        try:
                            item = srv_ref.sse_queue.get(timeout=0.5)
                        except queue.Empty:
                            try:
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                            except OSError:
                                return
                            continue
                        if item is None:
                            return
                        ev_type, payload = item
                        seq += 1
                        frame = "id: %d\nevent: %s\ndata: %s\n\n" % (seq, ev_type, json.dumps(payload, ensure_ascii=False))
                        try:
                            self.wfile.write(frame.encode("utf-8"))
                            self.wfile.flush()
                        except OSError:
                            return
                if path == "/v1/conversations":
                    with srv_ref.lock:
                        items = list(srv_ref.conversations.values())
                    return self._send_json(200, {"items": items, "next_cursor": "", "has_more": False})
                if path.startswith("/v1/conversations/") and path.endswith("/members"):
                    cid = urllib.parse.unquote(path[len("/v1/conversations/"):-len("/members")])
                    with srv_ref.lock:
                        items = list(srv_ref.members.get(cid, []))
                    return self._send_json(200, {"items": items, "partial": False, "next_cursor": "", "has_more": False})
                if path.startswith("/v1/conversations/"):
                    cid = urllib.parse.unquote(path[len("/v1/conversations/"):])
                    with srv_ref.lock:
                        conv = srv_ref.conversations.get(cid)
                    if conv is None:
                        return self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "not found"}})
                    return self._send_json(200, dict(conv))
                if path.startswith("/v1/messages/") and path.endswith("/reactions"):
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):-len("/reactions")])
                    with srv_ref.lock:
                        items = list(srv_ref.reactions.get(mid, []))
                    return self._send_json(200, {"items": items})
                if path.startswith("/v1/messages/"):
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):])
                    with srv_ref.lock:
                        ov = srv_ref.message_status_override.get(mid)
                        msg = srv_ref.messages.get(mid)
                    if ov is not None:
                        return self._send_json(ov[0], dict(ov[1]))
                    if msg is None:
                        return self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "not found"}})
                    return self._send_json(200, dict(msg))
                return self._send_json(404, {"error": {"code": "NOT_FOUND", "message": path}})

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                if not self._auth(write=True):
                    return
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n > 0 else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
                headers_snap = {
                    "account": self.headers.get("X-OpenMate-Account", ""),
                    "expected_user": self.headers.get("X-OpenMate-Expected-User", ""),
                    "expected_tenant": self.headers.get("X-OpenMate-Expected-Tenant", ""),
                    "client_id": self.headers.get("X-OpenMate-Client-Id", ""),
                }
                with srv_ref.lock:
                    srv_ref._msg_seq += 1
                    mid = "ext_srv_%d" % srv_ref._msg_seq
                    srv_ref.write_requests.append({"method": "POST", "path": path, "body": body, "headers": headers_snap})
                if path.startswith("/v1/conversations/") and path.endswith("/messages"):
                    cid = urllib.parse.unquote(path[len("/v1/conversations/"):-len("/messages")])
                    return self._send_json(200, {"message_id": mid, "chat_id": cid, "confirmed": True})
                if path.startswith("/v1/messages/") and path.endswith("/replies"):
                    target = urllib.parse.unquote(path[len("/v1/messages/"):-len("/replies")])
                    return self._send_json(200, {
                        "message_id": mid,
                        "chat_id": body.get("chat_id", ""),
                        "reply_to": target,
                        "confirmed": True,
                    })
                return self._send_json(404, {"error": {"code": "NOT_FOUND", "message": path}})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        try:
            self.sse_queue.put(None)
        except Exception:
            pass
        self._httpd.shutdown()
        self._httpd.server_close()


class ExternalPhase2DTest(unittest.TestCase):
    def setUp(self):
        self.now = time.time()
        self.clock = _FakeClock(self.now)
        self.tmp = tempfile.mkdtemp(prefix="om2d_ext_")
        self.srv = FakeExternal2DServer(now=self.now)
        self.apps = []
        self.backends = []

    def tearDown(self):
        for b in self.backends:
            b.close()
        for app in self.apps:
            if app.store is not None:
                app.store.close()
        self.srv.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_backend_and_app(self, *, write_mode="read_only", with_write_token=True, extra_cfg=None):
        cfg = {
            "hub_url": self.srv.url,
            "hub_account": "primary",
            "hub_write_mode": write_mode,
        }
        if extra_cfg:
            cfg.update(extra_cfg)
        sub = tempfile.mkdtemp(dir=self.tmp)
        b = ExternalBackend(cfg, sub, clock=self.clock)
        b.secrets = {"hub_read_token": self.srv.read_token}
        if with_write_token:
            b.secrets["hub_write_token"] = self.srv.write_token
        self.backends.append(b)

        plat = Platform(
            extension_id="openmate-feishu",
            connector_id="matefeishu",
            name="飞书",
            manifest_path=os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"),
            make_backend=lambda c, d: b,
            read_states=True,
            owner_response=True,
            self_mention=True,
            inbox_topics=False,
        )
        app = ConnectorApp(plat, timing=Timing(agent_fresh=600.0, inbox_window=86400.0))
        app.data_dir = sub
        app.config = dict(cfg)
        app.peer = _NullPeer()
        app.backend = b
        app.store = Store(os.path.join(sub, "store.sqlite"))
        b.attach_store(app.store)
        app.store.meta_set("account_id", "U100")
        app.store.meta_set("active_backend", "external")
        app.store.meta_set("backend_gen", "1")
        app.account = Account(id="U100", name="Alice")
        app._owner = "U100"
        app.creds = "present"
        app.link = "up"
        app.people = People(app)
        app.agent = AgentRunner(app)
        app.agent.enabled = True
        app.agent.auto = True
        self.apps.append(app)
        # Bind identity through restore() (enforces four-tuple lock)
        acct = b.restore({"account_id": "U100", "tenant_id": "T1", "hub_slot": "primary"})
        self.assertEqual(acct.id, "U100")
        self.assertEqual(b.bound_tenant_id, "T1")
        return b, app

    # ------------------------------------------------------------------ 1. Manifest schema & defaults

    def test_manifest_phase_2d_schema_and_defaults(self):
        path = os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json")
        with open(path, encoding="utf-8") as f:
            manifest = json.load(f)
        props = manifest["configuration"]["properties"]
        self.assertEqual(props["hub_write_mode"]["default"], "read_only")
        self.assertEqual(
            [o["const"] for o in props["hub_write_mode"]["oneOf"]],
            ["read_only", "confirm_only", "controlled_auto"],
        )
        for key in (
            "hub_settle_remote_read",
            "hub_settle_own_reply",
            "hub_settle_done_mark",
            "hub_settle_own_reaction",
        ):
            self.assertIn(key, props)
            self.assertEqual(props[key]["type"], "boolean")
            self.assertIs(props[key]["default"], False)

    # ------------------------------------------------------------------ 2. Three-tier modes & missing token auto-degrade

    def test_three_tier_mode_switching_and_missing_token_auto_degrade(self):
        # Default / read_only
        b, app = self._make_backend_and_app(write_mode="read_only", with_write_token=True)
        self.assertTrue(b.readonly_mode)
        self.assertEqual(b.effective_write_mode, "read_only")
        self.assertEqual(b.write_policy(), write_gate.READ_ONLY_POLICY)
        self.assertFalse(b.settle_remote_read)
        self.assertFalse(b.settle_own_reply)
        self.assertFalse(b.settle_done_mark)
        self.assertFalse(b.settle_own_reaction)

        # Switch to confirm_only (with token)
        b.config["hub_write_mode"] = "confirm_only"
        self.assertFalse(b.readonly_mode)
        self.assertEqual(b.effective_write_mode, "confirm_only")
        self.assertEqual(b.write_policy(), write_gate.CONFIRM_ONLY_2C_POLICY)
        self.assertFalse(write_gate.allows_auto_reply_direct(app))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "react"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "edit"))

        # Switch to controlled_auto (with token)
        b.config["hub_write_mode"] = "controlled_auto"
        self.assertFalse(b.readonly_mode)
        self.assertEqual(b.effective_write_mode, "controlled_auto")
        self.assertEqual(b.write_policy(), write_gate.CONTROLLED_AUTO_POLICY)
        self.assertTrue(write_gate.allows_auto_reply_direct(app))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "react"))
        self.assertFalse(write_gate.allows_implicit_agent_write(app, "edit"))

        # Remove hub_write_token -> automatically degrades back to read_only!
        b.secrets.pop("hub_write_token", None)
        self.assertTrue(b.readonly_mode)
        self.assertEqual(b.effective_write_mode, "read_only")
        self.assertEqual(b.write_policy(), write_gate.READ_ONLY_POLICY)
        with self.assertRaises(SendRejected):
            app.send_as_user("G_AUTO", "must not send", source="agent_auto")
        self.assertEqual(len(self.srv.write_requests), 0)

    # ------------------------------------------------------------------ 3. Controlled auto end-to-end: recall None pause, True tombstone, write_guard & confirm scope

    def test_controlled_auto_e2e_recall_pause_tombstone_write_guard_and_scope(self):
        self.srv.conversations["G_AUTO"] = {
            "id": "G_AUTO", "kind": "group", "name": "AutoGroup", "topic_mode": False,
            "muted": False, "muted_known": True, "member_count": 2,
        }
        self.srv.conversations["G_OTHER"] = {
            "id": "G_OTHER", "kind": "group", "name": "OtherGroup", "topic_mode": False,
            "muted": False, "muted_known": True, "member_count": 3,
        }
        self.srv.members["G_AUTO"] = [
            {"id": "U100", "name": "Alice", "group_nickname": "", "kind": "human"},
            {"id": "U200", "name": "Bob", "group_nickname": "", "kind": "human"},
        ]
        self.srv.messages["req_ok"] = {
            "id": "req_ok", "chat_id": "G_AUTO", "sender_id": "U200", "sender_name": "Bob",
            "position": 20, "type": "TEXT", "text": "@Alice 帮查下状态", "at": self.now - 10,
            "recalled": False, "deleted": False, "dlp_blocked": False, "restricted": False,
        }
        self.srv.messages["req_recalled"] = {
            "id": "req_recalled", "chat_id": "G_AUTO", "sender_id": "U200", "sender_name": "Bob",
            "position": 21, "type": "TEXT", "text": "@Alice 机密内容", "at": self.now - 8,
            "recalled": True, "deleted": False, "dlp_blocked": False, "restricted": False,
        }
        # Server returns 503 on req_unverified -> message_gone() returns None
        self.srv.message_status_override["req_unverified"] = (
            503, {"error": {"code": "UPSTREAM_NOT_READY", "message": "upstream unavailable"}}
        )

        b, app = self._make_backend_and_app(write_mode="controlled_auto", with_write_token=True)
        app.store.upsert_chat(Chat(id="G_AUTO", kind="group", name="AutoGroup"))
        app.store.upsert_chat(Chat(id="G_OTHER", kind="group", name="OtherGroup"))
        app.store.autoreply_set("G_AUTO", True)
        app.ingest([
            Message(id="req_unverified", chat_id="G_AUTO", position=19, sender_id="U200", sender_name="Bob",
                    mine=False, type="TEXT", text="@Alice 帮我看看", at=self.now - 12, at_me=True),
            Message(id="req_ok", chat_id="G_AUTO", position=20, sender_id="U200", sender_name="Bob",
                    mine=False, type="TEXT", text="@Alice 帮查下状态", at=self.now - 10, at_me=True),
            Message(id="req_recalled", chat_id="G_AUTO", position=21, sender_id="U200", sender_name="Bob",
                    mine=False, type="TEXT", text="@Alice 机密内容", at=self.now - 8, at_me=True),
        ], live=True)

        # (a) Non-allowlisted group rejected by write_gate (0 HTTP writes)
        with self.assertRaises(SendRejected) as ctx_wl:
            app.send_as_user("G_OTHER", "should block", source="agent_auto")
        self.assertEqual(ctx_wl.exception.code, "AUTOREPLY_CHAT_NOT_ALLOWED")
        self.assertEqual(len(self.srv.write_requests), 0)

        # (b) message_gone() is None (HTTP 503) -> conservative pause, 0 HTTP writes
        run_unv = {
            "id": "r_unv", "kind": "auto", "chat_id": "G_AUTO", "request_id": "req_unverified",
            "root_id": "", "thread_key": "req_unverified", "state": "running", "created": self.now - 5,
            "replies": 0, "guest": True,
        }
        app.store.run_put(run_unv)
        with self.assertRaises(RPCError) as ctx_unv:
            app.agent._send(run_unv, "agent:r_unv:final:1", "尝试回复", "req_unverified", "", final=True)
        self.assertEqual(ctx_unv.exception.code, "recall_unverified")
        self.assertEqual(len(self.srv.write_requests), 0)

        # (c) message_gone() is True (recalled=true) -> stop + irreversible tombstone + clear text, 0 HTTP writes
        run_rec = {
            "id": "r_rec", "kind": "auto", "chat_id": "G_AUTO", "request_id": "req_recalled",
            "root_id": "", "thread_key": "req_recalled", "state": "running", "created": self.now - 5,
            "replies": 0, "guest": True,
        }
        app.store.run_put(run_rec)
        with self.assertRaises(RPCError) as ctx_rec:
            app.agent._send(run_rec, "agent:r_rec:final:1", "绝不能发出", "req_recalled", "", final=True)
        self.assertEqual(ctx_rec.exception.code, "request_recalled")
        self.assertEqual(len(self.srv.write_requests), 0)
        self.assertIsNotNone(app.store.is_tombstoned("U100", "G_AUTO", "req_recalled"))
        self.assertNotIn("机密内容", app.store.message("G_AUTO", "req_recalled")["text"])

        # (d) Still rejects to_chat=True and ambiguous @ even in controlled_auto (0 HTTP writes)
        run_ok = {
            "id": "r_ok", "kind": "auto", "chat_id": "G_AUTO", "request_id": "req_ok",
            "root_id": "", "thread_key": "req_ok", "state": "running", "created": self.now - 5,
            "replies": 0, "guest": True,
        }
        app.store.run_put(run_ok)
        with self.assertRaises(RPCError):
            app.agent._send(run_ok, "agent:r_ok:bad_tochat", "同步主流", "req_ok", "req_ok", to_chat=True, final=True)
        with self.assertRaises(RPCError):
            app.agent._send(
                run_ok, "agent:r_ok:bad_at", "请 @Bob 联系 @Bob", "req_ok", "",
                mentions=[("U200", "Bob", 2)], final=True,
            )
        self.assertEqual(len(self.srv.write_requests), 0)

        # (e) Valid controlled_auto reply succeeds with four-tuple headers + deterministic client_id in write_journal
        res = app.agent._send(
            run_ok, "agent:r_ok:final:1", "@Bob 状态正常", "req_ok", "",
            mentions=[("U200", "Bob", 0)], final=True,
        )
        self.assertEqual(res["message_ref"], "ext_srv_1")
        self.assertEqual(len(self.srv.write_requests), 1)
        req = self.srv.write_requests[0]
        expected_cid = deterministic_client_id("U100", "agent:r_ok:final:1", 0)
        self.assertEqual(req["headers"]["account"], "primary")
        self.assertEqual(req["headers"]["expected_user"], "U100")
        self.assertEqual(req["headers"]["expected_tenant"], "T1")
        self.assertEqual(req["headers"]["client_id"], expected_cid)
        wj = app.store.write_journal_get("agent:r_ok:final:1", 0)
        self.assertEqual(wj["state"], "confirmed")
        self.assertEqual(wj["client_id"], expected_cid)

        # (f) Old confirm card from another backend_gen / backend is STILL rejected in controlled_auto
        toolmod.describe(app, {"name": "matefeishu_send", "args": {"chat": "G_AUTO", "text": "manual confirm"}})
        app.store.meta_set("backend_gen", "2")
        with self.assertRaises(RPCError) as ctx_scope:
            toolmod.do(app, {"name": "matefeishu_send", "args": {"chat": "G_AUTO", "text": "manual confirm"},
                             "request_id": "card_stale_1"})
        self.assertEqual(ctx_scope.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(self.srv.write_requests), 1)

    # ------------------------------------------------------------------ 4. SSE end-to-end: history late push, edit, agent_echo vs live_new

    def test_sse_history_late_push_edit_and_echo_reconciliation(self):
        self.srv.conversations["G1"] = {
            "id": "G1", "kind": "group", "name": "Team", "topic_mode": False,
            "muted": False, "muted_known": True, "member_count": 3,
        }
        self.srv.conversations["DM_ECHO"] = {
            "id": "DM_ECHO", "kind": "dm", "name": "Bob", "peer_id": "U200",
            "topic_mode": False, "muted": False, "muted_known": True,
        }
        self.srv.conversations["DM_PHONE"] = {
            "id": "DM_PHONE", "kind": "dm", "name": "Carol", "peer_id": "U300",
            "topic_mode": False, "muted": False, "muted_known": True,
        }

        b, app = self._make_backend_and_app(
            write_mode="controlled_auto",
            with_write_token=True,
            extra_cfg={"hub_settle_own_reply": True},
        )
        app.store.upsert_chat(Chat(id="G1", kind="group", name="Team"))
        app.store.upsert_chat(Chat(id="DM_ECHO", kind="dm", name="Bob", peer_id="U200"))
        app.store.upsert_chat(Chat(id="DM_PHONE", kind="dm", name="Carol", peer_id="U300"))
        app.store.autoreply_set("G1", True)

        bang_claims = []
        auto_starts = []
        app.agent._claim = lambda *a, **kw: bang_claims.append((a, kw))
        app.agent._maybe_auto = lambda *a, **kw: auto_starts.append((a, kw))

        # Wire backend callbacks as ConnectorApp does
        b.on_history_checked = app.ingest_checked

        # Seed open DMs from other users
        app.ingest([
            Message(id="q_echo", chat_id="DM_ECHO", position=1, sender_id="U200", sender_name="Bob",
                    mine=False, type="TEXT", text="帮我确认？", at=self.now - 30),
            Message(id="q_phone", chat_id="DM_PHONE", position=1, sender_id="U300", sender_name="Carol",
                    mine=False, type="TEXT", text="明天见吗？", at=self.now - 30),
        ], live=True)
        bang_claims.clear()
        auto_starts.clear()

        # History backfill stores a bang message in G1, sent too long ago (agent_fresh) for a late push to be taken
        app.ingest([
            Message(id="hist_bang", chat_id="G1", position=5, sender_id="U100", sender_name="Alice",
                    mine=True, type="TEXT", text="！历史补拉命令", at=self.now - 700),
        ], live=False, origin="history_backfill")

        # Record an uncertain write_journal entry for DM_ECHO to simulate late echo with client_id
        echo_cid = deterministic_client_id("U100", "agent:r_echo:final:1", 0)
        app.store.write_journal_claim(
            "agent:r_echo:final:1", 0,
            account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="agent_auto", chat_id="DM_ECHO", client_id=echo_cid,
        )
        app.store.write_journal_finish("agent:r_echo:final:1", 0, "uncertain", error_code="TIMEOUT")

        stop = threading.Event()
        up_ev = threading.Event()
        done_ev = threading.Event()
        seen_live = []

        def on_msg(m):
            seen_live.append(m.id)
            app.ingest([m], live=True)
            if m.id == "phone_live_reply":
                done_ev.set()

        def on_link(st, reason=""):
            if st == "up":
                up_ev.set()

        def on_recalled(cid, mid):
            app._on_live_recalled(app._gen, cid, mid, app.account_epoch())

        t = threading.Thread(
            target=b.listen_with_recall, args=(on_msg, on_link, stop, on_recalled), daemon=True
        )
        t.start()
        self.assertTrue(up_ev.wait(5.0))

        # Push 4 SSE events:
        # 1) Late live push of history-backfilled '！' message
        self.srv.sse_queue.put(("message.upserted", {
            "chat_id": "G1", "message_id": "hist_bang",
            "message": {
                "id": "hist_bang", "chat_id": "G1", "sender_id": "U100", "sender_name": "Alice",
                "position": 5, "type": "TEXT", "text": "！历史补拉命令", "at": self.now - 700, "edited": False,
            },
        }))
        # 2) Edited old message changed into '！xxx'
        self.srv.sse_queue.put(("message.upserted", {
            "chat_id": "G1", "message_id": "old_edited_bang",
            "message": {
                "id": "old_edited_bang", "chat_id": "G1", "sender_id": "U100", "sender_name": "Alice",
                "position": 6, "type": "TEXT", "text": "！编辑旧消息成指令", "at": self.now - 15, "edited": True,
            },
        }))
        # 3) Late agent echo matching write_journal client_id (even with '！' text)
        self.srv.sse_queue.put(("message.upserted", {
            "chat_id": "DM_ECHO", "message_id": "echo_srv_id",
            "message": {
                "id": "echo_srv_id", "chat_id": "DM_ECHO", "sender_id": "U100", "sender_name": "Alice",
                "position": 2, "type": "TEXT", "text": "！自动发出回声", "at": self.now - 10,
                "edited": False, "client_id": echo_cid,
            },
        }))
        # 4) Genuine mobile/official client own reply (live_new, not in write_journal)
        self.srv.sse_queue.put(("message.upserted", {
            "chat_id": "DM_PHONE", "message_id": "phone_live_reply",
            "message": {
                "id": "phone_live_reply", "chat_id": "DM_PHONE", "sender_id": "U100", "sender_name": "Alice",
                "position": 2, "type": "TEXT", "text": "好的明天见", "at": self.now - 5,
                "edited": False, "client_id": "mobile-official-uuid",
            },
        }))

        self.assertTrue(done_ev.wait(5.0))
        stop.set()
        self.srv.sse_queue.put(None)
        t.join(timeout=5.0)

        # Assertions: 0 bang triggers, 0 auto triggers
        self.assertEqual(bang_claims, [])
        self.assertEqual(auto_starts, [])

        # Origins strictly preserved
        self.assertEqual(app.store.message("G1", "hist_bang")["from_history"], 1)
        self.assertEqual(app.store.message_origin_get("U100", "G1", "hist_bang")["first_origin"], "history_backfill")
        self.assertEqual(app.store.message_origin_get("U100", "G1", "old_edited_bang")["first_origin"], "edit_update")
        self.assertEqual(app.store.message_origin_get("U100", "DM_ECHO", "echo_srv_id")["first_origin"], "agent_echo")
        self.assertEqual(app.store.message_origin_get("U100", "DM_PHONE", "phone_live_reply")["first_origin"], "live_new")
        self.assertEqual(app.store.write_journal_get("agent:r_echo:final:1", 0)["state"], "confirmed")

        # Settlement with hub_settle_own_reply=True: DM_ECHO (agent_echo) NOT settled, DM_PHONE (live_new) SETTLED!
        self.assertEqual(app.m_inbox_settle({"threads": ["DM_ECHO", "DM_PHONE"]})["settled"], {"DM_PHONE": "replied"})
        need_chats = {n["_chat"]["id"] for n in ChatsToday(app).needs()}
        self.assertIn("DM_ECHO", need_chats)
        self.assertNotIn("DM_PHONE", need_chats)

    # ------------------------------------------------------------------ 5. Four-dimension settle switches end-to-end over HTTP

    def test_four_dimension_settle_switches_end_to_end_over_http(self):
        # Seed 5 conversations covering every safeguard across the 4 dimensions:
        # - C_POLLUTED: has read_position=50 but remote_read_verified=False / local_read_polluted=True -> MUST NEVER settle
        # - C_REMOTE: remote_read_verified=True, server_read_position=50 -> settles ONLY when hub_settle_remote_read=True
        # - C_UNREAD: remote_read_verified=True, server_read_position=50, is_marked_unread=True -> MUST NEVER settle
        # - C_DONE_NO_TS: done=True, done_verified=True, done_at=0 -> MUST NEVER settle
        # - C_DONE_OK: done=True, done_verified=True, done_at=now-5 -> settles ONLY when hub_settle_done_mark=True
        # - C_REACT_NO_TS: mine=True reaction without timestamp -> MUST NEVER settle even when hub_settle_own_reaction=True
        # - C_REACT_TS: mine=True reaction with mine_at=now-5 -> settles ONLY when hub_settle_own_reaction=True
        self.srv.conversations = {
            "C_POLLUTED": {
                "id": "C_POLLUTED", "kind": "dm", "name": "P", "peer_id": "U201",
                "read_position": 50, "remote_read_verified": False, "local_read_polluted": True,
                "muted": False, "muted_known": True,
            },
            "C_REMOTE": {
                "id": "C_REMOTE", "kind": "dm", "name": "R", "peer_id": "U202",
                "server_read_position": 50, "last_position": 50, "remote_read_verified": True,
                "is_marked_unread": False, "muted": False, "muted_known": True,
            },
            "C_UNREAD": {
                "id": "C_UNREAD", "kind": "dm", "name": "U", "peer_id": "U203",
                "server_read_position": 50, "remote_read_verified": True,
                "is_marked_unread": True, "muted": False, "muted_known": True,
            },
            "C_DONE_NO_TS": {
                "id": "C_DONE_NO_TS", "kind": "dm", "name": "DN", "peer_id": "U204",
                "done": True, "done_verified": True, "done_at": 0,
                "muted": False, "muted_known": True,
            },
            "C_DONE_OK": {
                "id": "C_DONE_OK", "kind": "dm", "name": "DO", "peer_id": "U205",
                "done": True, "done_verified": True, "done_at": self.now - 5,
                "muted": False, "muted_known": True,
            },
            "C_REACT_NO_TS": {
                "id": "C_REACT_NO_TS", "kind": "dm", "name": "RN", "peer_id": "U206",
                "muted": False, "muted_known": True,
            },
            "C_REACT_TS": {
                "id": "C_REACT_TS", "kind": "dm", "name": "RT", "peer_id": "U207",
                "muted": False, "muted_known": True,
            },
        }
        self.srv.reactions = {
            "m_react_nots": [{"key": "THUMBSUP", "count": 1, "mine": True}],
            "m_react_ts": [{"key": "THUMBSUP", "count": 1, "mine": True, "mine_at": self.now - 5}],
        }

        b, app = self._make_backend_and_app(write_mode="read_only", with_write_token=False)
        all_cids = list(self.srv.conversations.keys())
        for cid, raw in self.srv.conversations.items():
            app.store.upsert_chat(Chat(id=cid, kind="dm", name=raw["name"], peer_id=raw["peer_id"]))
        app.ingest([
            Message(id="m_poll", chat_id="C_POLLUTED", position=50, sender_id="U201", sender_name="P",
                    mine=False, type="TEXT", text="请看", at=self.now - 30),
            Message(id="m_rem", chat_id="C_REMOTE", position=50, sender_id="U202", sender_name="R",
                    mine=False, type="TEXT", text="请看", at=self.now - 30),
            Message(id="m_unr", chat_id="C_UNREAD", position=50, sender_id="U203", sender_name="U",
                    mine=False, type="TEXT", text="请看", at=self.now - 30),
            Message(id="m_dn", chat_id="C_DONE_NO_TS", position=50, sender_id="U204", sender_name="DN",
                    mine=False, type="TEXT", text="请看", at=self.now - 30),
            Message(id="m_do", chat_id="C_DONE_OK", position=50, sender_id="U205", sender_name="DO",
                    mine=False, type="TEXT", text="请看", at=self.now - 30),
            Message(id="m_react_nots", chat_id="C_REACT_NO_TS", position=50, sender_id="U206", sender_name="RN",
                    mine=False, type="TEXT", text="请点赞", at=self.now - 30),
            Message(id="m_react_ts", chat_id="C_REACT_TS", position=50, sender_id="U207", sender_name="RT",
                    mine=False, type="TEXT", text="请点赞", at=self.now - 30),
        ], live=True)

        # (0) Default: all 4 switches OFF -> 0 settled, 0 done rounds
        self.assertEqual(app.m_inbox_settle({"threads": all_cids})["settled"], {})
        self.assertEqual(b.chat_read_states(all_cids), {})
        self.assertEqual(b.chat_done_states(all_cids), {})
        self.assertEqual(b.my_reactions(["m_react_nots", "m_react_ts"]), {})
        self.assertEqual(app._done_round(None), 0)

        # (1) Turn ON ONLY hub_settle_remote_read -> ONLY C_REMOTE settles (polluted & marked_unread rejected)
        b.config["hub_settle_remote_read"] = True
        self.assertEqual(app.m_inbox_settle({"threads": all_cids})["settled"], {"C_REMOTE": "read"})
        # Recent chats page also obeys remote_read_verified + marked_unread
        page = b.recent_chats_page(20)
        by_id = {c.id: c for c in page.chats}
        self.assertEqual(by_id["C_REMOTE"].read_position, 50)
        self.assertTrue(by_id["C_REMOTE"].remote_read_verified)
        self.assertIsNone(by_id["C_POLLUTED"].read_position)
        self.assertIsNone(by_id["C_UNREAD"].read_position)
        self.assertTrue(by_id["C_UNREAD"].marked_unread)

        # (2) Turn OFF remote_read, turn ON ONLY hub_settle_done_mark -> ONLY C_DONE_OK settles (no-ts rejected)
        b.config["hub_settle_remote_read"] = False
        b.config["hub_settle_done_mark"] = True
        self.assertEqual(app.m_inbox_settle({"threads": all_cids})["settled"], {"C_DONE_OK": "read"})
        self.assertEqual(app._done_round(None), 1)
        need_ids = {n["_chat"]["id"] for n in ChatsToday(app).needs()}
        self.assertNotIn("C_DONE_OK", need_ids)
        self.assertIn("C_DONE_NO_TS", need_ids)

        # (2b) Mark C_DONE_OK as manually unread -> MUST atomically clear persisted done_at=0.0 and reopen Inbox!
        self.srv.conversations["C_DONE_OK"]["is_marked_unread"] = True
        self.assertEqual(app.m_inbox_settle({"threads": ["C_DONE_OK"]})["settled"], {})
        self.assertEqual(app.store.read_states(["C_DONE_OK"], "U100")["C_DONE_OK"]["done_at"], 0.0)
        self.assertEqual(b.chat_done_states(["C_DONE_OK"]), {"C_DONE_OK": None})

        # (3) Turn OFF done_mark, turn ON ONLY hub_settle_own_reaction ->
        #     m_react_nots (no timestamp) REFUSED; m_react_ts (positive mine_at) SETTLED!
        b.config["hub_settle_done_mark"] = False
        b.config["hub_settle_own_reaction"] = True
        reacted = b.my_reactions(["m_react_nots", "m_react_ts"])
        self.assertNotIn("m_react_nots", reacted, "timestamp-less mine reaction MUST NEVER settle")
        self.assertIn("m_react_ts", reacted)
        self.assertGreater(reacted["m_react_ts"], 0.0)
        self.assertEqual(reacted.types.get("m_react_ts"), "THUMBSUP")
        self.assertEqual(app._done_round(None), 1)
        need_ids2 = {n["_chat"]["id"] for n in ChatsToday(app).needs()}
        self.assertIn("C_REACT_NO_TS", need_ids2)
        self.assertNotIn("C_REACT_TS", need_ids2)


if __name__ == "__main__":
    unittest.main()
