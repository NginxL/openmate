"""Phase 2C complex controlled-write contract & security regression tests for neutral ExternalBackend.

Uses a local stdlib fake HTTP/1.1 protocol v1 server to verify every Phase 2C requirement:
1. Threads & topics: ordinary group open thread, thread reply, topic group new topic & reply,
   409/404 root unconfirmed NEVER downgrades to direct/main stream, DM in_thread without valid root rejected,
   to_chat=True explicitly rejected (0 write calls).
2. Unambiguous real @ mentions: valid single/multi @ passes with exact wire mentions[], while repeated "@name",
   same name with different user_ids (both in mentions and group roster), mutual prefix names, wrong offset,
   self/@all, and the raw markdown branch are ALL rejected with SendRejected (0 write calls).
3. Pre-upload images (main stream + quote + thread + topic): PNG/JPEG <= 7.5 MiB pre-uploads via
   POST /v1/uploads/images (sharded/idempotent) then posts to /messages or /replies with images[] + \\uFFFC<id>\\uFFFC;
   >7.5 MiB or non-PNG/JPEG or to_chat=True rejected; Core image_threads=False refuses downgrade to main stream.
4. Files <= 30 MiB: POST /v1/conversations/:id/files binary stream succeeds; >30 MiB rejected;
   missing message_id or local:* marks write_journal uncertain with 0 resends.
5. Dynamic operation-config edit & recall: read-only GET /v1/messages/operation-config short-TTL cache & conservative
   fallback; min(local 24h/4000, server window/length) enforced; edit read-back mismatch -> uncertain 0 resend;
   recall uses ONLY POST /v1/messages/:id/recall (NEVER DELETE /v1/messages/:id) and persists local tombstone immediately.
6. Reactions: POST /reactions & DELETE /reactions/:key with mandatory GET /reactions read-back; mismatch -> uncertain 0 resend.
7. Explicit mark_read: single thread replies rejected; POST /read-position returning 500 or remote_confirmed=false ->
   UncertainWriteError (never treated as success even when GET /conversations has polluted read_position).
8. messaging.py Phase 2C external mode (images, files, reactions, thread replies via write_gate & write_journal)
   AND auto_reply=True stays pilot draft-only mode with 0 automatic remote writes.
"""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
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
from openmate_core.backend import (
    Account,
    BackendError,
    Chat,
    Message,
    SendRejected,
    UncertainWriteError,
)
from openmate_core.people import People
from openmate_core.platform import Platform, Timing
from openmate_core.store import Store, deterministic_client_id
from openmate_core.wire import RPCError

