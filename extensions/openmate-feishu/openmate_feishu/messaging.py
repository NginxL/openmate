"""Persona's Messages page for the signed-in Feishu account: the messaging source "matefeishu" (contributes.messaging).

The protocol is nwverse/persona docs/extensions/extension-messaging.md with schema/extension/messaging.schema.json (read
at 2828def3d3). The hub forwards /api/v1/messaging/matefeishu/... unchanged to the extension's HTTP side (runtime.http:
the Unix socket the host names in PERSONA_EXTENSION_SOCKET), checks each answer against the schema and pushes
messaging.changed to the apps, which draw everything with their own components: nothing of this runs in the App. The
shape follows the larkx extension's source (nwverse/persona-extensions extensions/larkx/src/larkx_persona/messaging.py at
4a1d71b580ab9674d455bf4bf9396832a97e6487, MIT): the connector already signed in, its store and its backend serve it.

    GET  status | me | conversations | pinned | emojis | reactions/quick
    GET  conversations/<id>/messages      before / after / around (positions), limit
    GET  messages/<id> | messages/<id>/media/<n>
    POST conversations/<id>/messages      a text, optionally quoting a message of the same chat (reply_to)
    POST conversations/<id>/attachments   one picture or one file, a message of its own
    POST messages/<id>/reactions          {key, remove}

Reads come from the store, which belongs to one account: another account's sign-in wipes it and moves the account
generation on, so nothing read, cached or sent here crosses accounts (every cache is keyed by that generation, every
answer says the default account "", GET me names who it is). A page older than the store holds is read from Feishu then
(the core's read_history_page); reactions are read for the page shown, kept REACTIONS_FRESH seconds. Cards are read as
the text of their visible fields (the backend's reading); no card action is ever run.

Writes are the user's own, typed or tapped in the App: only from one of their own signed-in devices with full access
(X-Persona-Role full and a device, never another extension); only into a chat of the account signed in now (expect_user,
the store's own chat, the generation checked again right before the send); each client_id once (the send journal: a
retry answers the first result, a different body under it is op_id_reused, one whose outcome is not known is never sent
again: 502 result_unknown). What went out is told to the hub's sent-as-user ledger as the owner's words (authored
owner). Its echo is the user's own line, as if typed in Feishu: no tool's send.

messaging.changed: a watch looks at the store once a second and names the chats whose messages changed (at most one
event a second; a change it cannot place asks for everything again); a sign-in, a sign-out or another account asks the
apps to read the status again (settings_changed).

messaging_pinned_only (off by default): the list's top level shows only the chats pinned in Feishu (置顶), the others
folded into one row 「其他会话（N）」, which opens as a read-only list of them, each with its latest lines.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
import socketserver
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

from openmate_core import images, views, write_gate
from openmate_core.backend import BackendError, Chat, Message, SendRejected, UncertainWriteError
from openmate_core.store import deterministic_client_id
from openmate_core.textutil import one_line, rfc3339
from openmate_core.todayapi import link_state
from openmate_core.wire import RPCError

log = logging.getLogger("openmate.feishu.messaging")

SOURCE = "matefeishu"
PREFIX = "/api/v1/messaging/%s/" % SOURCE
PINNED_ONLY = "messaging_pinned_only"  # the extension's setting
OTHERS = "others"  # the folded row's id (Feishu's chat ids are digits)
JOURNAL = "messaging:"  # send journal keys: messaging:<account>:<client_id>

MOST_AT_ONCE = 8  # requests served at once (a page may wait on Feishu)
UPLOADS_AT_ONCE = 2  # of them with an attachment's bytes in memory (sent, or fetched for the App)
READ_WAIT = 30.0  # a connection that sends nothing this long is closed
DRAIN_WAIT = 3.0  # stop() waits this long at most for the requests in flight
REST_WAIT = 2.0  # what is still coming of a refused request's body is taken this long at most (_rest)
JSON_MOST = 64 << 10  # a JSON body
FILE_MOST = 30 << 20  # an attachment's bytes (the backend's FILE_MOST)
MEDIA_MOST = 25 << 20  # a picture or file fetched for the App (matefeishu_media's MEDIA_MOST)
TEXT_MOST = 10000  # a text sent
PAGE_DEFAULT, PAGE_MOST = 50, 100
CHATS_MOST = 2000  # how deep the conversation list pages go
MEDIA_IN_MESSAGE = 20
PREVIEW_MOST = 200
REACTIONS_FRESH = 30.0
PINNED_FRESH = 120.0
PINNED_RETRY = 10.0
PINNED_INFO_MOST = 30  # pinned chats not in the store asked about (their names) in one read
OTHERS_LINES = 5  # latest lines shown for each folded chat
TICK = 1.0  # the change watch
CHANGED_MOST = 500  # conversations named in one messaging.changed (more: everything is read again)
KEEP_SENT = 7 * 24 * 3600  # client ids of sends read back from the journal

_CLIENT_ID = re.compile(r"[0-9a-f-]{8,64}")  # schema MessagingOutgoing.client_id
_POSITION = re.compile(r"[0-9]{1,18}")
_KEY = re.compile(r"[A-Za-z0-9_+\-]{1,100}")  # a reaction's key
_URL = re.compile(r"https?://[^\s<>\"'，。、；！？）】」》]+")
_NAME_BAD = re.compile(r"[/\\\x00-\x1f\x7f]")

# Feishu's reaction keys (case-sensitive, as messages carry them back) with an emoji standing for each. After the larkx
# source's EMOJI (nwverse/persona-extensions extensions/larkx/src/larkx_persona/messaging.py at 4a1d71b), with Feishu's
# own spelling where it differs.
EMOJI = {
    "THUMBSUP": "👍", "OK": "👌", "DONE": "✅", "HEART": "❤️", "JIAYI": "➕1", "SMILE": "😊", "LAUGH": "😄",
    "LOL": "😂", "CLAP": "👏", "APPLAUSE": "👏", "PARTY": "🎉", "SALUTE": "🫡", "FISTBUMP": "🤜🤛", "MUSCLE": "💪",
    "THANKS": "🙏", "FINGERHEART": "🫰", "LOVE": "😍", "HUG": "🤗", "WAVE": "👋", "THINKING": "🤔", "GLANCE": "👀",
    "WOW": "😮", "SHOCKED": "😱", "FACEPALM": "🤦", "SOB": "😭", "CRY": "😢", "ROSE": "🌹", "CAKE": "🎂",
    "BEER": "🍺", "GIFT": "🎁", "HEARTBROKEN": "💔", "Fire": "🔥", "Coffee": "☕", "CheckMark": "✔️",
    "CrossMark": "❌", "Hundred": "💯", "Trophy": "🏆", "ThumbsDown": "👎", "HIGHFIVE": "🙌", "LGTM": "👍",
    "OnIt": "🏃", "OneSecond": "☝️", "Get": "👌", "Typing": "⌨️",
}
QUICK = ["THUMBSUP", "OK", "DONE", "HEART", "JIAYI", "SMILE"]


class Problem(Exception):
    """An answer that is not a success: {error: one sentence, code?} with only the protocol's codes."""

    def __init__(self, status: int, error: str, code: str = ""):
        super().__init__(error)
        self.status, self.error, self.code = status, error, code

    def body(self) -> dict:
        out = {"error": self.error}
        if self.code:
            out["code"] = self.code
        return out


def _not_signed_in() -> Problem:
    return Problem(409, "还没有登录飞书（或登录已失效），请在 Persona 的飞书（OpenMate）扩展里扫码登录", "not_signed_in")


def _account_changed() -> Problem:
    return Problem(409, "飞书刚换了账号，请刷新后再试", "account_changed")


def _unknown(what: str = "这条消息") -> Problem:
    return Problem(502, "%s可能已经发出去了，也可能没有；不会自动重发，请先刷新看看" % what, "result_unknown")


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


