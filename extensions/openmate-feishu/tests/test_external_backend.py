"""End-to-end contract and unit tests for openmate-feishu Phase 2A neutral external backend.

Spins up a real local ThreadingHTTPServer speaking OpenMate External IM Protocol v1 (HTTP/1.1 + SSE) and verifies:
1. Four-tuple identity verification, request headers, and 409 IDENTITY_MISMATCH with 0 store wipes.
2. Bidirectional LarkAgentX <-> ExternalBackend credential rollback without losing legacy creds; logout() makes 0 remote calls.
3. SSE disconnect + reconnect (Last-Event-ID) + resync_required + three-chain reconcile + 0 false triggers on history/recall/edit.
4. Ordinary main-stream message normalization (threadId == id & threadPosition is None -> root_id == "").
5. Recall tombstones cannot be reverted by subsequent catch-up reads; topic_cards() never writes to store.
6. Bidirectional media refs (lx1: and ext1:) and file 403 rejection without fallback/downgrade.
7. Long search cursors (> 10,000 chars) paginated cleanly via short handles under lookup.py's 8192-char cap; upstream_ok=False handling.
8. muted_known=False fail-closed group archive block + lark-cli services independence.
9. Read-only mode: 403 never escalates to hub_write_token; all write methods raise SendRejected with 0 remote write calls.
10. backend_select / launch.py / richmd.py decoupling from larkagentx.py.
"""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import ast
import base64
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
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT_DIR))
for p in (os.path.join(ROOT, "core"), EXT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import openmate_feishu
from openmate_feishu import backend_select, launch, lookup, members, rich_text
from openmate_feishu.external import (
    BadSetting,
    CursorStore,
    ExternalBackend,
    ExternalClient,
    ExternalClientError,
    decode_ref,
    encode_ref,
)
from openmate_feishu.external.normalize import normalize_conversation, normalize_member, normalize_message
from openmate_core.app import ConnectorApp
from openmate_core.backend import Account, BackendError, Chat, CredentialsExpired, Message, SendRejected
from openmate_core.platform import Timing
from openmate_core.store import Store


class _FakeProtocolV1Server:
    """Thread-safe fake HTTP/1.1 + SSE server implementing openmate-external-protocol-v1."""

    def __init__(self):
        self.read_token = "read_tok_phase2a"
        self.write_token = "write_tok_unused"
        self.identity = {
            "authenticated": True,
            "synced": True,
            "account_slot": "primary",
            "user_id": "7098135078504611868",
            "tenant_id": "tenant_alpha",
            "name": "测试用户",
            "open_id": "",
        }
        self.force_identity_409 = False
        self.force_403_paths = set()
        self.force_redirect_paths = set()
        self.conversations = []
        self.messages_by_chat = {}
        self.threads_by_root = {}
        self.messages_by_id = {}
        self.members_by_chat = {}
        self.reactions_by_msg = {}
        self.read_state_by_msg = {}
        self.users_by_id = {}
        self.search_pages = {}
        self.doc_pages = {}
        self.people_hits = []
        self.media_blobs = {}
        self.file_403_keys = set()
        self.requests = []
        self.sse_queues = []
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        with self._lock:
            for q in self.sse_queues:
                q.put(None)
        self._server.shutdown()
        self._server.server_close()

    def push_sse(self, event: str, data: dict, ev_id: str = ""):
        frame = (event, ev_id, json.dumps(data, ensure_ascii=False))
        with self._lock:
            for q in list(self.sse_queues):
                q.put(frame)

    def close_sse_clients(self):
        with self._lock:
            for q in list(self.sse_queues):
                q.put(None)

    def _record(self, method, path, query, headers, body=None):
        with self._lock:
            self.requests.append({
                "method": method,
                "path": path,
                "query": dict(query),
                "headers": {k.lower(): v for k, v in headers.items()},
                "body": body,
            })

    def _make_handler(self):
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _send_json(self, status: int, obj: dict):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def _send_err(self, status: int, code: str, message: str, recoverable: bool = False):
                self._send_json(status, {"error": {"code": code, "message": message, "recoverable": recoverable}})

            def _auth_ok(self) -> bool:
                auth = self.headers.get("Authorization") or ""
                if auth != "Bearer " + srv.read_token:
                    self._send_err(401, "AUTH_REQUIRED", "invalid token")
                    return False
                return True

            def _check_expected_identity(self) -> bool:
                exp_u = (self.headers.get("X-OpenMate-Expected-User") or "").strip()
                exp_t = (self.headers.get("X-OpenMate-Expected-Tenant") or "").strip()
                slot = (self.headers.get("X-OpenMate-Account") or "").strip()
                if srv.force_identity_409:
                    self._send_err(409, "IDENTITY_MISMATCH", "bound user mismatch")
                    return False
                if exp_u and exp_u != srv.identity.get("user_id"):
                    self._send_err(409, "IDENTITY_MISMATCH", "expected user does not match")
                    return False
                if exp_t and srv.identity.get("tenant_id") and exp_t != srv.identity.get("tenant_id"):
                    self._send_err(409, "IDENTITY_MISMATCH", "expected tenant does not match")
                    return False
                if slot and srv.identity.get("account_slot") and slot != srv.identity.get("account_slot"):
                    self._send_err(409, "ACCOUNT_SLOT_MISMATCH", "slot mismatch")
                    return False
                return True

            def do_GET(self):
                u = urlsplit(self.path)
                path = u.path
                q = {k: v[-1] for k, v in parse_qs(u.query, keep_blank_values=True).items()}
                srv._record("GET", path, q, self.headers)

                if path in srv.force_redirect_paths:
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:%d/v1/health" % srv.port)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                if not self._auth_ok():
                    return
                if path in srv.force_403_paths:
                    self._send_err(403, "READ_ONLY_FORBIDDEN", "forbidden for read token")
                    return

                if path == "/v1/health":
                    self._send_json(200, {
                        "ok": True,
                        "protocol_version": 1,
                        "mode": "readonly",
                        "capabilities": ["sse", "threads", "search_messages", "search_docs", "members", "media",
                                         "reactions_read", "read_state_read"],
                        "upstream": {"state": "live", "mode": "frontier", "backlog": 0, "reconnect_count": 0},
                    })
                    return

                if path == "/v1/identity":
                    if not self._check_expected_identity():
                        return
                    self._send_json(200, srv.identity)
                    return

                if not self._check_expected_identity():
                    return

                if path == "/v1/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    q_ev: queue.Queue = queue.Queue()
                    with srv._lock:
                        srv.sse_queues.append(q_ev)
                    try:
                        # Send initial ready frame (or resync_required if Last-Event-ID is expired marker)
                        last_id = (self.headers.get("Last-Event-ID") or "").strip()
                        ready = {
                            "seq": 1,
                            "account_slot": srv.identity["account_slot"],
                            "user_id": srv.identity["user_id"],
                            "tenant_id": srv.identity["tenant_id"],
                            "upstream_state": "live",
                        }
                        self.wfile.write((": keepalive\n\nid: 1\nevent: ready\ndata: %s\n\n"
                                          % json.dumps(ready)).encode("utf-8"))
                        if last_id == "expired-cursor":
                            self.wfile.write(b'id: 2\nevent: resync_required\ndata: {"reason":"cursor_expired"}\n\n')
                        self.wfile.flush()
                        while True:
                            item = q_ev.get(timeout=10.0)
                            if item is None:
                                break
                            ev_name, ev_id, data_json = item
                            chunk = ""
                            if ev_id:
                                chunk += "id: %s\n" % ev_id
                            chunk += "event: %s\ndata: %s\n\n" % (ev_name, data_json)
                            self.wfile.write(chunk.encode("utf-8"))
                            self.wfile.flush()
                    except (OSError, queue.Empty):
                        pass
                    finally:
                        with srv._lock:
                            if q_ev in srv.sse_queues:
                                srv.sse_queues.remove(q_ev)
                    return

                if path == "/v1/conversations":
                    self._send_json(200, {"items": list(srv.conversations), "next_cursor": "", "has_more": False})
                    return

                if path.startswith("/v1/conversations/") and path.endswith("/messages"):
                    cid = path[len("/v1/conversations/"):-len("/messages")]
                    items = list(srv.messages_by_chat.get(cid, []))
                    if "before_position" in q:
                        bp = int(q["before_position"])
                        items = [m for m in items if int(m.get("position") or 0) < bp]
                    limit = int(q.get("limit") or 100)
                    has_older = len(items) > limit
                    items = items[-limit:]
                    self._send_json(200, {
                        "items": items,
                        "sync_state": "ready",
                        "has_older": has_older,
                        "next_older_cursor": str(items[0]["position"]) if (items and has_older) else "",
                    })
                    return

                if path.startswith("/v1/conversations/") and path.endswith("/members"):
                    cid = path[len("/v1/conversations/"):-len("/members")]
                    mem = srv.members_by_chat.get(cid, {"items": [], "partial": False})
                    self._send_json(200, {
                        "items": mem.get("items", []),
                        "partial": bool(mem.get("partial", False)),
                        "next_cursor": "",
                        "has_more": False,
                    })
                    return

                if path.startswith("/v1/conversations/"):
                    cid = path[len("/v1/conversations/"):]
                    for c in srv.conversations:
                        if c.get("id") == cid or c.get("open_id") == cid:
                            self._send_json(200, c)
                            return
                    self._send_err(404, "NOT_FOUND", "conversation not found")
                    return

                if path.startswith("/v1/messages/") and path.endswith("/thread"):
                    rid = path[len("/v1/messages/"):-len("/thread")]
                    td = srv.threads_by_root.get(rid)
                    if td is None:
                        self._send_json(200, {"root": None, "items": [], "has_older": False, "next_older_cursor": ""})
                        return
                    self._send_json(200, td)
                    return

                if path.startswith("/v1/messages/") and path.endswith("/reactions"):
                    mid = path[len("/v1/messages/"):-len("/reactions")]
                    self._send_json(200, {"items": srv.reactions_by_msg.get(mid, [])})
                    return

                if path.startswith("/v1/messages/") and path.endswith("/read-state"):
                    mid = path[len("/v1/messages/"):-len("/read-state")]
                    rs = srv.read_state_by_msg.get(mid)
                    if rs is None:
                        self._send_err(404, "NOT_FOUND", "no read state")
                        return
                    self._send_json(200, rs)
                    return

                if path.startswith("/v1/messages/"):
                    mid = path[len("/v1/messages/"):]
                    msg = srv.messages_by_id.get(mid)
                    if msg is None:
                        self._send_err(404, "NOT_FOUND", "message not found")
                        return
                    self._send_json(200, msg)
                    return

                if path.startswith("/v1/users/"):
                    uid = path[len("/v1/users/"):]
                    uobj = srv.users_by_id.get(uid)
                    if uobj is None:
                        self._send_err(404, "NOT_FOUND", "user not found")
                        return
                    self._send_json(200, uobj)
                    return

                if path == "/v1/search/people":
                    self._send_json(200, {"items": list(srv.people_hits)})
                    return

                if path == "/v1/search/documents":
                    cur = q.get("cursor", "")
                    page = srv.doc_pages.get(cur, {"items": [], "next_cursor": "", "has_more": False})
                    self._send_json(200, page)
                    return

                if path == "/v1/media":
                    kind = q.get("kind", "")
                    rkey = q.get("resource_key", "")
                    if kind == "file" and rkey in srv.file_403_keys:
                        self._send_err(403, "REJECTED", "file download blocked by group policy")
                        return
                    blob = srv.media_blobs.get((kind, rkey))
                    if blob is None:
                        self._send_err(404, "NOT_FOUND", "media not found")
                        return
                    mime, data = blob
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                self._send_err(404, "NOT_FOUND", "unknown route")

            def do_POST(self):
                u = urlsplit(self.path)
                path = u.path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = {}
                srv._record("POST", path, {}, self.headers, body)
                if not self._auth_ok():
                    return
                if not self._check_expected_identity():
                    return
                if path == "/v1/search/messages":
                    cur = str(body.get("cursor") or "")
                    key = (str(body.get("query") or ""), bool(body.get("at_me", False)), cur)
                    page = srv.search_pages.get(key, {"items": [], "next_cursor": "", "has_more": False,
                                                      "source": "remote", "upstream_ok": True})
                    self._send_json(200, page)
                    return
                self._send_err(403, "READ_ONLY_FORBIDDEN", "write routes are forbidden in Phase 2A")

            def do_DELETE(self):
                u = urlsplit(self.path)
                srv._record("DELETE", u.path, {}, self.headers)
                self._send_err(403, "READ_ONLY_FORBIDDEN", "delete forbidden")

        return Handler


class _MemoryPeer:
    def __init__(self, initial=None):
        self.data = base64.b64encode(json.dumps(initial).encode("utf-8")).decode("ascii") if initial else None
        self.calls = []

    def call(self, method, params, timeout=None):
        self.calls.append((method, dict(params or {})))
        if method == "connector.secrets.load":
            return {"data": self.data} if self.data else {}
        if method == "connector.secrets.save":
            self.data = params.get("data")
            return {}
        if method == "connector.secrets.delete":
            self.data = None
            return {}
        return {}

    def notify(self, method, params=None):
        pass

    def raw(self):
        return json.loads(base64.b64decode(self.data).decode("utf-8")) if self.data else None


class ExternalBackendContractTest(unittest.TestCase):
    def setUp(self):
        self.srv = _FakeProtocolV1Server()
        self.addCleanup(self.srv.close)
        self.tmp = tempfile.mkdtemp(prefix="om-ext-2a-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _make_backend(self, **cfg_extra):
        cfg = {"hub_url": self.srv.url, "hub_account": "primary"}
        cfg.update(cfg_extra)
        b = ExternalBackend(cfg, self.tmp)
        b.secrets = {"hub_read_token": self.srv.read_token, "hub_write_token": self.srv.write_token}
        return b

    def _make_app(self, backend, peer=None):
        plat = openmate_feishu.platform()
        plat.make_backend = lambda cfg, d: backend
        app = ConnectorApp(plat, timing=Timing(warm_pages=False, tail_sweep=0, done_check=3600), env={})
        app.peer = peer if peer is not None else _MemoryPeer()
        app.data_dir = self.tmp
        app.config = {"hub_url": self.srv.url, "hub_account": "primary"}
        app.secrets = dict(backend.secrets)
        app.store = Store(os.path.join(self.tmp, "openmate.db"))
        app.backend = backend
        backend.attach_store(app.store)
        backend.on_history_checked = app.ingest_checked
        backend.on_resync_required = app._on_resync_required
        return app

    # 1. Four-tuple verification + 409 IDENTITY_MISMATCH with 0 store wipes
    def test_identity_409_never_wipes_store_and_sends_expected_headers(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        app.store.meta_set("account_id", "7098135078504611868")
        app.store.upsert_chat(Chat(id="C1", kind="group", name="Important"))
        app.store.add_messages([Message(id="M1", chat_id="C1", position=1, text="precious", at=1000.0)],
                               from_history=False, strict_origin=True, account_id="7098135078504611868")
        b.core_account = "7098135078504611868"

        # Normal restore succeeds and sends expected headers
        done = b.login_direct()
        self.assertEqual(done.account.id, "7098135078504611868")
        app._bind_account(done.account)
        app._remember_account(done.account)
        self.srv.conversations = [{"id": "C1", "kind": "group", "name": "Important", "muted": False, "muted_known": True}]
        b.recent_chats(10)
        conv_req = [r for r in self.srv.requests if r["path"] == "/v1/conversations"][-1]
        self.assertEqual(conv_req["headers"]["authorization"], "Bearer " + self.srv.read_token)
        self.assertEqual(conv_req["headers"]["x-openmate-account"], "primary")
        self.assertEqual(conv_req["headers"]["x-openmate-expected-user"], "7098135078504611868")
        self.assertEqual(conv_req["headers"]["x-openmate-expected-tenant"], "tenant_alpha")

        # Server switches to wrong account -> 409 IDENTITY_MISMATCH, 0 wipes, message intact
        self.srv.identity = dict(self.srv.identity, user_id="9999999999999999999")
        with self.assertRaises(BackendError) as ctx:
            b.prepare_restore(done.credentials)
        self.assertEqual(ctx.exception.kind, "config")
        self.assertIsNotNone(app.store.message("C1", "M1"))
        self.assertEqual(app.store.message("C1", "M1")["text"], "precious")

    # 2. LarkAgentX <-> External bidirectional rollback + logout() makes 0 remote logout calls
    def test_bidirectional_rollback_and_logout_zero_remote_calls(self):
        legacy = {"cookies": {"sid": "legacy_cookie"}, "user_id": "7098135078504611868", "region": "feishu"}
        peer = _MemoryPeer(initial=legacy)
        b = self._make_backend()
        app = self._make_app(b, peer=peer)
        self.addCleanup(app.store.close)

        # Load under external -> seals legacy bucket without overwriting it
        self.assertIsNone(app._load_credentials())
        done = b.login_direct()
        app._save_credentials(done.credentials)
        self.assertEqual(peer.raw()["backends"]["larkagentx"], legacy)
        self.assertEqual(peer.raw()["backends"]["external"]["account_id"], "7098135078504611868")

        # External logout -> 0 remote DELETE/POST calls, legacy bucket stays intact
        before_req_count = len(self.srv.requests)
        app.m_logout({})
        after_reqs = self.srv.requests[before_req_count:]
        self.assertEqual(after_reqs, [], "ExternalBackend.logout must make 0 remote HTTP calls")
        self.assertEqual(peer.raw()["backends"]["larkagentx"], legacy)
        self.assertNotIn("external", peer.raw()["backends"])

        # Switch back (empty hub_url -> larkagentx): reads original legacy credentials seamlessly
        class _DummyLegacy:
            backend_id = "larkagentx"
        app.backend = _DummyLegacy()
        self.assertEqual(app._load_credentials(), legacy)

    # 3. SSE disconnect + reconnect + resync_required + main/thread dual watermarks + 0 false triggers
    def test_sse_reconnect_resync_and_zero_false_triggers(self):
        now = time.time()
        self.srv.conversations = [
            {"id": "C10", "kind": "group", "name": "Ops", "topic_mode": False, "muted": False,
             "muted_known": True, "updated_at_ms": int(now * 1000), "last_message_id": "M102"}
        ]
        self.srv.messages_by_chat["C10"] = [
            {"id": "M101", "chat_id": "C10", "sender_id": "7098135078504611868", "sender_name": "测试用户",
             "mine": True, "position": 101, "thread_id": "M101", "thread_position": None,
             "type": "TEXT", "text": "！历史命令", "at": now - 60, "edited": False},
            {"id": "M102", "chat_id": "C10", "sender_id": "U_OTHER", "sender_name": "同事",
             "mine": False, "position": 102, "type": "TEXT", "text": "@测试用户 历史问题",
             "mentions": [{"user_id": "7098135078504611868", "name": "测试用户", "is_me": True}],
             "at": now - 30, "edited": False},
        ]
        self.srv.threads_by_root["M101"] = {
            "root": self.srv.messages_by_chat["C10"][0],
            "items": [
                self.srv.messages_by_chat["C10"][0],  # duplicate root must be deduplicated
                {"id": "MR1", "chat_id": "C10", "sender_id": "U_OTHER", "sender_name": "同事",
                 "mine": False, "position": -1, "root_id": "M101", "thread_id": "M101",
                 "thread_position": 5, "thread_message_type": "reply", "type": "TEXT",
                 "text": "话题里的补拉回复", "at": now - 10},
            ],
            "has_older": False,
            "next_older_cursor": "",
        }
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)
        app.link = "up"
        app.timing.agent_fresh = 5.0  # what history reads below is older: no late push of it is taken any more
        b.register_active_thread("C10", "M101")

        # Spy agent to verify 0 false triggers on history, edits, recalls, and late duplicates
        agent_calls = []

        class _SpyAgent:
            def on_message(self, row, epoch=None):
                agent_calls.append(row)

            def on_recalled(self, cid, mid, epoch):
                pass

        app.agent = _SpyAgent()
        resync_reasons = []
        reconcile_done = threading.Event()

        def handle_resync(reason):
            resync_reasons.append(reason)
            app.reconcile_now(include_audit=False)
            reconcile_done.set()

        b.on_resync_required = handle_resync
        reaction_pushed = []
        b.on_reactions_changed = lambda ids: reaction_pushed.extend(ids)

        # First SSE connection: receives ready, edit, recall, reaction, local placeholder, then server disconnects
        stop1 = threading.Event()
        link_states = []
        recalled_seen = []

        def run_sse(stop_ev):
            b.listen_with_recall(
                lambda m: app.ingest([m], live=True),
                lambda st, why="": link_states.append((st, why)),
                stop_ev,
                lambda cid, mid: (recalled_seen.append((cid, mid)),
                                  app.store.mark_tombstone("7098135078504611868", cid, mid, state="recalled")),
            )

        t1 = threading.Thread(target=run_sse, args=(stop1,), daemon=True)
        t1.start()
        deadline = time.time() + 5
        while ("up", "") not in link_states and time.time() < deadline:
            time.sleep(0.02)
        self.assertIn(("up", ""), link_states)

        # Run initial three-chain reconcile (persists M101, M102, MR1 as history_backfill)
        stats = app.reconcile_now(include_audit=False)
        self.assertGreaterEqual(stats["main_stored"], 2)
        self.assertGreaterEqual(stats["thread_stored"], 1)
        self.assertEqual(app.store.sync_state_get("external", "7098135078504611868", "chat_main", "C10")["watermark_pos"], 102)
        self.assertEqual(app.store.sync_state_get("external", "7098135078504611868", "chat_thread", "C10:M101")["watermark_pos"], 5)

        # Push late duplicate of history message M101, an edited message, a local placeholder, a recall, and reaction
        self.srv.push_sse("message.upserted", {"chat_id": "C10", "message_id": "M101",
                                               "message": self.srv.messages_by_chat["C10"][0]}, ev_id="10")
        self.srv.push_sse("message.upserted", {
            "chat_id": "C10", "message_id": "M103",
            "message": {"id": "M103", "chat_id": "C10", "sender_id": "7098135078504611868", "mine": True,
                        "position": 103, "type": "TEXT", "text": "！编辑后的命令", "at": now, "edited": True},
        }, ev_id="11")
        self.srv.push_sse("message.upserted", {
            "chat_id": "C10", "message_id": "local:draft-99",
            "message": {"id": "local:draft-99", "chat_id": "C10", "position": 0, "text": "！本地草稿",
                        "is_local_placeholder": True},
        }, ev_id="12")
        self.srv.push_sse("message.recalled", {"chat_id": "C10", "message_id": "M102"}, ev_id="13")
        self.srv.push_sse("reaction.updated", {"chat_id": "C10", "message_id": "M101"}, ev_id="14")

        deadline = time.time() + 5
        while ("M101" not in reaction_pushed or ("C10", "M102") not in recalled_seen) and time.time() < deadline:
            time.sleep(0.02)

        # Force disconnect & reconnect with expired Last-Event-ID -> triggers resync_required
        self.srv.close_sse_clients()
        t1.join(timeout=3)
        self.assertEqual(b._last_event_id, "14")
        b._last_event_id = "expired-cursor"

        stop2 = threading.Event()
        t2 = threading.Thread(target=run_sse, args=(stop2,), daemon=True)
        t2.start()
        self.assertTrue(reconcile_done.wait(timeout=5), "resync_required must trigger three-chain reconcile")
        stop2.set()
        self.srv.close_sse_clients()
        t2.join(timeout=3)

        # Verify Last-Event-ID was sent on reconnect
        ev_reqs = [r for r in self.srv.requests if r["path"] == "/v1/events"]
        self.assertGreaterEqual(len(ev_reqs), 2)
        self.assertEqual(ev_reqs[-1]["headers"].get("last-event-id"), "expired-cursor")
        self.assertIn("cursor_expired", resync_reasons)

        # Verify ZERO false triggers on history backfill, late duplicate, edit, local placeholder, or recall!
        self.assertEqual(agent_calls, [])
        self.assertIsNone(app.store.message("C10", "local:draft-99"))
        self.assertTrue(app.store.message("C10", "M102")["blocked"])

    # 4. Ordinary message threadId == id normalized to root_id == "" + topic_cards() never writes to store
    def test_thread_id_equals_id_normalization_and_topic_cards_readonly(self):
        # Ordinary main-stream message with thread_id == id and thread_position == None
        m_snake = normalize_message({
            "id": "7722414534878645212",
            "chat_id": "7613678490398772155",
            "sender_id": "7098135078504611868",
            "position": 349209,
            "thread_id": "7722414534878645212",
            "thread_position": None,
            "root_id": "7722414534878645212",
            "placement": "thread",
            "type": "TEXT",
            "text": "普通主流消息",
            "at": 1766479173,
        }, bound_user_id="7098135078504611868", chat_topic_mode=False)
        self.assertEqual(m_snake.root_id, "")
        self.assertEqual(m_snake.thread_id, "")
        self.assertEqual(m_snake.placement, "")

        # Real thread reply keeps root_id and thread_position
        m_reply = normalize_message({
            "id": "7722414534878645999",
            "chat_id": "7613678490398772155",
            "sender_id": "U2",
            "position": -1,
            "thread_id": "7722414534878645212",
            "thread_position": 2,
            "root_id": "7722414534878645212",
            "thread_message_type": "reply",
            "placement": "thread",
            "type": "TEXT",
            "text": "真正的话题回复",
            "at": 1766479200,
        }, bound_user_id="7098135078504611868", chat_topic_mode=False)
        self.assertEqual(m_reply.root_id, "7722414534878645212")
        self.assertEqual(m_reply.thread_position, 2)

        # topic_cards(): root card first, respects before & exclude_id, and NEVER writes to store
        self.srv.threads_by_root["ROOT_CARD"] = {
            "root": {"id": "ROOT_CARD", "chat_id": "C1", "position": 1, "type": "CARD", "text": "根卡片", "at": 100},
            "items": [
                {"id": "CARD_1", "chat_id": "C1", "position": -1, "root_id": "ROOT_CARD", "thread_position": 1,
                 "type": "CARD", "text": "回复卡片1", "at": 150},
                {"id": "TEXT_1", "chat_id": "C1", "position": -1, "root_id": "ROOT_CARD", "thread_position": 2,
                 "type": "TEXT", "text": "普通文字", "at": 160},
                {"id": "CARD_EXCL", "chat_id": "C1", "position": -1, "root_id": "ROOT_CARD", "thread_position": 3,
                 "type": "CARD", "text": "被排除", "at": 170},
                {"id": "CARD_LATE", "chat_id": "C1", "position": -1, "root_id": "ROOT_CARD", "thread_position": 4,
                 "type": "CARD", "text": "超时卡片", "at": 300},
            ],
            "has_older": False,
        }
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        b.login_direct()
        changes_before = app.store.changes
        cards = b.topic_cards("C1", "ROOT_CARD", before=200.0, exclude_id="CARD_EXCL", limit=8)
        self.assertEqual([c.id for c in cards], ["ROOT_CARD", "CARD_1"])
        self.assertEqual(app.store.changes, changes_before, "topic_cards must never write to store")
        self.assertIsNone(app.store.message("C1", "ROOT_CARD"))

    # 5. Recall tombstone strips retained content and survives later catch-up
    def test_recall_tombstone_strips_retained_content_and_resists_backfill(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)

        # Even if upstream sends recalled=True WITH original text & media, normalize strips them
        recalled_msg = normalize_message({
            "id": "M500", "chat_id": "C5", "sender_id": "U2", "position": 50,
            "type": "IMAGE", "text": "不应泄露的撤回原文", "markdown": "**绝密**",
            "media": [{"kind": "image", "resource_key": "img_secret"}],
            "at": 1700000000, "recalled": True,
        }, bound_user_id="7098135078504611868")
        self.assertEqual(recalled_msg.security_state, "recalled")
        self.assertEqual(recalled_msg.media, [])
        self.assertEqual(recalled_msg.markdown, "")
        self.assertNotIn("撤回原文", recalled_msg.text)

        app.ingest([recalled_msg], live=False)
        # Now a later catch-up sends an un-recalled copy with original text + media
        stale_backfill = normalize_message({
            "id": "M500", "chat_id": "C5", "sender_id": "U2", "position": 50,
            "type": "IMAGE", "text": "旧缓存里的原文",
            "media": [{"kind": "image", "resource_key": "img_secret"}],
            "at": 1700000000, "recalled": False,
        }, bound_user_id="7098135078504611868")
        app.ingest([stale_backfill], live=False)

        row = app.store.message("C5", "M500")
        self.assertEqual(row["text"], "[这条消息已撤回]")
        self.assertEqual(row["media"], [])
        self.assertTrue(row["blocked"])

        # Also verify DLP & restricted states strip media and set blocked=True
        dlp = normalize_message({"id": "M501", "chat_id": "C5", "position": 51, "text": "机密", "dlp_blocked": True})
        self.assertTrue(dlp.blocked)
        self.assertEqual(dlp.security_state, "dlp_blocked")
        self.assertNotIn("机密", dlp.text)

    # 5b. Baseline regression test for feishu-thread-tombstone (#21):
    # First-time history sync of a recalled thread reply MUST preserve root_id/thread_id while clearing
    # body/parent/media so thread_messages() returns the recall notice (100% consistent with origin/main).
    def test_feishu_thread_tombstone_preserves_root_and_thread_id(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)

        root_msg = normalize_message({
            "id": "ROOT_T1", "chat_id": "C_THREAD", "sender_id": "U1", "position": 10,
            "type": "TEXT", "text": "话题根消息", "at": 1700000100,
        }, bound_user_id="7098135078504611868")
        recalled_reply = normalize_message({
            "id": "REPLY_REC_1", "chat_id": "C_THREAD", "sender_id": "U2", "position": -1,
            "root_id": "ROOT_T1", "thread_id": "ROOT_T1", "parent_id": "ROOT_T1",
            "thread_position": 2, "thread_message_type": "reply", "placement": "thread",
            "type": "TEXT", "text": "已撤回的话题回复原文",
            "media": [{"kind": "image", "resource_key": "sec_k"}],
            "at": 1700000120, "recalled": True,
        }, bound_user_id="7098135078504611868")
        app.store.add_messages([root_msg], from_history=True, strict_origin=True, account_id=app.account.id)
        app.store.add_messages(
            [recalled_reply], from_history=True, thread_history=True,
            strict_origin=True, account_id=app.account.id,
        )

        # Verify stored tombstone row clears text/parent_id/media while strictly keeping root_id & thread_id
        stored = app.store.message("C_THREAD", "REPLY_REC_1")
        self.assertIsNotNone(stored)
        self.assertEqual(stored["text"], "[这条消息已撤回]")
        self.assertEqual(stored["parent_id"], "")
        self.assertEqual(stored["media"], [])
        self.assertTrue(stored["blocked"])
        self.assertEqual(stored["root_id"], "ROOT_T1")
        self.assertEqual(stored["thread_id"], "ROOT_T1")

        # Verify thread_messages() still returns both the root and the recalled reply notice
        trows = app.store.thread_messages("C_THREAD", "ROOT_T1", 50)
        self.assertEqual([r["id"] for r in trows], ["ROOT_T1", "REPLY_REC_1"])
        self.assertEqual(trows[1]["text"], "[这条消息已撤回]")

        # Subsequent stale un-recalled catch-up copy must NEVER revive text/media/parent or drop root_id
        late_copy = normalize_message({
            "id": "REPLY_REC_1", "chat_id": "C_THREAD", "sender_id": "U2", "position": -1,
            "root_id": "ROOT_T1", "thread_id": "ROOT_T1", "parent_id": "ROOT_T1",
            "thread_position": 2, "thread_message_type": "reply", "placement": "thread",
            "type": "TEXT", "text": "企图复活的正文", "at": 1700000120, "recalled": False,
        }, bound_user_id="7098135078504611868")
        app.store.add_messages(
            [late_copy], from_history=True, thread_history=True,
            strict_origin=True, account_id=app.account.id,
        )
        trows2 = app.store.thread_messages("C_THREAD", "ROOT_T1", 50)
        self.assertEqual([r["id"] for r in trows2], ["ROOT_T1", "REPLY_REC_1"])
        self.assertEqual(trows2[1]["text"], "[这条消息已撤回]")
        self.assertEqual(trows2[1]["parent_id"], "")

    def _thread_store(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)

        def add(mid, root, parent, thread, at, **kw):
            m = normalize_message({
                "id": mid, "chat_id": "C1", "sender_id": "U1", "position": 60 if root else 50, "root_id": root,
                "thread_id": thread, "parent_id": parent, "thread_message_type": "reply" if root else "root",
                "placement": "thread" if root else "", "type": "TEXT", "text": "说 " + mid, "at": 1700000000 + at,
            }, bound_user_id="7098135078504611868")
            app.store.add_messages([m], strict_origin=True, account_id=app.account.id, **dict({"from_history": False}, **kw))
        return app.store, add

    def test_replies_filed_under_another_reply_come_together_once_the_first_message_is_known(self):
        store, add = self._thread_store()
        # R could not be had when these came: each was named after the reply it answers
        add("A", "R", "R", "R", 1)
        add("B", "A", "A", "R", 2)
        add("C", "B", "B", "R", 3)
        self.assertEqual([r["id"] for r in store.thread_messages("C1", "R", 50)], ["A"])
        again = dict(from_history=True, thread_history=True)
        add("R", "", "", "", 0, **again)
        for mid, parent, at in (("A", "R", 1), ("B", "A", 2), ("C", "B", 3)):
            add(mid, "R", parent, "R", at, **again)
        self.assertEqual([r["id"] for r in store.thread_messages("C1", "R", 50)], ["R", "A", "B", "C"])
        self.assertEqual(store.message("C1", "C")["parent_id"], "B")

    def test_a_thread_named_by_no_message_is_mended_by_its_first_message_only(self):
        store, add = self._thread_store()
        again = dict(from_history=True, thread_history=True)
        add("R", "", "", "", 0)
        add("A", "R", "R", "T-1", 1)
        add("B", "A", "A", "T-1", 2)
        add("A", "B", "R", "T-1", 1, **again)  # a reading that names it after a reply does not undo what is right…
        self.assertEqual(store.message("C1", "A")["root_id"], "R")
        add("B", "R", "A", "T-2", 2, **again)  # …nor one of another thread
        self.assertEqual(store.message("C1", "B")["root_id"], "A")
        add("B", "R", "A", "T-1", 2, **again)
        self.assertEqual(store.message("C1", "B")["root_id"], "R")
        add("R2", "", "", "", 5)
        add("B", "R2", "A", "T-1", 2, **again)  # its first message is known, and is none of another's
        self.assertEqual(store.message("C1", "B")["root_id"], "R")
        add("C", "B", "B", "T-1", 3)
        add("C", "A", "B", "T-1", 3, **again)  # one reply is no better than another
        self.assertEqual(store.message("C1", "C")["root_id"], "B")

    def test_a_thread_read_by_the_name_of_one_of_its_replies_is_whole(self):
        store, add = self._thread_store()
        again = dict(from_history=True, thread_history=True)
        add("A", "R", "R", "R", 1)
        add("B", "A", "A", "R", 2)
        add("C", "A", "B", "R", 3)
        add("R", "", "", "", 0, **again)
        add("B", "R", "A", "R", 2, **again)  # C is still filed under A
        for by_time in (True, False):
            self.assertEqual([r["id"] for r in store.thread_messages("C1", "A", 50, by_time=by_time)][-3:],
                             ["A", "B", "C"], by_time)
        self.assertEqual([r["id"] for r in store.thread_messages("C1", "A", 50, by_time=True)], ["R", "A", "B", "C"])
        self.assertEqual([r["id"] for r in store.thread_messages("C1", "A", 2, by_time=True)], ["B", "C"])
        at_c = next(r for r in store.thread_messages("C1", "A", 50, by_time=True) if r["id"] == "C")
        self.assertEqual([r["id"] for r in store.thread_messages("C1", "A", 50, by_time=True, before=(at_c["at"], 0))],
                         ["R", "A", "B"])

    def test_a_guessed_name_gives_way_to_the_first_message_and_never_replaces_it(self):
        store, add = self._thread_store()
        again = dict(from_history=True, thread_history=True)
        add("A", "T-1", "gone", "T-1", 1)  # named by the thread's id, which no message has
        add("R", "", "", "", 0, **again)
        add("A", "R", "gone", "T-1", 1, **again)
        self.assertEqual(store.message("C1", "A")["root_id"], "R")
        add("A", "T-1", "gone", "T-1", 1, **again)
        self.assertEqual(store.message("C1", "A")["root_id"], "R")

    def test_in_a_topic_chat_the_thread_is_renamed_with_its_first_message(self):
        store, add = self._thread_store()
        again = dict(from_history=True, thread_history=True)
        add("A", "R", "R", "R", 1)
        add("B", "A", "A", "A", 2)  # (there both name the first message)
        add("R", "", "", "", 0, **again)
        add("B", "R", "A", "R", 2, **again)
        row = store.message("C1", "B")
        self.assertEqual((row["root_id"], row["thread_id"]), ("R", "R"))
        self.assertEqual([r["id"] for r in store.thread_messages("C1", "R", 50)], ["R", "A", "B"])

    def test_a_thread_asked_for_by_one_of_its_replies_has_that_reply_too(self):
        b = self._make_backend()
        b.login_direct()

        def raw(mid, root, parent):
            return {"id": mid, "chat_id": "C1", "sender_id": "U1", "position": 60, "root_id": root, "thread_id": root,
                    "parent_id": parent, "thread_message_type": "reply" if root else "root", "type": "TEXT",
                    "text": "说 " + mid, "at": 1700000000}
        doc = {"root": raw("R", "", ""), "items": [raw("A", "R", "R"), raw("B", "R", "A")], "has_older": False}
        with mock.patch.object(b._require_client(), "get_json", return_value=doc):
            page = b.thread_history_page("C1", "A")
            self.assertEqual((page["root"].id, [(m.id, m.root_id) for m in page["items"]]), ("R", [("A", "R"), ("B", "R")]))
            doc["root"] = None
            self.assertEqual([m.id for m in b.thread_history_page("C1", "A")["items"]], ["A", "B"])
            doc["root"] = raw("R", "", "")
            doc["items"].append(raw("R", "", ""))
            self.assertEqual([m.id for m in b.thread_history_page("C1", "R")["items"]], ["A", "B"])

    # 6. Bidirectional lx1: & ext1: media refs + file 403 never downgrades
    def test_media_refs_bidirectional_and_file_403_no_downgrade(self):
        self.srv.media_blobs[("image", "img_key_1")] = ("image/png", b"\x89PNG\r\n\x1a\nDATA")
        self.srv.media_blobs[("image", "file_secret_key")] = ("application/octet-stream", b"SHOULD_NOT_BE_READ")
        self.srv.file_403_keys.add("file_secret_key")

        b = self._make_backend()
        b.login_direct()

        lx_ref = "lx1:image:1001:2002:img_key_1"
        ext_ref = encode_ref("image", "1001", "2002", "img_key_1")
        self.assertTrue(ext_ref.startswith("ext1:image:"))
        self.assertEqual(decode_ref(lx_ref).resource_key, "img_key_1")
        self.assertEqual(decode_ref(ext_ref).resource_key, "img_key_1")

        # Both lx1: and ext1: download identical bytes via ExternalBackend
        m1, d1 = b.media(lx_ref, 1024 * 1024)
        m2, d2 = b.media(ext_ref, 1024 * 1024)
        self.assertEqual((m1, d1), ("image/png", b"\x89PNG\r\n\x1a\nDATA"))
        self.assertEqual((m2, d2), (m1, d1))

        # Legacy larkagentx.parse_ref also parses ext1: refs (bidirectional compatibility!)
        from openmate_feishu import larkagentx
        self.assertEqual(larkagentx.parse_ref(ext_ref), ("image", "1001", "2002", "img_key_1"))

        # File 403 -> rejected, and strictly 1 media request (NEVER falls back to kind=image!)
        before = len(self.srv.requests)
        file_ref = encode_ref("file", "1001", "2003", "file_secret_key")
        with self.assertRaises(BackendError) as ctx:
            b.media(file_ref, 1024 * 1024)
        self.assertEqual(ctx.exception.kind, "rejected")
        media_reqs = [r for r in self.srv.requests[before:] if r["path"] == "/v1/media"]
        self.assertEqual(len(media_reqs), 1)
        self.assertEqual(media_reqs[0]["query"]["kind"], "file")

        # Too-large media is cut off cleanly
        with self.assertRaises(BackendError) as ctx2:
            b.media(ext_ref, 4)
        self.assertEqual(ctx2.exception.kind, "too_large")

    # 7. Long cursor (> 10,000 chars) works through lookup.py's 8192-char limit via short handles
    def test_long_cursor_short_handle_pagination_and_upstream_failure(self):
        long_cursor = "C" * 15000
        self.srv.search_pages[("预算", False, "")] = {
            "items": [{"id": "S1", "chat_id": "C1", "position": 1, "sender_id": "U2", "text": "第一页预算", "at": 1700000000}],
            "next_cursor": long_cursor,
            "has_more": True,
            "source": "remote",
            "upstream_ok": True,
        }
        self.srv.search_pages[("预算", False, long_cursor)] = {
            "items": [{"id": "S2", "chat_id": "C1", "position": 2, "sender_id": "U2", "text": "第二页预算", "at": 1700000010}],
            "next_cursor": "",
            "has_more": False,
            "source": "remote",
            "upstream_ok": True,
        }
        self.srv.search_pages[("故障词", False, "")] = {
            "items": [],
            "next_cursor": "",
            "has_more": False,
            "source": "local",
            "upstream_ok": False,
        }

        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)
        app.creds = "present"
        app.link = "up"

        # Page 1 through real lookup.search_messages
        p1 = lookup.search_messages(app, {"query": "预算", "limit": 20})
        self.assertEqual(p1["source"], "feishu")
        self.assertTrue(p1["more"])
        self.assertLess(len(p1["next"]), 512, "short handle must stay far below 8192 bytes")

        # Page 2 using s1. cursor seamlessly restores the 15,000-char upstream cursor
        p2 = lookup.search_messages(app, {"cursor": p1["next"], "limit": 20})
        self.assertEqual(p2["source"], "feishu")
        self.assertEqual([h["id"] for h in p2["hits"]], ["S2"])
        self.assertFalse(p2["more"])

        # Verify CursorStore rejects scope mismatch and TTL expiry
        now_box = [1000.0]
        cs = CursorStore(app.store, clock=lambda: now_box[0], ttl=60.0)
        h = cs.put("X" * 12000, account_id="U1", backend_id="external", kind="messages", scope={"query": "a"})
        self.assertEqual(cs.get(h, account_id="U1", backend_id="external", kind="messages", scope={"query": "a"}), "X" * 12000)
        with self.assertRaises(BackendError):
            cs.get(h, account_id="U1", backend_id="external", kind="messages", scope={"query": "b"})
        now_box[0] += 61.0
        with self.assertRaises(BackendError):
            cs.get(h, account_id="U1", backend_id="external", kind="messages", scope={"query": "a"})

        # upstream_ok=False falls back cleanly to source="local" instead of fake empty feishu result
        p_fail = lookup.search_messages(app, {"query": "故障词", "limit": 20})
        self.assertEqual(p_fail["source"], "local")

    # 8. muted_known=False blocks ordinary group archiving
    def test_muted_known_false_blocks_group_archive(self):
        self.srv.conversations = [
            {"id": "G_UNKNOWN", "kind": "group", "name": "MutedUnknown", "muted": False, "muted_known": False},
            {"id": "G_NORMAL", "kind": "group", "name": "NormalGroup", "muted": False, "muted_known": True},
        ]
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)
        app.creds = "present"
        app.link = "up"

        # chat_mute returns None when muted_known is False, False when muted_known is True
        self.assertIsNone(b.chat_mute("G_UNKNOWN"))
        self.assertIs(b.chat_mute("G_NORMAL"), False)

        app.store.upsert_chat(Chat(id="G_UNKNOWN", kind="group", name="MutedUnknown", muted=False, muted_known=False))
        app.store.add_messages([Message(id="M90", chat_id="G_UNKNOWN", position=1, text="group chat", at=time.time())],
                               from_history=False)
        out = app.m_archive_changes({"cursor": "0", "limit": 10})
        self.assertEqual(out["batches"], [], "muted_known=False must block ordinary group archiving")

    # 9. Read-only mode: 403 never escalates to write token + all write methods rejected with 0 HTTP calls
    def test_readonly_403_no_token_escalation_and_all_writes_rejected(self):
        self.srv.force_403_paths.add("/v1/search/people")
        b = self._make_backend()
        b.login_direct()

        before = len(self.srv.requests)
        with self.assertRaises(BackendError) as ctx:
            b.search("张三")
        self.assertEqual(ctx.exception.kind, "rejected")
        reqs = [r for r in self.srv.requests[before:] if r["path"] == "/v1/search/people"]
        self.assertEqual(len(reqs), 1, "403 must NOT retry or escalate token")
        self.assertEqual(reqs[0]["headers"]["authorization"], "Bearer " + self.srv.read_token)
        self.assertNotIn(self.srv.write_token, reqs[0]["headers"]["authorization"])

        # All write methods must raise SendRejected with 0 HTTP requests sent
        before_writes = len(self.srv.requests)
        write_calls = [
            lambda: b.send("C1", "hello"),
            lambda: b.send_image("C1", "/tmp/a.png"),
            lambda: b.send_file("C1", b"abc", "a.txt", "text/plain"),
            lambda: b.edit("C1", "M1", "edited"),
            lambda: b.recall("C1", "M1"),
            lambda: b.react("C1", "M1", "THUMBSUP"),
            lambda: b.unreact("C1", "M1", "THUMBSUP"),
            lambda: b.mark_read("C1", "M1", 1),
            lambda: b.create_chat("U2"),
            lambda: b.reply_doc_comment("https://feishu.cn/docx/x", "c1", "hi"),
        ]
        for fn in write_calls:
            with self.assertRaises(SendRejected):
                fn()
        self.assertEqual(len(self.srv.requests), before_writes, "write methods must make 0 HTTP calls in Phase 2A")

    # 10. Client transport security, member read-only guard, backend_select, and richmd decoupling
    def test_client_security_backend_select_and_decoupling(self):
        # Plain http allowed only for loopback; remote must be https
        with self.assertRaises(BadSetting) as ctx:
            ExternalClient("http://192.168.1.50:8082", "tok")
        self.assertEqual(ctx.exception.what, "insecure")
        self.assertIsNotNone(ExternalClient("https://example.com:8443", "tok"))
        self.assertIsNotNone(ExternalClient("http://127.0.0.1:8082", "tok"))
        self.assertIsNotNone(ExternalClient("http://localhost:8082", "tok"))

        # Redirects are refused (never followed)
        self.srv.force_redirect_paths.add("/v1/conversations")
        c = ExternalClient(self.srv.url, self.srv.read_token)
        with self.assertRaises(ExternalClientError) as rctx:
            c.get_json("/v1/conversations")
        self.assertEqual(rctx.exception.code, "REDIRECT_FORBIDDEN")

        # Forbidden /members/entities and /auth/session routes blocked client-side before sending any bytes
        before = len(self.srv.requests)
        with self.assertRaises(ExternalClientError):
            c.call_json("POST", "/v1/conversations/C1/members/entities", body={})
        with self.assertRaises(ExternalClientError):
            c.call_json("DELETE", "/v1/auth/session")
        self.assertEqual(len(self.srv.requests), before)

        # Read-only members contract matches openmate_feishu.members
        self.srv.members_by_chat["C1"] = {
            "items": [
                {"id": "U1", "name": "张三", "group_nickname": "阿三", "kind": "human"},
                {"id": "B1", "name": "助手", "group_nickname": "", "kind": "bot"},
            ],
            "partial": False,
        }
        b = self._make_backend()
        b.login_direct()
        roster = b.chat_members("C1")
        self.assertEqual(roster[0], {"id": "U1", "name": "阿三", "real_name": "张三", "kind": "user", "partial": False})
        self.assertEqual(roster[1]["kind"], "bot")

        # backend_select & launch.decide: hub_url selects external without execing larkx_python
        self.assertEqual(backend_select.select_backend({}, {"hub_url": "http://127.0.0.1:8082"}), "external")
        self.assertEqual(backend_select.select_backend({}, {}), "larkagentx")
        self.assertEqual(backend_select.select_backend({"OPENMATE_BACKEND": "fixture"}, {"hub_url": "http://127.0.0.1:8082"}), "fixture")
        self.assertEqual(
            launch.decide({}, {"hub_url": "http://127.0.0.1:8082", "larkx_python": "/nonexistent/python"},
                          check=lambda p: self.fail("must not probe larkx_python in external mode")),
            ("stay", ""),
        )

        # richmd.py must not import .larkagentx directly
        richmd_path = os.path.join(EXT_DIR, "openmate_feishu", "richmd.py")
        with open(richmd_path, encoding="utf-8") as f:
            richmd_src = f.read()
        tree = ast.parse(richmd_src, filename=richmd_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "larkagentx" in node.module:
                self.fail("richmd.py must not import larkagentx")

        # rich_text.render_parts handles real mentions, quote/code flags, and inline emotion keys
        rp = rich_text.render_parts([
            {"kind": "at", "user_id": "7098135078504611868", "text": "@测试用户"},
            {"kind": "text", "text": " "},
            {"kind": "code", "text": "！示例命令"},
            {"kind": "emotion", "key": "THUMBSUP"},
        ], bound_user_id="7098135078504611868")
        self.assertTrue(rp.at_me)
        self.assertTrue(rp.starts_code)
        self.assertTrue(rp.has_code)
        self.assertIn("[表情:THUMBSUP]", rp.text)

    def test_pinned_chats_read_state_reactions_docs_cursor_deleted_and_cli_services(self):
        self.srv.conversations = [
            {"id": "C_LOW", "kind": "group", "name": "LowPin", "pinned": True, "pinned_rank_ms": 1000, "muted_known": True},
            {"id": "C_HIGH", "kind": "group", "name": "HighPin", "pinned": True, "pinned_rank_ms": 5000, "muted_known": True},
            {"id": "C_NONE", "kind": "group", "name": "Unpinned", "pinned": False, "pinned_rank_ms": 0, "muted_known": True},
        ]
        self.srv.reactions_by_msg["M_RX"] = [{"key": "THUMBSUP", "count": 3, "mine": False}]
        self.srv.read_state_by_msg["M_RX"] = {
            "read_count": 2, "unread_count": 1,
            "read_users": ["U1", "U2"], "unread_users": ["U3"],
        }
        long_doc_cursor = "D" * 14000
        self.srv.doc_pages[""] = {
            "items": [{"id": "doc1", "title": "季度规划", "url": "https://feishu.cn/docx/doc1", "doc_type": "docx", "owner": "张三"}],
            "next_cursor": long_doc_cursor,
            "has_more": True,
        }
        self.srv.doc_pages[long_doc_cursor] = {
            "items": [{"id": "doc2", "title": "复盘报告", "url": "https://feishu.cn/docx/doc2", "doc_type": "docx", "owner": "李四"}],
            "next_cursor": "",
            "has_more": False,
        }
        self.srv.messages_by_id["M_DEL_ONLY"] = {
            "id": "M_DEL_ONLY", "chat_id": "C_HIGH", "position": 9, "type": "TEXT",
            "text": "deleted", "at": 1700000000, "deleted": True, "recalled": False,
        }

        b = openmate_feishu.make_backend({"hub_url": self.srv.url, "hub_account": "primary"}, self.tmp)
        self.assertIsInstance(b, ExternalBackend)
        b.secrets = {"hub_read_token": self.srv.read_token}
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account)
        app._remember_account(done.account)
        app.creds = "present"
        app.link = "up"

        # pinned_chats ordered by pinned_rank_ms desc
        self.assertEqual(b.pinned_chats(), ["C_HIGH", "C_LOW"])

        # reactions & read_state read-only endpoints
        self.assertEqual(b.reaction_counts(["M_RX"]), {"M_RX": [{"key": "THUMBSUP", "count": 3, "mine": False}]})
        rs = b.message_read_state("C_HIGH", "M_RX")
        self.assertEqual(rs["read_count"], 2)
        self.assertEqual(rs["unread_user_ids"], ["U3"])

        # search_docs with > 10,000 char cursor through lookup.py
        dp1 = lookup.search_docs(app, {"query": "规划", "limit": 20})
        self.assertEqual([h["token"] for h in dp1["hits"]], ["doc1"])
        self.assertLess(len(dp1["next"]), 512)
        dp2 = lookup.search_docs(app, {"cursor": dp1["next"], "limit": 20})
        self.assertEqual([h["token"] for h in dp2["hits"]], ["doc2"])
        self.assertFalse(dp2["more"])

        # message.deleted verifies via GET /v1/messages/:id and does NOT falsely invoke on_recalled
        recalled_ids = []
        b._handle_deleted_event("C_HIGH", "M_DEL_ONLY", lambda cid, mid: recalled_ids.append((cid, mid)))
        self.assertEqual(recalled_ids, [])
        self.assertTrue(app.store.message("C_HIGH", "M_DEL_ONLY")["blocked"])
        self.assertEqual(app.store.message("C_HIGH", "M_DEL_ONLY")["text"], "[这条消息已删除]")

        # lark-cli companion services construct cleanly under ExternalBackend (without starting threads when connector_on=False)
        app.connector_on = False
        openmate_feishu._start_services(app)
        for svc_name in ("meetings", "approvals", "mail", "cli_watch"):
            self.assertIsNotNone(getattr(app, svc_name, None), "%s should construct in external mode" % svc_name)
        self.assertFalse(b.doc_auto_reply_supported)

    def test_codex_review_regressions_404_delete_tombstone_media_search_and_markdown(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        done = b.login_direct()
        app._bind_account(done.account, proof=done.proof)
        app._remember_account(done.account)

        # 1. message.deleted with authoritative 404 clears local text, markdown, and media
        app.store.upsert_chat(Chat(id="C9", kind="group", name="G9"))
        app.ingest([Message(id="M404", chat_id="C9", position=1, text="secret body",
                            markdown="**secret**", at=1700000000)], live=False)
        b._handle_deleted_event("C9", "M404", lambda _c, _m: None)
        row404 = app.store.message("C9", "M404")
        self.assertTrue(row404["blocked"])
        self.assertEqual(row404["text"], "[这条消息已删除]")
        self.assertIsNotNone(app.store.is_tombstoned("7098135078504611868", "C9", "M404"))

        # 2. Tombstone blocks media() even after message row was pruned from messages table
        self.srv.media_blobs[("image", "pruned_key")] = ("image/png", b"IMG")
        app.store.mark_tombstone("7098135078504611868", "C9", "M_PRUNED", state="recalled", clear_message=False)
        self.assertIsNone(app.store.message("C9", "M_PRUNED"))
        with self.assertRaises(BackendError) as mctx:
            b.media(encode_ref("image", "C9", "M_PRUNED", "pruned_key"), 1024 * 1024)
        self.assertEqual(mctx.exception.kind, "rejected")

        # 3. Remote search filters out locally tombstoned, recalled, and local:* hits
        self.srv.search_pages[("机密", False, "")] = {
            "items": [
                {"id": "M404", "chat_id": "C9", "position": 1, "sender_id": "U2", "text": "已删机密原文"},
                {"id": "local:99", "chat_id": "C9", "position": 2, "sender_id": "U2", "text": "占位机密"},
                {"id": "M_REC_HIT", "chat_id": "C9", "position": 3, "sender_id": "U2", "text": "撤回机密", "recalled": True},
                {"id": "M_OK", "chat_id": "C9", "position": 4, "sender_id": "U2", "text": "公开结果"},
            ],
            "next_cursor": "",
            "has_more": False,
            "source": "remote",
            "upstream_ok": True,
        }
        res = b.search_messages("机密")
        self.assertEqual([h["id"] for h in res["hits"]], ["M_OK"])

        # 4. Raw unsanitized markdown from external service is ignored; only render_parts() output is kept
        unsafe = normalize_message({
            "id": "M_MD", "chat_id": "C9", "position": 5, "type": "TEXT",
            "text": "hello", "markdown": "[click](javascript:alert(1)) <script>x</script>", "at": 1700000000,
        })
        self.assertEqual(unsafe.markdown, "")

        # 4b. Non-numeric heading level in parts[] degrades safely without raising ValueError
        bad_heading = rich_text.render_parts([{"kind": "heading", "level": "h2", "text": "Title"}])
        self.assertIn("# Title", bad_heading.markdown)

        # 5. Missing tenant_id in /v1/identity after binding is rejected and does NOT wipe bound tenant
        self.srv.identity = dict(self.srv.identity, tenant_id="")
        with self.assertRaises(BackendError):
            b.prepare_restore(done.credentials)
        self.assertEqual(b._bound_tenant_id, "tenant_alpha")

        # 6. check_public_boundary works when sys.stdlib_module_names is absent (Python 3.9 fallback)
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        try:
            import check_public_boundary as cpb
            orig_attr = getattr(sys, "stdlib_module_names", None)
            if orig_attr is not None:
                delattr(sys, "stdlib_module_names")
            try:
                self.assertEqual(cpb.check_stdlib_only("core/openmate_core/t.py",
                                                       "from __future__ import annotations\nimport json\nimport http.client\n"), [])
                self.assertTrue(cpb.check_stdlib_only("core/openmate_core/t.py", "import third_party_pkg\n"))
            finally:
                if orig_attr is not None:
                    sys.stdlib_module_names = orig_attr
        finally:
            sys.path.remove(os.path.join(ROOT, "scripts"))


if __name__ == "__main__":
    unittest.main()
