"""Phase 2B end-to-end contract tests for openmate-feishu neutral external backend controlled writes.

Spins up a real local ThreadingHTTPServer speaking OpenMate External IM Protocol v1 (Section 1 + Section 4):
  POST /v1/conversations/dm
  POST /v1/conversations/:id/messages
  POST /v1/messages/:id/replies

Verifies every Phase 2B safety invariant and acceptance criterion:
1. Timeout / disconnect / 5xx / 202 {"message_id":"local:123"} / empty message_id -> write_journal 'uncertain';
   process restart, same-request retry, and switching back to larkagentx backend all cause 0 resends.
2. Old backend confirmation card rejected by confirm_scopes after switching to external backend.
3. External confirm_only + auto_reply=True -> group @me produces draft only, 0 calls to send/react/edit.
4. create_dm returning empty chat_id or wrong peer_id -> SendRejected, 0 follow-up message sends.
5. send_reply / send passing root, in_thread, to_chat=True, mentions, rich, attachments, topic_mode,
   recalled/wrong-chat/thread target -> all SendRejected with 0 write HTTP calls (never downgraded).
6. Strict read/write token isolation: read 403 NEVER escalates to hub_write_token; missing hub_write_token
   automatically stays readonly_mode=True; reads_only() blocks writes; write headers strictly verified.
7. 409 IDENTITY_MISMATCH / 404 / 403 / 400 -> definite failure (failed_definite/rejected), new request allowed.
8. Happy path end-to-end: create_dm + send_text + send_reply(direct) + messaging.py external mode.
"""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT_DIR))
for p in (os.path.join(ROOT, "core"), EXT_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import openmate_feishu
from openmate_feishu import messaging
from openmate_feishu.external import (
    ExternalBackend,
    ExternalClient,
    ExternalClientError,
    ExternalWriteClient,
)
from openmate_core import tools as toolmod
from openmate_core import write_gate
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from openmate_core.backend import Account, Backend, BackendError, Chat, Message, SendRejected, UncertainWriteError
from openmate_core.people import People
from openmate_core.platform import Timing
from openmate_core.store import Store
from openmate_core.wire import RPCError


class _NullPeer:
    def call(self, method, params=None, timeout=None):
        return {}

    def notify(self, method, params=None):
        pass


class _LegacySpyBackend(Backend):
    backend_id = "larkagentx"
    forbids_account_switch = False
    readonly_mode = False

    def __init__(self):
        self.sends = []

    def login_start(self):
        raise NotImplementedError

    def login_poll(self, state):
        raise NotImplementedError

    def login_finish(self, state):
        raise NotImplementedError

    def restore(self, credentials):
        return Account(id="7098135078504611868", name="测试用户")

    def logout(self):
        pass

    def listen(self, on_message, on_link, stop):
        pass

    def recent_chats(self, limit):
        return []

    def chat_info(self, chat_id):
        return Chat(id=chat_id, kind="group", name="普通群")

    def history(self, chat_id, before_position=None, limit=50):
        return []

    def search(self, query, limit=20):
        return []

    def user_name(self, user_id, chat_id=None):
        return user_id

    def media(self, ref, max_bytes):
        raise BackendError("no media", "not_found")

    def create_chat(self, user_id):
        return "DM_" + user_id

    def send(self, chat_id, text, reply_to=None, root=None, to_chat=False, **kwargs):
        self.sends.append((chat_id, text, reply_to, root))
        return "LX_M_%d" % len(self.sends)


class _FakeWriteProtocolServer:
    """Fake HTTP/1.1 server implementing Protocol v1 Section 1 + Section 4 controlled writes."""

    def __init__(self):
        self.read_token = "read_tok_2b_only"
        self.write_token = "write_tok_2b_only"
        self.identity = {
            "authenticated": True,
            "synced": True,
            "account_slot": "primary",
            "user_id": "7098135078504611868",
            "tenant_id": "tenant_2b",
            "name": "测试用户",
            "open_id": "",
        }
        self.conversations = {
            "C_GROUP": {"id": "C_GROUP", "kind": "group", "name": "普通群", "topic_mode": False, "muted": False, "muted_known": True},
            "C_TOPIC": {"id": "C_TOPIC", "kind": "group", "name": "话题群", "topic_mode": True, "muted": False, "muted_known": True},
            "C_DM_U2": {"id": "C_DM_U2", "kind": "dm", "name": "张三", "peer_id": "U2", "topic_mode": False, "muted": False, "muted_known": True},
        }
        self.messages = {
            "M_MAIN": {
                "id": "M_MAIN", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 10, "type": "TEXT", "text": "主流消息", "at": 1700000000,
                "recalled": False, "deleted": False,
            },
            "M_RECALLED": {
                "id": "M_RECALLED", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 11, "type": "TEXT", "text": "已撤回", "at": 1700000001,
                "recalled": True, "deleted": False,
            },
            "M_THREAD_REPLY": {
                "id": "M_THREAD_REPLY", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 0, "root_id": "M_MAIN", "thread_id": "T_1", "thread_position": 1,
                "type": "TEXT", "text": "话题内回复", "at": 1700000002,
                "recalled": False, "deleted": False,
            },
            "M_THREAD_ID_ONLY": {
                "id": "M_THREAD_ID_ONLY", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 0, "root_id": "", "thread_id": "T_ONLY_1", "thread_position": 2,
                "type": "TEXT", "text": "仅带 thread_id 的话题内消息", "at": 1700000004,
                "recalled": False, "deleted": False,
            },
            "M_LOCAL_TPOS": {
                "id": "M_LOCAL_TPOS", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 0, "root_id": "", "thread_id": "", "thread_position": 3, "placement": "thread",
                "type": "TEXT", "text": "本地缓存缺 thread_position 的话题消息", "at": 1700000005,
                "recalled": False, "deleted": False,
            },
            "M_OTHER_CHAT": {
                "id": "M_OTHER_CHAT", "chat_id": "C_OTHER", "sender_id": "U2", "sender_name": "张三",
                "position": 1, "type": "TEXT", "text": "别群消息", "at": 1700000003,
                "recalled": False, "deleted": False,
            },
        }
        self.dm_override = None       # callable(body, headers) -> (status, dict)
        self.send_override = None     # callable(chat_id, body, headers) -> (status, dict) | "drop" | ("sleep", sec)
        self.reply_override = None    # callable(msg_id, body, headers) -> (status, dict) | "drop" | ("sleep", sec)
        self.force_read_403 = set()
        self.force_read_503 = set()
        self.requests = []
        self.write_requests = []
        self._seq = 0
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()

    def _next_mid(self, prefix="M_SRV_"):
        with self._lock:
            self._seq += 1
            return "%s%d" % (prefix, self._seq)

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
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except OSError:
                    pass

            def _drop_conn(self):
                self.close_connection = True
                try:
                    self.request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    self.request.close()
                except OSError:
                    pass

            def _record(self, method, path, body, is_write=False):
                rec = {
                    "method": method,
                    "path": path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                with srv._lock:
                    srv.requests.append(rec)
                    if is_write:
                        srv.write_requests.append(rec)
                return rec

            def _check_read_auth(self):
                if self.headers.get("Authorization") != "Bearer " + srv.read_token:
                    self._send_json(401, {"error": {"code": "AUTH_REQUIRED", "message": "need read token", "recoverable": False}})
                    return False
                return True

            def _check_write_auth_and_identity(self):
                if self.headers.get("Authorization") != "Bearer " + srv.write_token:
                    self._send_json(403, {"error": {"code": "READ_ONLY_FORBIDDEN", "message": "write token required", "recoverable": False}})
                    return False
                exp_u = self.headers.get("X-OpenMate-Expected-User") or ""
                exp_t = self.headers.get("X-OpenMate-Expected-Tenant") or ""
                exp_a = self.headers.get("X-OpenMate-Account") or ""
                cid = self.headers.get("X-OpenMate-Client-Id") or ""
                if not cid:
                    self._send_json(400, {"error": {"code": "REJECTED", "message": "missing X-OpenMate-Client-Id", "recoverable": False}})
                    return False
                if (exp_u != srv.identity["user_id"]
                        or exp_t != srv.identity["tenant_id"]
                        or (exp_a and exp_a != srv.identity["account_slot"])):
                    self._send_json(409, {"error": {"code": "IDENTITY_MISMATCH", "message": "identity header mismatch", "recoverable": False}})
                    return False
                return True

            def do_GET(self):
                u = urlsplit(self.path)
                path = u.path
                self._record("GET", path, None, is_write=False)
                if not self._check_read_auth():
                    return
                if path in srv.force_read_403:
                    self._send_json(403, {"error": {"code": "READ_ONLY_FORBIDDEN", "message": "forbidden", "recoverable": False}})
                    return
                if path in srv.force_read_503:
                    self._send_json(503, {"error": {"code": "UPSTREAM_NOT_READY", "message": "chat lookup unavailable", "recoverable": True}})
                    return
                if path == "/v1/health":
                    self._send_json(200, {"ok": True, "protocol_version": 1, "mode": "confirm_only", "upstream": {"state": "live"}})
                    return
                if path == "/v1/identity":
                    self._send_json(200, dict(srv.identity))
                    return
                if path.startswith("/v1/conversations/"):
                    cid = path.split("/", 3)[3]
                    conv = srv.conversations.get(cid)
                    if conv is None:
                        self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "chat not found", "recoverable": False}})
                        return
                    self._send_json(200, dict(conv))
                    return
                if path.startswith("/v1/messages/"):
                    mid = path.split("/", 3)[3]
                    msg = srv.messages.get(mid)
                    if msg is None:
                        self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "message not found", "recoverable": False}})
                        return
                    self._send_json(200, dict(msg))
                    return
                if path == "/v1/search/people":
                    self._send_json(200, {"items": []})
                    return
                self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "unknown route", "recoverable": False}})

            def do_POST(self):
                u = urlsplit(self.path)
                path = u.path
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                self._record("POST", path, body, is_write=True)
                if not self._check_write_auth_and_identity():
                    return

                # 1. POST /v1/conversations/dm
                if path == "/v1/conversations/dm":
                    if srv.dm_override is not None:
                        res = srv.dm_override(body, self.headers)
                        if res == "drop":
                            self._drop_conn()
                            return
                        status, doc = res
                        self._send_json(status, doc)
                        return
                    uid = str(body.get("user_id") or "")
                    cid = "C_DM_" + uid
                    srv.conversations[cid] = {"id": cid, "kind": "dm", "name": "私聊" + uid, "peer_id": uid,
                                              "topic_mode": False, "muted": False, "muted_known": True}
                    self._send_json(200, {"created": True, "chat_id": cid, "peer_id": uid})
                    return

                # 2. POST /v1/conversations/:id/messages
                if path.startswith("/v1/conversations/") and path.endswith("/messages"):
                    chat_id = path[len("/v1/conversations/"):-len("/messages")]
                    if srv.send_override is not None:
                        res = srv.send_override(chat_id, body, self.headers)
                        if res == "drop":
                            self._drop_conn()
                            return
                        if isinstance(res, tuple) and res[0] == "sleep":
                            time.sleep(res[1])
                            self._send_json(200, {"message_id": srv._next_mid(), "chat_id": chat_id, "confirmed": True})
                            return
                        status, doc = res
                        self._send_json(status, doc)
                        return
                    mid = srv._next_mid("M_TEXT_")
                    self._send_json(200, {"message_id": mid, "chat_id": chat_id, "confirmed": True})
                    return

                # 3. POST /v1/messages/:id/replies
                if path.startswith("/v1/messages/") and path.endswith("/replies"):
                    target_mid = path[len("/v1/messages/"):-len("/replies")]
                    if srv.reply_override is not None:
                        res = srv.reply_override(target_mid, body, self.headers)
                        if res == "drop":
                            self._drop_conn()
                            return
                        status, doc = res
                        self._send_json(status, doc)
                        return
                    if body.get("reply_mode") != "direct":
                        self._send_json(400, {"error": {"code": "REJECTED", "message": "only direct reply allowed", "recoverable": False}})
                        return
                    mid = srv._next_mid("M_REPLY_")
                    self._send_json(200, {
                        "message_id": mid,
                        "chat_id": str(body.get("chat_id") or ""),
                        "reply_to": target_mid,
                        "confirmed": True,
                    })
                    return

                self._send_json(404, {"error": {"code": "NOT_FOUND", "message": "unknown write route", "recoverable": False}})

        return Handler


