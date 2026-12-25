"""AgentWechat as the link to WeChat: the account is signed in to an AgentWechat hub on this computer ("wx serve", or
the AgentWechat desktop app's own hub), and the extension is one more client of it, with a token of its own (read,
send, media). Nothing here signs in to WeChat or takes the account's computer slot: the user chats in the AgentWechat
desktop app at the same time.

HubLink answers the requests and gives the events the matewechat-native program does (native.py), so the backend's
rules stay one for both (what is live, names, groups, kinds, media, sends). Only the hub's public HTTP API is used
(thisnick/agent-wechat v2.7.1, MIT): /v1/accounts/{a}/… with "Authorization: Bearer".

What differs from the program, and how it is made the same:
- Messages come from the hub's event log (server-sent events, a decimal cursor). Live is what the hub committed after
  the stream it comes on was taken (the event's createdAt against that moment, one clock on this computer): what the
  log kept while the extension was off or the stream was down is caught up, history only, as the program's first
  sync after a reconnect is.
- Every send made through the hub (ours, the desktop app's) is echoed as local_send, and WeChat may sync ours back as
  an outgoing live message first. An outgoing message is ours when its ids are those a send of ours got: known from
  its answer, or, for a send whose outcome was not known, asked of the hub by the send's own key (its record holds
  WeChat's id and its message's). Not answerable now: taken as ours (never our own text as the user's command). Any
  other is the user's own, typed in the desktop app or on the phone: live, as the program gives one typed on the
  phone.
- A chat read on the phone or in the desktop app is the hub's thread.read-state event: the "read" event.
- Media: the message's media refers to the hub ("hub:<message id>:<copy>"); a fetch asks the hub to download that
  copy (a job, followed to its end) and saves its bytes, checked against their length and SHA-256.
"""

from __future__ import annotations

import contextlib
import http.client
import hashlib
import ipaddress
import itertools
import json
import logging
import os
import queue
import re
import ssl
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from openmate_core.backend import SendRejected

from .native import NativeError, NativeGone, clean_env

log = logging.getLogger("openmate.wechat.hub")

OPEN = "\x00open"  # events()'s first item: the hub took the stream
KEEPALIVE = "\x00keepalive"  # a comment from the hub, with no cursor to save
PROTOCOL = 2  # what native.Native.start expects of hello: the backend treats both the same
JSON_MOST = 8 << 20
LINE_MOST = 4 << 20
STREAM_IDLE = 60.0  # the hub writes a keepalive every 15 s: this long without a byte is a dead stream
SOFT_DOWN_RETRY = 60.0  # after this long without another tick failure, let the hub decide the next send
SIGNED_OUT_POLL = 5.0  # while the account is not signed in there, whether it is is asked at least this often
STUCK_AFTER = 3  # the same event failing this many times in a row is said (the link's reason, the log)…
STUCK_NOTE_EVERY = 10  # …and the log says it again every this many failures more
CATCH_UP_EVERY = 60.0  # a log that no longer has the cursor's events is caught up from the chat list this often at most
TAKEN_SLACK = 0.0  # one clock on this computer: committed before the stream was taken is before it
OWN_WAIT = 20.0  # a send to the chat still in flight is waited for this long before an outgoing message is judged
PENDING_KEEP = 30 * 86400.0  # how long a send with no known outcome is asked about (as long as the core keeps it)
SEND_WAIT = 40.0  # how long a send is followed before its outcome is "unknown"
IMAGE_WAIT = 120.0  # a picture: the hub checks the upload and puts it on WeChat's CDN before it is sent
IMAGE_MOST = 10 << 20  # what the core hands over at most (images.IMAGE_MOST)
GROUP_SYNC_EVERY = 3600.0  # at most this often the hub is asked to sync the group catalog from WeChat
CATCH_UP_CHATS = 200
CATCH_UP_EACH = 50
MEMBERS_MOST = 3000
RECORD_MOST = 4000  # legacy summary reference; full forwarded records are preserved up to RECORD_FULL_CHARS
RECORD_FULL_CHARS = 512 << 10
ID_MOST = 512
WAKE_CLOCK_JUMP_S = 30.0  # positive wall-clock vs monotonic jump indicating host sleep/wake
WAKE_SILENT_GAP_S = 90.0  # prolonged SSE stream silence well beyond AgentWechat's 15 s keepalive
DEFINITE_REJECT_STATUSES = frozenset((400, 401, 403, 404, 405, 409, 410, 413, 415, 422))
_ONLINE_UPSTREAM_STATES = frozenset(("online", "connected"))
_REAL_SERVER_ID_RE = re.compile(r"^[1-9][0-9]{0,19}$")
TOKEN = re.compile(r"^[\x21-\x7e]{16,1024}$")  # printable ASCII, no spaces: what the hub issues
HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")  # a host name
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_SEND_KINDS = frozenset(("text", "image", "file"))


@dataclass(frozen=True, eq=False)
class _PendingSend:
    at: float
    key: str
    kind: str


def _send_kind_can_match(sent: str, received: str) -> bool:
    # Media may be represented differently by the hub, but it cannot be plain text.
    return not sent or not received or (sent == "text") == (received == "text")


def _plain_echo_text(msg: dict) -> str:
    body = msg.get("body")
    mentions = msg.get("mentions")
    if (msg.get("type") != 1 or not isinstance(body, str) or msg.get("quote") or msg.get("recall")
            or (isinstance(mentions, dict) and (mentions.get("userIds") or mentions.get("all")))
            or any(msg.get(k) for k in ("bodyTruncated", "truncated", "is_truncated", "body_truncated",
                                        "content_truncated", "sourceTruncated", "source_truncated", "clipped"))):
        return ""
    return body.strip().replace("\r\n", "\n")


def is_real_server_id(sid: Any) -> bool:
    """True only for an authoritative WeChat 64-bit positive server message ID (never synthetic hub-* IDs)."""
    s = str(sid or "").strip()
    return bool(_REAL_SERVER_ID_RE.fullmatch(s)) and int(s) <= (2**64 - 1)


def is_health_response_ok(ans: Any) -> bool:
    """Strict whitelist check for AgentWechat /health JSON payload."""
    if not isinstance(ans, dict) or not ans:
        return False
    if "ok" in ans and ans["ok"] is not True:
        return False
    if "healthy" in ans and ans["healthy"] is not True:
        return False
    if "ready" in ans and ans["ready"] is False:
        return False
    has_positive = ans.get("ok") is True or ans.get("healthy") is True
    if "status" in ans:
        st = ans["status"]
        if not isinstance(st, str) or st.strip().lower() not in ("ok", "healthy"):
            return False
        has_positive = True
    return has_positive


def is_upstream_online(conn: Any) -> bool:
    """Strict whitelist check for AgentWechat upstream WeChat connection state."""
    return isinstance(conn, str) and conn.strip().lower() in _ONLINE_UPSTREAM_STATES


def _client_id_from_key(key: str) -> str:
    """Extract deterministic UUIDv5 client_id from an 'om-<uuid>' Idempotency-Key ('' for random keys)."""
    if isinstance(key, str) and key.startswith("om-"):
        rest = key[3:]
        if _UUID_RE.fullmatch(rest):
            return rest
    return ""