from openmate_feishu import edit as editmod
from openmate_feishu import messaging
from openmate_feishu import reactions as reactmod
from openmate_feishu.external import write_guard
from openmate_feishu.external.backend import ExternalBackend
from openmate_feishu.external.client import ExternalClientError, ExternalWriteClient

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64
GIF_BYTES = b"GIF89a" + b"\x00" * 64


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

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeExternalWrite2CServer:
    """Thread-safe local fake HTTP/1.1 protocol v1 server covering all Phase 2C read & write routes."""

    def __init__(self, *, now: float):
        self.read_token = "read_tok_2c_secret"
        self.write_token = "write_tok_2c_secret"
        self.now = float(now)
        self.identity = {
            "authenticated": True,
            "synced": True,
            "account_slot": "primary",
            "user_id": "7098135078504611868",
            "tenant_id": "tenant_2c",
            "name": "测试本人",
            "open_id": "",
        }
        self.operation_config = {
            "edit_window_seconds": 86400,
            "recall_window_seconds": 86400,
            "max_text_length": 4000,
        }
        self.op_config_status = 200
        self.capabilities = ["send_text", "send_reply", "mentions"]

        self.conversations = {
            "C_GROUP": {
                "id": "C_GROUP", "kind": "group", "name": "普通群",
                "topic_mode": False, "muted": False, "muted_known": True,
                "read_position": 5, "member_count": 3,
            },
            "C_TOPIC": {
                "id": "C_TOPIC", "kind": "group", "name": "话题群",
                "topic_mode": True, "muted": False, "muted_known": True,
                "read_position": 1, "member_count": 3,
            },
            "C_DM": {
                "id": "C_DM", "kind": "dm", "name": "张三", "peer_id": "U2",
                "topic_mode": False, "muted": False, "muted_known": True,
                "read_position": 2, "member_count": 2,
            },
            "C_OTHER": {
                "id": "C_OTHER", "kind": "group", "name": "别的群",
                "topic_mode": False, "muted": False, "muted_known": True,
                "read_position": 1, "member_count": 2,
            },
        }
        self.members = {
            "C_GROUP": [
                {"id": "7098135078504611868", "name": "测试本人", "group_nickname": "", "kind": "human"},
                {"id": "U2", "name": "张三", "group_nickname": "", "kind": "human"},
                {"id": "U3", "name": "李四", "group_nickname": "", "kind": "human"},
            ],
            "C_TOPIC": [
                {"id": "7098135078504611868", "name": "测试本人", "group_nickname": "", "kind": "human"},
                {"id": "U2", "name": "张三", "group_nickname": "", "kind": "human"},
            ],
        }
        self.members_partial = set()
        self.members_has_more_no_cursor = set()
        self.members_status = {}
        self.messages = {
            "M_MAIN": {
                "id": "M_MAIN", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 10, "type": "TEXT", "text": "主流普通消息", "at": self.now - 120,
            },
            "M_OWN": {
                "id": "M_OWN", "chat_id": "C_GROUP", "sender_id": "7098135078504611868", "sender_name": "测试本人",
                "mine": True, "position": 11, "type": "TEXT", "text": "我自己的消息", "at": self.now - 120,
            },
            "M_OWN_OLD": {
                "id": "M_OWN_OLD", "chat_id": "C_GROUP", "sender_id": "7098135078504611868", "sender_name": "测试本人",
                "mine": True, "position": 9, "type": "TEXT", "text": "十五分钟前发的", "at": self.now - 900,
            },
            "M_OWN_IMG": {
                "id": "M_OWN_IMG", "chat_id": "C_GROUP", "sender_id": "7098135078504611868", "sender_name": "测试本人",
                "mine": True, "position": 12, "type": "IMAGE", "text": "[图片]", "at": self.now - 60,
            },
            "M_ROOT": {
                "id": "M_ROOT", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 13, "type": "TEXT", "text": "话题根消息", "at": self.now - 120,
            },
            "M_SUB": {
                "id": "M_SUB", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 0, "root_id": "M_ROOT", "thread_id": "M_ROOT", "thread_position": 2,
                "placement": "thread", "type": "TEXT", "text": "话题内回复", "at": self.now - 100,
            },
            "M_THREAD_POS_ONLY": {
                "id": "M_THREAD_POS_ONLY", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 0, "thread_position": 3, "placement": "thread",
                "type": "TEXT", "text": "仅远端标话题的回复", "at": self.now - 90,
            },
            "M_TOPIC_ROOT": {
                "id": "M_TOPIC_ROOT", "chat_id": "C_TOPIC", "sender_id": "U2", "sender_name": "张三",
                "position": 1, "thread_id": "M_TOPIC_ROOT", "type": "TEXT", "text": "话题群首条", "at": self.now - 120,
            },
            "M_DM_PLAIN": {
                "id": "M_DM_PLAIN", "chat_id": "C_DM", "sender_id": "U2", "sender_name": "张三",
                "position": 2, "type": "TEXT", "text": "私聊普通消息", "at": self.now - 120,
            },
            "M_DM_THREAD_SUB": {
                "id": "M_DM_THREAD_SUB", "chat_id": "C_DM", "sender_id": "U2", "sender_name": "张三",
                "position": 0, "root_id": "M_DM_THREAD_ROOT", "thread_id": "M_DM_THREAD_ROOT", "thread_position": 1,
                "type": "TEXT", "text": "私聊话题回复", "at": self.now - 110,
            },
            "M_DM_THREAD_ROOT": {
                "id": "M_DM_THREAD_ROOT", "chat_id": "C_DM", "sender_id": "U2", "sender_name": "张三",
                "position": 3, "root_id": "M_DM_THREAD_ROOT", "thread_id": "M_DM_THREAD_ROOT", "thread_position": 0,
                "type": "TEXT", "text": "私聊话题根", "at": self.now - 120,
            },
            "M_RECALLED": {
                "id": "M_RECALLED", "chat_id": "C_GROUP", "sender_id": "U2", "sender_name": "张三",
                "position": 8, "type": "TEXT", "text": "已撤回", "at": self.now - 200, "recalled": True,
            },
            "M_OTHER_CHAT": {
                "id": "M_OTHER_CHAT", "chat_id": "C_OTHER", "sender_id": "U2", "sender_name": "张三",
                "position": 1, "type": "TEXT", "text": "别的群消息", "at": self.now - 120,
            },
        }
        self.reactions = {}  # msg_id -> [{"key": str, "count": int, "mine": bool}]
        self.uploaded_images = {}

        self._lock = threading.Lock()
        self.requests = []
        self.write_requests = []
        self.counter = 0

        # Fault-injection hooks
        self.send_override = None
        self.reply_override = None
        self.upload_override = None
        self.file_override = None
        self.edit_override = None
        self.edit_skip_apply = False
        self.recall_override = None
        self.react_override = None
        self.react_skip_apply = False
        self.unreact_skip_apply = False
        self.mark_read_override = None

        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def _send_json(self, status, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _err(self, status, code, msg):
                self._send_json(status, {"error": {"code": code, "message": msg, "recoverable": status >= 500}})

            def _read_raw(self):
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length > 0 else b""

            def _check_read_auth(self):
                if self.headers.get("Authorization") != "Bearer " + srv.read_token:
                    self._err(403, "AUTH_REQUIRED", "read token required")
                    return False
                return True

            def _check_write_auth(self, cid_in_payload):
                if self.headers.get("Authorization") != "Bearer " + srv.write_token:
                    self._err(403, "READ_ONLY_FORBIDDEN", "write token required")
                    return False
                exp_u = (self.headers.get("X-OpenMate-Expected-User") or "").strip()
                exp_t = (self.headers.get("X-OpenMate-Expected-Tenant") or "").strip()
                slot = (self.headers.get("X-OpenMate-Account") or "").strip()
                hdr_cid = (self.headers.get("X-OpenMate-Client-Id") or "").strip()
                if exp_u != srv.identity["user_id"]:
                    self._err(409, "IDENTITY_MISMATCH", "expected user mismatch")
                    return False
                if exp_t and exp_t != srv.identity["tenant_id"]:
                    self._err(409, "IDENTITY_MISMATCH", "expected tenant mismatch")
                    return False
                if slot and slot != srv.identity["account_slot"]:
                    self._err(409, "ACCOUNT_SLOT_MISMATCH", "slot mismatch")
                    return False
                if not hdr_cid or hdr_cid != str(cid_in_payload or "").strip():
                    self._err(400, "INVALID_CLIENT_ID", "client_id header/payload mismatch")
                    return False
                return True

            def _record(self, method, path, query, body, is_write=False, raw_len=0):
                rec = {
                    "method": method,
                    "path": path,
                    "query": dict(query),
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                    "raw_len": raw_len,
                }
                with srv._lock:
                    srv.requests.append(rec)
                    if is_write:
                        srv.write_requests.append(rec)
                return rec

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                self._record("GET", path, query, None, is_write=False)
                if not self._check_read_auth():
                    return
                if path == "/v1/health":
                    self._send_json(200, {"ok": True, "protocol_version": 1, "mode": "confirm_only",
                                          "capabilities": list(srv.capabilities)})
                    return
                if path == "/v1/identity":
                    said = {} if srv.capabilities is None else {"capabilities": list(srv.capabilities)}
                    self._send_json(200, dict(srv.identity, **said))
                    return
                if path == "/v1/messages/operation-config":
                    if srv.op_config_status != 200:
                        self._err(srv.op_config_status, "UPSTREAM_ERROR", "config unavailable")
                        return
                    self._send_json(200, dict(srv.operation_config))
                    return
                if path.startswith("/v1/conversations/") and path.endswith("/members"):
                    cid = urllib.parse.unquote(path[len("/v1/conversations/"):-len("/members")])
                    st = srv.members_status.get(cid, 200)
                    if st != 200:
                        self._err(st, "UPSTREAM_ERROR", "members unavailable")
                        return
                    items = list(srv.members.get(cid, []))
                    partial = cid in srv.members_partial
                    has_more = cid in srv.members_has_more_no_cursor
                    self._send_json(200, {"items": items, "partial": partial, "has_more": has_more, "next_cursor": ""})
                    return
                if path.startswith("/v1/conversations/") and path.count("/") == 3:
                    cid = urllib.parse.unquote(path[len("/v1/conversations/"):])
                    conv = srv.conversations.get(cid)
                    if conv is None:
                        self._err(404, "NOT_FOUND", "conversation not found")
                        return
                    self._send_json(200, dict(conv))
                    return
                if path.startswith("/v1/messages/") and path.endswith("/reactions"):
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):-len("/reactions")])
                    items = [dict(r) for r in srv.reactions.get(mid, [])]
                    self._send_json(200, {"items": items})
                    return
                if path.startswith("/v1/messages/") and path.count("/") == 3:
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):])
                    msg = srv.messages.get(mid)
                    if msg is None:
                        self._err(404, "NOT_FOUND", "message not found")
                        return
                    self._send_json(200, dict(msg))
                    return
                self._err(404, "NOT_FOUND", "no route " + path)

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                raw = self._read_raw()

                # Binary file upload route: POST /v1/conversations/:id/files
                if path.startswith("/v1/conversations/") and path.endswith("/files"):
                    cid_chat = urllib.parse.unquote(path[len("/v1/conversations/"):-len("/files")])
                    self._record("POST", path, query, None, is_write=True, raw_len=len(raw))
                    if not self._check_write_auth(query.get("client_id")):
                        return
                    if srv.file_override is not None:
                        st, doc = srv.file_override(cid_chat, query, raw, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    with srv._lock:
                        srv.counter += 1
                        mid = "M_FILE_%d" % srv.counter
                    self._send_json(201, {
                        "file_key": "fk_%d" % srv.counter,
                        "name": query.get("name", ""),
                        "size": len(raw),
                        "message_id": mid,
                        "chat_id": cid_chat,
                    })
                    return

                body = json.loads(raw.decode("utf-8")) if raw else {}
                self._record("POST", path, query, body, is_write=True, raw_len=len(raw))
                if not self._check_write_auth(body.get("client_id")):
                    return

                if path == "/v1/uploads/images":
                    if srv.upload_override is not None:
                        st, doc = srv.upload_override(body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    raw_img = base64.b64decode(body.get("data_base64") or "")
                    with srv._lock:
                        srv.counter += 1
                        key = "img_key_%d" % srv.counter
                        srv.uploaded_images[key] = {"name": body.get("name"), "mime_type": body.get("mime_type"), "size": len(raw_img)}
                    self._send_json(201, {"key": key, "name": body.get("name", ""), "size": len(raw_img)})
                    return

                if path.startswith("/v1/conversations/") and path.endswith("/messages"):
                    cid_chat = urllib.parse.unquote(path[len("/v1/conversations/"):-len("/messages")])
                    if srv.send_override is not None:
                        st, doc = srv.send_override(cid_chat, body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    with srv._lock:
                        srv.counter += 1
                        mid = "M_MSG_%d" % srv.counter
                    self._send_json(200, {"message_id": mid, "chat_id": cid_chat, "confirmed": True})
                    return

                if path.startswith("/v1/messages/") and path.endswith("/replies"):
                    target_mid = urllib.parse.unquote(path[len("/v1/messages/"):-len("/replies")])
                    if srv.reply_override is not None:
                        st, doc = srv.reply_override(target_mid, body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    with srv._lock:
                        srv.counter += 1
                        mid = "M_REP_%d" % srv.counter
                    self._send_json(200, {
                        "message_id": mid,
                        "chat_id": body.get("chat_id", ""),
                        "reply_to": target_mid,
                        "root_id": target_mid if body.get("reply_mode") == "thread" else "",
                        "confirmed": True,
                    })
                    return

                if path.startswith("/v1/messages/") and path.endswith("/recall"):
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):-len("/recall")])
                    if srv.recall_override is not None:
                        st, doc = srv.recall_override(mid, body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    if mid in srv.messages:
                        srv.messages[mid]["recalled"] = True
                    self._send_json(200, {"message_id": mid, "recalled": True})
                    return

                if path.startswith("/v1/messages/") and path.endswith("/reactions"):
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):-len("/reactions")])
                    if srv.react_override is not None:
                        st, doc = srv.react_override("POST", mid, body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    ekey = str(body.get("key") or "")
                    if not srv.react_skip_apply:
                        rows = srv.reactions.setdefault(mid, [])
                        hit = next((r for r in rows if r["key"] == ekey), None)
                        if hit is None:
                            rows.append({"key": ekey, "count": 1, "mine": True})
                        else:
                            if not hit["mine"]:
                                hit["count"] += 1
                            hit["mine"] = True
                    self._send_json(200, {"added": True})
                    return

                if path.startswith("/v1/conversations/") and path.endswith("/read-position"):
                    cid_chat = urllib.parse.unquote(path[len("/v1/conversations/"):-len("/read-position")])
                    if srv.mark_read_override is not None:
                        st, doc = srv.mark_read_override(cid_chat, body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    pos = int(body.get("position") or 0)
                    if cid_chat in srv.conversations:
                        srv.conversations[cid_chat]["read_position"] = pos
                    self._send_json(200, {"chat_id": cid_chat, "read_position": pos, "remote_confirmed": True})
                    return

                self._err(404, "NOT_FOUND", "no POST route " + path)

            def do_PATCH(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                raw = self._read_raw()
                body = json.loads(raw.decode("utf-8")) if raw else {}
                self._record("PATCH", path, query, body, is_write=True, raw_len=len(raw))
                if not self._check_write_auth(body.get("client_id")):
                    return
                if path.startswith("/v1/messages/") and path.count("/") == 3:
                    mid = urllib.parse.unquote(path[len("/v1/messages/"):])
                    if srv.edit_override is not None:
                        st, doc = srv.edit_override(mid, body, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    if not srv.edit_skip_apply and mid in srv.messages:
                        srv.messages[mid]["text"] = body.get("text", "")
                        srv.messages[mid]["edited"] = True
                    self._send_json(200, {"message_id": mid, "chat_id": body.get("chat_id", ""), "edited": True})
                    return
                self._err(404, "NOT_FOUND", "no PATCH route " + path)

            def do_DELETE(self):
                parsed = urllib.parse.urlsplit(self.path)
                path = parsed.path
                query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                self._record("DELETE", path, query, None, is_write=True)
                if not self._check_write_auth(query.get("client_id")):
                    return
                parts = path.split("/")
                # /v1/messages/:id/reactions/:key -> ['', 'v1', 'messages', mid, 'reactions', key]
                if len(parts) == 6 and parts[1] == "v1" and parts[2] == "messages" and parts[4] == "reactions":
                    mid = urllib.parse.unquote(parts[3])
                    ekey = urllib.parse.unquote(parts[5])
                    if srv.react_override is not None:
                        st, doc = srv.react_override("DELETE", mid, {"key": ekey, "query": query}, dict(self.headers))
                        self._send_json(st, doc)
                        return
                    if not srv.unreact_skip_apply:
                        rows = srv.reactions.get(mid, [])
                        for r in list(rows):
                            if r["key"] == ekey and r.get("mine"):
                                r["mine"] = False
                                r["count"] = max(0, int(r["count"]) - 1)
                                if r["count"] <= 0:
                                    rows.remove(r)
                    self._send_json(200, {"added": False})
                    return
                self._err(404, "NOT_FOUND", "no DELETE route " + path)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._httpd.shutdown()
        self._httpd.server_close()


class ExternalPhase2CContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om-2c-ext-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.base_now = time.time()
        self.clock = _FakeClock(self.base_now)
        self.srv = FakeExternalWrite2CServer(now=self.base_now)
        self.addCleanup(self.srv.close)

    def _make_backend(self, *, write_mode="confirm_only", include_write_token=True):
        cfg = {
            "hub_url": self.srv.url,
            "hub_account": "primary",
            "hub_write_mode": write_mode,
        }
        b = ExternalBackend(cfg, self.tmp, clock=self.clock)
        b.secrets = {"hub_read_token": self.srv.read_token}
        if include_write_token:
            b.secrets["hub_write_token"] = self.srv.write_token
        done = b.login_direct()
        self.assertIsNotNone(done)
        return b

    def _make_app(self, backend, *, config=None, store=None):
        def _platform_write_tools(app):
            return {**editmod.write_tools(app), **reactmod.write_tools(app)}

        plat = Platform(
            extension_id="openmate-feishu",
            connector_id="matefeishu",
            name="飞书",
            manifest_path=os.path.join(ROOT, "extensions", "openmate-feishu", "persona-extension.json"),
            make_backend=lambda cfg, d: backend,
            auto_reply_full=True,
            send_tool_images=True,
            inbox_topics=True,
            write_tools=_platform_write_tools,
        )
        app = ConnectorApp(plat, timing=Timing(warm_pages=False, tail_sweep=0, done_check=3600), env={})
        app.peer = _NullPeer()
        app.data_dir = self.tmp
        app.config = dict(config or {})
        app.store = store if store is not None else Store(os.path.join(self.tmp, "ext2c.db"))
        app.backend = backend
        backend.attach_store(app.store)
        uid = self.srv.identity["user_id"]
        app.account = Account(id=uid, name=self.srv.identity["name"])
        app._owner = uid
        app.creds = "present"
        app.link = "up"
        app.restored.set()
        app.store.meta_set("account_id", uid)
        app._note_backend_generation()
        app.people = People(app)
        app.agent = AgentRunner(app)
        return app

    def _seed_store(self, app):
        uid = app.account.id
        app.store.upsert_chat(Chat(id="C_GROUP", kind="group", name="普通群", topic=False))
        app.store.upsert_chat(Chat(id="C_TOPIC", kind="group", name="话题群", topic=True))
        app.store.upsert_chat(Chat(id="C_DM", kind="dm", name="张三", peer_id="U2", topic=False))
        app.store.add_messages(
            [
                Message(id="M_MAIN", chat_id="C_GROUP", position=10, sender_id="U2", sender_name="张三",
                        text="主流普通消息", at=self.base_now - 120),
                Message(id="M_OWN", chat_id="C_GROUP", position=11, sender_id=uid, sender_name="测试本人",
                        mine=True, text="我自己的消息", at=self.base_now - 120),
                Message(id="M_OWN_OLD", chat_id="C_GROUP", position=9, sender_id=uid, sender_name="测试本人",
                        mine=True, text="十五分钟前发的", at=self.base_now - 900),
                Message(id="M_ROOT", chat_id="C_GROUP", position=13, sender_id="U2", sender_name="张三",
                        text="话题根消息", at=self.base_now - 120),
                Message(id="M_SUB", chat_id="C_GROUP", position=0, sender_id="U2", sender_name="张三",
                        root_id="M_ROOT", thread_id="M_ROOT", text="话题内回复", at=self.base_now - 100),
                Message(id="M_THREAD_POS_ONLY", chat_id="C_GROUP", position=14, sender_id="U2", sender_name="张三",
                        text="本地缺root但远端在话题", at=self.base_now - 90),
                Message(id="M_TOPIC_ROOT", chat_id="C_TOPIC", position=1, sender_id="U2", sender_name="张三",
                        thread_id="M_TOPIC_ROOT", text="话题群首条", at=self.base_now - 120),
                Message(id="M_DM_PLAIN", chat_id="C_DM", position=2, sender_id="U2", sender_name="张三",
                        text="私聊普通消息", at=self.base_now - 120),
            ],
            from_history=True, strict_origin=True, account_id=uid,
        )

    def _tmp_file(self, name: str, data: bytes) -> str:
        p = os.path.join(self.tmp, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    # 1. Threads & topics: open thread, thread reply, topic group, 409/404 zero downgrade, to_chat=True & DM in_thread rejected
    def test_01_threads_topics_no_downgrade_and_to_chat_rejected(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) Ordinary group open thread (root == reply_to) -> reply_mode="thread"
        mid1 = b.send("C_GROUP", "开一个话题", reply_to="M_MAIN", root="M_MAIN", client_id="cid-open-1")
        self.assertTrue(mid1.startswith("M_REP_"))
        req1 = self.srv.write_requests[-1]
        self.assertEqual(req1["path"], "/v1/messages/M_MAIN/replies")
        self.assertEqual(req1["body"]["reply_mode"], "thread")

        # (b) Thread reply with both reply_to & root -> targets reply_to with reply_mode="thread"
        mid2 = b.send("C_GROUP", "回复话题内某条", reply_to="M_SUB", root="M_ROOT", client_id="cid-sub-1")
        self.assertTrue(mid2.startswith("M_REP_"))
        req2 = self.srv.write_requests[-1]
        self.assertEqual(req2["path"], "/v1/messages/M_SUB/replies")
        self.assertEqual(req2["body"]["reply_mode"], "thread")
        self.assertEqual(req2["body"]["expected_root_id"], "M_ROOT")

        # (c) Thread reply with only root (no reply_to) -> targets root with reply_mode="thread"
        mid3 = b.send("C_GROUP", "按根回复话题", root="M_ROOT", client_id="cid-root-only")
        self.assertTrue(mid3.startswith("M_REP_"))
        req3 = self.srv.write_requests[-1]
        self.assertEqual(req3["path"], "/v1/messages/M_ROOT/replies")
        self.assertEqual(req3["body"]["reply_mode"], "thread")

        # (d) Topic group: new topic -> /conversations/C_TOPIC/messages; reply -> /replies with reply_mode="thread"
        mid4 = b.send("C_TOPIC", "话题群新主题", client_id="cid-topic-new")
        self.assertTrue(mid4.startswith("M_MSG_"))
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/conversations/C_TOPIC/messages")

        mid5 = b.send("C_TOPIC", "话题群内回复", reply_to="M_TOPIC_ROOT", client_id="cid-topic-rep")
        self.assertTrue(mid5.startswith("M_REP_"))
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/messages/M_TOPIC_ROOT/replies")
        self.assertEqual(self.srv.write_requests[-1]["body"]["reply_mode"], "thread")

        # (e) Confirmed tool matefeishu_send into Inbox topic "<chat>:<root>"
        args_t = {"chat": "C_GROUP:M_ROOT", "text": "经确认卡回复话题"}
        toolmod.describe(app, {"name": "matefeishu_send", "args": args_t})
        res_t = toolmod.do(app, {"name": "matefeishu_send", "args": args_t, "request_id": "req-topic-card-1"})
        self.assertTrue(res_t["message_ref"].startswith("M_REP_"))
        self.assertEqual(self.srv.write_requests[-1]["body"]["reply_mode"], "thread")
        self.assertEqual(app.store.write_journal_get("action:req-topic-card-1", 0)["op_kind"], "send_thread_reply")

        # (f) Server returns 409 or 404 (unconfirmed root) -> SendRejected, STRICTLY 1 write attempt, ZERO downgrade!
        for status, code in ((409, "THREAD_ROOT_UNCONFIRMED"), (404, "NOT_FOUND")):
            with self.subTest(status=status):
                before = len(self.srv.write_requests)
                self.srv.reply_override = lambda tid, body, hdrs, st=status, cd=code: (
                    st, {"error": {"code": cd, "message": "cannot confirm root", "recoverable": False}}
                )
                with self.assertRaises(SendRejected) as ctx:
                    b.send("C_GROUP", "不能降级", reply_to="M_SUB", root="M_ROOT", client_id="cid-nodown-%d" % status)
                self.assertEqual(ctx.exception.status, status)
                self.assertFalse(getattr(ctx.exception, "unsent", False))
                new_reqs = self.srv.write_requests[before:]
                self.assertEqual(len(new_reqs), 1, "MUST NEVER retry with direct or main-stream fallback")
                self.assertEqual(new_reqs[0]["path"], "/v1/messages/M_SUB/replies")
                self.assertEqual(new_reqs[0]["body"]["reply_mode"], "thread")
        self.srv.reply_override = None

        # (g) to_chat=True hard rejected (both direct & confirmed tool) with 0 write calls
        before_rej = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as ctx_tc:
            b.send("C_GROUP", "同步主流", reply_to="M_SUB", root="M_ROOT", to_chat=True, client_id="cid-tc-1")
        self.assertEqual(ctx_tc.exception.code, "UNSUPPORTED_TO_CHAT")
        with self.assertRaises(SendRejected) as ctx_tc2:
            app.send_as_user("C_GROUP", "同步主流无root", reply_to="M_MAIN", to_chat=True, source="tool")
        self.assertEqual(ctx_tc2.exception.code, "UNSUPPORTED_TO_CHAT")
        with self.assertRaises(RPCError):
            toolmod.describe(app, {"name": "matefeishu_send", "args": {
                "chat": "C_GROUP", "reply_to": "M_SUB", "text": "同步主流卡", "to_chat": True,
            }})

        # (h) DM with in_thread=True and no valid DM thread root -> SendRejected (0 write calls)
        with self.assertRaises(SendRejected) as ctx_dm1:
            b.send("C_DM", "私聊硬开话题", reply_to="M_DM_PLAIN", in_thread=True, client_id="cid-dm-t1")
        self.assertEqual(ctx_dm1.exception.code, "DM_NO_THREAD_ROOT")
        with self.assertRaises(SendRejected) as ctx_dm2:
            b.send("C_DM", "私聊无根话题", in_thread=True, client_id="cid-dm-t2")
        self.assertEqual(ctx_dm2.exception.code, "DM_NO_THREAD_ROOT")
        # Valid existing DM thread still works
        self.assertEqual(len(self.srv.write_requests), before_rej)
        mid_dmt = b.send("C_DM", "私聊已有话题回复", reply_to="M_DM_THREAD_SUB", root="M_DM_THREAD_ROOT",
                         in_thread=True, client_id="cid-dm-t3")
        self.assertTrue(mid_dmt.startswith("M_REP_"))
        self.assertEqual(self.srv.write_requests[-1]["body"]["reply_mode"], "thread")

        # (i) Remotely recalled thread message (even when cached locally without recall flag) -> SendRejected (0 writes)
        before_rec = len(self.srv.write_requests)
        self.srv.messages["M_SUB"]["recalled"] = True
        try:
            with self.assertRaises(SendRejected) as ctx_r:
                b.send("C_GROUP", "回已撤回话题消息", reply_to="M_SUB", root="M_ROOT", client_id="cid-rec-sub")
            self.assertEqual(ctx_r.exception.code, "REPLY_TARGET_RECALLED")
            self.assertEqual(len(self.srv.write_requests), before_rec)
        finally:
            self.srv.messages["M_SUB"]["recalled"] = False

    # 2. Unambiguous real @ mentions: pass vs repeated / same-name diff user_id / wrong offset / markdown drop prevention
    def test_02_unambiguous_mentions_and_ambiguity_rejections(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) Valid unambiguous single and multi @ pass with exact wire payload
        mid = b.send(
            "C_GROUP",
            "@张三 请和 @李四 一起确认一下",
            mentions=[("U3", "李四", 7), ("U2", "张三", 0)],
            client_id="cid-at-ok",
        )
        self.assertTrue(mid.startswith("M_MSG_"))
        sent_mentions = self.srv.write_requests[-1]["body"].get("mentions")
        self.assertEqual(sent_mentions, [
            {"user_id": "U2", "name": "张三", "offset": 0},
            {"user_id": "U3", "name": "李四", "offset": 7},
        ])

        # (b) End-to-end confirmed tool matefeishu_send with at=["U2"]
        args = {"chat": "C_GROUP", "text": "@张三 请看下进度", "at": ["U2"]}
        card = toolmod.describe(app, {"name": "matefeishu_send", "args": args})
        self.assertIn("张三（U2）", card["summary"])
        res = toolmod.do(app, {"name": "matefeishu_send", "args": args, "request_id": "req-at-card-1"})
        self.assertTrue(res["message_ref"].startswith("M_MSG_"))
        self.assertEqual(self.srv.write_requests[-1]["body"]["mentions"], [{"user_id": "U2", "name": "张三", "offset": 0}])

        # (c) Ambiguous / invalid mentions ALL rejected with 0 write HTTP calls
        before_bad = len(self.srv.write_requests)
        bad_cases = [
            # Repeated "@张三" in text (appears twice)
            ("请 @张三 联系 @张三", [("U2", "张三", 2)], False, "", "MENTION_AMBIGUOUS_OCCURRENCE"),
            # Different user_id with the same name
            ("@张三 和 @张三", [("U2", "张三", 0), ("U3", "张三", 6)], False, "", "MENTION_DUPLICATE_NAME"),
            # Wrong offset
            ("@张三 请确认", [("U2", "张三", 1)], False, "", "MENTION_OFFSET_MISMATCH"),
            # Out-of-bounds offset
            ("@张三", [("U2", "张三", 5)], False, "", "MENTION_OFFSET_MISMATCH"),
            # Prefix ambiguity ("@张三" is a prefix of "@张三丰")
            ("@张三丰 和 @张三", [("U2", "张三", 7), ("U3", "张三丰", 0)], False, "", "MENTION_PREFIX_AMBIGUOUS"),
            # Self mention forbidden
            ("@测试本人 你好", [("7098135078504611868", "测试本人", 0)], False, "", "MENTION_SELF_FORBIDDEN"),
            # @all forbidden
            ("@all 通知", [("all", "all", 0)], False, "", "MENTION_ALL_FORBIDDEN"),
            # A service without rich_text takes no formatted text; none ever goes out as words
            ("@张三 **重要**", [("U2", "张三", 0)], True, "", "UNSUPPORTED_RICH_TEXT"),
            ("@张三 **重要**", [("U2", "张三", 0)], False, "markdown", "RICH_MENTIONS_UNSUPPORTED"),
        ]
        for txt, mlist, is_rich, ed_type, want_code in bad_cases:
            with self.subTest(code=want_code, text=txt):
                with self.assertRaises(SendRejected) as ctx:
                    b.send("C_GROUP", txt, mentions=mlist, rich=is_rich, editor_type=ed_type, client_id="cid-bad-at")
                self.assertEqual(ctx.exception.code, want_code)

        # (d) Group member roster fail-closed checks: duplicate name, longer prefix member, partial, empty, 503, unknown UID
        self.srv.members["C_GROUP"].append({"id": "U9", "name": "张三", "group_nickname": "", "kind": "human"})
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_dup:
                b.send("C_GROUP", "@张三 请看", mentions=[("U2", "张三", 0)], client_id="cid-dup-roster")
            self.assertEqual(ctx_dup.exception.code, "MENTION_DUPLICATE_NAME")
        finally:
            self.srv.members["C_GROUP"].pop()
            b._members_cache.clear()

        # Member with longer prefix name ("张三丰") appearing in text while mentioning "张三" -> rejected!
        self.srv.members["C_GROUP"].append({"id": "U10", "name": "张三丰", "group_nickname": "", "kind": "human"})
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_pref:
                b.send("C_GROUP", "@张三丰 请看", mentions=[("U2", "张三", 0)], client_id="cid-pref-roster")
            self.assertEqual(ctx_pref.exception.code, "MENTION_PREFIX_AMBIGUOUS")
        finally:
            self.srv.members["C_GROUP"].pop()
            b._members_cache.clear()

        # ASCII word continuation prefix ambiguity ("@AliceBob" mentioning "Alice")
        with self.assertRaises(SendRejected) as ctx_ascii:
            write_guard.validate_mentions("@AliceBob hi", [("U2", "Alice", 0)], expected_sender_id=app.account.id)
        self.assertEqual(ctx_ascii.exception.code, "MENTION_PREFIX_AMBIGUOUS")

        # Partial roster -> fail-closed SendRejected
        self.srv.members_partial.add("C_GROUP")
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_part:
                b.send("C_GROUP", "@张三 请看", mentions=[("U2", "张三", 0)], client_id="cid-part-roster")
            self.assertEqual(ctx_part.exception.code, "MENTION_MEMBERS_PARTIAL")
        finally:
            self.srv.members_partial.discard("C_GROUP")
            b._members_cache.clear()

        # Empty roster -> fail-closed SendRejected
        saved_members = list(self.srv.members["C_GROUP"])
        self.srv.members["C_GROUP"] = []
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_emp:
                b.send("C_GROUP", "@张三 请看", mentions=[("U2", "张三", 0)], client_id="cid-emp-roster")
            self.assertEqual(ctx_emp.exception.code, "MENTION_MEMBERS_UNVERIFIED")
        finally:
            self.srv.members["C_GROUP"] = saved_members
            b._members_cache.clear()

        # 503 on /members -> fail-closed SendRejected
        self.srv.members_status["C_GROUP"] = 503
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_503:
                b.send("C_GROUP", "@张三 请看", mentions=[("U2", "张三", 0)], client_id="cid-503-roster")
            self.assertEqual(ctx_503.exception.code, "MENTION_MEMBERS_UNVERIFIED")
        finally:
            self.srv.members_status.pop("C_GROUP", None)
            b._members_cache.clear()

        # has_more=True with missing/empty next_cursor -> partial=True -> fail-closed SendRejected
        self.srv.members_has_more_no_cursor.add("C_GROUP")
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_hm:
                b.send("C_GROUP", "@张三 请看", mentions=[("U2", "张三", 0)], client_id="cid-hm-roster")
            self.assertEqual(ctx_hm.exception.code, "MENTION_MEMBERS_PARTIAL")
        finally:
            self.srv.members_has_more_no_cursor.discard("C_GROUP")
            b._members_cache.clear()

        # Malformed/un-normalizable member entry in items -> partial=True -> fail-closed SendRejected
        self.srv.members["C_GROUP"].append({"id": "", "name": "坏条目"})
        b._members_cache.clear()
        try:
            with self.assertRaises(SendRejected) as ctx_badm:
                b.send("C_GROUP", "@张三 请看", mentions=[("U2", "张三", 0)], client_id="cid-badm-roster")
            self.assertEqual(ctx_badm.exception.code, "MENTION_MEMBERS_PARTIAL")
        finally:
            self.srv.members["C_GROUP"].pop()
            b._members_cache.clear()

        # Unknown UID not in complete roster -> SendRejected
        with self.assertRaises(SendRejected) as ctx_unk:
            b.send("C_GROUP", "@王五 请看", mentions=[("U999", "王五", 0)], client_id="cid-unk-roster")
        self.assertEqual(ctx_unk.exception.code, "MENTION_UNKNOWN_MEMBER")

        self.assertEqual(len(self.srv.write_requests), before_bad, "ALL invalid mentions must issue 0 write HTTP calls")

    # 3. Pre-upload images (main + thread + topic), >7.5 MiB / non-PNG-JPEG rejected, Core image_threads=False fix
    def test_03_preupload_images_and_core_image_threads_no_downgrade(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)
        self.assertTrue(b.image_threads)
        self.assertTrue(b.can_send_images)

        png_path = self._tmp_file("chart.png", PNG_BYTES)
        jpg_path = self._tmp_file("photo.jpg", JPEG_BYTES)
        gif_path = self._tmp_file("anim.gif", GIF_BYTES)
        exact_path = self._tmp_file("exact75.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * (write_guard.IMAGE_MAX_BYTES - 8))
        over_path = self._tmp_file("over75.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * (write_guard.IMAGE_MAX_BYTES - 7))

        # (a) Main-stream PNG pre-upload -> POST /v1/uploads/images -> POST /v1/conversations/C_GROUP/messages
        mid_main = b.send_image("C_GROUP", png_path, client_id="cid-img-main")
        self.assertTrue(mid_main.startswith("M_MSG_"))
        up_req, msg_req = self.srv.write_requests[-2], self.srv.write_requests[-1]
        self.assertEqual(up_req["path"], "/v1/uploads/images")
        self.assertEqual(up_req["body"]["mime_type"], "image/png")
        self.assertEqual(up_req["body"]["name"], "chart.png")
        self.assertEqual(base64.b64decode(up_req["body"]["data_base64"]), PNG_BYTES)
        self.assertEqual(msg_req["path"], "/v1/conversations/C_GROUP/messages")
        self.assertEqual(msg_req["body"]["text"], "\uFFFCimg_1\uFFFC")
        self.assertEqual(len(msg_req["body"]["images"]), 1)
        self.assertEqual(msg_req["body"]["images"][0]["id"], "img_1")
        self.assertEqual(msg_req["body"]["images"][0]["name"], "chart.png")
        self.assertTrue(msg_req["body"]["images"][0]["key"].startswith("img_key_"))
        # Verify /conversations/:id/images is NEVER called
        self.assertFalse(any(r["path"].endswith("/images") and "/conversations/" in r["path"] for r in self.srv.write_requests))

        # (b) Thread JPEG pre-upload -> POST /v1/uploads/images -> POST /v1/messages/M_SUB/replies (reply_mode="thread")
        mid_thr = b.send_image("C_GROUP", jpg_path, reply_to="M_SUB", root="M_ROOT", client_id="cid-img-thr")
        self.assertTrue(mid_thr.startswith("M_REP_"))
        up_req2, rep_req2 = self.srv.write_requests[-2], self.srv.write_requests[-1]
        self.assertEqual(up_req2["path"], "/v1/uploads/images")
        self.assertEqual(up_req2["body"]["mime_type"], "image/jpeg")
        self.assertEqual(rep_req2["path"], "/v1/messages/M_SUB/replies")
        self.assertEqual(rep_req2["body"]["reply_mode"], "thread")
        self.assertEqual(rep_req2["body"]["expected_root_id"], "M_ROOT")
        self.assertEqual(rep_req2["body"]["text"], "\uFFFCimg_1\uFFFC")
        self.assertEqual(rep_req2["body"]["images"][0]["id"], "img_1")

        # (c) Exact 7.5 MiB boundary passes
        mid_exact = b.send_image("C_GROUP", exact_path, client_id="cid-img-exact")
        self.assertTrue(mid_exact.startswith("M_MSG_"))

        # (d) Idempotent sharded pre-upload: if reply returns definite 409, retry with same client_id reuses uploaded key!
        uploads_before = sum(1 for r in self.srv.write_requests if r["path"] == "/v1/uploads/images")
        self.srv.reply_override = lambda tid, body, hdrs: (409, {"error": {"code": "TEMP_CONFLICT", "message": "conflict"}})
        with self.assertRaises(SendRejected):
            b.send_image("C_GROUP", png_path, reply_to="M_SUB", root="M_ROOT", client_id="cid-img-idem")
        self.srv.reply_override = None
        mid_idem = b.send_image("C_GROUP", png_path, reply_to="M_SUB", root="M_ROOT", client_id="cid-img-idem")
        self.assertTrue(mid_idem.startswith("M_REP_"))
        uploads_after = sum(1 for r in self.srv.write_requests if r["path"] == "/v1/uploads/images")
        self.assertEqual(uploads_after - uploads_before, 1, "idempotent pre-upload must reuse confirmed key on retry")

        # (e) >7.5 MiB, non-PNG/JPEG (GIF), and to_chat=True all rejected with 0 upload/write calls!
        before_rej = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as ctx_big:
            b.send_image("C_GROUP", over_path, client_id="cid-img-over")
        self.assertEqual(ctx_big.exception.code, "IMAGE_TOO_LARGE")
        with self.assertRaises(SendRejected) as ctx_gif:
            b.send_image("C_GROUP", gif_path, client_id="cid-img-gif")
        self.assertEqual(ctx_gif.exception.code, "UNSUPPORTED_IMAGE_FORMAT")
        with self.assertRaises(SendRejected) as ctx_tc:
            b.send_image("C_GROUP", png_path, reply_to="M_SUB", root="M_ROOT", to_chat=True, client_id="cid-img-tc")
        self.assertEqual(ctx_tc.exception.code, "UNSUPPORTED_TO_CHAT")
        # Oversized (>7.5 MiB) also rejected at matefeishu_send describe time (even though Core images.IMAGE_MOST is 10 MiB)
        with self.assertRaises(RPCError) as ctx_desc:
            toolmod.describe(app, {"name": "matefeishu_send", "args": {
                "chat": "C_GROUP", "text": "大图", "image": over_path,
            }})
        self.assertEqual(ctx_desc.exception.code, "IMAGE_TOO_LARGE")
        self.assertEqual(len(self.srv.write_requests), before_rej)

        # (f) in_thread=True with image via matefeishu_send MUST keep image in reply_mode="thread" (never direct!)
        args_it = {"chat": "C_GROUP", "reply_to": "M_MAIN", "in_thread": True, "text": "开话题带图", "image": png_path}
        toolmod.describe(app, {"name": "matefeishu_send", "args": args_it})
        res_it = toolmod.do(app, {"name": "matefeishu_send", "args": args_it, "request_id": "req-in-thread-img"})
        self.assertIn("图片也发出了", res_it["text"])
        # Last 3 write requests: text reply (thread), upload image, image reply (thread)
        txt_it, up_it, img_it = self.srv.write_requests[-3], self.srv.write_requests[-2], self.srv.write_requests[-1]
        self.assertEqual(txt_it["path"], "/v1/messages/M_MAIN/replies")
        self.assertEqual(txt_it["body"]["reply_mode"], "thread")
        self.assertEqual(up_it["path"], "/v1/uploads/images")
        self.assertEqual(img_it["path"], "/v1/messages/M_MAIN/replies")
        self.assertEqual(img_it["body"]["reply_mode"], "thread")

        # (g) Pre-upload strictly honors write_journal uncertain & digest_mismatch states (0 duplicate uploads)
        before_up_blk = len(self.srv.write_requests)
        app.store.write_journal_claim(
            "upload-image:cid-up-unc", 0,
            account_id=app.account.id, tenant_id="tenant_2c",
            backend_id="external", backend_gen=0,
            op_kind="upload_image", source="upload", chat_id="C_GROUP",
            request_digest="other",
        )
        app.store.write_journal_finish("upload-image:cid-up-unc", 0, "uncertain", error_code="TIMEOUT")
        with self.assertRaises(UncertainWriteError) as ctx_up_u:
            b.send_image("C_GROUP", png_path, client_id="cid-up-unc")
        self.assertEqual(ctx_up_u.exception.code, "IMAGE_UPLOAD_UNCERTAIN")

        app.store.write_journal_claim(
            "upload-image:cid-up-mm", 0,
            account_id=app.account.id, tenant_id="tenant_2c",
            backend_id="external", backend_gen=0,
            op_kind="upload_image", source="upload", chat_id="C_GROUP",
            request_digest="different_sha",
        )
        app.store.write_journal_finish("upload-image:cid-up-mm", 0, "confirmed", result={"key": "k_old"})
        with self.assertRaises(SendRejected) as ctx_up_mm:
            b.send_image("C_GROUP", png_path, client_id="cid-up-mm")
        self.assertEqual(ctx_up_mm.exception.code, "UPLOAD_DIGEST_MISMATCH")
        self.assertEqual(len(self.srv.write_requests), before_up_blk)

        # Pre-upload returning 500 -> marks upload journal uncertain (NOT failed_definite), retry blocks 0 re-uploads!
        before_u500 = len(self.srv.write_requests)
        self.srv.upload_override = lambda body, hdrs: (500, {"error": {"code": "UPSTREAM_ERROR", "message": "upload 500"}})
        with self.assertRaises(UncertainWriteError) as ctx_up500:
            b.send_image("C_GROUP", png_path, client_id="cid-up-500")
        self.assertEqual(ctx_up500.exception.code, "IMAGE_UPLOAD_UNCERTAIN")
        self.assertEqual(app.store.write_journal_get("upload-image:cid-up-500", 0)["state"], "uncertain")
        self.srv.upload_override = None
        with self.assertRaises(UncertainWriteError) as ctx_up500_2:
            b.send_image("C_GROUP", png_path, client_id="cid-up-500")
        self.assertEqual(ctx_up500_2.exception.code, "IMAGE_UPLOAD_UNCERTAIN")
        self.assertEqual(len(self.srv.write_requests), before_u500 + 1, "5xx upload MUST block duplicate upload on retry")

        # Malformed 200 pre-upload response (missing key) -> marks uncertain (NOT failed_definite), 0 duplicate uploads!
        before_um200 = len(self.srv.write_requests)
        self.srv.upload_override = lambda body, hdrs: (200, {"name": "chart.png", "size": len(PNG_BYTES)})
        with self.assertRaises(UncertainWriteError) as ctx_um200:
            b.send_image("C_GROUP", png_path, client_id="cid-up-malformed200")
        self.assertEqual(ctx_um200.exception.code, "IMAGE_UPLOAD_INVALID")
        self.assertEqual(app.store.write_journal_get("upload-image:cid-up-malformed200", 0)["state"], "uncertain")
        self.srv.upload_override = None
        with self.assertRaises(UncertainWriteError) as ctx_um200_2:
            b.send_image("C_GROUP", png_path, client_id="cid-up-malformed200")
        self.assertEqual(ctx_um200_2.exception.code, "IMAGE_UPLOAD_UNCERTAIN")
        self.assertEqual(len(self.srv.write_requests), before_um200 + 1, "malformed 200 upload MUST block re-upload")

        # Non-str or whitespace/control-char image keys in 200 upload response -> UncertainWriteError + 0 re-upload
        for idx, bad_up in enumerate(({"key": 123}, {"key": ["bad"]}, {"key": "img\n"}, {"key": " img_1"}, {"key": "local:k1"})):
            with self.subTest(bad_up=bad_up):
                with self.assertRaises(UncertainWriteError) as ctx_bk:
                    write_guard.validate_image_upload_response(bad_up, http_status=200)
                self.assertEqual(ctx_bk.exception.code, "IMAGE_UPLOAD_INVALID")
        before_ctrl = len(self.srv.write_requests)
        self.srv.upload_override = lambda body, hdrs: (200, {"key": "img_bad\n", "name": "chart.png", "size": 10})
        with self.assertRaises(UncertainWriteError):
            b.send_image("C_GROUP", png_path, client_id="cid-up-ctrlkey")
        self.assertEqual(app.store.write_journal_get("upload-image:cid-up-ctrlkey", 0)["state"], "uncertain")
        self.srv.upload_override = None
        with self.assertRaises(UncertainWriteError):
            b.send_image("C_GROUP", png_path, client_id="cid-up-ctrlkey")
        self.assertEqual(len(self.srv.write_requests), before_ctrl + 1)

        # (h) Core send_image_as_user with image_threads=False MUST refuse downgrade to main stream!
        before_core = len(self.srv.write_requests)
        b.image_threads = False
        try:
            with self.assertRaises(SendRejected) as ctx_core:
                app.send_image_as_user("C_GROUP", png_path, reply_to="M_SUB", root="M_ROOT", source="tool")
            self.assertEqual(ctx_core.exception.code, "IMAGE_THREADS_UNSUPPORTED")
            self.assertEqual(len(self.srv.write_requests), before_core)
        finally:
            b.image_threads = True

    # 4. File sending <= 30 MiB, > 30 MiB rejected, missing/local:* message_id -> uncertain 0 resend
    def test_04_file_send_limit_and_uncertain_zero_resend(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) Valid file send via POST /v1/conversations/C_GROUP/files
        payload = b"%PDF-1.4\nhello world\n"
        mid = b.send_file("C_GROUP", payload, "周报.pdf", "application/pdf",
                          reply_to="M_MAIN", client_id="cid-file-1")
        self.assertTrue(mid.startswith("M_FILE_"))
        req = self.srv.write_requests[-1]
        self.assertEqual(req["path"], "/v1/conversations/C_GROUP/files")
        self.assertEqual(req["query"]["name"], "周报.pdf")
        self.assertEqual(req["query"]["mime_type"], "application/pdf")
        self.assertEqual(req["query"]["client_id"], "cid-file-1")
        self.assertEqual(req["query"]["reply_to"], "M_MAIN")
        self.assertEqual(req["headers"]["content-type"], "application/octet-stream")
        self.assertEqual(req["headers"]["x-openmate-client-id"], "cid-file-1")
        self.assertEqual(req["raw_len"], len(payload))

        # (b) > 30 MiB rejected with 0 write HTTP calls
        before_rej = len(self.srv.write_requests)
        oversized = bytearray(write_guard.FILE_MAX_BYTES + 1)
        with self.assertRaises(SendRejected) as ctx_big:
            b.send_file("C_GROUP", oversized, "huge.bin", "application/octet-stream", client_id="cid-file-big")
        self.assertEqual(ctx_big.exception.code, "FILE_TOO_LARGE")
        with self.assertRaises(SendRejected):
            b.send_file("C_GROUP", b"abc", "../bad.txt", "text/plain", client_id="cid-file-badname")
        with self.assertRaises(SendRejected):
            b.send_file("C_GROUP", b"abc", "ok.txt", "text/plain", to_chat=True, client_id="cid-file-tc")
        self.assertEqual(len(self.srv.write_requests), before_rej)

        # (c) Missing message_id or local:* -> UncertainWriteError, journaled uncertain, retry issues 0 resends!
        for label, bad_doc in (
            ("missing_mid", {"file_key": "fk1", "name": "a.txt", "size": 3}),
            ("local_mid", {"file_key": "fk2", "name": "a.txt", "size": 3, "message_id": "local:f1"}),
        ):
            with self.subTest(label=label):
                self.srv.file_override = lambda cid, q, raw, hdrs, d=bad_doc: (200, dict(d))
                before_u = len(self.srv.write_requests)
                op_key = "file-op-" + label
                with self.assertRaises(RPCError) as ctx_u:
                    app.journaled_write(
                        op_key, 0, "send_file", "tool",
                        lambda cid_det: {"message_ref": b.send_file("C_GROUP", b"abc", "a.txt", "text/plain", client_id=cid_det)},
                        chat_id="C_GROUP", has_user_confirmation=True, gate_checked=True,
                    )
                self.assertEqual(ctx_u.exception.code, "uncertain")
                self.assertEqual(app.store.write_journal_get(op_key, 0)["state"], "uncertain")
                # Retry MUST NOT re-upload!
                self.srv.file_override = None
                with self.assertRaises(RPCError) as ctx_u2:
                    app.journaled_write(
                        op_key, 0, "send_file", "tool",
                        lambda cid_det: {"message_ref": b.send_file("C_GROUP", b"abc", "a.txt", "text/plain", client_id=cid_det)},
                        chat_id="C_GROUP", has_user_confirmation=True, gate_checked=True,
                    )
                self.assertEqual(ctx_u2.exception.code, "uncertain")
                self.assertEqual(len(self.srv.write_requests), before_u + 1)

    # 5. Dynamic operation-config edit/recall windows, edit read-back mismatch -> uncertain, recall POST-only + tombstone
    def test_05_dynamic_operation_config_edit_and_recall_tombstone(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) operation-config uses read-only token, short TTL cache (60s), conservative fallback on 503, strict min()
        self.srv.operation_config = {
            "edit_window_seconds": 600,     # 10 min (< 24h)
            "recall_window_seconds": 300,   # 5 min (< 24h)
            "max_text_length": 20,          # 20 chars (< 4000)
        }
        cfg1 = b.operation_config()
        self.assertEqual(cfg1, {"edit_window_seconds": 600.0, "recall_window_seconds": 300.0, "max_text_length": 20})
        cfg_reqs = [r for r in self.srv.requests if r["path"] == "/v1/messages/operation-config"]
        self.assertEqual(len(cfg_reqs), 1)
        self.assertEqual(cfg_reqs[0]["headers"]["authorization"], "Bearer " + self.srv.read_token)

        # Cached within 60s
        self.clock.advance(30)
        self.assertEqual(b.operation_config(), cfg1)
        self.assertEqual(len([r for r in self.srv.requests if r["path"] == "/v1/messages/operation-config"]), 1)

        # Shortened edit window (10 min) rejects M_OWN_OLD (15 min old) & >20 chars (both direct and matefeishu_edit!)
        before_e = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as ctx_ew:
            b.edit("C_GROUP", "M_OWN_OLD", "短新文本", client_id="cid-edit-old")
        self.assertEqual(ctx_ew.exception.code, "EDIT_WINDOW_EXCEEDED")
        with self.assertRaises(RPCError):
            toolmod.describe(app, {"name": "matefeishu_edit", "args": {
                "chat": "C_GROUP", "message_id": "M_OWN_OLD", "text": "短新文本",
            }})
        with self.assertRaises(SendRejected) as ctx_el:
            b.edit("C_GROUP", "M_OWN", "字" * 21, client_id="cid-edit-long")
        self.assertEqual(ctx_el.exception.code, "EDIT_TEXT_TOO_LONG")
        with self.assertRaises(SendRejected) as ctx_eo:
            b.edit("C_GROUP", "M_MAIN", "改别人消息", client_id="cid-edit-other")
        self.assertEqual(ctx_eo.exception.code, "EDIT_NOT_OWN_MESSAGE")
        with self.assertRaises(SendRejected) as ctx_ei:
            b.edit("C_GROUP", "M_OWN_IMG", "改图片消息", client_id="cid-edit-img")
        self.assertEqual(ctx_ei.exception.code, "EDIT_INVALID_TYPE")
        self.assertEqual(len(self.srv.write_requests), before_e)

        # After TTL (60s), server returning larger limits (48h / 9999) is still capped at local 24h / 4000;
        # and 503 falls back conservatively to 24h / 4000.
        self.clock.advance(40)
        self.srv.operation_config = {"edit_window_seconds": 172800, "recall_window_seconds": 172800, "max_text_length": 9999}
        cfg2 = b.operation_config()
        self.assertEqual(cfg2, {"edit_window_seconds": 86400.0, "recall_window_seconds": 86400.0, "max_text_length": 4000})
        b.invalidate_operation_config_cache()
        self.srv.op_config_status = 503
        cfg_fb = b.operation_config()
        self.assertEqual(cfg_fb, {"edit_window_seconds": 86400.0, "recall_window_seconds": 86400.0, "max_text_length": 4000})
        self.srv.op_config_status = 200

        # Arbitrarily huge integers / non-finite floats NEVER raise OverflowError -> conservative defaults
        cfg_huge = write_guard.effective_operation_config({
            "edit_window_seconds": 10 ** 10000,
            "recall_window_seconds": float("inf"),
            "max_text_length": 10 ** 10000,
        })
        self.assertEqual(cfg_huge, {"edit_window_seconds": 86400.0, "recall_window_seconds": 86400.0, "max_text_length": 4000})

        # (b) Valid confirmed matefeishu_edit: PATCH + read-back matches -> confirmed & store updated
        edit_args = {"chat": "C_GROUP", "message_id": "M_OWN", "text": "改后的正式内容"}
        toolmod.describe(app, {"name": "matefeishu_edit", "args": edit_args})
        res_e = toolmod.do(app, {"name": "matefeishu_edit", "args": edit_args, "request_id": "req-edit-ok"})
        self.assertIn("已修改", res_e["text"])
        self.assertEqual(self.srv.write_requests[-1]["method"], "PATCH")
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/messages/M_OWN")
        self.assertEqual(app.store.message("C_GROUP", "M_OWN")["text"], "改后的正式内容")
        self.assertEqual(app.store.write_journal_get("action:req-edit-ok", 0)["state"], "confirmed")

        # (c) Edit read-back mismatch -> UncertainWriteError, journaled uncertain, retry issues 0 PATCHes!
        self.srv.edit_skip_apply = True
        edit_args2 = {"chat": "C_GROUP", "message_id": "M_OWN", "text": "回读不一致的新内容"}
        toolmod.describe(app, {"name": "matefeishu_edit", "args": edit_args2})
        before_eu = len(self.srv.write_requests)
        with self.assertRaises(RPCError) as ctx_eu:
            toolmod.do(app, {"name": "matefeishu_edit", "args": edit_args2, "request_id": "req-edit-unc"})
        self.assertEqual(ctx_eu.exception.code, "uncertain")
        self.assertEqual(app.store.write_journal_get("action:req-edit-unc", 0)["state"], "uncertain")
        self.srv.edit_skip_apply = False
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_edit", "args": edit_args2, "request_id": "req-edit-unc"})
        self.assertEqual(len(self.srv.write_requests), before_eu + 1)

        # (d) Dynamic recall_window_seconds=300 rejects M_OWN_OLD; valid recall uses ONLY POST /recall + writes tombstone!
        self.srv.operation_config = {"edit_window_seconds": 86400, "recall_window_seconds": 300, "max_text_length": 4000}
        b.invalidate_operation_config_cache()
        before_rec = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as ctx_rw:
            b.recall("C_GROUP", "M_OWN_OLD", client_id="cid-rec-old")
        self.assertEqual(ctx_rw.exception.code, "RECALL_WINDOW_EXCEEDED")
        with self.assertRaises(SendRejected) as ctx_ro:
            b.recall("C_GROUP", "M_MAIN", client_id="cid-rec-other")
        self.assertEqual(ctx_ro.exception.code, "RECALL_NOT_OWN_MESSAGE")
        self.assertEqual(len(self.srv.write_requests), before_rec)

        b.recall("C_GROUP", "M_OWN", client_id="cid-rec-ok")
        rec_req = self.srv.write_requests[-1]
        self.assertEqual(rec_req["method"], "POST")
        self.assertEqual(rec_req["path"], "/v1/messages/M_OWN/recall")
        self.assertFalse(any(r["method"] == "DELETE" and r["path"] == "/v1/messages/M_OWN" for r in self.srv.requests))
        # Local recall tombstone persisted immediately & original text wiped!
        tomb = app.store.is_tombstoned(app.account.id, "C_GROUP", "M_OWN")
        self.assertIsNotNone(tomb)
        self.assertEqual(tomb["state"], "recalled")
        self.assertTrue(app.store.seen_has("recalled:C_GROUP:M_OWN"))
        row_after = app.store.message("C_GROUP", "M_OWN")
        self.assertTrue(row_after["blocked"])
        self.assertNotIn("改后的正式内容", row_after["text"])

        # Static client-side block on DELETE /v1/messages/:id, DELETE /auth/session, /members/entities
        wc = ExternalWriteClient(self.srv.url, self.srv.write_token, account_slot="primary",
                                 expected_user=app.account.id, expected_tenant="tenant_2c")
        before_blk = len(self.srv.requests)
        for m, p in (("DELETE", "/v1/messages/M_OWN"), ("DELETE", "/v1/auth/session"),
                     ("POST", "/v1/conversations/C_GROUP/members/entities"),
                     ("POST", "/v1/conversations/C_GROUP/images")):
            with self.assertRaises(ExternalClientError):
                wc.write_json(p, {}, method=m, client_id="cid-blk")
        self.assertEqual(len(self.srv.requests), before_blk)

    # 6. Reactions add/remove with mandatory read-back; mismatch -> uncertain 0 resend
    def test_06_reactions_readback_confirm_and_mismatch_uncertain(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) Confirmed add & remove via matefeishu_react
        add_args = {"chat": "C_GROUP", "message_id": "M_MAIN", "key": "THUMBSUP", "active": True}
        toolmod.describe(app, {"name": "matefeishu_react", "args": add_args})
        r_add = toolmod.do(app, {"name": "matefeishu_react", "args": add_args, "request_id": "req-react-add"})
        self.assertIn("已添加", r_add["text"])
        self.assertEqual(self.srv.write_requests[-1]["method"], "POST")
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/messages/M_MAIN/reactions")
        self.assertEqual(app.store.write_journal_get("action:req-react-add", 0)["state"], "confirmed")

        rem_args = {"chat": "C_GROUP", "message_id": "M_MAIN", "key": "THUMBSUP", "active": False}
        toolmod.describe(app, {"name": "matefeishu_react", "args": rem_args})
        r_rem = toolmod.do(app, {"name": "matefeishu_react", "args": rem_args, "request_id": "req-react-rem"})
        self.assertIn("已撤掉", r_rem["text"])
        self.assertEqual(self.srv.write_requests[-1]["method"], "DELETE")
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/messages/M_MAIN/reactions/THUMBSUP")
        self.assertEqual(self.srv.write_requests[-1]["query"]["chat_id"], "C_GROUP")
        self.assertEqual(app.store.write_journal_get("action:req-react-rem", 0)["op_kind"], "unreact")
        self.assertEqual(app.store.write_journal_get("action:req-react-rem", 0)["state"], "confirmed")

        # (b) Add read-back mismatch -> uncertain & 0 resend
        self.srv.react_skip_apply = True
        add_bad = {"chat": "C_GROUP", "message_id": "M_MAIN", "key": "OK", "active": True}
        toolmod.describe(app, {"name": "matefeishu_react", "args": add_bad})
        before_ra = len(self.srv.write_requests)
        with self.assertRaises(RPCError) as ctx_ra:
            toolmod.do(app, {"name": "matefeishu_react", "args": add_bad, "request_id": "req-react-add-unc"})
        self.assertEqual(ctx_ra.exception.code, "uncertain")
        self.assertEqual(app.store.write_journal_get("action:req-react-add-unc", 0)["state"], "uncertain")
        self.srv.react_skip_apply = False
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_react", "args": add_bad, "request_id": "req-react-add-unc"})
        self.assertEqual(len(self.srv.write_requests), before_ra + 1)

        # (c) Remove read-back mismatch -> uncertain & 0 resend
        self.srv.reactions["M_MAIN"] = [{"key": "DONE", "count": 1, "mine": True}]
        self.srv.unreact_skip_apply = True
        rem_bad = {"chat": "C_GROUP", "message_id": "M_MAIN", "key": "DONE", "active": False}
        toolmod.describe(app, {"name": "matefeishu_react", "args": rem_bad})
        before_rr = len(self.srv.write_requests)
        with self.assertRaises(RPCError) as ctx_rr:
            toolmod.do(app, {"name": "matefeishu_react", "args": rem_bad, "request_id": "req-react-rem-unc"})
        self.assertEqual(ctx_rr.exception.code, "uncertain")
        self.assertEqual(app.store.write_journal_get("action:req-react-rem-unc", 0)["state"], "uncertain")
        self.srv.unreact_skip_apply = False
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_react", "args": rem_bad, "request_id": "req-react-rem-unc"})
        self.assertEqual(len(self.srv.write_requests), before_rr + 1)

        # (d) Malformed or contradictory reaction read-back on unreact (want_mine=False) MUST raise UncertainWriteError
        for bad_items in (
            [None],
            [{}],
            [{"key": "OK", "mine": True, "count": "bad"}],
            [{"key": "OK", "mine": True, "count": 0}],
            [{"key": "OK", "mine": False}],
            [{"key": "OTHER", "mine": None, "count": 1}],
            [{"key": "OK", "count": 1}],
            [{"key": "OK", "mine": "yes", "count": 1}],
        ):
            with self.subTest(bad_items=bad_items):
                with self.assertRaises(UncertainWriteError) as ctx_rb:
                    write_guard.validate_reaction_readback(bad_items, key="OK", want_mine=False)
                self.assertEqual(ctx_rb.exception.code, "REACTION_READBACK_INVALID")

        # (e) Invalid emoji key -> SendRejected (0 write calls)
        before_inv = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as ctx_inv:
            b.react("C_GROUP", "M_MAIN", "bad key!", client_id="cid-bad-key")
        self.assertEqual(ctx_inv.exception.code, "INVALID_REACTION_KEY")
        self.assertEqual(len(self.srv.write_requests), before_inv)

    # 7. Confirmed mark_read: forbids thread replies; 500 or remote_confirmed=false -> UncertainWriteError
    def test_07_mark_read_forbids_thread_reply_and_requires_remote_confirmed(self):
        b = self._make_backend()
        app = self._make_app(b)
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) Valid main-stream mark_read via confirmed tool matefeishu_mark_read
        mr_args = {"chat": "C_GROUP", "message_id": "M_MAIN"}
        toolmod.describe(app, {"name": "matefeishu_mark_read", "args": mr_args})
        res_mr = toolmod.do(app, {"name": "matefeishu_mark_read", "args": mr_args, "request_id": "req-mr-ok"})
        self.assertIn("已标为已读", res_mr["text"])
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/conversations/C_GROUP/read-position")
        self.assertEqual(self.srv.write_requests[-1]["body"]["position"], 10)
        self.assertEqual(app.store.write_journal_get("action:req-mr-ok", 0)["state"], "confirmed")

        # (b) Single thread reply MUST be rejected (local root_id AND remote-only thread_position > 0) with 0 write calls
        before_t = len(self.srv.write_requests)
        with self.assertRaises(SendRejected) as ctx_t1:
            b.mark_read("C_GROUP", "M_SUB", 10, client_id="cid-mr-sub")
        self.assertEqual(ctx_t1.exception.code, "MARK_READ_THREAD_REPLY_FORBIDDEN")
        with self.assertRaises(SendRejected) as ctx_t2:
            b.mark_read("C_GROUP", "M_THREAD_POS_ONLY", 14, client_id="cid-mr-tpos")
        self.assertEqual(ctx_t2.exception.code, "MARK_READ_THREAD_REPLY_FORBIDDEN")
        with self.assertRaises(RPCError):
            toolmod.describe(app, {"name": "matefeishu_mark_read", "args": {"chat": "C_GROUP", "message_id": "M_SUB"}})
        self.assertEqual(len(self.srv.write_requests), before_t)

        # (c) POST /read-position returning 500 -> UncertainWriteError (even if conversation read_position is polluted!)
        def _fail_500_and_pollute(cid_chat, body, hdrs):
            self.srv.conversations[cid_chat]["read_position"] = 999  # simulates local-read pollution on failure
            return 500, {"error": {"code": "UPSTREAM_ERROR", "message": "receipt failed", "recoverable": True}}

        self.srv.mark_read_override = _fail_500_and_pollute
        with self.assertRaises(UncertainWriteError):
            b.mark_read("C_GROUP", "M_MAIN", 10, client_id="cid-mr-500")

        # (d) POST /read-position returning 200 with remote_confirmed=false -> UncertainWriteError
        self.srv.mark_read_override = lambda cid_chat, body, hdrs: (
            200, {"chat_id": cid_chat, "read_position": 10, "remote_confirmed": False}
        )
        with self.assertRaises(UncertainWriteError) as ctx_rc:
            b.mark_read("C_GROUP", "M_MAIN", 10, client_id="cid-mr-false")
        self.assertEqual(ctx_rc.exception.code, "MARK_READ_NOT_REMOTE_CONFIRMED")

        # Via confirmed tool: journaled uncertain and retry does 0 resends!
        toolmod.describe(app, {"name": "matefeishu_mark_read", "args": mr_args})
        before_u = len(self.srv.write_requests)
        with self.assertRaises(RPCError) as ctx_u:
            toolmod.do(app, {"name": "matefeishu_mark_read", "args": mr_args, "request_id": "req-mr-unc"})
        self.assertEqual(ctx_u.exception.code, "uncertain")
        self.assertEqual(app.store.write_journal_get("action:req-mr-unc", 0)["state"], "uncertain")
        self.srv.mark_read_override = None
        with self.assertRaises(RPCError):
            toolmod.do(app, {"name": "matefeishu_mark_read", "args": mr_args, "request_id": "req-mr-unc"})
        self.assertEqual(len(self.srv.write_requests), before_u + 1)

    # 8. messaging.py Phase 2C external writes + auto_reply=True stays pilot draft-only with 0 automatic writes
    def test_08_messaging_2c_writes_and_pilot_auto_reply_zero_auto_writes(self):
        b = self._make_backend()
        app = self._make_app(b, config={"auto_reply": True, "auto_reply_full": True, "agent": True})
        self.addCleanup(app.store.close)
        self._seed_store(app)

        # (a) messaging.py external confirm_only exposes can_reply (including topic group), can_react, images, files, thread replies
        src = messaging.Messaging(os.path.join(self.tmp, "msg2c.sock"))
        src.app = app
        epoch = app.account_epoch()
        owner = app.account.id

        tl_group = src.timeline(app, epoch, owner, "C_GROUP", {})
        self.assertTrue(tl_group["messages"][0]["can_reply"])
        self.assertTrue(tl_group["messages"][0]["can_react"])

        tl_topic = src.timeline(app, epoch, owner, "C_TOPIC", {})
        self.assertTrue(tl_topic["messages"][0]["can_reply"])
        self.assertTrue(tl_topic["messages"][0]["can_react"])

        # Thread reply from messaging UI
        r_thr = src.send_text(app, epoch, owner, "C_GROUP", {
            "client_id": "11111111-1111-4111-8111-111111111111",
            "text": "消息页话题回复",
            "reply_to": "M_SUB",
            "thread": True,
            "expect_user": owner,
        })
        self.assertTrue(r_thr["message_id"].startswith("M_REP_"))
        self.assertEqual(self.srv.write_requests[-1]["body"]["reply_mode"], "thread")
        self.assertEqual(
            app.store.write_journal_get("messaging:%s:11111111-1111-4111-8111-111111111111" % owner, 0)["op_kind"],
            "send_thread_reply",
        )

        # Topic group reply from messaging UI
        r_top = src.send_text(app, epoch, owner, "C_TOPIC", {
            "client_id": "22222222-2222-4222-8222-222222222222",
            "text": "消息页话题群回复",
            "reply_to": "M_TOPIC_ROOT",
            "expect_user": owner,
        })
        self.assertTrue(r_top["message_id"].startswith("M_REP_"))
        self.assertEqual(self.srv.write_requests[-1]["body"]["reply_mode"], "thread")

        # Image attachment via pre-upload + write_journal
        r_img = src.send_attachment(
            app, epoch, owner, "C_GROUP",
            {"client_id": "33333333-3333-4333-8333-333333333333", "kind": "image", "name": "ok.png",
             "mime": "image/png", "expect_user": owner},
            PNG_BYTES,
        )
        self.assertTrue(r_img["message_id"].startswith("M_MSG_"))
        self.assertEqual(self.srv.write_requests[-2]["path"], "/v1/uploads/images")
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/conversations/C_GROUP/messages")

        # File attachment via /files + write_journal
        r_file = src.send_attachment(
            app, epoch, owner, "C_GROUP",
            {"client_id": "44444444-4444-4444-8444-444444444444", "kind": "file", "name": "doc.txt",
             "mime": "text/plain", "expect_user": owner},
            b"file-bytes",
        )
        self.assertTrue(r_file["message_id"].startswith("M_FILE_"))
        self.assertEqual(self.srv.write_requests[-1]["path"], "/v1/conversations/C_GROUP/files")

        # Reaction add & remove via messaging UI (with read-back & write_journal)
        self.assertEqual(src.react(app, epoch, owner, "M_MAIN", {"key": "CLAP", "remove": False}), {})
        self.assertEqual(src.react(app, epoch, owner, "M_MAIN", {"key": "CLAP", "remove": True}), {})

        # messaging.py reaction read-back mismatch -> uncertain in write_journal, retry blocked with 0 extra writes!
        self.srv.react_skip_apply = True
        before_mr = len(self.srv.write_requests)
        with self.assertRaises(messaging.Problem) as p_ru:
            src.react(app, epoch, owner, "M_MAIN", {"key": "HEART", "remove": False})
        self.assertEqual((p_ru.exception.status, p_ru.exception.code), (502, "result_unknown"))
        self.srv.react_skip_apply = False
        with self.assertRaises(messaging.Problem) as p_ru2:
            src.react(app, epoch, owner, "M_MAIN", {"key": "HEART", "remove": False})
        self.assertEqual((p_ru2.exception.status, p_ru2.exception.code), (502, "result_unknown"))
        self.assertEqual(len(self.srv.write_requests), before_mr + 1, "uncertain messaging reaction MUST block retries")

        # Definite BackendError (expired) records failed_definite (NOT uncertain), allowing retry after re-sign-in
        orig_react = b.react
        b.react = lambda cid, mid, k, **kw: (_ for _ in ()).throw(BackendError("session expired", "expired"))
        exp_cid = "77777777-7777-4777-8777-777777777777"
        try:
            with self.assertRaises(messaging.Problem) as p_exp:
                src.react(app, epoch, owner, "M_MAIN", {"key": "SMILE", "remove": False, "client_id": exp_cid})
            self.assertEqual((p_exp.exception.status, p_exp.exception.code), (409, "not_signed_in"))
            self.assertEqual(
                app.store.write_journal_get("messaging-react:%s:%s" % (owner, exp_cid), 0)["state"],
                "failed_definite",
            )
        finally:
            b.react = orig_react
        # Retry with the same client_id succeeds after re-sign-in!
        self.assertEqual(src.react(app, epoch, owner, "M_MAIN", {"key": "SMILE", "remove": False, "client_id": exp_cid}), {})
        self.assertEqual(
            app.store.write_journal_get("messaging-react:%s:%s" % (owner, exp_cid), 0)["state"],
            "confirmed",
        )

        # messaging.py explicitly rejects to_chat=True on text & attachments (NEVER silently drops, 0 writes)
        before_tc = len(self.srv.write_requests)
        with self.assertRaises(messaging.Problem) as p_tc1:
            src.send_text(app, epoch, owner, "C_GROUP", {
                "client_id": "55555555-5555-4555-8555-555555555555",
                "text": "同步主流测试",
                "reply_to": "M_SUB",
                "thread": True,
                "to_chat": True,
                "expect_user": owner,
            })
        self.assertEqual((p_tc1.exception.status, p_tc1.exception.code), (501, "unsupported"))
        with self.assertRaises(messaging.Problem) as p_tc2:
            src.send_attachment(
                app, epoch, owner, "C_GROUP",
                {"client_id": "66666666-6666-4666-8666-666666666666", "kind": "file", "name": "a.txt",
                 "mime": "text/plain", "to_chat": "true", "expect_user": owner},
                b"abc",
            )
        self.assertEqual((p_tc2.exception.status, p_tc2.exception.code), (501, "unsupported"))
        self.assertEqual(len(self.srv.write_requests), before_tc)

        # (b) auto_reply=True STILL stays pilot draft-only mode with ZERO automatic remote writes!
        before_auto = len(self.srv.write_requests)
        self.srv.conversations["C_AUTO"] = {
            "id": "C_AUTO", "kind": "group", "name": "自动代答测试群",
            "topic_mode": False, "muted": False, "muted_known": True, "member_count": 3,
        }
        self.srv.messages["M_AUTO_2C"] = {
            "id": "M_AUTO_2C", "chat_id": "C_AUTO", "sender_id": "U2", "sender_name": "张三",
            "position": 1, "type": "TEXT", "text": "@测试本人 帮我看下这个配置", "at": self.base_now,
        }
        app.store.upsert_chat(Chat(id="C_AUTO", kind="group", name="自动代答测试群", topic=False))
        app.store.autoreply_set("C_AUTO", True)
        app.store.set_people_kinds({"U2": "user"})
        started = []
        app.agent._start_run = lambda run, row, epoch=None: started.append(dict(run))
        msg_at = Message(
            id="M_AUTO_2C", chat_id="C_AUTO", position=1, sender_id="U2", sender_name="张三",
            mine=False, text="@测试本人 帮我看下这个配置", at=self.base_now, at_me=True,
        )
        rows = app.store.add_messages([msg_at], from_history=False, strict_origin=True, account_id=owner)
        app.agent._auto_start(rows[0], rows[0]["text"], self.base_now, app.account_epoch())
        self.assertEqual(len(started), 1)
        self.assertTrue(started[0].get("draft_only"))
        with self.assertRaises(RPCError) as ctx_ar:
            app.agent.reply_tool(started[0]["id"], "直接自动回复")
        self.assertEqual(ctx_ar.exception.code, "confirm_required")

        # Implicit agent reactions / progress edits / ack recalls still produce 0 writes
        run_imp = dict(started[0], id="run-2c-imp", acked="THINKING", ack_id="M_OWN", stop_reason="recalled")
        app.store.run_put(run_imp)
        app.agent._ack_request(run_imp, app.account_epoch())
        app.agent._end_reaction(run_imp["id"], "done")
        app.agent._recall_ack(run_imp["id"], app.account_epoch())
        self.assertFalse(app.agent._can_edit())
        self.assertFalse(app.agent._edit(run_imp, "M_OWN", "进度更新", "progress"))

        # Single-use confirm_scopes still blocks unconfirmed do() and replayed cards on 2C tools
        with self.assertRaises(RPCError) as ctx_nosig:
            toolmod.do(app, {"name": "matefeishu_mark_read", "args": {"chat": "C_GROUP", "message_id": "M_MAIN"},
                             "request_id": "req-no-card-2c"})
        self.assertEqual(ctx_nosig.exception.code, "confirm_scope_missing")
        self.assertEqual(len(self.srv.write_requests), before_auto, "pilot auto_reply & implicit writes MUST issue 0 writes")


if __name__ == "__main__":
    unittest.main()