class ExternalPhase2BContractTest(unittest.TestCase):
    def setUp(self):
        self.srv = _FakeWriteProtocolServer()
        self.addCleanup(self.srv.close)
        self.tmp = tempfile.mkdtemp(prefix="om-ext-2b-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _make_backend(self, *, write_mode="confirm_only", include_write_token=True):
        cfg = {
            "hub_url": self.srv.url,
            "hub_account": "primary",
            "hub_write_mode": write_mode,
        }
        b = ExternalBackend(cfg, self.tmp)
        sec = {"hub_read_token": self.srv.read_token}
        if include_write_token:
            sec["hub_write_token"] = self.srv.write_token
        b.secrets = sec
        return b

    def _make_app(self, backend, *, config_extra=None, store=None):
        plat = openmate_feishu.platform()
        plat.make_backend = lambda cfg, d: backend
        app = ConnectorApp(plat, timing=Timing(warm_pages=False, tail_sweep=0, done_check=3600), env={})
        app.peer = _NullPeer()
        app.data_dir = self.tmp
        app.config = {"hub_url": self.srv.url, "hub_account": "primary", "hub_write_mode": "confirm_only"}
        if config_extra:
            app.config.update(config_extra)
        app.secrets = dict(getattr(backend, "secrets", {}) or {})
        app.store = store if store is not None else Store(os.path.join(self.tmp, "openmate.db"))
        app.backend = backend
        if hasattr(backend, "attach_store"):
            backend.attach_store(app.store)
        if hasattr(backend, "login_direct") and isinstance(backend, ExternalBackend):
            done = backend.login_direct()
            app.account = done.account
        else:
            app.account = Account(id=self.srv.identity["user_id"], name=self.srv.identity["name"])
        app._owner = app.account.id
        app.creds = "present"
        app.link = "up"
        app.restored.set()
        app.store.meta_set("account_id", app.account.id)
        app._note_backend_generation()
        app.people = People(app)
        app.agent = AgentRunner(app)
        return app

    # 7. Happy path: create_dm + send_text + send_reply(direct) end-to-end on fake HTTP server
    def test_happy_path_create_dm_send_text_and_send_reply_direct(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群", topic=False))
        app.store.add_messages(
            [Message(id="M_MAIN", chat_id="C_GROUP", position=10, sender_id="U2", sender_name="张三",
                     text="主流消息", at=1700000000.0)],
            from_history=True, strict_origin=True, account_id=app.account.id,
        )

        # (a) create_dm + send_text via matefeishu_send_dm
        dm_args = {"user": "U_NEW", "text": "你好，这是私聊测试"}
        card_dm = toolmod.describe(app, {"name": "matefeishu_send_dm", "args": dm_args})
        self.assertIn("私聊", card_dm["summary"])
        res_dm = toolmod.do(app, {"name": "matefeishu_send_dm", "args": dm_args, "request_id": "dm-ok-1"})
        self.assertTrue(res_dm["message_ref"].startswith("M_TEXT_"))
        # Replay same request_id -> 0 extra HTTP write calls!
        before_replay = len(self.srv.write_requests)
        res_dm2 = toolmod.do(app, {"name": "matefeishu_send_dm", "args": dm_args, "request_id": "dm-ok-1"})
        self.assertEqual(res_dm2, res_dm)
        self.assertEqual(len(self.srv.write_requests), before_replay)

        # Verify wire headers & body for create_dm and send_text
        dm_req = self.srv.write_requests[0]
        self.assertEqual(dm_req["path"], "/v1/conversations/dm")
        self.assertEqual(dm_req["headers"]["authorization"], "Bearer " + self.srv.write_token)
        self.assertEqual(dm_req["headers"]["x-openmate-account"], "primary")
        self.assertEqual(dm_req["headers"]["x-openmate-expected-user"], self.srv.identity["user_id"])
        self.assertEqual(dm_req["headers"]["x-openmate-expected-tenant"], self.srv.identity["tenant_id"])
        self.assertEqual(dm_req["headers"]["x-openmate-client-id"], dm_req["body"]["client_id"])
        self.assertEqual(dm_req["body"]["user_id"], "U_NEW")

        msg_req = self.srv.write_requests[1]
        self.assertEqual(msg_req["path"], "/v1/conversations/C_DM_U_NEW/messages")
        self.assertEqual(msg_req["body"]["expected_sender_id"], self.srv.identity["user_id"])
        self.assertEqual(msg_req["body"]["text"], "你好，这是私聊测试")
        self.assertNotEqual(dm_req["body"]["client_id"], msg_req["body"]["client_id"])

        # (b) send_text to ordinary group
        txt_args = {"chat": "C_GROUP", "text": "群里纯文本测试"}
        toolmod.describe(app, {"name": "matefeishu_send", "args": txt_args})
        res_txt = toolmod.do(app, {"name": "matefeishu_send", "args": txt_args, "request_id": "txt-ok-1"})
        self.assertTrue(res_txt["message_ref"].startswith("M_TEXT_"))

        # (c) send_reply(direct) quoting ordinary main-stream message
        rep_args = {"chat": "C_GROUP", "reply_to": "M_MAIN", "text": "引用回复测试"}
        toolmod.describe(app, {"name": "matefeishu_send", "args": rep_args})
        res_rep = toolmod.do(app, {"name": "matefeishu_send", "args": rep_args, "request_id": "rep-ok-1"})
        self.assertTrue(res_rep["message_ref"].startswith("M_REPLY_"))
        rep_req = self.srv.write_requests[-1]
        self.assertEqual(rep_req["path"], "/v1/messages/M_MAIN/replies")
        self.assertEqual(rep_req["body"]["reply_mode"], "direct")
        self.assertEqual(rep_req["body"]["chat_id"], "C_GROUP")
        self.assertEqual(rep_req["body"]["expected_sender_id"], self.srv.identity["user_id"])
        self.assertEqual(rep_req["headers"]["authorization"], "Bearer " + self.srv.write_token)

    # 1. Timeout / disconnect / 5xx / 202 local:* / empty message_id -> uncertain + restart + switch back = 0 resends
    def test_uncertain_responses_zero_resend_across_restart_and_legacy_switch(self):
        cases = [
            ("local_202", lambda cid, body, hdrs: (202, {"message_id": "local:123", "chat_id": cid, "confirmed": False})),
            ("empty_mid", lambda cid, body, hdrs: (200, {"message_id": "", "chat_id": cid, "confirmed": True})),
            ("http_503", lambda cid, body, hdrs: (503, {"error": {"code": "UPSTREAM_ERROR", "message": "upstream down"}})),
            ("disconnect", lambda cid, body, hdrs: "drop"),
        ]
        for label, override in cases:
            with self.subTest(case=label):
                sub_dir = tempfile.mkdtemp(prefix="om-2b-unc-")
                self.addCleanup(shutil.rmtree, sub_dir, True)
                self.srv.send_override = override
                b1 = ExternalBackend({"hub_url": self.srv.url, "hub_account": "primary", "hub_write_mode": "confirm_only"}, sub_dir)
                b1.secrets = {"hub_read_token": self.srv.read_token, "hub_write_token": self.srv.write_token}
                app1 = self._make_app(b1)
                app1.data_dir = sub_dir
                app1.store.close()
                app1.store = Store(os.path.join(sub_dir, "openmate.db"))
                b1.attach_store(app1.store)
                app1.store.meta_set("account_id", app1.account.id)
                app1._note_backend_generation()
                app1.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群"))

                args = {"chat": "C_GROUP", "text": "不确定测试-" + label}
                req_id = "unc-" + label
                toolmod.describe(app1, {"name": "matefeishu_send", "args": args})
                before_n = len(self.srv.write_requests)
                with self.assertRaises(RPCError) as ctx:
                    toolmod.do(app1, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                self.assertIn("不确定", str(ctx.exception))
                self.assertEqual(len(self.srv.write_requests), before_n + 1)
                jrow = app1.store.write_journal_get("action:" + req_id, 0)
                self.assertEqual(jrow["state"], "uncertain")
                self.assertEqual(jrow["result_message_id"], "")

                # Retry in same process -> 0 resends
                with self.assertRaises(RPCError):
                    toolmod.do(app1, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                self.assertEqual(len(self.srv.write_requests), before_n + 1)
                app1.store.close()

                # Restart new process on same SQLite -> 0 resends
                self.srv.send_override = None  # even if server recovered!
                b2 = ExternalBackend({"hub_url": self.srv.url, "hub_account": "primary", "hub_write_mode": "confirm_only"}, sub_dir)
                b2.secrets = {"hub_read_token": self.srv.read_token, "hub_write_token": self.srv.write_token}
                app2 = self._make_app(b2, store=Store(os.path.join(sub_dir, "openmate.db")))
                with self.assertRaises(RPCError):
                    toolmod.do(app2, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                self.assertEqual(len(self.srv.write_requests), before_n + 1)
                app2.store.close()

                # Switch back to larkagentx -> 0 resends!
                legacy = _LegacySpyBackend()
                app3 = self._make_app(legacy, store=Store(os.path.join(sub_dir, "openmate.db")))
                with self.assertRaises(RPCError):
                    toolmod.do(app3, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                self.assertEqual(len(legacy.sends), 0)
                app3.store.close()

        # Timeout test with short client timeout
        b_to = self._make_backend()
        app_to = self._make_app(b_to)
        self.addCleanup(app_to.store.close)
        app_to.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群"))
        self.srv.send_override = lambda cid, body, hdrs: ("sleep", 0.35)
        wclient = b_to._require_write_client()
        orig_write = wclient.write_json
        wclient.write_json = lambda path, body, **kw: orig_write(path, body, timeout=0.05, **kw)
        args_to = {"chat": "C_GROUP", "text": "超时测试"}
        toolmod.describe(app_to, {"name": "matefeishu_send", "args": args_to})
        before_to = len(self.srv.write_requests)
        with self.assertRaises(RPCError) as ctx_to:
            toolmod.do(app_to, {"name": "matefeishu_send", "args": args_to, "request_id": "unc-timeout"})
        self.assertIn("不确定", str(ctx_to.exception))
        self.assertEqual(app_to.store.write_journal_get("action:unc-timeout", 0)["state"], "uncertain")
        # Retry -> 0 extra sends
        self.srv.send_override = None
        with self.assertRaises(RPCError):
            toolmod.do(app_to, {"name": "matefeishu_send", "args": args_to, "request_id": "unc-timeout"})
        self.assertEqual(len(self.srv.write_requests), before_to + 1)

    # 2. Old larkagentx confirm card rejected after switching to ExternalBackend
    def test_legacy_confirm_card_rejected_on_external_backend(self):
        legacy = _LegacySpyBackend()
        app_old = self._make_app(legacy)
        app_old.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群"))
        args = {"chat": "C_GROUP", "text": "旧卡消息"}
        toolmod.describe(app_old, {"name": "matefeishu_send", "args": args})
        app_old.store.close()

        b_ext = self._make_backend()
        app_ext = self._make_app(b_ext, store=Store(os.path.join(self.tmp, "openmate.db")))
        self.addCleanup(app_ext.store.close)
        before_n = len(self.srv.write_requests)
        with self.assertRaises(RPCError) as ctx:
            toolmod.do(app_ext, {"name": "matefeishu_send", "args": args, "request_id": "old-card-1"})
        self.assertEqual(ctx.exception.code, "confirm_scope_mismatch")
        self.assertEqual(len(self.srv.write_requests), before_n)

    # 3. External confirm_only + auto_reply=True -> draft only, 0 calls to send/react/edit
    def test_external_auto_reply_produces_draft_only_zero_writes(self):
        b = self._make_backend()
        app = self._make_app(b, config_extra={"auto_reply": True, "auto_reply_full": True, "agent": True})
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群"))
        app.store.autoreply_set("C_GROUP", True)
        app.store.set_people_kinds({"U2": "user"})
        started = []
        app.agent._start_run = lambda run, row, epoch=None: started.append(dict(run))

        now = time.time()
        msg = Message(id="M_MAIN", chat_id="C_GROUP", position=10, sender_id="U2", sender_name="张三",
                      text="@测试用户 请问进度？", at=now, at_me=True)
        rows = app.store.add_messages([msg], from_history=False, strict_origin=True, account_id=app.account.id)
        before_w = len(self.srv.write_requests)
        app.agent._auto_start(rows[0], rows[0]["text"], now, app.account_epoch())
        self.assertEqual(len(started), 1)
        self.assertTrue(started[0].get("draft_only"))
        # Calling agent_reply is blocked; drafting card succeeds with 0 HTTP write calls
        with self.assertRaises(RPCError):
            app.agent.reply_tool(started[0]["id"], "直接回复")
        card = toolmod.describe(app, {
            "name": "matefeishu_send",
            "args": {"chat": "C_GROUP", "reply_to": "M_MAIN", "text": "草稿：进展正常"},
        })
        self.assertIn("草稿：进展正常", card["summary"])
        self.assertEqual(len(self.srv.write_requests), before_w)

    # 4. create_dm empty chat_id or wrong peer_id -> SendRejected, 0 text sends
    def test_create_dm_empty_chat_id_or_wrong_peer_rejects_and_never_sends_text(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)

        for label, bad_resp in (
            ("empty_chat_id", {"created": True, "chat_id": "", "peer_id": "U_TARGET"}),
            ("wrong_peer_id", {"created": False, "chat_id": "C_DM_WRONG", "peer_id": "U_SOMEONE_ELSE"}),
            ("missing_peer_id", {"created": True, "chat_id": "C_DM_X", "peer_id": ""}),
        ):
            with self.subTest(case=label):
                self.srv.dm_override = lambda body, hdrs, r=bad_resp: (200, dict(r))
                args = {"user": "U_TARGET", "text": "绝不能发到错人"}
                toolmod.describe(app, {"name": "matefeishu_send_dm", "args": args})
                before_msg_posts = [r for r in self.srv.write_requests if r["path"].endswith("/messages")]
                with self.assertRaises(RPCError):
                    toolmod.do(app, {"name": "matefeishu_send_dm", "args": args, "request_id": "bad-dm-" + label})
                after_msg_posts = [r for r in self.srv.write_requests if r["path"].endswith("/messages")]
                self.assertEqual(len(after_msg_posts), len(before_msg_posts),
                                 "MUST NEVER send message text after create_dm mismatch")
                j0 = app.store.write_journal_get("action:bad-dm-" + label, 0)
                self.assertEqual(j0["state"], "failed_definite")
                self.assertIsNone(app.store.write_journal_get("action:bad-dm-" + label, 1))

    # 5. Permanent prohibitions & Phase 2B policy-locked ops rejected without downgrade (0 write HTTP calls)
    def test_phase2c_complex_writes_all_rejected_without_downgrade(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群", topic=False))
        app.store.upsert_chat(Chat(id="C_TOPIC", kind="group", name="话题群", topic=True))
        app.store.add_messages(
            [Message(id="M_LOCAL_TPOS", chat_id="C_GROUP", position=0, sender_id="U2", sender_name="张三",
                     text="本地缓存缺 thread_position 的话题消息", at=1700000005.0)],
            from_history=True, strict_origin=True, account_id=app.account.id,
        )

        before_w = len(self.srv.write_requests)
        # Permanent prohibitions that MUST ALWAYS raise SendRejected with 0 write calls.
        rejected_calls = [
            lambda: b.send("C_GROUP", "hello", reply_to="M_MAIN", to_chat=True),
            lambda: b.send("C_GROUP", "**bold**", rich=True),
            lambda: b.send("C_GROUP", "@张三 **bold**", mentions=[("U2", "张三", 0)], rich=True),
            lambda: b.send("C_GROUP", "with file", attachments=[{"name": "a.txt"}]),
            lambda: b.send("C_GROUP", "回撤回消息", reply_to="M_RECALLED"),
            lambda: b.send("C_GROUP", "回别群消息", reply_to="M_OTHER_CHAT"),
            lambda: b.send("C_GROUP", "回不存在消息", reply_to="M_NO_SUCH"),
            lambda: b.send("C_GROUP", "   "),
            lambda: b.send("C_GROUP", "x" * 8001),
            lambda: b.reply_doc_comment("https://feishu.cn/docx/x", "c1", "hi"),
        ]
        for fn in rejected_calls:
            with self.assertRaises(SendRejected):
                fn()
        self.assertEqual(len(self.srv.write_requests), before_w, "ALL rejected ops must issue 0 write HTTP calls")

        # mail_reply remains outside external write allowlist; and under CONFIRM_ONLY_2B_POLICY,
        # 2C extension write tools are also refused at describe and do time.
        with self.assertRaises(RPCError):
            toolmod.describe(app, {"name": "matefeishu_mail_reply", "args": {"message_id": "mail_1", "body": "reply"}})
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_mail_reply", "args": {"message_id": "mail_1", "body": "reply"},
                             "request_id": "deny-mail"})

        orig_policy = b.write_policy
        b.write_policy = lambda: write_gate.CONFIRM_ONLY_2B_POLICY
        try:
            for tool_name, targs in (
                ("matefeishu_edit", {"chat": "C_GROUP", "message_id": "M_MAIN", "text": "x"}),
                ("matefeishu_react", {"chat": "C_GROUP", "message_id": "M_MAIN", "key": "OK", "active": True}),
                ("matefeishu_mark_read", {"chat": "C_GROUP", "message_id": "M_MAIN"}),
            ):
                with self.assertRaises(RPCError):
                    toolmod.describe(app, {"name": tool_name, "args": targs})
                with self.assertRaises(RPCError):
                    toolmod.do(app, {"name": tool_name, "args": targs, "request_id": "deny-2b-" + tool_name})
        finally:
            b.write_policy = orig_policy

        # Chat type fail-closed: remote chat_info 503 failure MUST fail closed (0 write HTTP calls).
        self.srv.force_read_503.add("/v1/conversations/C_GROUP")
        try:
            with self.assertRaises(SendRejected) as ctx_unv:
                b.send("C_GROUP", "无法核验群模式")
            self.assertEqual(ctx_unv.exception.code, "CHAT_TYPE_UNVERIFIED")
            self.assertIs(ctx_unv.exception.unsent, True)
        finally:
            self.srv.force_read_503.discard("/v1/conversations/C_GROUP")
        self.assertEqual(len(self.srv.write_requests), before_w)

        for path, invoke, code in (
            ("/v1/conversations/C_GROUP/members",
             lambda: b._members_for_mentions("C_GROUP", "group"), "MENTION_MEMBERS_UNVERIFIED"),
            ("/v1/messages/M_MAIN", lambda: b.send("C_GROUP", "回复", reply_to="M_MAIN"), "REPLY_TARGET_UNVERIFIED"),
        ):
            with self.subTest(path=path):
                self.srv.force_read_503.add(path)
                try:
                    with self.assertRaises(SendRejected) as ctx_unv:
                        invoke()
                    self.assertEqual(ctx_unv.exception.code, code)
                    self.assertIs(ctx_unv.exception.unsent, True)
                finally:
                    self.srv.force_read_503.discard(path)
                self.assertEqual(len(self.srv.write_requests), before_w)

        # ExternalWriteClient static allowlist blocks forbidden paths and disallowed methods client-side
        wc = ExternalWriteClient(self.srv.url, self.srv.write_token, account_slot="primary",
                                 expected_user=self.srv.identity["user_id"], expected_tenant="tenant_2b")
        for method, bad_path in (
            ("POST", "/v1/conversations/C_GROUP/images"),
            ("DELETE", "/v1/messages/M_MAIN"),
            ("POST", "/v1/conversations/C_GROUP/members/entities"),
            ("DELETE", "/v1/auth/session"),
            ("POST", "/v1/auth/session"),
        ):
            with self.assertRaises(ExternalClientError):
                wc.write_json(bad_path, {}, method=method, client_id="cid-1")
        self.assertEqual(len(self.srv.write_requests), before_w)

    # 6. Strict read/write token isolation & 409/404/403/400 definite errors
    def test_token_isolation_and_definite_http_errors(self):
        # (a) Missing hub_write_token -> automatically readonly_mode=True even if hub_write_mode=confirm_only
        b_no_wt = self._make_backend(write_mode="confirm_only", include_write_token=False)
        self.assertTrue(b_no_wt.readonly_mode)
        app_ro = self._make_app(b_no_wt)
        self.addCleanup(app_ro.store.close)
        app_ro.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群"))
        with self.assertRaises(RPCError) as ctx_ro:
            toolmod.describe(app_ro, {"name": "matefeishu_send", "args": {"chat": "C_GROUP", "text": "无写token"}})
        self.assertEqual(ctx_ro.exception.code, "read_only")
        with self.assertRaises(SendRejected):
            b_no_wt.send("C_GROUP", "无写token")
        self.assertEqual(len(self.srv.write_requests), 0)

        # (b) Read 403 NEVER escalates to hub_write_token (even when hub_write_token is configured!)
        b_rw = self._make_backend(write_mode="confirm_only", include_write_token=True)
        self.assertFalse(b_rw.readonly_mode)
        app_rw = self._make_app(b_rw)
        self.addCleanup(app_rw.store.close)
        app_rw.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群"))
        self.srv.force_read_403.add("/v1/search/people")
        before_r = len(self.srv.requests)
        with self.assertRaises(BackendError) as ctx_403:
            b_rw.search("张三")
        self.assertEqual(ctx_403.exception.kind, "rejected")
        read_reqs = [r for r in self.srv.requests[before_r:] if r["path"] == "/v1/search/people"]
        self.assertEqual(len(read_reqs), 1, "read 403 MUST NOT retry or switch tokens")
        self.assertEqual(read_reqs[0]["headers"]["authorization"], "Bearer " + self.srv.read_token)
        self.assertNotIn(self.srv.write_token, read_reqs[0]["headers"]["authorization"])

        # (c) reads_only() context blocks writes
        with b_rw.reads_only():
            with self.assertRaises(SendRejected):
                b_rw.send("C_GROUP", "reads_only 内禁止写")

        # (d) 409 IDENTITY_MISMATCH / 404 / 403 / 400 -> definite failure (failed_definite or rejected),
        #     and a fresh confirmed request can succeed afterwards.
        for status, code, expect_state in (
            (409, "IDENTITY_MISMATCH", "failed_definite"),
            (404, "NOT_FOUND", "failed_definite"),
            (403, "READ_ONLY_FORBIDDEN", "rejected"),
            (400, "REJECTED", "rejected"),
        ):
            with self.subTest(status=status, code=code):
                self.srv.send_override = lambda cid, body, hdrs, st=status, cd=code: (
                    st, {"error": {"code": cd, "message": "definite fail " + cd, "recoverable": False}}
                )
                args = {"chat": "C_GROUP", "text": "错误测试-" + code}
                toolmod.describe(app_rw, {"name": "matefeishu_send", "args": args})
                req_id = "def-%d" % status
                with self.assertRaises(RPCError):
                    toolmod.do(app_rw, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                jrow = app_rw.store.write_journal_get("action:" + req_id, 0)
                self.assertEqual(jrow["state"], expect_state)
                self.assertEqual(jrow["http_status"], status)

        # (e) Status-first invariant: 5xx / 429 MUST ALWAYS be uncertain even when body code looks like 4xx!
        for status, body_code in (
            (500, "REJECTED"),
            (429, "REJECTED"),
            (503, "IDENTITY_MISMATCH"),
        ):
            with self.subTest(status=status, body_code=body_code):
                self.srv.send_override = lambda cid, body, hdrs, st=status, cd=body_code: (
                    st, {"error": {"code": cd, "message": "ambiguous status vs code", "recoverable": True}}
                )
                args = {"chat": "C_GROUP", "text": "状态优先测试-%d-%s" % (status, body_code)}
                toolmod.describe(app_rw, {"name": "matefeishu_send", "args": args})
                req_id = "status-first-%d-%s" % (status, body_code)
                before_sf = len(self.srv.write_requests)
                with self.assertRaises(RPCError) as ctx_sf:
                    toolmod.do(app_rw, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                self.assertEqual(ctx_sf.exception.code, "uncertain")
                jrow = app_rw.store.write_journal_get("action:" + req_id, 0)
                self.assertEqual(jrow["state"], "uncertain")
                # Retry MUST NOT resend!
                self.srv.send_override = None
                with self.assertRaises(RPCError):
                    toolmod.do(app_rw, {"name": "matefeishu_send", "args": args, "request_id": req_id})
                self.assertEqual(len(self.srv.write_requests), before_sf + 1)

        self.srv.send_override = None
        ok_args = {"chat": "C_GROUP", "text": "恢复后新确认发送"}
        toolmod.describe(app_rw, {"name": "matefeishu_send", "args": ok_args})
        ok_res = toolmod.do(app_rw, {"name": "matefeishu_send", "args": ok_args, "request_id": "after-definite-ok"})
        self.assertTrue(ok_res["message_ref"].startswith("M_TEXT_"))

    # 8. messaging.py external mode: text & direct reply through write_journal; 2B policy still blocks 2C ops
    def test_messaging_external_mode_text_reply_and_blocked_attachments_reactions(self):
        b = self._make_backend(write_mode="confirm_only", include_write_token=True)
        # Pin policy to CONFIRM_ONLY_2B_POLICY to verify Phase 2B write_gate lockdown remains exact.
        b.write_policy = lambda: write_gate.CONFIRM_ONLY_2B_POLICY
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        app.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群", topic=False))
        app.store.upsert_chat(Chat(id="C_TOPIC", kind="group", name="话题群", topic=True))
        app.store.add_messages(
            [Message(id="M_MAIN", chat_id="C_GROUP", position=10, sender_id="U2", sender_name="张三",
                     text="主流消息", at=1700000000.0)],
            from_history=True, strict_origin=True, account_id=app.account.id,
        )
        app.store.add_messages(
            [Message(id="M_T1", chat_id="C_TOPIC", position=1, sender_id="U2", sender_name="张三",
                     text="话题群根", at=1700000001.0)],
            from_history=True, strict_origin=True, account_id=app.account.id,
        )

        src = messaging.Messaging(os.path.join(self.tmp, "msg.sock"))
        src.app = app
        epoch = app.account_epoch()
        owner = app.account.id

        # Rendered messages hide can_react in external 2B, allow can_reply in ordinary group, hide in topic group
        tl_group = src.timeline(app, epoch, owner, "C_GROUP", {})
        self.assertEqual(len(tl_group["messages"]), 1)
        self.assertTrue(tl_group["messages"][0]["can_reply"])
        self.assertFalse(tl_group["messages"][0]["can_react"])

        tl_topic = src.timeline(app, epoch, owner, "C_TOPIC", {})
        self.assertFalse(tl_topic["messages"][0]["can_reply"])
        self.assertFalse(tl_topic["messages"][0]["can_react"])

        # Manual text & direct reply succeed and record in unified write_journal
        cid1 = "11111111-1111-4111-8111-111111111111"
        cid2 = "22222222-2222-4222-8222-222222222222"
        cid_unc = "33333333-3333-4333-8333-333333333333"
        cid_att1 = "44444444-4444-4444-8444-444444444444"
        cid_att2 = "55555555-5555-4555-8555-555555555555"

        r_txt = src.send_text(app, epoch, owner, "C_GROUP", {
            "client_id": cid1, "text": "消息页纯文本", "expect_user": owner,
        })
        self.assertTrue(r_txt["message_id"].startswith("M_TEXT_"))
        wj_key = "messaging:%s:%s" % (owner, cid1)
        wj = app.store.write_journal_get(wj_key, 0)
        self.assertEqual(wj["state"], "confirmed")
        self.assertEqual(wj["source"], "messaging_ui")
        self.assertEqual(wj["result_message_id"], r_txt["message_id"])

        r_rep = src.send_text(app, epoch, owner, "C_GROUP", {
            "client_id": cid2, "text": "消息页引用", "reply_to": "M_MAIN", "expect_user": owner,
        })
        self.assertTrue(r_rep["message_id"].startswith("M_REPLY_"))

        # Uncertain local:* in messaging -> write_journal uncertain, retry -> 0 resends
        self.srv.send_override = lambda cid, body, hdrs: (202, {"message_id": "local:msg99", "chat_id": cid})
        before_u = len(self.srv.write_requests)
        with self.assertRaises(messaging.Problem) as p_unc:
            src.send_text(app, epoch, owner, "C_GROUP", {
                "client_id": cid_unc, "text": "占位符", "expect_user": owner,
            })
        self.assertEqual(p_unc.exception.code, "result_unknown")
        self.assertEqual(app.store.write_journal_get("messaging:%s:%s" % (owner, cid_unc), 0)["state"], "uncertain")
        self.srv.send_override = None
        with self.assertRaises(messaging.Problem) as p_unc2:
            src.send_text(app, epoch, owner, "C_GROUP", {
                "client_id": cid_unc, "text": "占位符", "expect_user": owner,
            })
        self.assertEqual(p_unc2.exception.code, "result_unknown")
        self.assertEqual(len(self.srv.write_requests), before_u + 1)

        # Attachments (image/file) and reactions are explicitly rejected with 501 unsupported (0 HTTP write calls)
        before_blk = len(self.srv.write_requests)
        with self.assertRaises(messaging.Problem) as p_img:
            src.send_attachment(app, epoch, owner, "C_GROUP",
                                {"client_id": cid_att1, "kind": "image", "name": "a.png", "mime": "image/png"},
                                b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        self.assertEqual(p_img.exception.status, 501)
        with self.assertRaises(messaging.Problem) as p_file:
            src.send_attachment(app, epoch, owner, "C_GROUP",
                                {"client_id": cid_att2, "kind": "file", "name": "a.txt", "mime": "text/plain"},
                                b"hello")
        self.assertEqual(p_file.exception.status, 501)
        with self.assertRaises(messaging.Problem) as p_react:
            src.react(app, epoch, owner, "M_MAIN", {"key": "THUMBSUP", "remove": False})
        self.assertEqual(p_react.exception.status, 501)
        self.assertEqual(len(self.srv.write_requests), before_blk)


if __name__ == "__main__":
    unittest.main()