class WakeDetector:
    """Separate host sleep/wake clock-jump detection from SSE stream-silence heartbeat monitoring.

    - Positive wall-vs-monotonic jump (dw > 0 and dw - dm >= jump_threshold) signals host sleep/wake.
    - Backward wall-clock adjustments (dw < 0, e.g. NTP step back) re-baseline clocks without false wake alerts.
    - Stream silence is measured strictly from the last real SSE frame/keepalive timestamp (monotonic),
      so idle 1s queue polls NEVER reset the silence timer.
    """

    def __init__(
        self,
        *,
        jump_threshold: float = WAKE_CLOCK_JUMP_S,
        gap_threshold: float = WAKE_SILENT_GAP_S,
        wall_clock: Callable[[], float] = time.time,
        mono_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.jump_threshold = float(jump_threshold)
        self.gap_threshold = float(gap_threshold)
        self._wall = wall_clock
        self._mono = mono_clock
        self._mu = threading.Lock()
        now_w = float(self._wall())
        now_m = float(self._mono())
        self._last_wall = now_w
        self._last_mono = now_m
        self._stream_active = False
        self._last_stream_mono = now_m
        self._silence_triggered_for_mono = -1.0
        self.generation = 0
        self.verified_generation = 0
        self.pending = False
        self.wake_events = 0
        self.clock_adjustments = 0
        self.last_wake_at = 0.0
        self.last_jump_s = 0.0
        self.last_gap_s = 0.0
        self.last_check_at = 0.0
        self.last_check_ok: Optional[bool] = None

    def record_stream_activity(self) -> None:
        """Record real SSE stream open / keepalive / data activity (never called by empty queue polls)."""
        now_m = float(self._mono())
        with self._mu:
            self._stream_active = True
            self._last_stream_mono = now_m
            self._silence_triggered_for_mono = -1.0

    def record_stream_closed(self) -> None:
        with self._mu:
            self._stream_active = False

    def observe(self, *, check_stream_silence: bool = True) -> Optional[dict]:
        """Inspect host clock jump and (optionally) SSE stream silence without resetting stream heartbeat."""
        now_w = float(self._wall())
        now_m = float(self._mono())
        with self._mu:
            dw = now_w - self._last_wall
            dm = now_m - self._last_mono
            self._last_wall = now_w
            self._last_mono = now_m

            # Backward NTP adjustment: re-baseline without false-positive wake.
            if dw < 0 and dm >= 0:
                self.clock_adjustments += 1
                return None

            jump = dw - dm
            if dw > 0 and jump >= self.jump_threshold:
                self.generation += 1
                self.pending = True
                self.wake_events += 1
                self.last_wake_at = now_w
                self.last_jump_s = jump
                self.last_gap_s = max(dw, dm)
                return {
                    "kind": "clock_jump",
                    "at": now_w,
                    "jump_s": jump,
                    "gap_s": max(dw, dm),
                    "count": self.wake_events,
                    "generation": self.generation,
                }

            if check_stream_silence and self._stream_active:
                silent_s = now_m - self._last_stream_mono
                if silent_s >= self.gap_threshold and self._silence_triggered_for_mono != self._last_stream_mono:
                    self._silence_triggered_for_mono = self._last_stream_mono
                    self.generation += 1
                    self.pending = True
                    self.wake_events += 1
                    self.last_wake_at = now_w
                    self.last_jump_s = jump
                    self.last_gap_s = silent_s
                    return {
                        "kind": "stream_silence",
                        "at": now_w,
                        "jump_s": jump,
                        "gap_s": silent_s,
                        "count": self.wake_events,
                        "generation": self.generation,
                    }
            return None

    def current_generation(self) -> int:
        with self._mu:
            return self.generation

    def needs_verification(self) -> bool:
        with self._mu:
            return bool(self.pending or self.verified_generation < self.generation)

    def mark_checked(self, ok: bool, *, generation: Optional[int] = None) -> None:
        now_w = float(self._wall())
        with self._mu:
            self.last_check_at = now_w
            self.last_check_ok = bool(ok)
            if ok:
                gen = self.generation if generation is None else int(generation)
                if gen > self.verified_generation:
                    self.verified_generation = gen
                if self.verified_generation >= self.generation:
                    self.pending = False

    def mark_checked_if_current(self, ok: bool, generation: int) -> bool:
        """Atomically record verification ONLY when generation is still the latest wake generation.

        Returns True iff ok is True AND no newer wake advanced self.generation while probing.
        """
        # Observe clock jump first so any wake during the probe advances self.generation before locking.
        self.observe(check_stream_silence=False)
        now_w = float(self._wall())
        gen = int(generation)
        with self._mu:
            self.last_check_at = now_w
            if not ok:
                self.last_check_ok = False
                return False
            if self.generation != gen:
                # A newer sleep/wake happened while this probe was running: do NOT clear pending!
                self.last_check_ok = False
                self.pending = True
                return False
            self.last_check_ok = True
            if gen > self.verified_generation:
                self.verified_generation = gen
            self.pending = False
            return True

    def reset(self) -> None:
        now_w = float(self._wall())
        now_m = float(self._mono())
        with self._mu:
            self._last_wall = now_w
            self._last_mono = now_m
            self._last_stream_mono = now_m
            self._silence_triggered_for_mono = -1.0

    def snapshot(self) -> Dict[str, Any]:
        with self._mu:
            return {
                "wake_events": self.wake_events,
                "wake_generation": self.generation,
                "verified_generation": self.verified_generation,
                "clock_adjustments": self.clock_adjustments,
                "last_wake_at": self.last_wake_at,
                "wake_pending": self.pending,
                "last_wake_check_at": self.last_check_at,
                "last_wake_check_ok": self.last_check_ok,
                "last_jump_s": round(self.last_jump_s, 2),
                "last_gap_s": round(self.last_gap_s, 2),
            }


def is_group(chat_id: str) -> bool:
    return "@chatroom" in chat_id or chat_id.endswith(("@im.chatroom", "@qy_g"))


def seconds(rfc3339: Any) -> int:
    """An RFC 3339 time as Unix seconds; 0 when missing or not one."""
    if not isinstance(rfc3339, str) or not rfc3339:
        return 0
    s = rfc3339.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        # Python before 3.11 takes at most 6 fraction digits
        head, dot, rest = s.partition(".")
        if not dot:
            return 0
        frac = "".join(itertools.takewhile(str.isdigit, rest))
        try:
            return int(datetime.fromisoformat(head + "." + frac[:6] + rest[len(frac):]).timestamp())
        except ValueError:
            return 0


def stamp(rfc3339: Any) -> float:
    """An RFC 3339 time as Unix seconds with its fraction; 0.0 when missing or not one."""
    if not isinstance(rfc3339, str) or not rfc3339:
        return 0.0
    s = rfc3339.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    head, dot, rest = s.partition(".")
    if dot:  # Python before 3.11 takes at most 6 fraction digits
        frac = "".join(itertools.takewhile(str.isdigit, rest))
        s = head + "." + frac[:6] + rest[len(frac):]
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


def strip_label(body: str, label: str) -> str:
    """The hub's English label off the front of a body ("[Link] title…"): what follows it."""
    b = (body or "").strip()
    return b[len(label):].strip() if b.startswith(label) else b



# an error code as the hub writes them (event_cursor_expired): the same shape the core's log keeps
ERROR_CODE = re.compile(r"[a-z]{1,12}(?:_[a-z]{1,12})+")


NUMBERED = re.compile(r"(?m)^[0-9]{1,4}\.(?: |$)")  # an entry's line in a note's text, as the official clients number it


def group_note(body: str, summary: Any) -> str:
    """A Group Note (群接龙, app message 53) as matewechat-native shows it: "[接龙] 共 N 条" and the whole note below
    (the count stays when a reader gets the text cut short). The hub's body is the note's text as WeChat shows it
    (title, example line, numbered entries, text after them), its entries counted by their numbered lines; without a
    body, the note is written out from the hub's summary (kind group_note) the same way."""
    text = body.strip()
    count = len(NUMBERED.findall(text.replace("\r\n", "\n")))
    s = summary if isinstance(summary, dict) and summary.get("kind") == "group_note" else {}
    if not text and s:
        entries = [str(e.get("text") or "").strip() for e in s.get("entries") or [] if isinstance(e, dict)]
        text = str(s.get("title") or "").strip()
        if s.get("format"):
            text += "\n" + str(s["format"]).strip()
        text += "\n\n" + "\n".join("%d. %s" % (n, e) for n, e in enumerate(entries, 1))
        if s.get("extra"):
            text += "\n\n" + str(s["extra"]).strip()
        text, count = text.strip(), len(entries)
    if not text:
        return "[接龙]"
    return ("[接龙] 共 %d 条\n%s" % (count, text)) if count else "[接龙] %s" % text


def frame_code(data: str) -> str:
    """The code of the hub's error frame ({"error":{"code":…}}), never its other text (a reason may end up in a log)."""
    try:
        err = json.loads(data).get("error")
    except (ValueError, AttributeError):
        return "unreadable"
    code = str(err.get("code") or "") if isinstance(err, dict) else ""
    return code if ERROR_CODE.fullmatch(code) and len(code) <= 64 else "unknown"

class HubError(Exception):
    """The hub answered with an error (status, its error code)."""

    def __init__(self, status: int, code: str):
        super().__init__("%s (%d)" % (code, status))
        self.status = status
        self.code = code


class HubDown(Exception):
    """The hub could not be reached, or the connection broke: whether it did anything is unknown."""


class BadSetting(ValueError):
    """The hub's address or token cannot be used (what: "address", "insecure" or "token")."""

    def __init__(self, what: str):
        super().__init__(what)
        self.what = what


def seg(value: Any) -> str:
    """One path segment (ids hold "@" and may hold anything else)."""
    v = str(value or "")
    if not v or len(v) > ID_MOST:
        raise HubError(400, "bad_id")
    return urllib.parse.quote(v, safe="")


def loopback(host: str) -> bool:
    if host.lower() in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class _Raw:
    """A request body as it is (not JSON), with its content type."""

    def __init__(self, data: bytes, content_type: str):
        self.data = data
        self.content_type = content_type


class HubClient:
    """The hub's HTTP API, with the extension's token. No proxy: the hub is reached directly. Plain http only to this
    computer (the token goes in every request), as the AgentWechat clients themselves require."""

    def __init__(self, url: str, token: str):
        if any(ord(c) < 0x20 or ord(c) == 0x7f for c in (url or "")) or " " in (url or "").strip():
            raise BadSetting("address")
        try:
            u = urllib.parse.urlsplit((url or "").strip())
            host, port = u.hostname, u.port
        except ValueError:  # its message holds the address: never shown
            raise BadSetting("address")
        if u.scheme not in ("http", "https") or not host or u.username or u.password or u.query or u.fragment:
            raise BadSetting("address")
        if any(c.isspace() or ord(c) < 0x21 or c in "%[]" for c in host):
            raise BadSetting("address")
        if not HOST.match(host) and not loopback(host):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise BadSetting("address")
        if u.scheme == "http" and not loopback(host):
            raise BadSetting("insecure")
        if not TOKEN.match(token or ""):
            raise BadSetting("token")
        self.https = u.scheme == "https"
        self.host = host
        self.port = port or (443 if self.https else 80)
        self.base = u.path.rstrip("/")
        self.token = token
        self._gate_tls = threading.local()

    @contextlib.contextmanager
    def write_gate(self, check: Optional[Callable[[], None]], before_send: Optional[Callable[[], None]] = None):
        """Bind the write checks to this thread; the caller's cancellation check runs only at submission."""
        prev = getattr(self._gate_tls, "before_send", None)
        self._gate_tls.before_send = (check, before_send)
        try:
            yield
        finally:
            self._gate_tls.before_send = prev

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.https:
            return http.client.HTTPSConnection(self.host, self.port, timeout=timeout,
                                               context=ssl.create_default_context())
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _headers(self, extra: Optional[Dict[str, str]] = None, accept: str = "application/json") -> Dict[str, str]:
        h = {"Authorization": "Bearer " + self.token, "Accept": accept, "User-Agent": "openmate-wechat"}
        h.update(extra or {})
        return h

    @staticmethod
    def _error(status: int, raw: bytes) -> HubError:
        code = "http_%d" % status
        try:
            e = json.loads(raw.decode("utf-8"))
            if isinstance(e, dict) and isinstance(e.get("error"), dict) and e["error"].get("code"):
                code = str(e["error"]["code"])[:100]
        except (ValueError, UnicodeDecodeError):
            pass
        return HubError(status, code)

    def call(self, method: str, path: str, body: Any = None, headers: Optional[Dict[str, str]] = None,
             timeout: float = 20.0) -> Any:
        """One request; its JSON answer. HubError for an error answer, HubDown when there was no answer."""
        h = self._headers(headers)
        data = None
        if isinstance(body, _Raw):
            data = body.data
            h["Content-Type"] = body.content_type
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")  # the hub takes 128 KiB at most
            h["Content-Type"] = "application/json"
        checks = (
            getattr(self._gate_tls, "before_send", None)
            if str(method or "").upper() in ("POST", "PUT", "PATCH", "DELETE")
            else None
        )
        gate, before_send = checks or (None, None)
        if gate is not None:
            gate()
        conn = self._conn(timeout)
        try:
            if before_send is not None:
                # HTTPConnection normally connects in request(); finish TCP/TLS first so a slow connect
                # cannot leave the caller's cancellation check stale before the POST goes out.
                conn.connect()
                before_send()
            if gate is not None:
                gate()
            conn.request(method, self.base + path, body=data, headers=h)
            r = conn.getresponse()
            cl_hdr = r.getheader("Content-Length")
            expected_len = int(cl_hdr) if (cl_hdr is not None and cl_hdr.strip().isdigit()) else -1
            raw = r.read(JSON_MOST + 1)
            status = r.status
        except (OSError, http.client.HTTPException) as e:
            raise HubDown(type(e).__name__)
        finally:
            conn.close()
        if expected_len >= 0 and expected_len <= JSON_MOST and len(raw) != expected_len:
            raise HubDown("truncated response")
        if status >= 400:
            raise self._error(status, raw)
        if len(raw) > JSON_MOST:
            raise HubDown("answer too long")
        if not raw.strip():
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise HubDown("answer is not JSON")

    def health(self, timeout: float = 5.0) -> Any:
        """Probe AgentWechat's /health route and return the raw decoded JSON payload for strict whitelist validation."""
        return self.call("GET", "/health", timeout=timeout)

    def upload(self, path: str, name: str, data: bytes, mime: str, timeout: float = 120.0) -> Any:
        """One file to the hub's /uploads (multipart, the field "file"); its answer (the staged source: its id)."""
        boundary = "openmate-" + os.urandom(12).hex()
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] or "image"
        head = ('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\nContent-Type: %s\r\n\r\n'
                % (boundary, safe, mime)).encode("ascii")
        raw = _Raw(head + data + ("\r\n--%s--\r\n" % boundary).encode("ascii"),
                   "multipart/form-data; boundary=" + boundary)
        return self.call("POST", path, raw, timeout=timeout)

    def download(self, url: str, out: str, most: int, sha256: str = "", timeout: float = 120.0) -> Tuple[int, str]:
        """The bytes at the hub's url ("/v1/…", as its contentUrl) into out, whole and checked (its length, its
        SHA-256 when given) before it is renamed into place; (size, content type)."""
        if not url.startswith("/v1/"):
            raise HubError(400, "not_a_hub_path")
        conn = self._conn(timeout)
        tmp = out + ".part"
        try:
            conn.request("GET", self.base + url, headers=self._headers(accept="*/*"))
            r = conn.getresponse()
            if r.status >= 400:
                raise self._error(r.status, r.read(65536))
            ctype = str(r.getheader("Content-Type") or "")
            try:
                length = int(r.getheader("Content-Length") or -1)
            except ValueError:
                length = -1
            if length > most:
                raise HubError(413, "too_large")
            h = hashlib.sha256()
            n = 0
            with open(tmp, "wb") as f:
                os.chmod(tmp, 0o600)
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    n += len(chunk)
                    if n > most:
                        raise HubError(413, "too_large")
                    h.update(chunk)
                    f.write(chunk)
            if (length >= 0 and n != length) or (sha256 and h.hexdigest() != sha256.lower()):
                raise HubDown("the download was cut short or is not the hub's copy")
            os.replace(tmp, out)
            return n, ctype
        except (OSError, http.client.HTTPException) as e:
            raise HubDown(type(e).__name__)
        finally:
            conn.close()
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def events(self, path: str, stop: threading.Event,
               hold: Optional[Callable[[Optional[http.client.HTTPConnection]], None]] = None, *,
               keepalives: bool = False
               ) -> Iterator[Tuple[str, str]]:
        """The server-sent events at path: (id, data) each, after (OPEN, "") once the hub took the stream. If
        requested, comments yield (KEEPALIVE, ""). Ends when the hub closes it. HubError when the hub refuses it
        (an expired cursor, a revoked token), HubDown when it breaks or goes quiet too long. hold(conn) gets the
        connection while it is open (closing it ends the read)."""
        conn = self._conn(STREAM_IDLE)
        if hold is not None:
            hold(conn)
        try:
            try:
                conn.request("GET", self.base + path, headers=self._headers(accept="text/event-stream"))
                live_sock = conn.sock
                conn._openmate_sock = live_sock  # type: ignore[attr-defined]
                r = conn.getresponse()
                resp_sock = getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
                if resp_sock is not None:
                    conn._openmate_sock = resp_sock  # type: ignore[attr-defined]
            except (OSError, http.client.HTTPException) as e:
                raise HubDown(type(e).__name__)
            if r.status >= 400:
                raise self._error(r.status, r.read(65536))
            yield OPEN, ""
            eid, name, data = "", "", []
            while not stop.is_set():
                try:
                    raw = r.readline(LINE_MOST)
                except (OSError, ValueError, AttributeError, http.client.HTTPException) as e:
                    raise HubDown(type(e).__name__)  # socket.timeout among them; a closed connection too
                if not raw:
                    return
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data and name == "error":
                        # the hub's last frame before it closes the stream ({"error":{"code":…}}): whatever it says,
                        # the reconnect's own answer tells (a cursor really too old is a 410 then)
                        raise HubDown("the stream ended with an error: %s" % frame_code("".join(data)))
                    if data:
                        yield eid, "\n".join(data)
                    eid, name, data = "", "", []
                    continue
                if line.startswith(":"):
                    if keepalives:
                        yield KEEPALIVE, ""
                    continue
                field, _, value = line.partition(":")
                if value.startswith(" "):
                    value = value[1:]
                if field == "data":
                    data.append(value)
                elif field == "id":
                    eid = value
                elif field == "event":
                    name = value
        finally:
            if hold is not None:
                hold(None)
            conn._openmate_sock = None  # type: ignore[attr-defined]
            conn.close()


class _Closed(Exception):
    """The link was closed (signed out here, or the extension stopping) before the request went."""


class _OtherAccount(Exception):
    """Another WeChat account than the one this extension serves is signed in on the hub."""


class _SignedOut(Exception):
    """The account is not signed in on the hub (signed out in the desktop app, pushed out, or never signed in)."""


def _stuck_doc(raw: str) -> Optional[Tuple[str, str, int, dict]]:
    """A stuck event as the backend kept it (HubLink._stuck_keep's JSON): None when there is none, or it does not
    read."""
    try:
        d = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(d, dict) or not isinstance(d.get("event"), dict):
        return None
    at, acct, count = str(d.get("at") or ""), str(d.get("account") or ""), d.get("count")
    if not at.isdigit() or not acct or not isinstance(count, int):
        return None
    return acct, at, count, d["event"]


class _Listen:
    """One listen: its stop, and the stream it reads (closed to wake the read or cut short a backoff sleep)."""

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.conn: Optional[http.client.HTTPConnection] = None
        self.mu = threading.Lock()
        self._cv = threading.Condition(self.mu)
        self._kicked = False

    def hold(self, conn: Optional[http.client.HTTPConnection]) -> None:
        with self.mu:
            self.conn = conn
            closing = conn is not None and self.stop.is_set()
        if closing:
            self._close(conn)

    def end(self) -> None:
        self.stop.set()
        with self._cv:
            conn = self.conn
            self._cv.notify_all()
        if conn is not None:
            self._close(conn)

    def abort_stream(self, *, reset_backoff: bool = True) -> None:
        """Close the active SSE socket; only wake backoff / reset backoff when reset_backoff is True."""
        with self._cv:
            if reset_backoff:
                self._kicked = True
                self._cv.notify_all()
            conn = self.conn
        if conn is not None:
            self._close(conn)

    def consume_kick(self) -> bool:
        with self._cv:
            was = self._kicked
            self._kicked = False
            return was

    def wait(self, seconds: float) -> bool:
        """Wait up to seconds for stop or kick; returns True when woken early by kick (not stop)."""
        if type(self.stop) is not threading.Event:
            self.stop.wait(seconds)
            return False
        deadline = time.monotonic() + max(0.0, float(seconds))
        with self._cv:
            while not self.stop.is_set() and not self._kicked:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
            if self.stop.is_set():
                return False
            self._kicked = False
            return True

    @staticmethod
    def _close(conn: http.client.HTTPConnection) -> None:
        try:
            sock = conn.sock or getattr(conn, "_openmate_sock", None)
            if sock is not None:
                sock.shutdown(2)  # wakes a read in another thread
        except OSError:
            pass


class _WakeStale(Exception):
    """Wake generation advanced between preflight verification and HTTP connection/submission."""


class _ForeignMessage(Exception):
    """A message or its event envelope conflicts with the bound account."""