class Messaging:
    """The source on the extension's socket. start() binds and serves (before initialize is answered: the host checks
    /health right after); attach(app) hands it the program once its store and backend are there (until then the routes
    answer 503); stop() stops taking requests and removes the socket it bound."""

    def __init__(self, path: str):
        self.path = path
        self.app = None
        self._server: Optional[_Server] = None
        self._ino: Optional[int] = None
        self._slots = threading.BoundedSemaphore(MOST_AT_ONCE)
        self._uploads = threading.BoundedSemaphore(UPLOADS_AT_ONCE)
        self._idle = threading.Condition()
        self._busy = 0
        self._mu = threading.Lock()
        self._inflight: Set[str] = set()  # journal keys being sent by this run
        self._reactions: Dict[str, Tuple[float, int, list]] = {}  # message id → (when read, generation, counts)
        self._at_start: Dict[Tuple[int, str], bool] = {}  # (generation, chat): its history's start is in the store
        self._sent: Dict[str, Tuple[int, str, str]] = {}  # message id → (generation, chat, client id) of sends
        self._sent_loaded = -1  # the generation whose journal _sent was filled from
        self._pinned: Tuple[int, float, Optional[List[str]]] = (-1, 0.0, None)  # (generation, read at, chat ids)
        self._pinned_info: Dict[str, Tuple[int, Chat]] = {}  # pinned chats the store has not: (generation, Chat)
        self._pinned_reading = False
        self._pinned_tried = float("-inf")  # when a reading last started (one at most every PINNED_RETRY seconds)
        self._watch: Optional[threading.Thread] = None
        self._seen: Optional[tuple] = None  # (link state, account, generation, pinned only) the watch saw last
        self._seen_changes = -1
        self._seen_seq = 0
        self._seen_gen: Optional[int] = None
        self._seen_versions: Dict[str, int] = {}
        self._poked: Set[str] = set()  # chats to name in the next event (a send, a reaction)
        self._poke_all = False
        self._seen_recall = 0.0  # the newest recall mark the watch has named (the store's seen "recalled:…" keys)
        self._seen_recall_keys: Set[str] = set()  # the marks of that very time already named

    # ------------------------------------------------------------------ serving

    def start(self) -> None:
        source = self

        class Handler(BaseHTTPRequestHandler):
            timeout = READ_WAIT
            protocol_version = "HTTP/1.0"
            server_version = "OpenMate"
            sys_version = ""

            def address_string(self) -> str:
                return "unix"

            def log_message(self, fmt, *args) -> None:
                pass  # paths carry chat and message ids, attachments their names

            def do_GET(self) -> None:
                source._handle(self, "GET")

            def do_POST(self) -> None:
                source._handle(self, "POST")
                _rest(self)

            def do_PUT(self) -> None:
                source._handle(self, "PUT")
                _rest(self)

            def do_DELETE(self) -> None:
                source._handle(self, "DELETE")
                _rest(self)

        try:
            if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                os.unlink(self.path)  # one left by an earlier run (the host removes it too); nothing else
        except OSError:
            pass
        server = _Server(self.path, Handler)
        try:
            os.chmod(self.path, 0o600)
            st = os.lstat(self.path)
            if not stat.S_ISSOCK(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
                raise OSError("the socket is not this user's alone")
            self._ino = st.st_ino
        except OSError:
            server.server_close()
            raise
        self._server = server
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5}, name="openmate-messaging",
                         daemon=True).start()
        log.info("serving Persona's Messages on the extension's socket")

    def attach(self, app) -> None:
        self.app = app
        if hasattr(app.backend, "on_reactions_changed"):  # anyone's reactions changed (a push): counts read again
            app.backend.on_reactions_changed = self._reactions_pushed
        if self._watch is None:
            self._watch = threading.Thread(target=self._watch_loop, name="openmate-messaging-watch", daemon=True)
            self._watch.start()

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is None:
            return
        server.shutdown()
        deadline = time.monotonic() + DRAIN_WAIT
        with self._idle:
            while self._busy and time.monotonic() < deadline:
                self._idle.wait(max(0.0, deadline - time.monotonic()))
        server.server_close()
        try:
            if self._ino is not None and os.stat(self.path).st_ino == self._ino:
                os.unlink(self.path)
        except OSError:
            pass

    def _handle(self, h: BaseHTTPRequestHandler, method: str) -> None:
        url = urlsplit(h.path)
        if url.path == "/health":
            return _send_json(h, 200, {"ok": True})
        if not url.path.startswith(PREFIX):
            return _send_json(h, 404, {"error": "没有这个接口", "code": "not_found"})
        seg = [unquote(s) for s in url.path[len(PREFIX):].split("/")]
        try:
            q = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True, max_num_fields=32).items()}
        except ValueError:
            return _send_json(h, 400, {"error": "请求的参数不对"})
        heavy = (method == "POST" and seg[-1:] == ["attachments"]) or (method == "GET" and seg[-2:-1] == ["media"])
        if not self._slots.acquire(blocking=False):
            return _send_json(h, 429, {"error": "请求太多，请稍后再试", "code": "rate_limited"}, close=True)
        with self._idle:
            self._busy += 1
        held = False
        try:
            if method != "GET":
                _own_device(h)  # (before an attachment's body is read)
            if heavy:  # an attachment's bytes, or a picture or file fetched for the App: a few at once
                held = self._uploads.acquire(timeout=READ_WAIT)
                if not held:
                    raise Problem(429, "同时传的图片和文件太多，请稍后再试", "rate_limited")
            body = _body(h, FILE_MOST if method == "POST" and heavy else JSON_MOST) if method != "GET" else b""
            out = self._route(h, method, seg, q, body)
            if isinstance(out, tuple):
                _send_bytes(h, *out)
            else:
                _send_json(h, 200, out)
        except Problem as e:
            _send_json(h, e.status, e.body(), close=e.status == 413)
        except Exception:
            log.exception("a Messages request failed")
            _send_json(h, 502, {"error": "飞书扩展出错了，请稍后再试"})
        finally:
            if held:
                self._uploads.release()
            self._slots.release()
            with self._idle:
                self._busy -= 1
                self._idle.notify_all()

    # ------------------------------------------------------------------ routes

    def _route(self, h, method: str, seg: List[str], q: Dict[str, str], body: bytes):
        app = self.app
        if app is None or app.store is None or app.closing.is_set():
            raise Problem(503, "飞书扩展还在启动，请稍后再试")
        if method == "GET" and seg == ["status"]:
            return self.status(app)
        if method == "POST":
            _own_device(h)
        elif method != "GET":
            raise Problem(501, "不支持这个操作", "unsupported")
        epoch, owner = _account(app, q)
        if method == "GET":
            out = self._get(app, epoch, owner, seg, q)
            if not app.owns(epoch, owner=owner):  # another account came in while it was read (a hand-over in
                raise _account_changed()                # progress is waited for: its wipe comes before the generation)
            return out
        n = len(seg)
        if n == 3 and seg[0] == "conversations" and seg[2] == "messages":
            return self.send_text(app, epoch, owner, seg[1], _json(body))
        if n == 3 and seg[0] == "conversations" and seg[2] == "attachments":
            return self.send_attachment(app, epoch, owner, seg[1], q, body)
        if n == 3 and seg[0] == "messages" and seg[2] == "reactions":
            return self.react(app, epoch, owner, seg[1], _json(body))
        raise Problem(501, "飞书（OpenMate）不支持这个操作", "unsupported")

    def _get(self, app, epoch: int, owner: str, seg: List[str], q: Dict[str, str]):
        n = len(seg)
        if seg == ["me"]:
            out = {"account": "", "user_id": owner}
            name = str(getattr(app.account, "name", "") or "")[:200]
            if name:
                out["name"] = name
            return out
        if seg == ["conversations"]:
            return self.conversations(app, epoch, owner, q)
        if seg == ["pinned"]:
            return self.pinned(app, epoch, owner)
        if seg == ["emojis"]:
            return {"emojis": {k: {"label": v} for k, v in EMOJI.items()},
                    "groups": [{"title": "常用", "keys": list(EMOJI)}]}
        if seg == ["reactions", "quick"]:
            return {"keys": list(QUICK)}
        if n == 3 and seg[0] == "conversations" and seg[2] == "messages":
            return self.timeline(app, epoch, owner, seg[1], q)
        if n == 2 and seg[0] == "messages":
            return self.one(app, epoch, owner, seg[1])
        if n == 4 and seg[0] == "messages" and seg[2] == "media":
            return self.media(app, epoch, seg[1], seg[3])
        raise Problem(501, "飞书（OpenMate）不支持这个操作", "unsupported")

    # ---- status

    def status(self, app) -> dict:
        state = link_state(app)
        configured = app.backend is not None and not getattr(app, "setup_error", "")
        signed_in = state in ("up", "down") and app.account is not None and bool(getattr(app.account, "id", ""))
        out: Dict[str, Any] = {"configured": configured, "connected": signed_in and state == "up",
                               "signed_in": signed_in}
        name = str(getattr(app.account, "name", "") or "") if signed_in else ""
        if name:
            out["name"] = name[:200]
        error = ""
        if not configured:
            error = str(getattr(app, "setup_error", "") or "") or "飞书（OpenMate）扩展还没有设置好"
        elif state == "expired":
            error = "飞书登录已失效，请在 Persona 的飞书（OpenMate）扩展里重新扫码登录"
        elif not signed_in and state != "loading":
            error = "还没有登录飞书，请在 Persona 的飞书（OpenMate）扩展里扫码登录"
        elif not getattr(app, "connector_on", True):
            error = "飞书（OpenMate）连接器在 Persona 里关着：只能看，不能发"
        if error:
            out["error"] = error[:2000]
        return out

    # ---- conversations

    def conversations(self, app, epoch: int, owner: str, q: Dict[str, str]) -> dict:
        offset = _number(q.get("cursor"), 0, CHATS_MOST)
        limit = _number(q.get("limit"), PAGE_DEFAULT, PAGE_MOST) or PAGE_DEFAULT
        pinned = self._pinned_ids(app, epoch)
        if _pinned_only(app) and pinned is not None:
            return self._pinned_only_page(app, epoch, owner, pinned)
        rows = app.store.chats_recent(min(offset + limit + 1, CHATS_MOST + 1))[offset:]
        out: Dict[str, Any] = {"account": "", "conversations": self._conversation_rows(app, owner, rows[:limit],
                                                                                         set(pinned or ()))}
        if len(rows) > limit and offset + limit < CHATS_MOST:
            out["next_cursor"] = str(offset + limit)
        return out

    def pinned(self, app, epoch: int, owner: str) -> dict:
        pinned = self._pinned_ids(app, epoch)
        if not pinned or _pinned_only(app):  # (the pinned-only list shows them itself)
            return {"account": "", "conversations": []}
        return {"account": "", "conversations": self._conversation_rows(app, owner, self._pinned_rows(app, epoch, pinned),
                                                                        set(pinned))}

    def _pinned_rows(self, app, epoch: int, pinned: List[str]) -> List[dict]:
        rows = []
        for cid in pinned:
            row = app.store.get_chat(cid)
            if row is None:
                hit = self._pinned_info.get(cid)
                if hit is None or hit[0] != epoch:
                    continue
                c = hit[1]
                row = {"id": c.id, "kind": c.kind, "name": c.name, "peer_id": c.peer_id, "muted": c.muted,
                       "last_at": 0, "_avatar": c.avatar or ""}
            elif app.store.is_gone(cid):
                continue
            rows.append(row)
        return rows

    def _pinned_only_page(self, app, epoch: int, owner: str, pinned: List[str]) -> dict:
        rows = self._pinned_rows(app, epoch, pinned)
        out = self._conversation_rows(app, owner, rows, set(pinned))
        others = [c for c in app.store.chats_recent(CHATS_MOST) if c["id"] not in set(pinned)]
        if others:
            names = "、".join(one_line(_chat_title(app, c), 20) for c in others[:4])
            row: Dict[str, Any] = {"id": OTHERS, "name": "其他会话（%d）" % len(others), "kind": "group", "unread": 0,
                                   "preview": one_line(names + ("等" if len(others) > 4 else ""), PREVIEW_MOST)}
            if others[0].get("last_at"):
                row["updated_at"] = rfc3339(others[0]["last_at"])
            out.append(row)
        return {"account": "", "conversations": out}

    def _conversation_rows(self, app, owner: str, chats: List[dict], pinned: Set[str]) -> List[dict]:
        store = app.store
        ids = [c["id"] for c in chats]
        avatars = store.avatars(ids)
        mutes = store.mutes(ids, owner)
        me = _me(app)
        out = []
        for c in chats:
            cid = c["id"]
            dm = c.get("kind") == "dm"
            last = _newest_main(store, cid)
            d: Dict[str, Any] = {"id": cid, "name": _chat_title(app, c)[:500], "kind": "direct" if dm else "group",
                                 "unread": 0, "preview": ""}
            if last is not None:
                d["preview"] = _preview(store, last)
                d["preview_mine"] = bool(last.get("mine"))
                if not dm and not last.get("mine") and not views.is_system(last):
                    d["preview_sender"] = views.sender_of(last, me)[:200]
            at = float(c.get("last_at") or 0) or float((last or {}).get("at") or 0)
            if at > 0:
                d["updated_at"] = rfc3339(at)
            mute = mutes.get(cid)
            if (mute[0] == "muted") if mute else bool(c.get("muted")):
                d["muted"] = True
            avatar = (avatars.get(cid) or ("",))[0] or c.get("_avatar") or ""
            if avatar.startswith("https://") and len(avatar) <= 2000:
                d["avatar"] = avatar
            if cid in pinned:
                d["pinned"] = True
            out.append(d)
        return out

    # ---- pinned chats (置顶), read from Feishu in the background

    def _pinned_ids(self, app, epoch: int) -> Optional[List[str]]:
        """The chats pinned in Feishu as last read for this generation (None: not read yet, or not readable); an
        older reading starts a new one in the background, which tells the apps when the list changed."""
        gen, at, ids = self._pinned
        if gen != epoch:
            ids = None
        now = time.monotonic()
        if ((gen != epoch or now - at > PINNED_FRESH) and now - self._pinned_tried > PINNED_RETRY
                and callable(getattr(app.backend, "pinned_chats", None))):
            with self._mu:
                start = not self._pinned_reading
                self._pinned_reading = True
                if start:
                    self._pinned_tried = now
            if start:
                threading.Thread(target=self._read_pinned, args=(app, epoch), name="openmate-messaging-pinned",
                                 daemon=True).start()
        return ids

    def _read_pinned(self, app, epoch: int) -> None:
        try:
            if link_state(app) != "up":
                return
            ids = list(app.backend.pinned_chats())
            missing = [c for c in ids if app.store.get_chat(c) is None and
                       (self._pinned_info.get(c) or (None,))[0] != epoch][:PINNED_INFO_MOST]
            infos = {}
            for cid in missing:
                try:
                    infos[cid] = (epoch, app.backend.chat_info(cid))
                except BackendError:
                    pass
            with self._mu:
                if not app.owns(epoch, settle=False):
                    return
                self._pinned_info.update(infos)
            before = self._pinned
            self._pinned = (epoch, time.monotonic(), ids)
            if before[0] != epoch or before[2] != ids:
                self._poke(None)
        except Exception as e:  # noqa: BLE001 (not known: the list stays as it is, tried again later)
            log.info("the pinned chats could not be read (%s)", type(e).__name__)
        finally:
            with self._mu:
                self._pinned_reading = False

    # ---- messages

    def timeline(self, app, epoch: int, owner: str, chat_id: str, q: Dict[str, str]) -> dict:
        limit = _number(q.get("limit"), PAGE_DEFAULT, PAGE_MOST) or PAGE_DEFAULT
        before, after, around = (_position(q.get(k)) for k in ("before", "after", "around"))
        if chat_id == OTHERS and _pinned_only(app):
            return self._others_page(app, epoch, before, limit)
        chat = self._chat(app, epoch, chat_id)
        store = app.store
        want = min(limit * 2, 200)  # a thread's replies are left out of the main stream: take more
        has_newer = False
        cursor = ""
        if after is not None:
            rows = store.messages_after(chat_id, after, want)
            main = [r for r in rows if not r.get("root_id")]
            has_newer = len(main) > limit or len(rows) >= want
            main, has_older = main[:limit], True
        elif around is not None:
            older, _, _ = self._older(app, epoch, chat_id, around + 1, max(1, limit // 2 + 1))
            newer = [r for r in store.messages_after(chat_id, around, want) if not r.get("root_id")]
            main = (older + newer)[:limit]
            has_older, has_newer = True, len(older) + len(newer) > len(main) or bool(newer and len(newer) >= want)
        else:
            main, has_older, floor = self._older(app, epoch, chat_id, before, limit)
            if not main and has_older and floor is not None:
                cursor = str(max(0, floor))  # a page of thread replies only: the next one starts below them
        out: Dict[str, Any] = {"account": "", "messages": self._render(app, epoch, owner, chat, main),
                               "has_older": has_older}
        if has_newer:
            out["has_newer"] = True
        if cursor:
            out["older_cursor"] = cursor
        return out

    def _older(self, app, epoch: int, chat_id: str, before: Optional[int],
               limit: int) -> Tuple[List[dict], bool, Optional[int]]:
        """Up to limit main-stream messages before before (the newest when None), oldest first, whether older ones
        may be there, and the oldest position looked at (None: none): from the store, read from Feishu first when it
        has fewer (once a chat's start is reached it is not asked again for this generation)."""
        store = app.store
        want = min(limit * 2, 200)
        rows = store.messages_before(chat_id, before, want)
        at_start: Optional[bool] = False
        if len(rows) < want and not self._at_start.get((epoch, chat_id)):
            try:
                rows, at_start = app.read_history_page(chat_id, before, want, epoch)
            except RPCError as e:
                raise Problem(502, str(e.args[0] if e.args else "") or "暂时读不到更早的消息，请稍后再试")
            if at_start:
                with self._mu:
                    if len(self._at_start) > 5000:
                        self._at_start.clear()
                    self._at_start[(epoch, chat_id)] = True
        elif len(rows) < want:
            at_start = True
        floor = int(rows[0]["position"]) if rows else None
        main = [r for r in rows if not r.get("root_id")]
        more = len(main) > limit
        main = main[-limit:]
        if more or len(rows) >= want:
            return main, True, floor
        if at_start is None:  # not known (not signed in, or Feishu did not answer): older ones while some are shown
            if not main:  # nothing to show: not the chat's start, a read to try again
                raise Problem(503, "暂时读不到这个会话的消息，请稍后再试")
            return main, True, floor
        return main, not at_start, floor

    def _others_page(self, app, epoch: int, before: Optional[int], limit: int) -> dict:
        """The folded row of messaging_pinned_only opened: one read-only message for each chat not pinned, the one
        active last at the bottom, each its latest lines (a forward card); its position the chat's activity in ms."""
        pinned = set(self._pinned_ids(app, epoch) or ())
        chats = [c for c in app.store.chats_recent(CHATS_MOST) if c["id"] not in pinned]
        placed = []
        for c in chats:
            pos = int(float(c.get("last_at") or 0) * 1000)
            placed.append((pos, c))
        placed.sort(key=lambda pc: (pc[0], pc[1]["id"]))
        keyed, last, k = [], None, 0
        for pos, c in placed:  # equal times: one after another in id order, never the same position
            k = k + 1 if pos == last else 0
            last = pos
            keyed.append((pos * 1000 + k, c))
        if before is not None:
            keyed = [pc for pc in keyed if pc[0] < before]
        page = keyed[-limit:]
        me = _me(app)
        msgs = []
        for pos, c in page:
            title = _chat_title(app, c)
            lines = [r for r in app.store.messages_before(c["id"], None, OTHERS_LINES * 2) if not r.get("root_id")]
            lines = lines[-OTHERS_LINES:]
            previews = [{"sender_name": views.sender_of(r, me)[:200], "text": one_line(views.text_of(r), 300)}
                        for r in lines]
            part: Dict[str, Any] = {"kind": "forward", "title": title[:500], "previews": previews}
            msg: Dict[str, Any] = {"id": "%s:%s" % (OTHERS, c["id"]), "position": str(pos),
                                   "sender": {"name": title[:200]}, "mine": False, "parts": [part],
                                   "text": previews[-1]["text"] if previews else title,
                                   "can_reply": False, "can_react": False}
            if c.get("last_at"):
                msg["created_at"] = rfc3339(c["last_at"])
            msgs.append(msg)
        return {"account": "", "messages": msgs, "has_older": len(keyed) > len(page)}

    def one(self, app, epoch: int, owner: str, message_id: str) -> dict:
        row = app.store.find_message(message_id)
        if row is None:
            self._client_ids(app, epoch, owner)  # (the journal's sends too: this message may be one from before a restart)
            hit = self._sent.get(message_id)
            if hit is not None and hit[0] == epoch and link_state(app) == "up":
                try:  # this run's own send, its echo not in yet: read from Feishu
                    m = app.backend.quoted_message(hit[1], message_id)
                except BackendError:
                    m = None
                if m is not None and m.id == message_id and app.owns(epoch, settle=False):
                    row = _row_of(m)
        if row is None:
            raise Problem(404, "没有这条消息", "not_found")
        chat = self._chat(app, epoch, row["chat_id"])
        return {"account": "", "message": self._render(app, epoch, owner, chat, [row])[0]}

    def media(self, app, epoch: int, message_id: str, index: str):
        row = app.store.find_message(message_id)
        if row is None or not _POSITION.fullmatch(index or ""):
            raise Problem(404, "没有这个附件", "not_found")
        media = row.get("media") or []
        i = int(index)
        if i >= len(media) or not (media[i] or {}).get("ref"):
            raise Problem(404, "没有这个附件", "not_found")
        if link_state(app) not in ("up", "down"):
            raise _not_signed_in()
        try:
            mime, data = app.backend.media(media[i]["ref"], MEDIA_MOST)
        except BackendError as e:
            raise Problem({"not_found": 404, "too_large": 413, "unsupported": 415, "rejected": 403}.get(e.kind, 502),
                          e.message or "附件下载不下来", "not_found" if e.kind == "not_found" else "")
        if not app.owns(epoch, settle=False):
            raise _account_changed()
        return (mime or "application/octet-stream"), bytes(data or b"")

    def _render(self, app, epoch: int, owner: str, chat: dict, rows: List[dict]) -> List[dict]:
        store = app.store
        me = _me(app)
        chat_id = chat["id"]
        dm = chat.get("kind") == "dm"
        avatar = ""
        if dm:
            avatar = (store.avatars([chat_id]).get(chat_id) or ("",))[0]
            avatar = avatar if avatar.startswith("https://") and len(avatar) <= 2000 else ""
        counts = self._reaction_counts(app, epoch, [r["id"] for r in rows if not views.is_system(r)])
        cids = self._client_ids(app, epoch, owner)
        out = []
        pol = write_gate.policy_for(app)
        allow_thread_reply = write_gate.allows_messaging_op(app, "send_thread_reply")
        allow_reply = write_gate.allows_messaging_op(app, "send_reply") and (
            pol.mode == "legacy" or not bool(chat.get("topic")) or allow_thread_reply
        )
        allow_react = write_gate.allows_messaging_op(app, "react")
        for r in rows:
            parent = store.message(chat_id, r["parent_id"]) if r.get("parent_id") else None
            recalled = store.seen_has("recalled:%s:%s" % (chat_id, r["id"]))
            row_can_reply = allow_reply and (pol.mode == "legacy" or not bool(r.get("root_id")) or allow_thread_reply)
            out.append(_message(r, me, parent, recalled, counts.get(r["id"]), cids.get(r["id"]),
                                avatar if dm and not r.get("mine") else "",
                                allow_reply=row_can_reply, allow_react=allow_react))
        return out

    def _reaction_counts(self, app, epoch: int, ids: List[str]) -> Dict[str, list]:
        now = time.monotonic()
        out, ask = {}, []
        for mid in ids:
            hit = self._reactions.get(mid)
            if hit is not None and hit[1] == epoch and now - hit[0] < REACTIONS_FRESH:
                out[mid] = hit[2]
            else:
                ask.append(mid)
        read = getattr(app.backend, "reaction_counts", None)
        if ask and callable(read) and link_state(app) == "up":
            try:
                got = read(ask)
            except BackendError as e:
                log.info("reactions could not be read (%s)", e.kind)
                got = {}
            if app.owns(epoch, settle=False):
                with self._mu:
                    if len(self._reactions) > 5000:
                        self._reactions.clear()
                    for mid, rows in got.items():
                        self._reactions[mid] = (now, epoch, rows)
                out.update(got)
        return out

    def _client_ids(self, app, epoch: int, owner: str) -> Dict[str, str]:
        """message id → client id of the sends made here (this run's, and the journal's of owner, the account of
        epoch)."""
        if self._sent_loaded != epoch:
            prefix = "%s%s:" % (JOURNAL, owner)
            loaded = {}
            for key, res in app.store.sends_done(prefix, time.time() - KEEP_SENT):
                mid = str((res or {}).get("message_id") or "")
                if mid:
                    loaded[mid] = (epoch, str((res or {}).get("chat") or ""), key[len(prefix):])
            with self._mu:
                self._sent = {k: v for k, v in self._sent.items() if v[0] == epoch}
                self._sent.update(loaded)
                self._sent_loaded = epoch
        return {mid: v[2] for mid, v in self._sent.items() if v[0] == epoch}

    # ---- writes

    def send_text(self, app, epoch: int, owner: str, chat_id: str, o: dict) -> dict:
        client = _client_id(o.get("client_id"))
        text = o.get("text")
        if o.get("to_chat"):
            raise Problem(501, "不支持将话题回复同时同步到群主流（to_chat=True），未发出", "unsupported")
        if any(o.get(k) for k in ("mentions", "mode", "prepared")):
            raise Problem(501, "这里只能发纯文字（可以引用一条消息），不能 @人 或用别的输入方式", "unsupported")
        pol = write_gate.policy_for(app)
        raw_thread = o.get("thread")
        if raw_thread:
            if pol.mode == "legacy" or not write_gate.allows_messaging_op(app, "send_thread_reply"):
                raise Problem(501, "这里只能发纯文字（可以引用一条消息），不能 @人、进话题或用别的输入方式", "unsupported")
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise Problem(400, "消息内容是空的")
        if len(text) > TEXT_MOST:
            raise Problem(400, "消息太长了（最多 %d 个字）" % TEXT_MOST)
        reply_to = o.get("reply_to") or ""
        if not isinstance(reply_to, str):
            raise Problem(400, "要引用的消息不在这个会话里")
        root_id = ""
        in_thread = False
        if isinstance(raw_thread, str) and raw_thread.strip():
            root_id = raw_thread.strip()
            in_thread = True
            if not reply_to:
                reply_to = root_id
        elif raw_thread is True:
            in_thread = True
            if not reply_to:
                raise Problem(400, "话题回复缺少目标消息 id")
        elif raw_thread not in (None, False, ""):
            raise Problem(400, "话题参数格式不对")
        _expect(o, owner)
        chat_row = app.store.get_chat(chat_id) if chat_id else None
        target = app.store.message(chat_id, reply_to) if reply_to else None
        if reply_to and target is not None:
            if target.get("root_id") and pol.mode != "legacy":
                root_id = root_id or str(target.get("root_id") or "")
            elif bool((chat_row or {}).get("topic")) and pol.mode != "legacy":
                root_id = root_id or reply_to
            elif in_thread and not root_id:
                root_id = reply_to
        op_kind = (
            "send_thread_reply"
            if (root_id or in_thread or (reply_to and bool((chat_row or {}).get("topic")) and pol.mode != "legacy"))
            else ("send_reply" if reply_to else "send_text")
        )
        digest_parts = ["text", chat_id, text, reply_to]
        if root_id or in_thread:
            digest_parts.extend([root_id, "thread" if in_thread else ""])
        digest = _digest(digest_parts)
        done = self._sent_before(app, owner, client, digest, "这条消息")
        if done is not None:  # a retry of one that went: its first result, whatever changed since
            return done
        try:
            write_gate.WriteGate.check_execute(
                app, op_kinds=op_kind, source="messaging_ui", has_user_confirmation=True, verify_scope=False
            )
        except SendRejected as e:
            raise Problem(501, e.message or "当前模式不支持在消息页发送文字", "unsupported")
        chat = self._destination(app, epoch, chat_id)
        if reply_to:
            if target is None or views.is_system(target) or (pol.mode == "legacy" and target.get("root_id")):
                raise Problem(400, "要引用的消息不在这个会话里")

        def go(det_client_id: str) -> str:
            self._still(app, epoch, owner)
            extra: Dict[str, Any] = {"account": owner}
            if in_thread:
                extra["in_thread"] = True
            if getattr(app.backend, "supports_client_id", False):
                extra["client_id"] = det_client_id
                sc = write_gate.current_scope(app)
                if sc.account_id:
                    extra["expected_user"] = sc.account_id
                if sc.tenant_id:
                    extra["expected_tenant"] = sc.tenant_id
            mid = str(app.backend.send(chat_id, text, reply_to or None, root_id or None, **extra) or "")
            if not mid or mid.startswith("local:"):
                raise UncertainWriteError("飞书没有给出正式消息 id，结果不确定，请去飞书核对，不会重发")
            _record(app, chat_id, text, mid, reply_to,
                    "你在 Persona 的消息页里以你的身份发到" + views.where(app.platform.name, chat, chat_id))
            return mid

        return self._once(app, epoch, owner, client, digest, chat_id, go, "这条消息",
                          op_kind=op_kind, target_id=reply_to or root_id)

    def send_attachment(self, app, epoch: int, owner: str, chat_id: str, q: Dict[str, str], data: bytes) -> dict:
        client = _client_id(q.get("client_id"))
        kind, name, mime = q.get("kind") or "", (q.get("name") or "").strip(), (q.get("mime") or "").strip()[:100]
        if (q.get("to_chat") or "").strip().lower() in ("1", "true", "yes"):
            raise Problem(501, "不支持将附件同时同步到群主流（to_chat=True），未发出", "unsupported")
        if q.get("reply_to") or (q.get("thread") or "").lower() in ("1", "true"):
            raise Problem(501, "图片和文件只能单独发，不能引用消息或发进话题", "unsupported")
        if kind not in ("image", "file"):
            raise Problem(400, "附件的种类不对（只能是 image 或 file）")
        op_kind = "send_image" if kind == "image" else "send_file"
        try:
            write_gate.WriteGate.check_execute(
                app, op_kinds=op_kind, source="messaging_ui", has_user_confirmation=True, verify_scope=False
            )
        except SendRejected as e:
            raise Problem(501, e.message or "当前模式不支持在消息页发送图片或文件", "unsupported")
        if not data:
            raise Problem(400, "附件是空的")
        if not name or name in (".", "..") or len(name.encode("utf-8")) > 255 or _NAME_BAD.search(name):
            raise Problem(400, "附件的文件名不对")
        backend = app.backend
        if kind == "image":
            ext, _ = images.kind_of(data[:16])
            img_cap = min(images.IMAGE_MOST, int(getattr(backend, "image_max_bytes", images.IMAGE_MOST) or images.IMAGE_MOST))
            if not ext or len(data) > img_cap:
                if img_cap < images.IMAGE_MOST:
                    raise Problem(400, "只能发 %.1f MB 以内的 PNG 或 JPG 图片" % (img_cap / 1048576.0))
                raise Problem(400, "只能发 %d MB 以内的 PNG 或 JPG 图片" % (images.IMAGE_MOST >> 20))
            if not getattr(backend, "can_send_images", False):
                raise Problem(501, "现在不能发图片", "unsupported")
        elif not callable(getattr(backend, "send_file", None)) or not getattr(backend, "can_send_files", False):
            raise Problem(501, "现在不能发文件", "unsupported")
        elif len(data) > FILE_MOST:
            raise Problem(413, "文件太大了（最多 %d MB）" % (FILE_MOST >> 20))
        _expect(q, owner)
        digest = _digest(["attachment", chat_id, kind, name, mime, hashlib.sha256(data).hexdigest()])
        what = "这张图片" if kind == "image" else "这个文件"
        done = self._sent_before(app, owner, client, digest, what)
        if done is not None:
            return done
        chat = self._destination(app, epoch, chat_id)

        def go(det_client_id: str) -> str:
            self._still(app, epoch, owner)
            sc = write_gate.current_scope(app)
            if kind == "image":
                path, _ = images.keep(data, app.data_dir)  # (RPCError: refused, nothing sent)
                extra: Dict[str, Any] = {}
                if _takes_account(backend.send_image):
                    extra["account"] = owner
                if getattr(backend, "supports_client_id", False):
                    extra["client_id"] = det_client_id
                    if sc.account_id:
                        extra["expected_user"] = sc.account_id
                    if sc.tenant_id:
                        extra["expected_tenant"] = sc.tenant_id
                mid = backend.send_image(chat_id, path, **extra)
                said, words = "[图片]", "一张图片"
            else:
                extra = {}
                if _takes_account(backend.send_file):
                    extra["account"] = owner
                if getattr(backend, "supports_client_id", False):
                    extra["client_id"] = det_client_id
                    if sc.account_id:
                        extra["expected_user"] = sc.account_id
                    if sc.tenant_id:
                        extra["expected_tenant"] = sc.tenant_id
                mid = backend.send_file(chat_id, data, name, mime, **extra)
                said, words = "[文件] " + name, "一个文件"
            mid = str(mid or "")
            if not mid or mid.startswith("local:"):
                raise UncertainWriteError("飞书没有给出正式消息 id，结果不确定，请去飞书核对，不会重发")
            _record(app, chat_id, said, mid, "", "你在 Persona 的消息页里以你的身份发了%s到" % words
                    + views.where(app.platform.name, chat, chat_id))
            return mid

        return self._once(app, epoch, owner, client, digest, chat_id, go, what, op_kind=op_kind)

    def react(self, app, epoch: int, owner: str, message_id: str, o: dict) -> dict:
        key, remove = o.get("key"), o.get("remove", False)
        if not isinstance(key, str) or not _KEY.fullmatch(key) or type(remove) is not bool:
            raise Problem(400, "表情回应的参数不对")
        explicit_cid = _client_id(o.get("client_id")) if o.get("client_id") is not None else ""
        op_kind = "unreact" if remove else "react"
        other_op = "react" if remove else "unreact"
        try:
            write_gate.WriteGate.check_execute(
                app, op_kinds=op_kind, source="messaging_ui", has_user_confirmation=True, verify_scope=False
            )
        except SendRejected as e:
            raise Problem(501, e.message or "当前模式不支持在消息页添加或移除表情回应", "unsupported")
        row = app.store.find_message(message_id)
        if row is None:
            raise Problem(404, "没有这条消息", "not_found")
        if views.is_system(row):
            raise Problem(400, "系统消息不能回应表情")
        self._destination(app, epoch, row["chat_id"])
        self._still(app, epoch, owner)
        put = app.backend.unreact if remove else app.backend.react
        sc = write_gate.current_scope(app)
        store = app.store
        strict_journal = bool(explicit_cid or sc.policy_mode != "legacy")
        req_digest = _digest(["react", row["chat_id"], message_id, key, str(remove)])
        lock_key = "messaging-react:%s:%s:%s" % (owner, message_id, key)
        if explicit_cid:
            op_key = "messaging-react:%s:%s" % (owner, explicit_cid)
            other_key = ""
        else:
            op_key = "messaging-react:%s:%s:%s:%s" % (owner, message_id, key, op_kind)
            other_key = "messaging-react:%s:%s:%s:%s" % (owner, message_id, key, other_op)
        with self._mu:
            if lock_key in self._inflight:
                raise _unknown("这个表情回应")
            self._inflight.add(lock_key)
        try:
            part_index = 0
            det_cid = ""
            wj_claimed = False
            if strict_journal:
                if hasattr(store, "write_journal_has_blocking"):
                    if store.write_journal_has_blocking(op_key) is not None:
                        raise _unknown("这个表情回应")
                    if other_key and store.write_journal_has_blocking(other_key) is not None:
                        raise _unknown("这个表情回应")
                if explicit_cid and hasattr(store, "write_journal_get"):
                    existing = store.write_journal_get(op_key, 0)
                    if existing is not None:
                        st = str(existing.get("state") or "")
                        if st == "confirmed":
                            old_dig = str(existing.get("request_digest") or "")
                            if old_dig and old_dig != req_digest:
                                raise Problem(409, "这个 client_id 已经用来做过另一项表情回应了", "op_id_reused")
                            return {}
                        if st in ("uncertain", "pending"):
                            raise _unknown("这个表情回应")
                elif not explicit_cid and hasattr(store, "write_journal_parts"):
                    prev_parts = store.write_journal_parts(op_key)
                    if prev_parts:
                        part_index = max(int(p.get("part_index") or 0) for p in prev_parts) + 1
                det_cid = deterministic_client_id(sc.account_id or owner, op_key, part_index)
                if hasattr(store, "write_journal_claim"):
                    outcome, _ = store.write_journal_claim(
                        op_key, part_index,
                        account_id=sc.account_id or owner,
                        tenant_id=sc.tenant_id,
                        backend_id=sc.backend_id,
                        backend_gen=sc.backend_gen,
                        op_kind=op_kind,
                        source="messaging_ui",
                        chat_id=row["chat_id"],
                        target_id=message_id,
                        client_id=det_cid,
                        request_digest=req_digest,
                        allow_retry_definite=True,
                    )
                    if outcome == "confirmed":
                        return {}
                    if outcome == "digest_mismatch":
                        raise Problem(409, "这个 client_id 已经用来做过另一项表情回应了", "op_id_reused")
                    if outcome != "claimed":
                        raise _unknown("这个表情回应")
                    wj_claimed = True
            extra: Dict[str, Any] = {}
            if _takes_account(put):  # (LarkXBackend: only as this account, checked where its session is taken)
                extra["account"] = owner
            if getattr(app.backend, "supports_client_id", False):
                extra["client_id"] = det_cid
                if sc.account_id:
                    extra["expected_user"] = sc.account_id
                if sc.tenant_id:
                    extra["expected_tenant"] = sc.tenant_id
            try:
                put(row["chat_id"], message_id, key, **extra)
            except SendRejected as e:  # surely not put
                if wj_claimed:
                    store.write_journal_finish(
                        op_key, part_index, "rejected",
                        http_status=int(getattr(e, "status", 0) or 0),
                        error_code=str(getattr(e, "code", "") or "SEND_REJECTED"),
                        result={"error": e.message},
                    )
                if not app.owns(epoch, owner=owner, settle=False):
                    raise _account_changed()
                raise Problem(400, "没有回应：%s" % (e.message or "飞书拒绝了"))
            except BackendError as e:
                if wj_claimed:
                    jstate = "failed_definite" if e.kind in ("expired", "not_found", "rejected") else "uncertain"
                    store.write_journal_finish(
                        op_key, part_index, jstate,
                        http_status=int(getattr(e, "status", 0) or 0),
                        error_code=str(getattr(e, "code", "") or e.kind or "BACKEND_ERROR"),
                        result={"error": e.message},
                    )
                if e.kind == "expired":
                    raise _not_signed_in()
                if e.kind == "not_found":
                    raise Problem(404, "没有这条消息", "not_found")
                raise _unknown("这个表情回应")
            except Exception as e:
                if wj_claimed:
                    store.write_journal_finish(
                        op_key, part_index, "uncertain",
                        error_code=type(e).__name__,
                        result={"error": type(e).__name__},
                    )
                log.warning("a reaction ended with an unknown outcome")
                raise _unknown("这个表情回应")
            if wj_claimed:
                store.write_journal_finish(
                    op_key, part_index, "confirmed",
                    chat_id=row["chat_id"], http_status=200,
                    result={"message_id": message_id, "key": key, "remove": remove},
                )
            with self._mu:
                self._reactions.pop(message_id, None)
            self._poke(row["chat_id"])
            return {}
        finally:
            with self._mu:
                self._inflight.discard(lock_key)

    def _once(self, app, epoch: int, owner: str, client: str, digest: str, chat_id: str, go, what: str,
              *, op_kind: str = "send_text", target_id: str = "") -> dict:
        """go(det_client_id) once for this account's client id through the unified write_journal (and legacy sends):
        a confirmed one answers its first message id (op_id_reused under another body); one still going or uncertain
        is NEVER sent again across restarts or backend switches (result_unknown); one surely refused may be tried again."""
        store = app.store
        key = "%s%s:%s" % (JOURNAL, owner, client)
        done = self._sent_before(app, owner, client, digest, what)
        if done is not None:
            return done
        with self._mu:
            if key in self._inflight:
                raise _unknown(what)
            self._inflight.add(key)
        try:
            sc = write_gate.current_scope(app)
            det_client_id = deterministic_client_id(sc.account_id or owner, key, 0)
            wj_claimed = False
            if hasattr(store, "write_journal_claim"):
                outcome, wrow = store.write_journal_claim(
                    key, 0,
                    account_id=sc.account_id or owner,
                    tenant_id=sc.tenant_id,
                    backend_id=sc.backend_id,
                    backend_gen=sc.backend_gen,
                    op_kind=op_kind,
                    source="messaging_ui",
                    chat_id=chat_id,
                    target_id=target_id,
                    client_id=det_client_id,
                    request_digest=digest,
                    allow_retry_definite=True,
                )
                if outcome == "confirmed":
                    return {"message_id": str(wrow.get("result_message_id") or (wrow.get("result") or {}).get("message_id") or "")}
                if outcome == "digest_mismatch":
                    raise Problem(409, "这个 client_id 已经用来发过另一条内容了", "op_id_reused")
                if outcome != "claimed":
                    raise _unknown(what)
                wj_claimed = True
            if not store.send_claim(key, "messaging"):  # another request with it got there first
                if wj_claimed:
                    store.write_journal_finish(key, 0, "failed_definite", error_code="LEGACY_INFLIGHT")
                done = self._sent_before(app, owner, client, digest, what)
                if done is not None:
                    return done
                if not store.send_claim(key, "messaging"):  # (its claim was freed meanwhile: surely refused)
                    raise _unknown(what)
            try:
                mid = go(det_client_id)
            except Problem as e:
                if wj_claimed:
                    store.write_journal_finish(key, 0, "failed_definite", http_status=e.status,
                                               error_code=e.code or "PROBLEM", result={"error": e.error},
                                               mirror_legacy_key=key)
                else:
                    store.send_release(key)
                raise
            except SendRejected as e:
                if wj_claimed:
                    st = "rejected" if e.status == 403 else "failed_definite"
                    store.write_journal_finish(key, 0, st, http_status=int(getattr(e, "status", 0) or 0),
                                               error_code=str(getattr(e, "code", "") or "SEND_REJECTED"),
                                               result={"error": e.message}, mirror_legacy_key=key)
                else:
                    store.send_release(key)
                log.info("a Messages send was refused, nothing went out")
                raise Problem(400, "没有发出去：%s" % (e.message or "飞书拒绝了"))
            except RPCError as e:
                if wj_claimed:
                    store.write_journal_finish(key, 0, "failed_definite",
                                               error_code=str(getattr(e, "code", "") or "RPC_ERROR"),
                                               result={"error": e.args[0] if e.args else "出错了"},
                                               mirror_legacy_key=key)
                else:
                    store.send_release(key)
                raise Problem(400, "没有发出去：%s" % (e.args[0] if e.args else "出错了"))
            except Exception as e:  # noqa: BLE001 (it may have gone out: never sent again)
                err_msg = e.message if isinstance(e, BackendError) else "发送时出错"
                if wj_claimed:
                    fin = store.write_journal_finish(
                        key, 0, "uncertain",
                        http_status=int(getattr(e, "status", 0) or 0),
                        error_code=str(getattr(e, "code", "") or type(e).__name__),
                        result={"digest": digest, "chat": chat_id, "error": err_msg},
                        mirror_legacy_key=key,
                    )
                    if fin is not None and str(fin.get("state") or "") == "confirmed":
                        mid_ok = str(fin.get("result_message_id") or (fin.get("result") or {}).get("message_id") or "")
                        if mid_ok:
                            with self._mu:
                                self._sent[mid_ok] = (epoch, chat_id, client)
                            self._poke(chat_id)
                            return {"message_id": mid_ok}
                else:
                    store.send_finish(key, "uncertain", {"digest": digest, "chat": chat_id, "error": err_msg})
                log.warning("a Messages send ended with an unknown outcome (%s)", type(e).__name__)
                raise _unknown(what)
            try:
                if wj_claimed:
                    store.write_journal_finish(
                        key, 0, "confirmed", result_message_id=mid, chat_id=chat_id,
                        http_status=200,
                        result={"digest": digest, "chat": chat_id, "message_id": mid},
                        mirror_legacy_key=key,
                    )
                else:
                    store.send_finish(key, "done", {"digest": digest, "chat": chat_id, "message_id": mid})
            except Exception as e:  # noqa: BLE001 (it went, but the journal still says sending: never sent again)
                log.warning("a Messages send went out but its journal could not be written (%s)", type(e).__name__)
                raise _unknown(what)
            with self._mu:
                self._sent[mid] = (epoch, chat_id, client)
            self._poke(chat_id)
            return {"message_id": mid}
        finally:
            with self._mu:
                self._inflight.discard(key)

    def _sent_before(self, app, owner: str, client: str, digest: str, what: str) -> Optional[dict]:
        """The first result of this account's client id when it went out (op_id_reused under another body); None when
        it has not been tried, or was surely refused; result_unknown while it is going or its outcome is not known."""
        key = "%s%s:%s" % (JOURNAL, owner, client)
        if hasattr(app.store, "write_journal_get"):
            wrow = app.store.write_journal_get(key, 0)
            if wrow is not None:
                st = str(wrow.get("state") or "")
                if st == "confirmed":
                    old_dig = str(wrow.get("request_digest") or (wrow.get("result") or {}).get("digest") or "")
                    if old_dig and old_dig != digest:
                        raise Problem(409, "这个 client_id 已经用来发过另一条内容了", "op_id_reused")
                    return {"message_id": str(wrow.get("result_message_id") or (wrow.get("result") or {}).get("message_id") or "")}
                if st in ("uncertain", "pending"):
                    raise _unknown(what)
        row = app.store.send_get(key)
        if row is None:
            return None
        res = row.get("result") or {}
        if row.get("state") == "done":
            if res.get("digest") != digest:
                raise Problem(409, "这个 client_id 已经用来发过另一条内容了", "op_id_reused")
            return {"message_id": str(res.get("message_id") or "")}
        raise _unknown(what)

    def _destination(self, app, epoch: int, chat_id: str) -> dict:
        """A chat of the account signed in now that can take the user's message, with sends allowed here."""
        chat = self._chat(app, epoch, chat_id)
        if not getattr(app, "connector_on", True):
            raise Problem(403, "飞书（OpenMate）连接器在 Persona 里关着，不能以你的身份发消息")
        if link_state(app) == "expired":
            raise _not_signed_in()
        if chat.get("kind") not in ("dm", "group"):
            raise Problem(403, "这个会话不能发消息")
        return chat

    def _still(self, app, epoch: int, owner: str) -> None:
        """Right before a write: the account it was asked for is the one signed in, and no other is being taken in."""
        if not app.owns(epoch, owner=owner) or app.handing_off():
            raise _account_changed()
        if not app.signed_in or link_state(app) == "expired":
            raise _not_signed_in()

    def _chat(self, app, epoch: int, chat_id: str) -> dict:
        """The chat in this account's store (or pinned in its Feishu, read for this generation); 404 else."""
        row = app.store.get_chat(chat_id) if chat_id else None
        if row is not None and not app.store.is_gone(chat_id):
            return row
        hit = self._pinned_info.get(chat_id)
        if row is None and hit is not None and hit[0] == epoch:
            c = hit[1]
            return {"id": c.id, "kind": c.kind, "name": c.name, "peer_id": c.peer_id}
        raise Problem(404, "没有这个会话（可能已经退出，或换了账号）", "not_found")

    # ------------------------------------------------------------------ messaging.changed

    def _reactions_pushed(self, message_ids: List[str]) -> None:
        store = self.app.store if self.app is not None else None
        if store is None:
            return
        chats = set()
        for mid in message_ids[:CHANGED_MOST]:
            with self._mu:
                self._reactions.pop(mid, None)
            row = store.find_message(mid)
            if row is not None:
                chats.add(row["chat_id"])
        for cid in chats:
            self._poke(cid)

    def _poke(self, chat_id: Optional[str]) -> None:
        with self._mu:
            if chat_id:
                self._poked.add(chat_id)
            else:
                self._poke_all = True

    def _watch_loop(self) -> None:
        app = self.app
        while not app.closing.wait(TICK):
            try:
                self._tick(app)
            except Exception as e:  # noqa: BLE001 (looked at again next second)
                log.debug("the Messages watch failed once (%s)", type(e).__name__)

    def _tick(self, app) -> None:
        store = app.store
        if store is None:
            return
        state = (link_state(app), str(getattr(app.account, "id", "") or ""), app.account_epoch(), _pinned_only(app))
        changes = store.changes
        if state != self._seen:  # (also the first look: a setting changed restarts the program)
            self._seen = state
            self._seen_changes, self._seen_seq, self._seen_gen, self._seen_versions = changes, _max_seq(store), None, {}
            self._seen_recall, self._seen_recall_keys = _recall_mark(store), set()
            self._forget_other(state[2])
            self._emit({"source": SOURCE, "conversations": [], "settings_changed": True})  # (empty: read everything)
            return
        if state[0] not in ("up", "down"):
            return
        ids: Set[str] = set()
        every = False
        with self._mu:
            ids |= self._poked
            every = self._poke_all
            self._poked, self._poke_all = set(), False
        recalled, self._seen_recall, self._seen_recall_keys = _newest_recall(store, self._seen_recall,
                                                                             self._seen_recall_keys)
        ids |= recalled  # (a recall writes no message row)
        if changes != self._seen_changes:
            self._seen_changes = changes
            new, top = _rows_since(store, self._seen_seq)
            self._seen_seq = max(self._seen_seq, top)
            ids |= new
            recent = [c["id"] for c in store.chats_recent(200)]
            gen, versions = store.chat_versions(recent)
            if gen == self._seen_gen:
                ids |= {c for c in recent if versions.get(c, 0) != self._seen_versions.get(c, 0)}
            elif not new and self._seen_gen is not None:
                every = True  # something changed that cannot be placed (a name, a picture, a mute)
            self._seen_gen, self._seen_versions = gen, versions
        if every or len(ids) > CHANGED_MOST:
            self._emit({"source": SOURCE, "conversations": []})
        elif ids:
            self._emit({"source": SOURCE, "conversations": sorted(ids)})

    def _forget_other(self, epoch: int) -> None:
        """What was kept for another generation (another account's, or before a sign-out) goes."""
        with self._mu:
            self._at_start = {k: v for k, v in self._at_start.items() if k[0] == epoch}
            self._pinned_info = {k: v for k, v in self._pinned_info.items() if v[0] == epoch}
            self._reactions = {k: v for k, v in self._reactions.items() if v[1] == epoch}
            self._sent = {k: v for k, v in self._sent.items() if v[0] == epoch}

    def _emit(self, params: dict) -> None:
        peer = getattr(self.app, "peer", None)
        if peer is not None:
            try:
                peer.notify("messaging.changed", params)
            except Exception:
                pass


# ---------------------------------------------------------------------- module state: the program's one source

_SOURCE: Optional[Messaging] = None


def serve(env=None) -> Optional[Messaging]:
    """Bind the source on the host's socket (runtime.http: PERSONA_EXTENSION_SOCKET) and serve /health at once; None
    when the host names none (an older hub, a run by hand) or it cannot be bound (the rest of the program goes on)."""
    global _SOURCE
    path = (os.environ if env is None else env).get("PERSONA_EXTENSION_SOCKET") or ""
    if not path:
        return None
    source = Messaging(path)
    try:
        source.start()
    except OSError as e:
        log.warning("Persona's Messages could not listen on the extension's socket (%s)", e.__class__.__name__)
        return None
    _SOURCE = source
    return source


def attach(app) -> None:
    """The program is up (its store and backend are there): the source serves it from now on."""
    if _SOURCE is not None:
        _SOURCE.attach(app)


# ---------------------------------------------------------------------- helpers


def _own_device(h) -> None:
    """A write is passed on only from one of the user's own signed-in devices with full access (the hub and the manager
    refuse the rest first: messaging_write_gate); checked here again."""
    role = h.headers.get("X-Persona-Role") or ""
    device = h.headers.get("X-Persona-Device") or ""
    if role != "full" or not device or device.startswith("extension:") or h.headers.get("X-Persona-Extension"):
        raise Problem(403, "只有你自己登录的设备才能以你的身份发消息")


def _account(app, q: Dict[str, str]) -> Tuple[int, str]:
    """(generation, account id) of the account signed in now; not_signed_in, or account_changed for another asked."""
    if not app.settle():  # (a sign-in being taken in: decided once it is bound; False: closing)
        raise Problem(503, "飞书扩展正在关闭")
    with app.lock:  # the account and its generation read together
        owner = str(getattr(getattr(app, "account", None), "id", "") or "")
        epoch = app.account_epoch()
    state = link_state(app)
    if state in ("loading", "error"):  # the saved sign-in not read yet (or not readable now): not signed out
        raise Problem(503, "飞书扩展正在读取登录信息，请稍后再试")
    if state not in ("up", "down", "expired") or not owner:
        raise _not_signed_in()
    asked = q.get("account") or ""
    if asked and asked != owner:
        raise _account_changed()
    return epoch, owner


def _takes_account(fn) -> bool:
    try:
        return "account" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _expect(o: dict, owner: str) -> None:
    expect = o.get("expect_user")
    if expect and expect != owner:
        raise _account_changed()


def _client_id(v) -> str:
    if not isinstance(v, str) or not _CLIENT_ID.fullmatch(v):
        raise Problem(400, "client_id 不对（要小写的 UUID）")
    return v


def _record(app, chat_id: str, text: str, message_id: str, reply_to: str, summary: str) -> None:
    """The hub's sent-as-user ledger: the owner's own words (a failed record never makes a send's outcome unknown)."""
    try:
        app.record_sent(chat_id, text, message_id, reply_to=reply_to, authored="owner", summary=summary)
    except Exception as e:  # noqa: BLE001
        log.warning("a Messages send could not be told to the hub's ledger (%s)", type(e).__name__)


def _digest(parts: list) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _pinned_only(app) -> bool:
    return bool((getattr(app, "config", None) or {}).get(PINNED_ONLY))


def _number(v: Optional[str], default: int, most: int) -> int:
    if v is None or v == "":
        return default
    if not _POSITION.fullmatch(v):
        raise Problem(400, "请求的参数不对")
    return min(int(v), most)


def _position(v: Optional[str]) -> Optional[int]:
    if v is None or v == "":
        return None
    if not _POSITION.fullmatch(v):
        raise Problem(400, "消息位置不对")
    return int(v)


def _me(app) -> str:
    try:
        return app.me_name() or "我"
    except Exception:
        return "我"


def _chat_title(app, chat: dict) -> str:
    name = str(chat.get("name") or "").strip()
    if name:
        return name
    if chat.get("kind") == "dm" and chat.get("peer_id"):
        try:
            name = app.store.name(chat["peer_id"])
        except Exception:
            name = ""
    return name or ("飞书私聊" if chat.get("kind") == "dm" else "飞书群聊")


def _newest_main(store, chat_id: str) -> Optional[dict]:
    rows = store.messages_before(chat_id, None, 5)
    for r in reversed(rows):
        if not r.get("root_id"):
            return r
    return rows[-1] if rows else None


def _preview(store, row: dict) -> str:
    if store.seen_has("recalled:%s:%s" % (row["chat_id"], row["id"])):
        return "[消息已撤回]"
    return one_line(views.text_of(row), PREVIEW_MOST)


def _max_seq(store) -> int:
    try:
        rows = store._all("SELECT MAX(seq) AS s FROM messages")  # (the store's reader: a read, nothing written)
        return int(rows[0]["s"] or 0) if rows else 0
    except Exception:
        return 0


def _recall_mark(store) -> float:
    """The time of the newest recall mark stored (0: none)."""
    try:
        rows = store._all("SELECT MAX(at) AS at FROM seen WHERE key >= 'recalled:' AND key < 'recalled;'")
        return float(rows[0]["at"] or 0.0) if rows else 0.0
    except Exception:
        return 0.0


def _newest_recall(store, since: float, named: Set[str]) -> Tuple[Set[str], float, Set[str]]:
    """The chats with a message recalled (the store's seen key "recalled:<chat>:<message>") since then that were not
    named yet (named: the keys of that very time already named), the newest such mark's time and its keys."""
    try:
        rows = store._all("SELECT key, at FROM seen WHERE key >= 'recalled:' AND key < 'recalled;' AND at >= ? "
                          "ORDER BY at LIMIT ?", (float(since), CHANGED_MOST + len(named) + 1))
    except Exception:
        return set(), since, named
    rows = [r for r in rows if not (float(r["at"]) == since and str(r["key"]) in named)]
    if not rows:
        return set(), since, named
    chats = {str(r["key"]).split(":", 2)[1] for r in rows if str(r["key"]).count(":") >= 2}
    top = max(float(r["at"]) for r in rows)
    keys = {str(r["key"]) for r in rows if float(r["at"]) == top} | (named if top == since else set())
    return chats, top, keys


def _rows_since(store, seq: int) -> Tuple[Set[str], int]:
    """The chats with messages stored (or stored again) after seq, and the newest seq; at most CHANGED_MOST + 1."""
    try:
        rows = store._all("SELECT chat_id, MAX(seq) AS s FROM messages WHERE seq > ? GROUP BY chat_id LIMIT ?",
                          (int(seq), CHANGED_MOST + 1))
    except Exception:
        return set(), seq
    return {str(r["chat_id"]) for r in rows}, max([int(r["s"] or 0) for r in rows] + [seq])


def _row_of(m: Message) -> dict:
    return {"id": m.id, "chat_id": m.chat_id, "position": int(m.position or 0), "sender_id": m.sender_id,
            "sender_name": m.sender_name, "mine": bool(m.mine), "type": m.type or "TEXT", "text": m.text or "",
            "at": float(m.at or 0), "root_id": m.root_id or "", "parent_id": m.parent_id or "",
            "media": [x.to_dict() for x in m.media or []], "blocked": bool(m.blocked)}


def _text_parts(text: str) -> List[dict]:
    """A message's text as text and link segments (each web address its own link)."""
    parts: List[dict] = []
    at = 0
    for m in _URL.finditer(text):
        if len(parts) >= 400:
            break
        if m.start() > at:
            parts.append({"kind": "text", "text": text[at:m.start()]})
        url = m.group(0)
        if len(url) <= 2000:
            parts.append({"kind": "link", "text": url, "url": url})
        else:
            parts.append({"kind": "text", "text": url})
        at = m.end()
    if at < len(text):
        parts.append({"kind": "text", "text": text[at:]})
    return [p for p in parts if len(p.get("text") or "") <= 20000] or [{"kind": "text", "text": text[:20000]}]


def _message(row: dict, me: str, parent: Optional[dict], recalled: bool, reactions: Optional[list],
             client_id: Optional[str], avatar: str, *, allow_reply: bool = True, allow_react: bool = True) -> dict:
    """One stored message as the protocol's Message."""
    system = views.is_system(row)
    mid = row["id"]
    text = views.text_of(row)
    sender: Dict[str, Any] = {"name": ("系统" if system else views.sender_of(row, me))[:200],
                              "kind": "system" if system else "user"}
    if row.get("sender_id") and not system:
        sender["id"] = str(row["sender_id"])[:200]
    if avatar:
        sender["avatar"] = avatar
    parts: List[dict] = []
    if recalled:
        text = ""
    elif system:
        parts.append({"kind": "system", "text": text[:2000]})
    else:
        body = row.get("text") or ""
        if body.strip():
            parts.extend(_text_parts(body))
        for i, m in enumerate((row.get("media") or [])[:MEDIA_IN_MESSAGE]):
            if not isinstance(m, dict) or not m.get("ref"):
                continue
            path = "messages/%s/media/%d" % (quote(mid, safe=""), i)
            kind = m.get("kind") or "file"
            if kind in ("image", "sticker"):
                part: Dict[str, Any] = {"kind": kind, "media": path}
                for k in ("width", "height"):
                    if isinstance(m.get(k), int) and m[k] > 0:
                        part[k] = m[k]
            elif kind == "video":
                part = {"kind": "video", "media": path}
            elif kind == "voice":
                part = {"kind": "audio", "media": path}
            else:
                name = str(m.get("name") or "文件")[:500]
                part = {"kind": "file", "name": name, "media": path}
                if isinstance(m.get("size"), int) and m["size"] > 0:
                    part["size"] = m["size"]
                ext = os.path.splitext(name)[1].lstrip(".")
                if ext and len(ext) <= 20:
                    part["ext"] = ext.lower()
            parts.append(part)
        if not parts:
            parts.append({"kind": "text", "text": (text or "[消息]")[:20000]})
    out: Dict[str, Any] = {"id": mid[:200], "position": str(max(0, int(row.get("position") or 0))),
                           "sender": sender, "mine": bool(row.get("mine")), "parts": parts[:500],
                           "text": text[:20000], "can_reply": bool(allow_reply) and not system and not recalled,
                           "can_react": bool(allow_react) and not system and not recalled}
    if row.get("at"):
        out["created_at"] = rfc3339(row["at"])
    if recalled:
        out["recalled"] = True
    if client_id and row.get("mine"):
        out["client_id"] = client_id[:100]
    if (row.get("type") or "").upper() == "CARD" and not recalled:
        out["decorations"] = [{"text": "卡片"}]
    if row.get("parent_id") and not system:
        quote_of: Dict[str, Any] = {"id": str(row["parent_id"])[:200], "summary": "引用了一条消息"}
        if parent is not None:
            quote_of["sender_name"] = views.sender_of(parent, me)[:200]
            quote_of["summary"] = one_line(views.text_of(parent), PREVIEW_MOST) or "引用了一条消息"
        out["reply_to"] = quote_of
    if reactions:
        out["reactions"] = [{"key": r["key"], "count": int(r["count"]), "mine": bool(r.get("mine"))}
                            for r in reactions[:100]]
    return out


def _json(raw: bytes) -> dict:
    try:
        o = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, ValueError):
        raise Problem(400, "请求不是 JSON")
    if not isinstance(o, dict):
        raise Problem(400, "请求要是一个 JSON 对象")
    return o


def _body(h, most: int) -> bytes:
    if h.headers.get("Transfer-Encoding"):
        raise Problem(411, "要给出 Content-Length")
    try:
        n = int(h.headers.get("Content-Length") or "0")
    except ValueError:
        raise Problem(400, "Content-Length 不对")
    if n < 0 or n > most:
        raise Problem(413, "请求太大了")
    h.body_taken = True
    data = h.rfile.read(n) if n else b""
    if len(data) != n:
        raise Problem(400, "请求没有传完")
    return data


def _rest(h) -> None:
    """After an answer given before the request's body was read (a refusal): what still comes of the body is dropped,
    for REST_WAIT at most. Closed at once, a caller still sending it could meet a broken pipe instead of the answer
    (the manager's proxy then says 502, not what was refused and why)."""
    if getattr(h, "body_taken", False):
        return
    try:
        left = int(h.headers.get("Content-Length") or "0")
        until = time.monotonic() + REST_WAIT
        while left > 0 and time.monotonic() < until:
            h.connection.settimeout(max(0.01, until - time.monotonic()))
            got = len(h.rfile.read1(min(left, 64 << 10)))
            if not got:
                return  # the caller has its answer and went away
            left -= got
    except (OSError, ValueError):
        pass


def _send_json(h, status: int, body: dict, close: bool = False) -> None:
    _send_bytes(h, "application/json; charset=utf-8", json.dumps(body, ensure_ascii=False).encode("utf-8"),
                status=status, close=close)


def _send_bytes(h, mime: str, data: bytes, status: int = 200, close: bool = False) -> None:
    try:
        h.send_response(status)
        h.send_header("Content-Type", mime)
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store" if mime.startswith("application/json") else "private, max-age=86400")
        if close:
            h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(data)
    except OSError:
        pass  # the caller went away