class HubLink:
    """native.Native's requests and events over an AgentWechat hub (see the module's docstring)."""

    def __init__(self, client: HubClient, prefer: str = ""):
        self.client = client
        self.prefer = prefer  # the hub account this extension used before: chosen when the token reads several
        self.epoch = 0  # the backend stamps it; nothing here is sealed
        self.events: "queue.Queue[Optional[dict]]" = queue.Queue()
        self.account = ""  # the hub's account id
        self.me = ""  # its WeChat username
        # the WeChat account this extension serves (bound once, never switched in place): another one signed in on
        # the hub is neither read nor sent as
        self.expect = ""
        self.foreign = False
        self._mu = threading.Lock()
        self._sent = threading.Condition(self._mu)
        self._subs: Dict[int, "queue.Queue[Optional[dict]]"] = {}
        self._listens: Dict[int, _Listen] = {}
        self._alive = False
        # our own sends: the hub's message ids and WeChat's ids they answered with, and their texts by chat
        self._own_hub: Dict[str, float] = {}
        self._own_server: Dict[str, float] = {}
        self._pending: Dict[str, List[_PendingSend]] = {}  # chat → sends with no known outcome
        self.on_settled: Optional[Callable[[str], None]] = None  # a pending send's key whose message is known now
        self._inflight: Dict[str, Dict[_PendingSend, str]] = {}  # plain text when safe to compare, otherwise empty
        self._group_sync_at = 0.0
        # the event that keeps failing (hub account, its cursor, failures in a row, the event itself): kept across the
        # listens of this link (a reconnect makes a new one), and handed to the backend to keep across restarts
        # ("stuck" events, given back to _op_listen), so no listen's catch-up ever moves the cursor past it
        self._stuck: Optional[Tuple[str, str, int, dict]] = None
        # Confirmed client IDs bound strictly to authoritative server IDs for write_journal echo convergence.
        # Maps server_id -> (account_user, account_slot, chat_id, client_id). NEVER keyed by synthetic hub_id.
        self._confirmed_client_by_server: Dict[str, Tuple[str, str, str, str]] = {}
        # Three-segment health metrics & macOS sleep/wake detector.
        self.wake = WakeDetector()
        self._wake_probe_mu = threading.Lock()
        self._wake_probe_gen = -1
        self._wake_probe_result: Tuple[bool, str] = (True, "")
        self._wake_probe_inflight: Dict[Tuple[int, bool], Tuple[threading.Event, List[Tuple[bool, str]]]] = {}
        self._local_state = "disconnected"  # connected | reconnecting | disconnected | closed
        self._stream_open = False
        self._streams_opened = 0
        self._sse_reconnects = 0
        self._last_event_at = 0.0
        self._last_data_event_at = 0.0
        self._last_health_ok_at = 0.0
        self._last_health_error = ""
        self._upstream_state = "unknown"  # online | connection_unavailable | disconnected | signed_out | reconnecting | unknown
        self._cursor_current = -1  # strictly reflects persisted cursor (updated via initial load / catchup / ack_cursor)
        self._cursor_emitted = -1  # latest event cursor read from SSE (may be ahead of persisted cursor)
        self._cursor_head = -1
        self._cursor_expired = False
        self._cursor_expired_count = 0
        self._last_sync_at = 0.0

    # ---------------------------------------------------------------- life

    def alive(self) -> bool:
        return self._alive

    def start(self) -> None:
        """Which account the token reads: the one used before, else the only one (or the only one signed in)."""
        try:
            got = self.client.call("GET", "/v1/accounts", timeout=10)
        except HubDown as e:
            raise NativeGone("连不上 AgentWechat（%s）：确认 AgentWechat 在运行" % e)
        except HubError as e:
            raise NativeError("config", self._refusal(e))
        items = [a for a in (got.get("items") if isinstance(got, dict) else None) or []
                 if isinstance(a, dict) and a.get("id")]
        if not items:
            raise NativeError("config", "这个 AgentWechat 访问密钥读不到任何微信账号：发密钥时要用 --accounts 指定账号")
        chosen = [a for a in items if a.get("id") == self.prefer] if self.prefer else []
        if not chosen:
            chosen = items if len(items) == 1 else [a for a in items if a.get("authenticated")]
        if len(chosen) != 1:
            raise NativeError("config", "这个 AgentWechat 访问密钥能读 %d 个账号：请发一个只限一个账号的密钥（--accounts）"
                              % len(items))
        self.account = str(chosen[0]["id"])
        self.wake.reset()
        with self._mu:
            self._alive = True
            self._local_state = "connected"

    def close(self) -> None:
        with self._mu:
            self._alive = False
            self._stream_open = False
            self._local_state = "closed"
            listens = list(self._listens.values())
            self._listens.clear()
            subs = list(self._subs.values())
            self._sent.notify_all()
        for li in listens:
            li.end()
        for q in subs:
            q.put(None)
        self.events.put(None)

    def subscribe(self, gen: int) -> "queue.Queue[Optional[dict]]":
        q: "queue.Queue[Optional[dict]]" = queue.Queue()
        with self._mu:
            self._subs[gen] = q
            if not self._alive:
                q.put(None)
        return q

    def unsubscribe(self, gen: int) -> None:
        with self._mu:
            self._subs.pop(gen, None)

    def _emit(self, gen: int, ev: dict) -> None:
        ev["gen"] = gen
        with self._mu:
            q = self._subs.get(gen)
        if q is not None:
            q.put(ev)

    # ---------------------------------------------------------------- requests

    def call(self, op: str, timeout: float = 20.0, **params: Any) -> dict:
        if not self._alive:
            raise NativeGone("AgentWechat 的连接已关闭")
        fn = getattr(self, "_op_" + op, None)
        if fn is None:
            raise NativeError("unsupported", "AgentWechat 模式不支持 %s" % op)
        if self.foreign and self.wake.needs_verification() and op in ("send", "send_image", "recall"):
            ok_w, why_w = self.verify_after_wake(force=True)
            if not ok_w:
                raise NativeError("config" if why_w == OTHER_ACCOUNT else "input",
                                  "休眠唤醒自检未通过：%s" % why_w)
        if self.foreign and op not in ("hello", "restore", "logout", "stop", "listen", "account_check"):
            raise NativeError("config", OTHER_ACCOUNT)
        try:
            return fn(timeout, **params)
        except HubDown as e:
            raise NativeGone("连不上 AgentWechat（%s）" % e)
        except HubError as e:
            if e.code in ("auth_required", "profile_keys_missing"):
                raise NativeError("hub_signed_out", SIGNED_OUT)
            if e.status in (401, 403):
                raise NativeError("config", self._refusal(e))
            raise NativeError("input" if e.status < 500 else "error", "AgentWechat 拒绝了：%s" % e.code)

    @staticmethod
    def _refusal(e: HubError) -> str:
        if e.status == 401:
            return "AgentWechat 不认这个访问密钥（填错了，或已被收回）"
        if e.status == 403:
            return "AgentWechat 访问密钥的权限不够（要 read、send、media）：%s" % e.code
        return "AgentWechat 拒绝了：%s" % e.code

    def _path(self, tail: str) -> str:
        return "/v1/accounts/%s%s" % (seg(self.account), tail)

    def _get(self, tail: str, timeout: float = 20.0) -> Any:
        if not self._alive:
            raise HubDown("closed")
        return self.client.call("GET", self._path(tail), timeout=timeout)

    def _assert_wake_gen(self, verified_wake_gen: int) -> None:
        """Final atomic wake-generation gate invoked at HTTP connection & submission boundaries."""
        if not self._alive:
            raise _Closed()
        if (self.wake.observe(check_stream_silence=False) is not None
                or self.wake.current_generation() != int(verified_wake_gen)
                or self.wake.needs_verification()):
            log.info("a write was refused at HTTP submit boundary (wake_gen %d != verified %d)",
                     self.wake.current_generation(), int(verified_wake_gen))
            raise _WakeStale("提交写请求前再次发生休眠唤醒，为防误发已拒绝本次写操作，请重试")

    def _post(self, tail: str, body: Any = None, headers: Optional[Dict[str, str]] = None,
              timeout: float = 20.0, *, verified_wake_gen: Optional[int] = None,
              before_send: Optional[Callable[[], None]] = None) -> Any:
        if not self._alive:
            raise _Closed()
        gate: Optional[Callable[[], None]] = None
        if verified_wake_gen is not None:
            vgen = int(verified_wake_gen)
            gate = lambda: self._assert_wake_gen(vgen)  # noqa: E731
            gate()
        if (gate is not None or before_send is not None) and isinstance(
                getattr(self.client, "_gate_tls", None), threading.local):
            with self.client.write_gate(gate, before_send):
                return self.client.call("POST", self._path(tail), body, headers=headers, timeout=timeout)
        if before_send is not None:
            before_send()
            if gate is not None:
                gate()
        return self.client.call("POST", self._path(tail), body, headers=headers, timeout=timeout)

    def _op_hello(self, timeout: float) -> dict:
        return {"protocol": PROTOCOL, "hub": True}

    def _op_login_start(self, timeout: float, **_: Any) -> dict:
        raise NativeError("unsupported", "AgentWechat 模式在 AgentWechat 里登录微信，这里不用扫码")

    _op_login_poll = _op_login_start
    _op_login_finish = _op_login_start

    def _op_logout(self, timeout: float, **_: Any) -> dict:
        return {}  # the account stays signed in on the hub: only this extension lets go of it

    def ack_cursor(self, cursor_str: str) -> None:
        """Called by WeChatBackend ONLY AFTER the cursor has been persisted to SQLite."""
        num = self.cursor_of(cursor_str)
        if num < 0:
            return
        with self._mu:
            self._cursor_current = num
            if self._cursor_head >= 0 and num > self._cursor_head:
                self._cursor_head = num
            self._last_sync_at = time.time()

    def _op_account_check(self, timeout: float, **_: Any) -> dict:
        """Lightweight account identity & connection status check for verify_identity().
        Always trusts the authoritative slot id returned by the detail endpoint (never overwrites with list slot)."""
        a = self._get("", timeout=min(timeout, 10))
        if not isinstance(a, dict):
            return {"authenticated": False, "own_username": "", "hub_account": "", "connection": "unknown"}
        auth = bool(a.get("authenticated"))
        own = str(a.get("ownUsername") or "")
        detail_slot = str(a.get("id") or "").strip()
        slot_conflict = (not detail_slot) or (bool(self.account) and detail_slot != self.account)
        conn = a.get("connection")
        if not auth:
            up_state = "signed_out"
        elif is_upstream_online(conn):
            up_state = "online"
        elif isinstance(conn, str) and conn.strip():
            up_state = conn.strip()
        else:
            up_state = "unknown"
        with self._mu:
            self._upstream_state = up_state
        return {
            "authenticated": auth and not slot_conflict,
            "own_username": own,
            "hub_account": detail_slot,
            "list_account": self.account,
            "slot_mismatch": slot_conflict,
            "connection": up_state,
        }

    def probe_health(self, timeout: float = 5.0) -> dict:
        """Actively probe AgentWechat /health and enforce strict JSON whitelist validation."""
        if not self._alive:
            raise HubDown("closed")
        try:
            res = self.client.health(timeout=timeout)
        except (HubDown, HubError) as e:
            with self._mu:
                self._last_health_error = str(e)
            raise
        if not is_health_response_ok(res):
            err_msg = "unhealthy_response"
            if isinstance(res, dict) and res.get("status"):
                err_msg = "status=%s" % str(res.get("status"))[:40]
            with self._mu:
                self._last_health_error = err_msg
            raise HubDown(err_msg)
        now = time.time()
        with self._mu:
            self._last_health_ok_at = now
            self._last_health_error = ""
        return res

    def verify_after_wake(self, *, force: bool = False, timeout: float = 5.0,
                          require_online: bool = True) -> Tuple[bool, str]:
        """Coalesced per-generation wake verification (singleflight across concurrent force/non-force callers):
        /health whitelist + account/slot/upstream-online check + atomic generation verification."""
        ev = self.wake.observe()
        if ev is None and not self.wake.needs_verification() and not force:
            return True, ""
        if ev is not None:
            log.info("detected potential sleep/wake (%s, jump=%.1fs, gap=%.1fs, gen=%d): probing AgentWechat /health and account",
                     ev.get("kind", "wake"), ev["jump_s"], ev["gap_s"], ev.get("generation", 0))

        # Singleflight coalescing: concurrent callers targeting the exact same wake generation (including force=True)
        # share one in-flight probe instead of issuing duplicate /health + account checks.
        waiter: Optional[Tuple[threading.Event, List[Tuple[bool, str]]]] = None
        target_gen = 0
        key = (0, bool(require_online))
        with self._wake_probe_mu:
            target_gen = self.wake.current_generation()
            key = (target_gen, bool(require_online))
            # If an identical-generation probe is already running (or a stronger require_online=True probe is running),
            # join it and reuse its result.
            existing = self._wake_probe_inflight.get(key) or (
                self._wake_probe_inflight.get((target_gen, True)) if not require_online else None
            )
            if existing is not None:
                waiter = existing
            elif (not force and not self.wake.needs_verification()
                  and self._wake_probe_gen == target_gen and self._wake_probe_result[0]):
                return self._wake_probe_result
            else:
                done_ev = threading.Event()
                holder: List[Tuple[bool, str]] = []
                self._wake_probe_inflight[key] = (done_ev, holder)

        if waiter is not None:
            waiter[0].wait(timeout=max(timeout * 3.0, 15.0))
            if waiter[1]:
                return waiter[1][0]
            return False, "休眠唤醒探活超时"

        res: Tuple[bool, str] = (False, "休眠唤醒自检未完成")
        try:
            try:
                self.probe_health(timeout=timeout)
            except (HubDown, HubError) as e:
                self.wake.mark_checked(False, generation=target_gen)
                with self._mu:
                    self._local_state = "disconnected"
                res = (False, "探活 AgentWechat /health 失败（%s）" % e)
                return res
            try:
                acct = self._check_account()
            except _OtherAccount:
                self.wake.mark_checked(False, generation=target_gen)
                res = (False, OTHER_ACCOUNT)
                return res
            except _SignedOut:
                self.wake.mark_checked(False, generation=target_gen)
                res = (False, SIGNED_OUT)
                return res
            except (HubDown, HubError) as e:
                self.wake.mark_checked(False, generation=target_gen)
                res = (False, "校验 AgentWechat 账号绑定失败（%s）" % e)
                return res
            if require_online and not is_upstream_online(acct.get("connection")):
                conn_state = str(acct.get("connection") or "unknown")
                self.wake.mark_checked(False, generation=target_gen)
                res = (False, "AgentWechat 微信上游未在线（%s）" % conn_state)
                return res
            # Atomically commit verification ONLY if no new sleep/wake advanced the generation mid-probe.
            if not self.wake.mark_checked_if_current(True, target_gen):
                res = (False, "探活期间再次发生休眠唤醒，需重新校验")
                return res
            with self._mu:
                if self._alive:
                    self._local_state = "connected"
            res = (True, "")
            return res
        finally:
            with self._wake_probe_mu:
                self._wake_probe_gen, self._wake_probe_result = target_gen, res
                entry = self._wake_probe_inflight.pop(key, None)
                if entry is not None:
                    entry[1].append(res)
                    entry[0].set()

    def _preflight_write_with_gen(self, timeout: float = 10.0) -> Tuple[Optional[str], bool, int]:
        """Unified write preflight gate returning (refused_reason, hub_down, verified_wake_gen).

        Verifies latest wake generation, /health (when wake pending), account identity, non-empty matching hub slot,
        explicit upstream WeChat online state, and rejects submission if a new sleep/wake occurred during this probe."""
        if not self._alive:
            return "已退出登录，没有发送", False, -1
        if not str(self.account or "").strip():
            log.info("a send was refused before it went out (missing_local_slot)")
            return "AgentWechat 缺少已绑定的账号槽位，没有发送", False, -1
        ok, wake_why = self.verify_after_wake(require_online=True)
        if not ok:
            log.info("a send was refused before it went out (wake_check_failed)")
            return "休眠唤醒自检未通过，没有发送：%s" % wake_why, False, -1
        snap_gen = self.wake.current_generation()
        try:
            a = self._get("", timeout=min(timeout, 10.0))
        except HubDown:
            log.info("a send was refused before it went out (hub_unreachable)")
            return "连不上 AgentWechat，没有发送", True, -1
        except HubError as e:
            log.info("a send was refused before it went out (hub_error %s %s)", e.status, e.code)
            return "AgentWechat 拒绝了：%s" % e.code, False, -1
        except _Closed:
            log.info("a send was refused before it went out (closed)")
            return "已退出登录，没有发送", False, -1
        if not isinstance(a, dict) or a.get("authenticated") is not True:
            log.info("a send was refused before it went out (hub_signed_out)")
            return (OTHER_ACCOUNT if self.foreign else SIGNED_OUT), False, -1
        slot_id = str(a.get("id") or "").strip()
        if not slot_id:
            log.info("a send was refused before it went out (missing_slot)")
            return "AgentWechat 账号详情缺少槽位标识，没有发送", False, -1
        if slot_id != self.account:
            log.info("a send was refused before it went out (slot_mismatch)")
            return "AgentWechat 账号槽位不一致（期望 %s，实际 %s），没有发送" % (self.account, slot_id), False, -1
        own = str(a.get("ownUsername") or "")
        if not own:
            log.info("a send was refused before it went out (hub_no_username)")
            return "AgentWechat 暂时读不到微信号，没有发送", False, -1
        if self.expect and own != self.expect:
            self.foreign = True
            log.info("a send was refused before it went out (other_account)")
            return OTHER_ACCOUNT, False, -1
        conn = a.get("connection")
        if not is_upstream_online(conn):
            conn_str = str(conn or "unknown")
            with self._mu:
                self._upstream_state = conn_str
            log.info("a send was refused before it went out (upstream_not_online %s)", conn_str)
            return "AgentWechat 与微信上游连接未在线（%s），没有发送" % conn_str, False, -1
        with self._mu:
            self._upstream_state = "online"
        # Final atomic wake-generation check: if another sleep/wake happened during the final probe,
        # strictly refuse this submission (never send on a stale verification generation).
        if self.wake.observe(check_stream_silence=False) is not None or self.wake.current_generation() != snap_gen or self.wake.needs_verification():
            log.info("a send was refused before it went out (wake_advanced_during_preflight)")
            return "写前探活期间再次发生休眠唤醒，为防误发已拒绝本次发送，请重试", False, -1
        return None, False, snap_gen

    def _preflight_write(self, timeout: float = 10.0) -> Tuple[Optional[str], bool]:
        """Backward-compatible wrapper returning (refused_reason, hub_down)."""
        refused, down, _ = self._preflight_write_with_gen(timeout=timeout)
        return refused, down

    def check_wake_idle(self) -> Optional[Tuple[bool, str]]:
        """Called periodically from the idle listen loop: detect clock jump or SSE silence without
        resetting stream heartbeat, and NEVER reset backoff on failed checks."""
        ev = self.wake.observe()
        if ev is None:
            return None
        ok, why = self.verify_after_wake(force=True, require_online=False)
        with self._mu:
            listens = list(self._listens.values())
            was_open = self._stream_open
            if not ok and self._alive:
                self._stream_open = False
                self._local_state = "reconnecting"
        if ok:
            # Healthy after wake/silence: recycle potentially half-open SSE and reconnect immediately.
            for li in listens:
                li.abort_stream(reset_backoff=True)
        elif was_open:
            # Unhealthy while stream appeared open: close stale socket WITHOUT resetting reconnect backoff.
            for li in listens:
                li.abort_stream(reset_backoff=False)
        return ok, why

    def health_snapshot(self, *, probe: bool = False) -> Dict[str, Any]:
        """Return three-segment health metrics + sleep/wake status for matewechat_status."""
        if probe and self._alive:
            try:
                self.probe_health(timeout=3.0)
            except (HubDown, HubError):
                pass
            try:
                self._check_account()
            except (_SignedOut, _OtherAccount, HubDown, HubError):
                pass
        with self._mu:
            cur = self._cursor_current
            head = self._cursor_head
            lag = max(0, head - cur) if (head >= 0 and cur >= 0) else 0
            stuck_at = self._stuck[1] if self._stuck is not None else ""
            bound = self.expect or self.me
            consistent = (not self.foreign) and bool(self.me) and (not self.expect or self.me == self.expect)
            return {
                "openmate_to_hub": {
                    "state": self._local_state,
                    "stream_open": self._stream_open,
                    "last_event_at": self._last_event_at,
                    "last_data_event_at": self._last_data_event_at,
                    "sse_reconnects": self._sse_reconnects,
                    "last_health_ok_at": self._last_health_ok_at,
                    "last_health_error": self._last_health_error,
                },
                "hub_to_wechat": {
                    "upstream_state": self._upstream_state,
                    "cursor_current": cur,
                    "cursor_head": head,
                    "cursor_lag": lag,
                    "cursor_expired": self._cursor_expired,
                    "cursor_expired_count": self._cursor_expired_count,
                    "stuck_cursor": stuck_at,
                },
                "account_sync": {
                    "bound_account": bound,
                    "active_account": self.me,
                    "hub_account": self.account,
                    "consistent": consistent,
                    "foreign": self.foreign,
                    "last_sync_at": self._last_sync_at,
                },
                "wake": self.wake.snapshot(),
            }

    def _op_restore(self, timeout: float, lookup_name: bool = True, **_: Any) -> dict:
        a = self._get("", timeout=min(timeout, 15))
        if not isinstance(a, dict) or not a.get("authenticated") or not a.get("ownUsername"):
            raise NativeError("hub_signed_out", SIGNED_OUT)
        detail_slot = str(a.get("id") or "").strip()
        if not detail_slot:
            raise NativeError("config", "AgentWechat 账号详情缺少槽位标识，已拒绝登录")
        if self.account and detail_slot != self.account:
            raise NativeError(
                "config",
                "AgentWechat 账号详情槽位与预选槽位不一致（预选 %s，详情 %s），已拒绝登录"
                % (self.account, detail_slot),
            )
        if self.expect and str(a.get("ownUsername")) != self.expect:
            self.foreign = True
            raise NativeError("config", OTHER_ACCOUNT)
        self.me = str(a.get("ownUsername"))
        self.expect = self.expect or self.me
        self.foreign = False
        conn = a.get("connection")
        with self._mu:
            self._upstream_state = (
                "online" if is_upstream_online(conn) else (str(conn).strip() if isinstance(conn, str) and conn.strip() else "unknown")
            )
        name = self._own_nickname(self.me) if lookup_name else ""
        return {"account": {"id": self.me, "name": name or self.me, "hub_account": detail_slot}}

    def _own_nickname(self, user_id: str) -> str:
        name = ""
        try:
            c = self._get("/contacts/" + seg(user_id), timeout=10)
            if isinstance(c, dict):
                name = str(c.get("nickname") or "")
        except (HubError, HubDown):
            pass
        if not name:  # the hub keeps the account's own row without its nickname: asked of WeChat
            try:
                got = self._post("/contacts/lookup", {"ids": [user_id]}, timeout=10)
                for c in (got.get("items") if isinstance(got, dict) else None) or []:
                    if isinstance(c, dict) and c.get("id") == user_id and c.get("displayName") != user_id:
                        name = str(c.get("displayName") or "")
            except (_Closed, HubError, HubDown):
                pass
        return name

    # ---- names, groups, members

    @staticmethod
    def _contact(c: dict) -> dict:
        cls = c.get("classification") if isinstance(c.get("classification"), dict) else {}
        cat = str((cls or {}).get("category") or "")
        out = {"id": str(c.get("id") or c.get("username") or ""), "nickname": str(c.get("nickname") or ""),
               "remark": str(c.get("remark") or "")}
        if cat and cat != "unknown":  # the hub said what it is: an official / service account, or a person
            out["verify_flag"] = 8 if cat in ("business", "system") else 0
            out["business"] = cat in ("business", "system")
        return out

    def _op_contacts(self, timeout: float, ids: Any = None, **_: Any) -> dict:
        out: List[dict] = []
        failed: List[str] = []
        live: List[str] = []
        for cid in [str(i) for i in (ids or []) if i][:40]:
            try:
                if is_group(cid):
                    g = self._get("/groups/" + seg(cid))
                    out.append({"id": cid, "nickname": str(g.get("name") or ""), "remark": str(g.get("remark") or "")})
                else:
                    out.append(self._contact(self._get("/contacts/" + seg(cid))))
            except HubError as e:
                if e.status == 404 and not is_group(cid):
                    live.append(cid)  # not saved on the hub: asked of WeChat, two at a time
                elif e.status != 404:
                    failed.append(cid)
            except HubDown:
                failed.append(cid)
        for i in range(0, len(live), 2):
            pair = live[i:i + 2]
            try:
                got = self._post("/contacts/lookup", {"ids": pair}, timeout=timeout)
            except (HubError, HubDown):
                failed.extend(pair)
                continue
            for c in (got.get("items") if isinstance(got, dict) else None) or []:
                cid = str(c.get("id") or "") if isinstance(c, dict) else ""
                if cid in pair:
                    # a live lookup gives one name (remark, else nickname) and says nothing of what the account is
                    shown = str(c.get("displayName") or "")
                    out.append({"id": cid, "nickname": "", "remark": "" if shown == cid else shown})
        return {"contacts": out, "failed": failed}

    def _pages(self, tail: str, most: int, query: Optional[Dict[str, Any]] = None) -> List[dict]:
        q = dict(query or {})
        q["limit"] = min(200, max(1, most))
        out: List[dict] = []
        cursor = ""
        while len(out) < most:
            if cursor:
                q["cursor"] = cursor
            got = self._get(tail + "?" + urllib.parse.urlencode(q), timeout=30)
            items = got.get("items") if isinstance(got, dict) else None
            out.extend(i for i in items or [] if isinstance(i, dict) and not i.get("deleted"))
            cursor = str(got.get("nextCursor") or "") if isinstance(got, dict) else ""
            if not cursor or not items:
                break
        return out[:most]

    def _op_room(self, timeout: float, room_id: str = "", **_: Any) -> dict:
        g = self._get("/groups/" + seg(room_id))
        members = []
        for m in self._pages("/groups/%s/members" % seg(room_id), MEMBERS_MOST):
            uid = str(m.get("id") or m.get("username") or "")
            if uid:
                members.append({"id": uid, "display": str(m.get("roomDisplayName") or ""),
                                "nickname": str(m.get("nickname") or "")})
        out: Dict[str, Any] = {"members": members, "member_count": len(members)}
        if isinstance(g.get("isInGroup"), bool):
            out["me_in"] = g["isInGroup"]  # null on the hub: not known (never taken as gone)
        return out

    def _op_group_notice(self, timeout: float, room_id: str = "", **_: Any) -> dict:
        """The announcement AgentWechat keeps for the group (its text only: no editor, no time)."""
        g = self._get("/groups/" + seg(room_id))
        return {"room_id": room_id, "announcement": str(g.get("announcement") or ""), "editor": "", "published_at": 0,
                "saved": True}

    def _op_groups(self, timeout: float, catalog: bool = False, **_: Any) -> dict:
        if catalog and time.time() - self._group_sync_at > GROUP_SYNC_EVERY:
            self._group_sync_at = time.time()
            for what in ("/group-sync", "/contact-sync"):  # the hub reads WeChat's catalogs in the background
                try:
                    self._post(what, timeout=15)
                except (HubError, HubDown) as e:
                    log.info("AgentWechat %s not started: %s", what, e)
        ids: List[str] = []
        names: Dict[str, str] = {}
        # the list's rows say no more than id and displayName (remark, else name, else the id); whether the account
        # is still in a group is the room request's (the backend's member check) and group.updated's
        for g in self._pages("/groups", 20000):
            gid = str(g.get("id") or g.get("roomId") or "")
            if not is_group(gid):
                continue
            ids.append(gid)
            name = str(g.get("displayName") or "").strip()
            if name and name != gid:
                names[gid] = name
        return {"groups": ids, "names": names, "complete": True, "catalog_read": False, "catalog_complete": True,
                "catalog": len(ids), "contacts": len(ids)}

    # ---- media

    @staticmethod
    def _ref(file_id: Any) -> Tuple[str, str]:
        s = str(file_id or "")
        if not s.startswith("hub:"):
            raise NativeError("input", "不是 AgentWechat 的附件")
        hub_id, _, quality = s[4:].rpartition(":")
        if not hub_id or quality not in ("original", "standard", "thumbnail", "normal", "encoded"):
            raise NativeError("input", "不是 AgentWechat 的附件")
        return hub_id, quality

    def _assets(self, hub_id: str) -> List[dict]:
        got = self._get("/messages/%s/media" % seg(hub_id))
        return [a for a in (got.get("items") if isinstance(got, dict) else None) or [] if isinstance(a, dict)]

    @staticmethod
    def _pick(assets: List[dict], quality: str) -> Optional[dict]:
        for a in assets:
            if a.get("variant") == quality:
                return a
        return None

    def fetch(self, hub_id: str, quality: str, out: str, most: int, wait: float) -> Tuple[int, str]:
        """One copy (original, standard, thumbnail, normal) of a message's media into out: downloaded by the hub
        first when it has not got it (a job, followed to its end). Never "best": that is whichever copy is there
        first, a thumbnail as often as not."""
        deadline = time.time() + wait
        assets = self._assets(hub_id)
        a = self._pick(assets, quality)
        if quality == "normal" and (a is None or a.get("state") in ("expired", "unsupported")):
            o = self._pick(assets, "original")  # a video whose original copy is what there is
            if o is not None and o.get("state") not in ("expired", "unsupported"):
                a, quality = o, "original"
        if a is None:
            raise NativeError("input", "这条消息没有这份附件（%s）" % quality)
        state = str(a.get("state") or "")
        if state in ("expired", "unsupported"):
            raise NativeError("expired" if state == "expired" else "input",
                              "文件已过期，微信服务器上取不到了" if state == "expired" else "AgentWechat 不支持下载这份附件")
        advertised = a.get("advertisedByteLength") or a.get("byteLength")
        if isinstance(advertised, int) and advertised > most:
            raise NativeError("input", "附件超过 %d MB 上限" % (most >> 20))  # the hub is not asked for it at all
        if state != "available":
            job = self._post("/messages/%s/media-transfers" % seg(hub_id),
                             {"messageId": hub_id, "assetId": a.get("id"), "quality": quality})
            retried = False
            while True:
                js = str(job.get("state") or "") if isinstance(job, dict) else ""
                if js == "available":
                    break
                if js == "failed" and job.get("retryable") and job.get("id") and not retried:
                    retried = True  # the hub keeps one job per copy: a failed one is started again, once
                    job = self._post("/jobs/%s/retry" % seg(job["id"]), {})
                    continue
                if js in ("failed", "expired", "unsupported", "cancelled"):
                    why = str(job.get("reason") or js)
                    expired = js == "expired" or why == "media_expired"
                    raise NativeError("expired" if expired else "input",
                                      "文件已过期，微信服务器上取不到了" if expired else "AgentWechat 没能下载：%s" % why)
                if time.time() > deadline or not job.get("id"):
                    raise NativeGone("AgentWechat 下载附件超时")
                time.sleep(1.0)
                job = self._get("/jobs/" + seg(job["id"]), timeout=15)
            a = self._pick(self._assets(hub_id), quality) or {}
        size = a.get("byteLength")
        if isinstance(size, int) and size > most:
            raise NativeError("input", "附件超过 %d MB 上限" % (most >> 20))
        url, sha = str(a.get("contentUrl") or ""), str(a.get("sha256") or "")
        preview = a.get("preview") if isinstance(a.get("preview"), dict) else {}
        if a.get("contentType") == "image/x-wxgf" and preview.get("contentUrl"):
            # WeChat's own picture format: the hub's JPEG still of it
            url, sha = str(preview["contentUrl"]), str(preview.get("sha256") or "")
        if not url:
            raise NativeError("input", "AgentWechat 还没有这份附件")
        if not self._alive:
            raise NativeGone("AgentWechat 的连接已关闭")
        return self.client.download(url, out, most, sha256=sha, timeout=max(30.0, deadline - time.time()))

    def _op_media(self, timeout: float, file_id: Any = None, path: str = "", most: int = 25 << 20,
                  size: Any = None, **_: Any) -> dict:
        hub_id, quality = self._ref(file_id)
        n, _ = self.fetch(hub_id, quality, path, int(most), timeout)
        if quality == "original" and isinstance(size, int) and size and n != size and os.path.isfile(path):
            # a file's size is the one the message gave: anything else is not that file
            os.remove(path)
            raise NativeError("input", "下载的文件大小不对（%d，消息说 %d）" % (n, size))
        return {"size": n}

    def _op_voice(self, timeout: float, path: str = "", ref: str = "", **_: Any) -> dict:
        """A voice note as WAV: the hub's playable copy (WAV already), else turned into WAV with ffmpeg."""
        if not ref:
            raise NativeError("input", "这条语音没有 AgentWechat 的下载信息")
        raw = path + ".hub"
        try:
            _, ctype = self.fetch(ref, "normal", raw, 8 << 20, timeout)
            with open(raw, "rb") as f:
                head = f.read(12)
            if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
                os.replace(raw, path)
                return {}
            from .media import find_ffmpeg

            ff = find_ffmpeg()
            if not ff:
                raise NativeError("input", "语音是 %s，转成 WAV 要装 ffmpeg" % (ctype or "未知格式"))
            r = subprocess.run([ff, "-nostdin", "-v", "error", "-y", "-i", raw, "-ar", "16000", "-ac", "1", path],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=60, check=False, env=clean_env())
            if r.returncode != 0 or not os.path.isfile(path):
                raise NativeError("input", "语音转 WAV 没成功")
            return {}
        finally:
            if os.path.exists(raw):
                try:
                    os.remove(raw)
                except OSError:
                    pass

    # ---- sends

    def _keep_own(self, hub_id: str, server_id: str) -> None:
        now = time.time()
        with self._mu:
            if hub_id:
                self._own_hub[hub_id] = now
            if server_id:
                self._own_server[server_id] = now
            for d in (self._own_hub, self._own_server):
                if len(d) > 2000:
                    for k, _ in sorted(d.items(), key=lambda kv: kv[1])[:1000]:
                        d.pop(k, None)

    def _receipt(self, chat: str, entry: _PendingSend, hub_id: str, server_id: str) -> None:
        """A send's ids from its answer, and the send off the pending ones ONLY once a real server_id is proven."""
        real_server = server_id if is_real_server_id(server_id) else ""
        if not (hub_id or real_server):
            return
        now = time.time()
        cid = _client_id_from_key(entry.key)
        cur_user = str(self.me or self.expect or "").strip()
        cur_slot = str(self.account or "").strip()
        with self._mu:
            if hub_id:
                self._own_hub[hub_id] = now
            if real_server:
                self._own_server[real_server] = now
                if cid and not self.foreign:
                    self._confirmed_client_by_server[real_server] = (cur_user, cur_slot, chat, cid)
                entries = self._pending.get(chat, [])
                if entry in entries:
                    entries.remove(entry)  # only remove pending entry once authoritative server_id is bound
            for d in (self._own_hub, self._own_server):
                if len(d) > 2000:
                    for k, _ in sorted(d.items(), key=lambda kv: kv[1])[:1000]:
                        d.pop(k, None)
                        self._confirmed_client_by_server.pop(k, None)

    def _confirmed_client_id_of(self, chat: str, server_id: str) -> str:
        """Return confirmed client_id ONLY for an authoritative WeChat server_id matching active account, slot & chat."""
        if self.foreign or not is_real_server_id(server_id):
            return ""
        cur_user = str(self.me or self.expect or "").strip()
        cur_slot = str(self.account or "").strip()
        with self._mu:
            rec = self._confirmed_client_by_server.get(server_id)
            if rec is None:
                return ""
            rec_user, rec_slot, rec_chat, cid = rec
            if rec_user and cur_user and rec_user != cur_user:
                return ""
            if rec_slot and cur_slot and rec_slot != cur_slot:
                return ""
            if rec_chat and rec_chat != chat:
                return ""
            return cid

    def _known_id(self, hub_id: str, server_id: str) -> bool:
        with self._mu:
            return bool((hub_id and hub_id in self._own_hub) or (server_id and server_id in self._own_server))

    def remember_own(self, hub_id: str, server_id: str) -> None:
        """A message of ours known by its ids (kept by the backend across a restart): its echo is ours."""
        self._keep_own(hub_id, server_id)

    def remember_pending(self, chat: str, at: float, key: str, kind: str = "") -> None:
        """A send of ours whose outcome is not known (kept by the backend across a restart): its echo is ours."""
        if chat and time.time() - at < PENDING_KEEP:
            with self._mu:
                self._pending.setdefault(chat, []).append(_PendingSend(at, key, kind if kind in _SEND_KINDS else ""))

    def _settle(self, chat: str, entry: _PendingSend, tell: bool = True) -> None:
        with self._mu:
            entries = self._pending.get(chat, [])
            if entry not in entries:
                return
            entries.remove(entry)
        if tell and self.on_settled is not None:
            try:
                self.on_settled(entry.key)
            except Exception:
                log.exception("a settled send could not be noted")

    def _valid_send_proof(
        self,
        s: Any,
        *,
        expected_chat: str,
        expected_server_id: str = "",
    ) -> Tuple[bool, str, bool]:
        """Strict unified delivery proof check shared by sync receipts, timeout lookups, and SSE echo reconciliation.

        Returns (ok, reason, hard_mismatch) where hard_mismatch=True indicates the receipt belongs to another
        account, another chat, or a non-outgoing direction and MUST stay uncertain (never confirmed).
        """
        if not isinstance(s, dict):
            return False, "回执格式无效", False
        if self.foreign:
            return False, "当前处于异号冲突保护状态，拒绝确认回执", True
        state = str(s.get("state") or "")
        if state != "accepted":
            return False, "状态未受理（%s）" % (state or "unknown"), False
        rec_acct = str(s.get("accountId") or "").strip()
        if rec_acct and self.account and rec_acct != self.account:
            return False, "回执账号槽位不匹配（期望 %s，实际 %s）" % (self.account, rec_acct), True
        cur_user = str(self.me or self.expect or "").strip()
        for uk in ("ownUsername", "accountUsername", "senderId"):
            rec_user = str(s.get(uk) or "").strip()
            if rec_user and cur_user and rec_user != cur_user:
                return False, "回执归属微信号不匹配", True
        rec_dir = str(s.get("direction") or "").strip().lower()
        if rec_dir and rec_dir != "outgoing":
            return False, "回执消息方向非发出（%s）" % rec_dir, True
        rec_dest = str(s.get("destination") or "").strip()
        rec_thread = str(s.get("threadId") or "").strip()
        exp_chat = str(expected_chat or "").strip()
        if exp_chat:
            if rec_dest and rec_dest != exp_chat:
                return False, "回执目标会话不匹配（期望 %s，实际 %s）" % (exp_chat, rec_dest), True
            if rec_thread and rec_thread != exp_chat:
                return False, "回执会话线程不匹配（期望 %s，实际 %s）" % (exp_chat, rec_thread), True
        server = str(s.get("serverId") or s.get("serverMessageId") or "").strip()
        if not is_real_server_id(server):
            return False, "尚未返回正式微信服务端消息 ID", False
        if expected_server_id and server != expected_server_id:
            return False, "回执服务端消息 ID 不匹配", True
        return True, "", False

    def _reconcile_pending_echo(self, chat: str, hub_id: str, server_id: str, kind: str,
                                body: str = "") -> Tuple[bool, bool]:
        """Reconcile pending uncertain sends against hub records.

        Returns (matched_own, inconclusive) independently of echo suppression so earlier hub_id display suppression
        NEVER removes the pending entry or aborts ledger convergence before the authoritative server_id arrives.
        """
        if self.foreign or not chat:
            return False, False
        now = time.time()
        with self._mu:
            entries = [e for e in self._pending.get(chat, []) if now - e.at < PENDING_KEEP]
            self._pending[chat] = list(entries)  # snapshot: a settle never mutates our iteration
            going = dict(self._inflight.get(chat, {}))
        matched_any = False
        inconclusive = False
        cur_user = str(self.me or self.expect or "").strip()
        cur_slot = str(self.account or "").strip()
        has_real_echo_server = is_real_server_id(server_id)
        for entry in entries:
            if not _send_kind_can_match(entry.kind, kind):
                continue  # only a known wire kind can rule out a pending echo without querying its key
            if entry in going and not self._text_can_match(going[entry], body):
                continue  # being sent right now, and other words: the user's own line beside it
            s = None
            for key in (entry.key, entry.key + "-no-at"):  # the send itself, or its answer again without an @
                try:
                    s = self._get("/sends/by-idempotency-key?" + urllib.parse.urlencode({"key": key}), timeout=10)
                    break
                except HubError as e:
                    if e.status != 404:
                        return matched_any, True
                except HubDown:
                    return matched_any, True
            if s is None:
                if entry in going:
                    inconclusive = True  # being handed over right now, with these words: it may be this one
                continue  # never made: not this message
            if not isinstance(s, dict):
                return matched_any, True
            ids = (str(s.get("localMessageId") or ""), str(s.get("serverId") or s.get("serverMessageId") or ""))
            state = str(s.get("state") or "")
            if (hub_id and hub_id == ids[0]) or (has_real_echo_server and server_id == ids[1]):
                proof_ok, _, hard_bad = self._valid_send_proof(
                    s, expected_chat=chat, expected_server_id=(server_id if has_real_echo_server else "")
                )
                if hard_bad:
                    # Mismatched account/chat/direction receipt MUST NEVER confirm or settle this pending send.
                    continue
                # Echo suppression: recognize our own send on same account/chat so it never self-triggers /agent.
                self._keep_own(hub_id, server_id if has_real_echo_server else "")
                matched_any = True
                # Delivery proof & pending settlement: ONLY when THIS echo carries a real authoritative server_id
                # matching the verified receipt may we bind client_id for write_journal convergence AND remove pending.
                # An early echo carrying only a synthetic/local hub_id MUST keep the pending entry intact!
                if proof_ok and has_real_echo_server and server_id == ids[1]:
                    cid = _client_id_from_key(entry.key)
                    if cid:
                        with self._mu:
                            self._confirmed_client_by_server[server_id] = (cur_user, cur_slot, chat, cid)
                    self._settle(chat, entry)
                return True, False
            if state in ("failed", "cancelled", "unsupported"):
                self._settle(chat, entry)  # never went out: no message of it will come
            elif not any(ids) or (entry in going and not ((hub_id and ids[0]) or (has_real_echo_server and ids[1]))):
                # went out or may be going out and the hub cannot say which message it is (or, of one being sent with
                # these words, says it by the id this one does not have yet): keep safe side
                inconclusive = True
        return matched_any, inconclusive

    def _own(self, chat: str, hub_id: str, server_id: str, *, kind: str = "", body: str = "") -> bool:
        """An outgoing message is ours: separated echo suppression vs. ledger reconciliation.

        Even when hub_id/server_id is already suppressed for display, pending sends are STILL reconciled so an
        earlier hub_id echo never interrupts write_journal convergence when the real server_id arrives.
        """
        already_known = self._known_id(hub_id, server_id)
        needs_reconcile = True
        if is_real_server_id(server_id):
            with self._mu:
                has_pending = bool(self._pending.get(chat))
                already_bound = server_id in self._confirmed_client_by_server
            needs_reconcile = has_pending and not already_bound
        else:
            with self._mu:
                needs_reconcile = bool(self._pending.get(chat))
        matched, inconclusive = (
            self._reconcile_pending_echo(chat, hub_id, server_id, kind, body) if needs_reconcile else (False, False)
        )
        if already_known or matched or inconclusive:
            return True
        # a receipt may have landed while the records were read: its ids say last
        return self._known_id(hub_id, server_id)

    @contextlib.contextmanager
    def _track_send(self, chat: str, key: str, kind: str, plain_text: str = "") -> Iterator[_PendingSend]:
        entry = _PendingSend(time.time(), key, kind)
        with self._sent:
            self._inflight.setdefault(chat, {})[entry] = plain_text
            # The echo may come before the send's answer, or as an outgoing live message.
            self._pending.setdefault(chat, []).append(entry)
        try:
            yield entry
        except SendRejected:
            self._settle(chat, entry, tell=False)  # the caller stopped it before submission
            raise
        finally:
            with self._sent:
                inflight = self._inflight[chat]
                del inflight[entry]
                if not inflight:
                    del self._inflight[chat]
                self._sent.notify_all()

    @staticmethod
    def _text_can_match(sent: str, body: str) -> bool:
        # A partial body or a transformed (quoted or @-mentioned) send is ambiguous.
        return not (body and sent) or sent.startswith(body) or body.startswith(sent)

    def _wait_sends(self, chat: str, kind: str, body: str, stop: Optional[threading.Event]) -> bool:
        """Wait for sends that could be this echo; True if a possible match is still in flight."""
        def could_match(entry: _PendingSend, text: str) -> bool:
            return _send_kind_can_match(entry.kind, kind) and self._text_can_match(text, body)

        deadline = time.monotonic() + OWN_WAIT
        with self._sent:
            while any(could_match(entry, text) for entry, text in self._inflight.get(chat, {}).items()):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self._alive or (stop is not None and stop.is_set()):
                    return True
                self._sent.wait(min(remaining, 0.5))
        return False

    def _hub_id_of(self, chat: str, server_id: str) -> str:
        """The hub's id of a message known here by WeChat's id only (kept before the hub, or before its echo): its
        chat's latest 600 messages looked through."""
        cursor = ""
        for _ in range(3):
            q = {"limit": 200}
            if cursor:
                q["cursor"] = cursor
            try:
                got = self._get("/threads/%s/messages?%s" % (seg(chat), urllib.parse.urlencode(q)), timeout=15)
            except (HubError, HubDown):
                return ""
            for m in (got.get("items") if isinstance(got, dict) else None) or []:
                if isinstance(m, dict) and str(m.get("serverId") or "") == server_id:
                    return str(m.get("id") or "")
            cursor = str(got.get("nextCursor") or "") if isinstance(got, dict) else ""
            if not cursor:
                return ""
        return ""

    def _remarked(self, user_id: str) -> bool:
        """The user may have a private remark for this account. Only a saved contact read without one counts as
        none: a former contact still in a group keeps its remark on the hub while its contact row is not given."""
        if not user_id:
            return True
        try:
            c = self._get("/contacts/" + seg(user_id), timeout=10)
        except (HubError, HubDown):
            return True
        return not (isinstance(c, dict) and c.get("id") and not str(c.get("remark") or "").strip())

    def _op_send(self, timeout: float, chat: str = "", text: str = "", key: str = "", mentions: Any = None,
                 quote: Any = None, before_send: Optional[Callable[[], None]] = None, **_: Any) -> dict:
        body: Dict[str, Any] = {"kind": "text", "threadId": chat, "text": text}
        ids = [str(m.get("id")) for m in mentions or [] if isinstance(m, dict) and m.get("id")]
        if ids and chat.endswith("@chatroom"):  # the hub @s in ordinary groups only (WeCom ones get the plain text)
            body["mentions"] = {"userIds": list(dict.fromkeys(ids))}
        if isinstance(quote, dict) and quote.get("server_id"):
            server = str(quote["server_id"])
            hub_id = str(quote.get("hub_id") or "") or self._hub_id_of(chat, server)
            who = str(quote.get("sender") or "")
            if quote.get("envelope") or (is_group(chat) and not chat.endswith("@chatroom")):
                # a WeCom group: AgentWechat names the card by the line's own sender (the group), not the one checked
                hub_id = ""
            if hub_id and (quote.get("outgoing") or not self._remarked(who)):
                body["quote"] = {"messageId": hub_id, "serverId": server}
            # AgentWechat names the quoted sender by the user's private remark for them when there is one (its quote
            # card carries that name to the group, or to the person): such a reply goes without the quote
        plain = text.strip().replace("\r\n", "\n") if "mentions" not in body and "quote" not in body else ""
        with self._track_send(chat, key, "text", plain) as entry:
            r = self._send(body, key, min(timeout, SEND_WAIT), before_send=before_send)
            if r.get("status") == "sent":
                self._receipt(chat, entry, str(r.get("hub_id") or ""), str(r.get("message_id") or ""))
            elif r.get("status") == "rejected":
                self._settle(chat, entry, tell=False)  # surely not sent
            r["quoted"] = "quote" in body
            r["mentioned"] = "mentions" in body
            return r

    def _op_send_image(self, timeout: float, chat: str = "", path: str = "", key: str = "", **_: Any) -> dict:
        """A picture into chat: staged on the hub (/uploads), then sent as an image under key, followed to its end like
        a text. Its echo is told by its ids (WeChat's, from the send's answer), or by its key while those are not
        known."""
        try:
            with open(path, "rb") as f:
                data = f.read(IMAGE_MOST + 1)
        except OSError as e:
            return {"status": "rejected", "message": "读不了要发的图片（%s）" % (e.strerror or type(e).__name__)}
        mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg" if data.startswith(b"\xff\xd8\xff") else ""
        if not data or len(data) > IMAGE_MOST or not mime:
            return {"status": "rejected", "message": "只能发 10 MB 以内的 PNG 或 JPG 图片"}

        def stage(body: dict, verified_wake_gen: Optional[int] = None) -> Optional[dict]:
            gate = (lambda: self._assert_wake_gen(int(verified_wake_gen))) if verified_wake_gen is not None else None
            try:
                if gate is not None:
                    gate()
                if gate is not None and isinstance(getattr(self.client, "_gate_tls", None), threading.local):
                    with self.client.write_gate(gate):
                        up = self.client.upload(self._path("/uploads"), os.path.basename(path), data, mime,
                                                timeout=min(timeout, 60.0))
                else:
                    up = self.client.upload(self._path("/uploads"), os.path.basename(path), data, mime,
                                            timeout=min(timeout, 60.0))
            except _WakeStale as e:
                return {"status": "rejected", "message": str(e)}
            except _Closed:
                return {"status": "rejected", "message": "已退出登录，没有发送"}
            except HubDown:
                return {"status": "rejected", "message": "图片没传到 AgentWechat，没有发送"}
            except HubError as e:
                if e.code in ("auth_required", "profile_keys_missing"):
                    return {"status": "rejected", "message": SIGNED_OUT}
                return {"status": "rejected", "message": "AgentWechat 没收下这张图片：%s" % e.code}
            sid = str(up.get("id") or "") if isinstance(up, dict) else ""
            if not sid:
                return {"status": "rejected", "message": "AgentWechat 没给出上传的编号，没有发送"}
            body["sourceId"] = sid
            return None

        with self._track_send(chat, key, "image") as entry:
            body = {"threadId": chat, "kind": "image", "imageQuality": "original"}
            r = self._send(body, key, min(timeout, IMAGE_WAIT), before=stage)
            if r.get("status") == "sent":
                self._receipt(chat, entry, str(r.get("hub_id") or ""), str(r.get("message_id") or ""))
            elif r.get("status") == "rejected":
                self._settle(chat, entry, tell=False)  # surely not sent
            return r

    def _send(self, body: dict, key: str, wait: float,
              before: Optional[Callable[..., Optional[dict]]] = None,
              before_send: Optional[Callable[[], None]] = None) -> dict:
        refused_pre, _, wake_gen = self._preflight_write_with_gen(timeout=10.0)
        if refused_pre is not None:
            return {"status": "rejected", "message": refused_pre}
        if before is not None:
            try:
                refused = before(body, wake_gen)
            except TypeError:
                refused = before(body)  # what the send needs first (a picture's upload): nothing is sent when it fails
            if refused is not None:
                return refused
            # Re-verify account, slot, upstream online, and latest wake generation AFTER staging/uploading
            # and immediately before committing POST /sends.
            refused_post_stage, _, wake_gen = self._preflight_write_with_gen(timeout=10.0)
            if refused_post_stage is not None:
                return {"status": "rejected", "message": refused_post_stage}
        expected_chat = str(body.get("threadId") or "")
        try:
            try:
                s = self._post("/sends", body, headers={"Idempotency-Key": key}, verified_wake_gen=wake_gen,
                               before_send=before_send)
            except HubError as e:
                # ALWAYS classify HTTP transport/status certainty FIRST: HTTP 408 / 429 / 499 / 5xx are UNCERTAIN
                # and MUST NEVER trigger degraded retries (e.g. -no-at), even if the body carries a whitelisted code.
                if (e.status not in DEFINITE_REJECT_STATUSES
                        or e.code != "mention_member_unavailable"
                        or "mentions" not in body):
                    raise
                # Re-verify before degraded retry without @-mentions (only on definite non-timeout 4xx refusal).
                refused_retry, _, retry_wake_gen = self._preflight_write_with_gen(timeout=10.0)
                if refused_retry is not None:
                    return {"status": "rejected", "message": refused_retry}
                # refused before any intent was made: the same answer without the @, under a key of its own
                body.pop("mentions", None)
                key = key + "-no-at"
                s = self._post("/sends", body, headers={"Idempotency-Key": key}, verified_wake_gen=retry_wake_gen,
                               before_send=before_send)
        except _WakeStale as e:
            return {"status": "rejected", "message": str(e)}
        except _Closed:
            return {"status": "rejected", "message": "已退出登录，没有发送"}
        except HubError as e:
            # Classify uncertain HTTP statuses (408 timeout, 429, 499, 5xx) BEFORE checking error codes.
            if e.status not in DEFINITE_REJECT_STATUSES:
                try:
                    s = self._get("/sends/by-idempotency-key?" + urllib.parse.urlencode({"key": key}), timeout=10)
                except (HubError, HubDown):
                    return {
                        "status": "unknown",
                        "http_status": e.status,
                        "code": "HUB_5XX" if e.status >= 500 else ("HTTP_%d" % e.status),
                        "message": "AgentWechat 响应超时或状态未知（HTTP %d %s），发送结果不确定" % (e.status, e.code),
                    }
            elif e.code in ("auth_required", "profile_keys_missing"):
                return {"status": "rejected", "http_status": e.status, "message": SIGNED_OUT}
            else:
                return {"status": "rejected", "http_status": e.status, "message": "AgentWechat 没有接受：%s" % e.code}
        except HubDown:
            # the answer was lost: the send is looked up by its key (never made again), once the hub had the time
            # to finish taking it
            time.sleep(2.0)
            try:
                s = self._get("/sends/by-idempotency-key?" + urllib.parse.urlencode({"key": key}), timeout=10)
            except HubError:
                # not found (yet) is not "not sent": the request may still be on its way in; never sent again
                return {"status": "unknown", "code": "HUB_UNREACHABLE", "message": "连不上 AgentWechat，发送结果不确定"}
            except HubDown:
                return {"status": "unknown", "code": "HUB_UNREACHABLE", "message": "连不上 AgentWechat，发送结果不确定"}
        deadline = time.monotonic() + wait
        poll_delay = 0.1
        while True:
            state = str(s.get("state") or "") if isinstance(s, dict) else ""
            if state in ("failed", "cancelled", "unsupported"):
                why = s.get("errorCode") or s.get("reason") or state
                return {"status": "rejected", "message": "微信没有接受这条消息（%s）" % why}
            if state == "needs_review":
                why = s.get("errorCode") or s.get("reason") or ""
                return {"status": "unknown", "code": "NEEDS_REVIEW", "message": "AgentWechat 说结果要核对（%s）" % why}
            if state == "accepted":
                proof_ok, proof_why, hard_bad = self._valid_send_proof(s, expected_chat=expected_chat)
                if hard_bad:
                    return {
                        "status": "unknown",
                        "code": "RECEIPT_MISMATCH",
                        "message": "AgentWechat 返回的回执校验不通过（%s），保持结果不确定" % proof_why,
                    }
                if proof_ok:
                    server = str(s.get("serverId") or s.get("serverMessageId") or "").strip()
                    hub_id = str(s.get("localMessageId") or "")
                    return {"status": "sent", "message_id": server,
                            "created_at": seconds(s.get("createdAt")) or int(time.time()), "hub_id": hub_id}
                if time.monotonic() >= deadline:
                    return {"status": "unknown", "code": "MISSING_SERVER_ID",
                            "message": "AgentWechat 已受理但尚未返回正式微信消息 ID，结果不确定"}
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (isinstance(s, dict) and s.get("id")):
                return {"status": "unknown", "code": "HUB_TIMEOUT", "message": "AgentWechat %d 秒没有确认" % int(wait)}
            time.sleep(min(poll_delay, remaining))
            poll_delay = 0.5
            if time.monotonic() >= deadline:
                continue  # keep the current receipt so an accepted send without an ID gets the right diagnostic
            try:
                s = self._get("/sends/" + seg(s["id"]), timeout=10)
            except (HubError, HubDown) as e:
                if not self._alive or (isinstance(e, HubError) and (
                        e.status in (401, 403) or e.code in ("auth_required", "profile_keys_missing"))):
                    return {"status": "unknown", "code": "HUB_POLL_UNAVAILABLE",
                            "http_status": e.status if isinstance(e, HubError) else 0,
                            "message": "AgentWechat 暂时无法查单，发送结果不确定"}
                log.info("a send's state could not be read now: %s", e)

    def _op_recall(self, timeout: float, hub_id: str, server_id: str, chat: str = "") -> dict:
        refused_pre, pre_down, wake_gen = self._preflight_write_with_gen(timeout=min(timeout, 5.0))
        if refused_pre is not None:
            if pre_down:
                raise NativeGone(refused_pre)
            raise NativeError("config" if refused_pre == OTHER_ACCOUNT else "input", refused_pre)
        deadline = time.monotonic() + timeout
        if not hub_id and chat:
            # A send of a moment ago: among the chat's latest messages, looked up within the same budget.
            got = self._get("/threads/%s/messages?%s" % (seg(chat), urllib.parse.urlencode({"limit": 50})),
                            timeout=timeout)
            for m in (got.get("items") if isinstance(got, dict) else None) or []:
                if isinstance(m, dict) and str(m.get("serverId") or "") == server_id:
                    hub_id = str(m.get("id") or "")
                    break
            if not hub_id:
                raise NativeError("not_found", "AgentWechat 里还找不到这条消息")
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise NativeError("timeout", "AgentWechat 撤回确认超时")
            # Re-verify immediately before committing recall after lookup.
            refused_after, after_down, wake_gen = self._preflight_write_with_gen(timeout=min(timeout, 5.0))
            if refused_after is not None:
                if after_down:
                    raise NativeGone(refused_after)
                raise NativeError("config" if refused_after == OTHER_ACCOUNT else "input", refused_after)
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise NativeError("timeout", "AgentWechat 撤回确认超时")
        key = "om-recall-" + hashlib.sha256(hub_id.encode()).hexdigest()
        try:
            op = self._post("/messages/%s/recall" % seg(hub_id), {"serverId": server_id},
                            headers={"Idempotency-Key": key}, timeout=timeout, verified_wake_gen=wake_gen)
        except _WakeStale as e:
            raise NativeError("input", str(e))
        except _Closed:
            raise NativeGone("AgentWechat 的连接已关闭")
        op_id = op.get("id") if isinstance(op, dict) else None
        while op_id and isinstance(op, dict) and op.get("id") == op_id:
            state = op.get("state")
            if state == "succeeded":
                return {}
            if state in ("rejected", "failed", "cancelled", "expired", "needs_review"):
                result = op.get("result")
                rejected = state == "rejected" or (isinstance(result, dict) and result.get("remoteOutcome") == "rejected")
                kind = "input" if rejected else ("unknown" if state == "needs_review" else "failed")
                raise NativeError(kind, "AgentWechat 没能确认撤回（%s）" % state)
            if state not in ("queued", "running"):
                break
            time.sleep(max(0.0, min(0.25, deadline - time.monotonic())))
            left = deadline - time.monotonic()
            if left <= 0:
                raise NativeError("timeout", "AgentWechat 撤回确认超时")
            op = self._get("/operations/" + seg(op_id), timeout=left)
        raise NativeError("unknown", "AgentWechat 返回了无效的撤回操作")

    # ---------------------------------------------------------------- the live link

    def _op_listen(self, timeout: float, cursor: str = "", gen: int = 0, stuck: str = "", **_: Any) -> dict:
        kept = _stuck_doc(stuck)  # the backend's (a run before this one's): this link's own, if any, is newer
        li = _Listen()
        with self._mu:
            if not self._alive:
                raise NativeGone("AgentWechat 的连接已关闭")
            if self._stuck is None and kept is not None:
                self._stuck = kept
            old = self._listens.pop(gen, None)
            self._listens[gen] = li
        if old is not None:
            old.end()
        threading.Thread(target=self._listen, args=(gen, str(cursor or ""), li), name="matewechat-hub-listen",
                         daemon=True).start()
        return {}

    def _op_stop(self, timeout: float, gen: int = 0, **_: Any) -> dict:
        with self._mu:
            li = self._listens.pop(gen, None)
        if li is not None:
            li.end()
        return {}

    def _head(self, chats: int = 1) -> Tuple[int, List[dict]]:
        """The event log's cursor now, with the chats' first page read at that same moment (newest first).
        Re-baselines _cursor_head cleanly when the hub's event log resets."""
        got = self._get("/threads?limit=%d" % chats, timeout=30)
        head_raw = str((got or {}).get("asOfEventCursor") or "") if isinstance(got, dict) else ""
        items = [t for t in (got.get("items") if isinstance(got, dict) else None) or []
                 if isinstance(t, dict) and not t.get("deleted")]
        if head_raw.isdigit():
            val = int(head_raw)
            with self._mu:
                # Re-baseline directly to the authoritative server head (handles log resets without sticking high).
                self._cursor_head = val
            return val, items
        return 0, items

    def _stuck_load(self, gen: int, after: int) -> Tuple[str, int, Optional[dict]]:
        """The event kept as stuck, when it is still ahead of this listen's cursor (this hub account's): its cursor,
        failures in a row and the event; else nothing (it went through, or the cursor is another's), forgotten."""
        with self._mu:
            s = self._stuck
            if s is None:
                return "", 0, None
            acct, at, count, ev = s
            if acct == self.account and after >= 0 and at.isdigit() and int(at) > after:
                return at, count, ev
            self._stuck = None
        self._emit(gen, {"event": "stuck", "stuck": ""})
        return "", 0, None

    def _stuck_keep(self, gen: int, stop: threading.Event, at: str, count: int, ev: Optional[dict]) -> None:
        """The listen's stuck event now (at "" when none): for the next listen of this link, and for the backend."""
        with self._mu:
            if stop.is_set():
                return  # a listen that ended: the one after it keeps its own
            self._stuck = (self.account, at, count, ev) if at and ev is not None else None
            doc = json.dumps({"account": self.account, "at": at, "count": count, "event": ev},
                             ensure_ascii=False, separators=(",", ":")) if self._stuck is not None else ""
        self._emit(gen, {"event": "stuck", "stuck": doc})

    def cursor_of(self, saved: str) -> int:
        """A cursor saved here ("<hub account>:<n>"): its n when it is this hub account's, else -1 (none; 0 is the
        start of an empty log, a cursor like any other)."""
        acct, _, n = (saved or "").rpartition(":")
        return int(n) if acct == self.account and n.isdigit() else -1

    def _listen(self, gen: int, saved: str, li: _Listen) -> None:
        """The log, from the kept cursor. Live is what the hub committed after the stream this event came on was taken
        (its createdAt against that moment, one clock on this computer): what it kept meanwhile is caught up, history
        only, as the program's first sync after a reconnect is.

        An event that fails each time it is read (the hub answers the read of its message with an error of its own,
        not a refusal of the token or the sign-in; or handling it fails unexpectedly) keeps the cursor before it: it is
        never skipped, since what comes after it may be a recall, a newer state of the same message, or a request that
        would then be read as if nothing were missing. After STUCK_AFTER failures in a row the link says so (STUCK,
        which the core's status and link alert carry) and the log says which cursor; once it goes through, so does
        the log."""
        stop = li.stop
        after = self.cursor_of(saved)
        with self._mu:
            if after >= 0:
                self._cursor_current = after
        backoff = 1.0
        caught_up = -1e9
        # the event that failed the last time it was read, how many times in a row, and that event itself (handled
        # again by itself should the log drop it): kept by the link, so a listen made again goes on with it
        stuck_at, stuck, stuck_ev = self._stuck_load(gen, after)
        while not stop.is_set() and self._alive:
            reason = "连接断开，正在重连"
            handling = failed_on = ""  # the event being handled now; the one this round failed on
            handling_ev: Optional[dict] = None
            try:
                ok_wake, wake_why = self.verify_after_wake(require_online=False)
                if not ok_wake:
                    if wake_why == OTHER_ACCOUNT:
                        raise _OtherAccount()
                    if wake_why == SIGNED_OUT:
                        raise _SignedOut()
                    raise HubDown(wake_why)
                self._check_account()
                head, _ = self._head()
                if after < 0 or after > head:
                    # none yet, or from another log (a new hub, a log started over): re-baseline cursor metrics
                    # cleanly and catch up recent chats as history.
                    if stuck_ev is not None:
                        handling, handling_ev = stuck_at, stuck_ev
                        signal = self._on_event(gen, stuck_ev, stop, replay=True)
                        handling, handling_ev = "", None
                        if signal != "account_conflict":
                            log.warning("the event at cursor %s went through by itself after %d failures in a row "
                                        "(the log is another one now)", stuck_at, stuck)
                        stuck_at, stuck, stuck_ev = "", 0, None
                        self._stuck_keep(gen, stop, "", 0, None)
                        if signal == "account_conflict":
                            self._check_account()
                    after = self._catch_up(gen, stop)
                    with self._mu:
                        # Record head & emitted cursor only; persisted _cursor_current advances strictly on ack_cursor().
                        self._cursor_head = after
                        self._cursor_emitted = after
                        if self._cursor_current > after:
                            self._cursor_current = -1
                        self._cursor_expired = False
                    self._emit(gen, {"event": "cursor", "cursor": "%s:%d" % (self.account, after)})
                began = time.monotonic()
                taken = float("inf")  # when this stream was taken (wall clock): nothing is live before it is
                soft_down_at: Optional[float] = None  # bridge-side link alert timer only (separate from upstream state!)
                upstream_soft_down = False  # independent upstream WeChat unavailability flag (never cleared by KEEPALIVE)
                disconnected = False
                path = self._path("/events/stream?after=%d" % after)
                for eid, data in self.client.events(path, stop, li.hold, keepalives=True):
                    if stop.is_set():
                        return
                    if eid == OPEN:
                        began = time.monotonic()
                        taken = time.time()
                        self.wake.record_stream_activity()
                        with self._mu:
                            self._stream_open = True
                            self._local_state = "connected"
                            self._last_event_at = taken
                            self._streams_opened += 1
                            if self._streams_opened > 1:
                                self._sse_reconnects += 1
                        self._emit(gen, {"event": "link", "up": True})
                        continue
                    if self.wake.observe() is not None or self.wake.needs_verification():
                        ok_w, wake_w = self.verify_after_wake(force=True, require_online=False)
                        if not ok_w:
                            if wake_w == OTHER_ACCOUNT:
                                raise _OtherAccount()
                            if wake_w == SIGNED_OUT:
                                raise _SignedOut()
                            raise HubDown(wake_w)
                        backoff = 1.0  # …and the stream goes on: a new one would take what came meanwhile for history
                    self.wake.record_stream_activity()
                    if time.monotonic() - began > 60:
                        backoff = 1.0  # a stable local stream, even without any WeChat messages
                    if eid == KEEPALIVE:
                        # SSE keepalive proves ONLY the OpenMate<->Bridge link is alive:
                        # NEVER alter _upstream_state or clear upstream_soft_down from a keepalive!
                        with self._mu:
                            self._last_event_at = time.time()
                        if (soft_down_at is not None and not self.foreign
                                and time.monotonic() - soft_down_at >= SOFT_DOWN_RETRY):
                            soft_down_at = None
                            self._emit(gen, {"event": "link", "up": True})
                        continue
                    now_ev = time.time()
                    with self._mu:
                        self._last_event_at = now_ev
                        self._last_data_event_at = now_ev
                    try:
                        ev = json.loads(data)
                    except ValueError:
                        continue
                    cur = str(ev.get("cursor") or eid or "") if isinstance(ev, dict) else ""
                    if not cur.isdigit():
                        continue
                    handling, handling_ev = cur, ev
                    # committed before this stream was taken: kept while not listening, history only
                    replay = stamp(ev.get("createdAt")) < taken - TAKEN_SLACK
                    signal = self._on_event(gen, ev, stop, replay=replay)
                    if signal == "disconnected":
                        disconnected = True
                        soft_down_at = None
                        upstream_soft_down = False
                        with self._mu:
                            self._upstream_state = "disconnected"
                        self._emit(gen, {"event": "link", "up": False, "why": "AgentWechat 断开了与微信的连接"})
                    elif signal == "connection_unavailable" and not disconnected:
                        upstream_soft_down = True
                        with self._mu:
                            self._upstream_state = "connection_unavailable"
                        if soft_down_at is None:
                            self._emit(gen, {"event": "link", "up": False, "why": "AgentWechat 暂时连不上微信，正在重连"})
                        soft_down_at = time.monotonic()
                    elif not self.foreign and disconnected and signal == "push_connected":
                        disconnected = False
                        soft_down_at = None
                        upstream_soft_down = False
                        with self._mu:
                            self._upstream_state = "online"
                        self._emit(gen, {"event": "link", "up": True})
                    elif not self.foreign and not disconnected and signal in ("activity", "push_connected"):
                        emit_link_up = soft_down_at is not None
                        soft_down_at = None
                        if upstream_soft_down or signal == "push_connected":
                            upstream_soft_down = False
                            with self._mu:
                                self._upstream_state = "online"
                        else:
                            with self._mu:
                                if self._upstream_state in ("unknown", "reconnecting", "connection_unavailable"):
                                    self._upstream_state = "online"
                        if emit_link_up:
                            self._emit(gen, {"event": "link", "up": True})
                    after = int(cur)
                    with self._mu:
                        # Record emitted cursor & server head only; persisted _cursor_current advances on ack_cursor().
                        self._cursor_emitted = after
                        if after > self._cursor_head:
                            self._cursor_head = after
                        self._cursor_expired = False
                    self._emit(gen, {"event": "cursor", "cursor": "%s:%d" % (self.account, after)})
                    handling, handling_ev = "", None
                    if stuck_at and after >= int(stuck_at):
                        if stuck >= STUCK_AFTER:
                            log.warning("the event at cursor %s went through after %d failures in a row", stuck_at, stuck)
                        stuck_at, stuck, stuck_ev = "", 0, None
                        self._stuck_keep(gen, stop, "", 0, None)
                    if signal == "signed_out":
                        over = self._signed_out_before() if replay else None
                        if over is None:
                            raise _SignedOut()  # after its cursor: a reconnect never reads this event again
                        if over and (disconnected or soft_down_at is not None or upstream_soft_down) and not self.foreign:
                            # the disconnect read before it was that same sign-out's (the log kept both while
                            # nothing listened): signed in again since and connected, as the account says now
                            emit_link_up = disconnected or soft_down_at is not None
                            disconnected = False
                            soft_down_at = None
                            upstream_soft_down = False
                            with self._mu:
                                self._upstream_state = "online"
                            log.info("a disconnect from before this stream was that sign-out's: the link is up")
                            if emit_link_up:
                                self._emit(gen, {"event": "link", "up": True})
                    if signal == "account_conflict":
                        # A rejected frame is consumed even if the identity query fails: reconnect past it.
                        self._check_account()
            except _SignedOut:
                reason = SIGNED_OUT
            except _OtherAccount:
                reason = OTHER_ACCOUNT
            except HubError as e:
                if e.code == "event_cursor_expired":
                    with self._mu:
                        self._cursor_expired = True
                        self._cursor_expired_count += 1
                if e.code == "event_cursor_expired" and time.monotonic() - caught_up > CATCH_UP_EVERY:
                    caught_up = time.monotonic()  # once a minute at most: a log that keeps expiring backs off
                    log.warning("AgentWechat no longer has events after %s: catching up from the chat list", after)
                    try:
                        if stuck_ev is not None:
                            # the event that keeps failing is gone from the log: handled again by itself (as
                            # history) before the chat list's catch-up moves the cursor past it; failing still, the
                            # cursor stays before it (never skipped, as in the stream)
                            signal = self._on_event(gen, stuck_ev, stop, replay=True)
                            if signal != "account_conflict":
                                log.warning("the event at cursor %s went through by itself after %d failures in a row "
                                            "(the log no longer has it)", stuck_at, stuck)
                            stuck_at, stuck, stuck_ev = "", 0, None
                            self._stuck_keep(gen, stop, "", 0, None)
                            if signal == "account_conflict":
                                self._check_account()
                        ok_cw, why_cw = self.verify_after_wake(require_online=False)
                        if not ok_cw:
                            raise HubDown(why_cw)
                        after = self._catch_up(gen, stop)
                        with self._mu:
                            # Record head & emitted cursor only; persisted _cursor_current advances strictly on ack_cursor().
                            self._cursor_head = after
                            self._cursor_emitted = after
                            if self._cursor_current > after:
                                self._cursor_current = -1
                            self._cursor_expired = False
                        self._emit(gen, {"event": "cursor", "cursor": "%s:%d" % (self.account, after)})
                        continue
                    except _SignedOut:
                        reason = SIGNED_OUT
                    except _OtherAccount:
                        reason = OTHER_ACCOUNT
                    except (HubError, HubDown) as e2:
                        reason = "补读漏掉的消息时出错：%s" % e2
                        failed_on = stuck_at  # still the event that keeps failing (when one does)
                    except Exception:
                        if stuck_ev is None:
                            raise
                        log.exception("the event the AgentWechat log dropped failed again")
                        failed_on = stuck_at
                elif e.status in (401, 403):
                    reason = self._refusal(e)
                elif e.code in ("auth_required", "profile_keys_missing"):
                    reason = SIGNED_OUT
                elif e.code == "event_cursor_expired" and stuck >= STUCK_AFTER:
                    reason = STUCK  # the catch-up's next turn is not yet: still the event that keeps failing
                else:
                    reason = "AgentWechat 出错了：%s" % e.code
                    failed_on = handling  # the hub answered an event's read with an error of its own
            except HubDown as e:
                reason = "连不上 AgentWechat（%s）" % e
            except Exception:
                log.exception("the AgentWechat stream failed")
                failed_on = handling  # handling an event failed unexpectedly: counted as one too
            if stop.is_set():
                return
            self.wake.record_stream_closed()
            with self._mu:
                self._stream_open = False
                if self._alive:
                    self._local_state = "reconnecting"
            if failed_on:
                if failed_on != stuck_at:
                    stuck, stuck_ev = 0, handling_ev
                stuck += 1
                stuck_at = failed_on
                self._stuck_keep(gen, stop, stuck_at, stuck, stuck_ev)
                if stuck >= STUCK_AFTER:
                    reason = STUCK
                    if stuck == STUCK_AFTER or stuck % STUCK_NOTE_EVERY == 0:
                        log.warning("the event at cursor %s failed %d times in a row: the cursor stays before it "
                                    "(never skipped)", stuck_at, stuck)
            if li.consume_kick():
                backoff = 1.0
                continue
            self._emit(gen, {"event": "link", "up": False, "why": reason})
            # signed out there: asked again every few seconds at most, so a sign-in there is seen soon (a request to
            # the hub on this computer each time); a hub that is down, another account or an error backs off as ever
            ceiling = SIGNED_OUT_POLL if reason == SIGNED_OUT else 60.0
            delay = min(backoff, ceiling)
            if li.wait(delay):
                backoff = 1.0
            else:
                backoff = min(delay * 2, ceiling)

    def _check_account(self) -> dict:
        """The hub's account is signed in as the one this extension serves (its answer): _SignedOut when it is not
        signed in (or its name cannot be read yet), _OtherAccount when another WeChat account is."""
        try:
            a = self._get("", timeout=10)
        except HubError as e:
            if e.code not in ("auth_required", "profile_keys_missing"):
                raise
            a = None
        if not isinstance(a, dict) or not a.get("authenticated"):
            with self._mu:
                self._upstream_state = "signed_out"
            raise _SignedOut()
        detail_slot = str(a.get("id") or "").strip()
        if not detail_slot or (self.account and detail_slot != self.account):
            raise HubError(409, "slot_mismatch")
        own = str(a.get("ownUsername") or "")
        if not own:
            with self._mu:
                self._upstream_state = "signed_out"
            raise _SignedOut()  # no name for the account yet: as restore takes it, never another account
        if self.expect and own != self.expect:
            self.foreign = True
            raise _OtherAccount()
        self.foreign = False
        self.me = own or self.me
        conn = a.get("connection")
        with self._mu:
            self._upstream_state = (
                "online" if is_upstream_online(conn) else (str(conn).strip() if isinstance(conn, str) and conn.strip() else "unknown")
            )
        return a

    def _signed_out_before(self) -> Optional[bool]:
        """A sign-out the log kept from before this stream was taken, read now: is it over? One sign-out on the hub
        writes several events (account.updated disconnected, then logged out, then account.connection) and the
        cursor stops after the first that says signed out, so after a sign-in the stream opens on the next; and an
        extension that was not listening at all reads every one of them. The account is asked again here: None when
        it is not signed in, or the hub cannot say (down, as for a sign-out read live); else the sign-out is over
        (the stream goes on), and True when the account says it is connected now (online, or it does not say: as a
        reconnect would take it), False when it says otherwise (reconnecting, disconnected); _OtherAccount when another
        account is signed in."""
        try:
            a = self._check_account()
        except _SignedOut:
            return None
        except (HubError, HubDown) as e:
            log.info("a sign-out from before this stream could not be checked: %s", getattr(e, "code", "") or "hub_down")
            return None
        log.info("a sign-out from before this stream was read again: signed in still, the stream goes on")
        conn = a.get("connection")
        # AgentWechat says online/connected (reconnecting, disconnected, or unknown are not online)
        return is_upstream_online(conn)

    def _on_event(self, gen: int, ev: dict, stop: threading.Event, replay: bool) -> str:
        """Handle one log event and return any signal it carries about the WeChat connection."""
        try:
            return self._dispatch_event(gen, ev, stop, replay)
        except _ForeignMessage:
            log.warning("skipping a message event at cursor %s because its account conflicts with the binding",
                        ev.get("cursor") or "unknown")
            return "account_conflict"

    def _dispatch_event(self, gen: int, ev: dict, stop: threading.Event, replay: bool) -> str:
        kind = str(ev.get("kind") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if kind in ("message.committed", "message.recalled"):
            self._check_message_account(ev)
            self._check_message_account(data)
        if kind == "message.committed":
            origin = str(data.get("origin") or "")
            mid = str(data.get("messageId") or "")
            if not mid or origin == "profile_import":
                return ""
            activity = "activity" if origin in ("live", "local_send") else ""
            msg = self._message(mid)
            if msg is None:
                return activity
            if replay:
                origin = "catchup"  # kept while the extension was not listening: history, never acted on
            out = self.message_event(msg, origin, stop)
            if out is not None:
                self._emit(gen, out)
            return activity
        elif kind == "message.recalled":
            mid = str(data.get("messageId") or "")
            msg = self._message(mid) if mid else None
            out = self.message_event(msg, "catchup", stop) if msg is not None else None
            self._check_message_account(data)  # the account may have changed during the detail read
            recall_obj = msg.get("recall") if (isinstance(msg, dict) and isinstance(msg.get("recall"), dict)) else {}
            notice = str(data.get("replacementText") or recall_obj.get("replacementText") or "[撤回了一条消息]")
            obs = seconds(data.get("observedAt")) or seconds(recall_obj.get("observedAt")) or seconds(ev.get("createdAt")) or int(time.time())
            if out is None and data.get("serverId") and data.get("threadId"):
                # the hub had not kept it: known here by WeChat's id, plus hub_id/local_id when present
                out = {"event": "message", "origin": "catchup", "id": str(data["serverId"]),
                       "chat": str(data["threadId"]), "group": is_group(str(data["threadId"])),
                       "sender": "", "mine": False, "at": obs}
                if mid:
                    out["hub_id"] = mid
                    out["local_id"] = mid
            elif out is None and mid and data.get("threadId"):
                out = {"event": "message", "origin": "catchup",
                       "id": "hub-" + hashlib.sha256(mid.encode()).hexdigest()[:32],
                       "hub_id": mid, "local_id": mid, "chat": str(data["threadId"]),
                       "group": is_group(str(data["threadId"])),
                       "sender": "", "mine": False, "at": obs}
            if out is not None and mid and not out.get("hub_id"):
                out["hub_id"] = mid
                out["local_id"] = mid
            if out is not None:
                # NEVER allow a stale message snapshot from GET /messages/{id} to leak original text, content,
                # quote fields, or media through a recall event.
                out.pop("media", None)
                out.pop("client_id", None)
                out.update({
                    "type": "SYSTEM",
                    "text": notice,
                    "quotable": False,
                    "content": "",
                    "parent": "",
                    "quoted_sender": "",
                    "quoted_text": "",
                    "at_me": False,
                    "at_all": False,
                    "update": True,
                    "recalled": True,
                    "recalled_at": obs,
                    "_raw_frame": {"source": "hub_recall", "data": dict(data)},
                })
                self._emit(gen, out)
        elif kind == "thread.read-state":
            # read on the phone (remote_read, or entering / leaving the chat there) or in the desktop app
            tid = str(data.get("threadId") or "")
            through = data.get("throughTime")
            at = int(through) if isinstance(through, (int, float)) and through > 0 else seconds(ev.get("createdAt"))
            if tid and at:
                self._emit(gen, {"event": "read", "chat": tid, "at": at})
        elif kind in ("contacts.updated", "contact.updated"):
            self._emit(gen, {"event": "contacts"})
        elif kind == "group.updated":
            gid = str(data.get("groupId") or "")
            if is_group(gid):
                try:
                    g = self._get("/groups/" + seg(gid))
                    if isinstance(g, dict) and g.get("isInGroup") is False:
                        self._emit(gen, {"event": "removed", "id": gid, "origin": "live"})
                        return ""
                except HubError:
                    pass
            self._emit(gen, {"event": "contacts"})
        elif kind == "operation.updated":
            if data.get("kind") == "metadata" and data.get("state") == "succeeded":
                self._emit(gen, {"event": "contacts"})  # a catalog sync finished: the groups are read again
        elif kind == "account.updated":
            if str(data.get("authentication") or "") == "logged_out":
                return "signed_out"  # signed out there, or pushed out by another computer's sign-in
            if str(data.get("connection") or "") == "disconnected":
                return "disconnected"
        elif kind == "account.connection":
            st = str(data.get("state") or "")
            if st in ("auth_required", "logged_out") or data.get("authentication") == "logged_out":
                return "signed_out"
            if st == "connection_unavailable":
                return st
            if st:
                return "activity"
        elif kind == "account.push":
            if data.get("state") == "connected":
                return "push_connected"
            if data.get("state") == "notified":
                return "activity"
        elif kind in ("sync.received", "sync.committed") or (kind == "send.updated" and data.get("state") == "accepted"):
            return "activity"
        return ""

    def _message(self, mid: str) -> Optional[dict]:
        for attempt in range(3):  # a passing error is tried again here: a reconnect would make it history
            try:
                msg = self._get("/messages/" + seg(mid))
                if isinstance(msg, dict):
                    # A deleted snapshot can still identify a foreign recall; check before using the fallback.
                    self._check_message_account(msg)
                    if not msg.get("deleted"):
                        return msg
                return None
            except HubError as e:
                if e.status in (404, 410):
                    return None  # gone already: nothing to keep
                if e.status < 500 or attempt == 2:
                    raise
            except HubDown:
                if attempt == 2 or not self._alive:
                    raise
            time.sleep(0.5)
        return None

    def _op_message_gone(self, timeout: float, hub_id: str, chat: str) -> dict:
        """Read once before a reply, with a shorter timeout than the event stream's reads."""
        msg = self._get("/messages/" + seg(hub_id), timeout=timeout)
        if not isinstance(msg, dict) or msg.get("id") != hub_id or msg.get("threadId") != chat:
            return {}
        if isinstance(msg.get("recall"), dict):
            return {"gone": True}
        return {} if msg.get("deleted") else {"gone": False}

    def _catch_up(self, gen: int, stop: threading.Event) -> int:
        """After a gap the event log no longer covers: the chats active since, read at one moment (the log's head
        then), each up to its last message at that moment, as history. Returns that head: what comes after it is
        read from the log, so nothing is both."""
        head, threads = self._head(CATCH_UP_CHATS)
        for t in threads:
            if stop.is_set():
                break
            tid = str(t.get("id") or "")
            last = t.get("lastMessage") if isinstance(t.get("lastMessage"), dict) else {}
            if not tid or not last.get("id"):
                continue
            try:
                got = self._get("/threads/%s/messages?limit=%d" % (seg(tid), CATCH_UP_EACH), timeout=30)
            except (HubError, HubDown) as e:  # a chat too big to page, or slow: the others go on
                log.info("a chat was not caught up: %s", getattr(e, "code", e))
                continue
            items = [m for m in (got.get("items") if isinstance(got, dict) else None) or []
                     if isinstance(m, dict) and not m.get("deleted")]
            ids = [str(m.get("id") or "") for m in items]
            if last["id"] in ids:
                items = items[ids.index(last["id"]):]  # newest first: the ones after that moment are the log's
            else:  # pushed off the page by newer ones: those after the snapshot's last one are the log's
                until = seconds(last.get("createdAt"))
                items = [m for m in items if until and seconds(m.get("createdAt")) < until]
            for m in reversed(items):
                if stop.is_set():
                    break
                try:
                    out = self.message_event(m, "catchup", stop)
                except _ForeignMessage:
                    log.warning("skipping a catch-up message because its account conflicts with the binding")
                    self._check_account()
                    continue
                if out is not None:
                    self._emit(gen, out)
        return head

    # ---------------------------------------------------------------- messages

    def _check_message_account(self, frame: dict) -> None:
        user = str(self.expect or self.me or "").strip()
        slot = str(frame.get("accountId") or "").strip()
        claimed = [str(frame.get(k) or "").strip() for k in ("ownUsername", "accountUsername")]
        if frame.get("direction") == "outgoing":
            claimed.append(str(frame.get("senderId") or "").strip())
        if self.foreign or (slot and self.account and slot != self.account) or (
                user and any(value and value != user for value in claimed)):
            raise _ForeignMessage()

    def message_event(self, msg: dict, origin: str, stop: Optional[threading.Event] = None) -> Optional[dict]:
        """A hub message as the program's message event."""
        self._check_message_account(msg)
        hub_id = str(msg.get("id") or "")
        chat = str(msg.get("threadId") or "")
        if not hub_id or not chat:
            return None
        server = str(msg.get("serverId") or "")
        outgoing = msg.get("direction") == "outgoing"
        matched_client_id = ""
        if outgoing:
            wire, app = msg.get("type"), msg.get("appMessageType")
            if type(wire) is not int:
                kind = ""
            elif wire == 1 or (wire == 49 and type(app) is int and app == 57):
                kind = "text"
            elif wire == 3:
                kind = "image"
            elif wire == 49 and type(app) is int and app == 6:
                kind = "file"
            else:
                kind = ""
            body = _plain_echo_text(msg)
            if not self._known_id(hub_id, server):
                self._wait_sends(chat, kind, body, stop)
            if self._own(chat, hub_id, server, kind=kind, body=body):
                origin = "local_send"  # ours: history (the backend kept it when it sent it)
                matched_client_id = self._confirmed_client_id_of(chat, server)
            elif origin == "local_send":
                origin = "live"  # the user's own, typed in the desktop app (one typed on the phone is live already)
        ev = parse_hub_message(msg, me=self.me, origin=origin, file_media_fn=self._file_media)
        if ev is None:
            return None
        # A concurrent write preflight may have discovered a switch while the echo or media was being read.
        self._check_message_account(msg)
        if matched_client_id and is_real_server_id(server) and ev.get("id") == server:
            ev["client_id"] = matched_client_id
        ev["_raw_frame"] = {"source": "hub", "msg": msg}
        return ev

    def _file_media(self, hub_id: str, name: str) -> dict:
        media: Dict[str, Any] = {"kind": "file", "url": "hub:%s:original" % hub_id, "aes_key": "hub", "name": name,
                                 "hub": True}
        try:
            for a in self._assets(hub_id):
                if a.get("kind") == "file":
                    if a.get("filename"):
                        media["name"] = str(a["filename"])
                    size = a.get("advertisedByteLength") or a.get("byteLength")
                    if isinstance(size, int) and size > 0:
                        media["size"] = size
                    break
        except (HubError, HubDown) as e:
            log.info("a file message's details were not read: %s", e)
        return media


def parse_hub_message(
    msg: dict,
    *,
    me: str = "",
    origin: str = "live",
    file_media_fn: Optional[Callable[[str, str], dict]] = None,
) -> Optional[dict]:
    """Pure parser converting a raw AgentWechat message dict into OpenMate's normalized WeChat message event.

    Shared by live ingestion (HubLink.message_event) and local offline re-projection (reproject_messages).
    """
    if not isinstance(msg, dict):
        return None
    hub_id = str(msg.get("id") or "")
    chat = str(msg.get("threadId") or "")
    if not hub_id or not chat:
        return None
    server = str(msg.get("serverId") or "")
    outgoing = msg.get("direction") == "outgoing"
    body = str(msg.get("body") or "")
    group = is_group(chat)
    envelope = False
    sender = me if outgoing else str(msg.get("senderId") or ("" if group else chat))
    if group and not outgoing and sender in ("", chat):
        # a WeCom group's line the hub did not split ("<member id>:\n<text>"), as matewechat-native reads it
        who, nl, rest = body.partition(":\n")
        if nl and who and " " not in who and len(who) <= 128 and who != chat:
            sender, body, envelope = who, rest, True
        else:
            sender = ""  # never the group itself: someone in it, not known
    wire = msg.get("type") if isinstance(msg.get("type"), int) else 0
    app = msg.get("appMessageType") if isinstance(msg.get("appMessageType"), int) else 0
    link = msg.get("link") if isinstance(msg.get("link"), dict) else {}
    title = str(link.get("title") or "")
    m = msg.get("mentions") if isinstance(msg.get("mentions"), dict) else {}
    known = m.get("state") == "known"
    quote = msg.get("quote") if isinstance(msg.get("quote"), dict) else None
    parent = quoted_who = quoted_text = ""
    media: Optional[dict] = None

    def ref(quality: str) -> str:
        return "hub:%s:%s" % (hub_id, quality)

    if wire == 1:
        kind, text = "TEXT", body
    elif wire == 3:
        kind, text = "IMAGE", "[图片]"
        # the fetcher tries "mid" first, then "big", then "thumb": the original picture first here
        media = {"kind": "image", "mid": ref("original"), "big": ref("standard"), "thumb": ref("thumbnail"),
                 "aes_key": "hub", "hub": True}
    elif wire == 34:
        kind, text = "AUDIO", "[语音]"
        media = {"kind": "voice", "length": 1, "ref": hub_id, "hub": True}
    elif wire in (43, 62):
        kind, text = "VIDEO", "[视频]"
        if wire == 43:  # the hub keeps no copies of an old short video (62): a placeholder only
            media = {"kind": "video", "thumb": ref("thumbnail"), "url": ref("normal"), "aes_key": "hub",
                     "hub": True}
    elif wire == 42:
        kind, text = "CARD", ("[名片] %s" % strip_label(body, "[Shared contact]")) if body else "[名片]"
    elif wire == 47:
        kind, text = "STICKER", "[表情]"
    elif wire == 48:
        loc = msg.get("location") if isinstance(msg.get("location"), dict) else {}
        place = " ".join(str(loc.get(k) or "") for k in ("name", "address") if loc.get(k))
        kind, text = "CARD", ("[位置] %s" % place) if place else "[位置]"
    elif wire == 49 and app == 57:
        kind, text = "TEXT", body
    elif wire == 49 and app == 6:
        if callable(file_media_fn):
            media = file_media_fn(hub_id, title)
        else:
            media = {"kind": "file", "url": "hub:%s:original" % hub_id, "aes_key": "hub", "name": title, "hub": True}
        kind, text = "FILE", ("[文件] %s" % media["name"]).rstrip()
    elif wire == 49 and app == 19:
        # Preserve full forwarded chat record text so tool-layer spill-to-disk handles oversized records losslessly.
        raw_rec = strip_label(body, "[Chat History]")
        source_cut = any(
            bool(msg.get(k))
            for k in ("truncated", "is_truncated", "bodyTruncated", "body_truncated",
                      "content_truncated", "sourceTruncated", "source_truncated", "clipped")
        )
        if len(raw_rec) > RECORD_FULL_CHARS:
            raw_rec = raw_rec[:RECORD_FULL_CHARS] + "\n（注：单条合并转发超过 %d 字节上限，尾部已截断）" % RECORD_FULL_CHARS
        if source_cut:
            raw_rec = raw_rec + "\n（注：源合并转发数据本身已被上游截断，以上为上游提供的全部内容）"
        kind, text = "CARD", "[聊天记录] %s" % raw_rec
    elif wire == 49 and app in (33, 36):
        kind, text = "CARD", "[小程序] %s" % (title or body)
    elif wire == 49 and app == 53:
        kind, text = "CARD", group_note(body, msg.get("summary"))
    elif wire == 49:
        kind, text = "CARD", ("[链接] %s" % title) if title else (
            "[链接] %s" % strip_label(body, "[Link]") if body else "[卡片消息]")
    elif wire == 50:
        kind, text = "SYSTEM", "[通话]"
    elif wire == 10000:
        kind, text = "SYSTEM", body or "[系统消息]"
    elif wire == 10002:
        kind, text = "SYSTEM", "[撤回了一条消息]"
    else:
        kind, text = "SYSTEM", "[暂不支持的消息]"
    if quote is not None:
        parent = str(quote.get("serverId") or "")
        quoted_who = str(quote.get("senderName") or quote.get("senderId") or "")
        quoted_text = str(quote.get("embeddedText") or "")
    recalled = isinstance(msg.get("recall"), dict)
    recalled_at = 0
    if recalled:
        kind = "SYSTEM"
        text = str(msg["recall"].get("replacementText") or "[撤回了一条消息]")
        recalled_at = seconds(msg["recall"].get("observedAt")) or int(time.time())
        media = None
        parent = quoted_who = quoted_text = ""
    quotable = (not recalled) and wire == 1 and bool(server) and (outgoing or bool(sender))
    ev: Dict[str, Any] = {
        "event": "message", "origin": origin, "id": server or ("hub-" + hashlib.sha256(hub_id.encode()).hexdigest()[:32]),
        "hub_id": hub_id, "local_id": hub_id, "chat": chat,
        "group": group, "sender": sender, "mine": outgoing, "type": kind, "wire_type": wire, "text": text,
        "at": seconds(msg.get("createdAt")) or int(time.time()),
        "at_me": (not recalled) and (not outgoing) and known and bool(m.get("self")),
        "at_all": (not recalled) and (not outgoing) and known and bool(m.get("all")),
        "mentions_known": known, "parent": parent, "quoted_sender": quoted_who, "quoted_text": quoted_text,
        "quotable": quotable, "content": (body if (wire == 1 and not recalled) else ""), "msgsource": "",
    }
    if media is not None:
        ev["media"] = media
    if envelope:
        ev["envelope"] = True  # its sender read from the text: a quote of it would be named otherwise
    if recalled:
        ev["update"] = True  # kept already: its text and media go (wherever the recall was seen)
        ev["recalled"] = True
        ev["recalled_at"] = recalled_at
    return ev


STUCK = "AgentWechat 里有一条消息一直读不出来：停在这条等它恢复（不跳过，后面的消息也先等着）"
SIGNED_OUT = "AgentWechat 里的微信还没登录：在 AgentWechat 桌面端扫码登录后，这里会自动连上"
OTHER_ACCOUNT = ("AgentWechat 里登录的是另一个微信号：这里只服务原来那个号，换回原来的号会自动连上（要改用新号，"
                 "先在 Persona 里清掉这个扩展的数据）")
