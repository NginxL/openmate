"""Direct HTTP/1.1 + SSE client for the neutral OpenMate external IM protocol v1.

Pure Python 3.9+ standard library only (http.client + ssl + ipaddress + urllib.parse).

Security invariants:
- Plain http:// is allowed strictly for loopback hosts (127.0.0.1, localhost, ::1); remote hosts require https://.
- Environment proxies are never used (direct http.client connections).
- HTTP 3xx redirects are never followed (prevents Authorization header leakage).
- Strict response size caps: JSON <= 8 MiB, SSE line <= 2 MiB, media <= min(max_bytes, 25 MiB).
- Tokens are sent only in Authorization headers, never in URLs, logs, or error strings.
- Read-only client never escalates to a write token on HTTP 403 and blocks forbidden routes statically.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import ssl
import threading
import urllib.parse
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

JSON_MOST = 8 << 20        # 8 MiB max JSON response body
MEDIA_MOST = 25 << 20      # 25 MiB absolute media ceiling
FILE_UPLOAD_MOST = 30 << 20  # 30 MiB strict file upload ceiling
SSE_LINE_MOST = 2 << 20    # 2 MiB max single SSE line
STREAM_IDLE = 45.0         # > 2x 15s keepalive interval
EVENT_OPEN = "__open__"
EVENT_KEEPALIVE = "__keepalive__"

_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_TOKEN_RE = re.compile(r"^[\x21-\x7e]{1,512}$")
_SLOT_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_CLIENT_ID_RE = re.compile(r"^[0-9A-Za-z._:-]{1,128}$")
_FORBIDDEN_PATH_FRAGMENTS = ("/members/entities", "/auth/session")
_READONLY_POST_PATHS = frozenset(("/v1/search/messages",))
_PHASE_2C_WRITE_ROUTES = (
    ("POST", re.compile(r"^/v1/conversations/dm$")),
    ("POST", re.compile(r"^/v1/conversations/[^/?#]+/messages$")),
    ("POST", re.compile(r"^/v1/messages/[^/?#]+/replies$")),
    ("POST", re.compile(r"^/v1/uploads/images$")),
    ("POST", re.compile(r"^/v1/conversations/[^/?#]+/files$")),
    ("PATCH", re.compile(r"^/v1/messages/[^/?#]+$")),
    ("POST", re.compile(r"^/v1/messages/[^/?#]+/recall$")),
    ("POST", re.compile(r"^/v1/messages/[^/?#]+/reactions$")),
    ("DELETE", re.compile(r"^/v1/messages/[^/?#]+/reactions/[^/?#]+$")),
    ("POST", re.compile(r"^/v1/conversations/[^/?#]+/read-position$")),
)
_FILE_UPLOAD_PATH_RE = re.compile(r"^/v1/conversations/[^/?#]+/files$")


class BadSetting(Exception):
    """Invalid hub URL, token, or account slot configuration (message never contains the secret or raw URL)."""

    def __init__(self, what: str):
        super().__init__(what)
        self.what = what


class ExternalClientError(Exception):
    """Structured HTTP / protocol error returned by the external service."""

    def __init__(self, status: int, code: str, message: str = "", recoverable: bool = True):
        super().__init__(message or code)
        self.status = int(status)
        self.code = str(code or ("http_%d" % status))
        self.message = str(message or "")
        self.recoverable = bool(recoverable)


class ExternalDown(Exception):
    """Network, socket, framing, or unexpected response failure."""


def is_loopback(host: str) -> bool:
    h = (host or "").strip().lower()
    if h in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def quote_segment(value: Any) -> str:
    v = str(value or "").strip()
    if not v or len(v) > 256 or any(ord(c) < 0x20 or ord(c) == 0x7F for c in v):
        raise ExternalClientError(400, "REJECTED", "请求标识符格式不对", recoverable=False)
    return urllib.parse.quote(v, safe="")


class ExternalClient:
    """Thread-safe direct HTTP/1.1 + SSE client for protocol v1 read-only operations."""

    def __init__(
        self,
        url: str,
        read_token: str,
        *,
        account_slot: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        readonly: bool = True,
    ):
        raw_url = url or ""
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw_url) or " " in raw_url.strip():
            raise BadSetting("address")
        try:
            parsed = urllib.parse.urlsplit(raw_url.strip())
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise BadSetting("address")
        if (parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise BadSetting("address")
        if any(c.isspace() or ord(c) < 0x21 or c in "%[]" for c in host):
            raise BadSetting("address")
        if not _HOST_RE.match(host) and not is_loopback(host):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise BadSetting("address")
        if parsed.scheme == "http" and not is_loopback(host):
            raise BadSetting("insecure")
        if not _TOKEN_RE.match(read_token or ""):
            raise BadSetting("token")
        slot = (account_slot or "").strip()
        if slot and not _SLOT_RE.match(slot):
            raise BadSetting("account_slot")

        self.https = parsed.scheme == "https"
        self.host = host
        self.port = port or (443 if self.https else 80)
        self.base = parsed.path.rstrip("/")
        self._read_token = read_token
        self.readonly = bool(readonly)
        self._lock = threading.Lock()
        self._account_slot = slot
        self._expected_user = (expected_user or "").strip()
        self._expected_tenant = (expected_tenant or "").strip()

    @property
    def account_slot(self) -> str:
        with self._lock:
            return self._account_slot

    def set_expected_identity(self, user_id: str, tenant_id: str = "", account_slot: Optional[str] = None) -> None:
        with self._lock:
            self._expected_user = (user_id or "").strip()
            self._expected_tenant = (tenant_id or "").strip()
            if account_slot is not None:
                self._account_slot = account_slot.strip()

    def clear_expected_identity(self) -> None:
        with self._lock:
            self._expected_user = ""
            self._expected_tenant = ""

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.https:
            return http.client.HTTPSConnection(
                self.host, self.port, timeout=timeout, context=ssl.create_default_context()
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _headers(
        self,
        extra: Optional[Dict[str, str]] = None,
        *,
        accept: str = "application/json",
        include_expected: bool = True,
    ) -> Dict[str, str]:
        with self._lock:
            slot = self._account_slot
            exp_user = self._expected_user
            exp_tenant = self._expected_tenant
        h = {
            "Authorization": "Bearer " + self._read_token,
            "Accept": accept,
            "User-Agent": "openmate-feishu",
        }
        if slot:
            h["X-OpenMate-Account"] = slot
        if include_expected:
            if exp_user:
                h["X-OpenMate-Expected-User"] = exp_user
            if exp_tenant:
                h["X-OpenMate-Expected-Tenant"] = exp_tenant
        if extra:
            h.update(extra)
        return h

    def _guard_request(self, method: str, path: str) -> str:
        m = (method or "").upper()
        p = path or ""
        if not p.startswith("/"):
            raise ExternalClientError(400, "REJECTED", "非法请求路径", recoverable=False)
        raw_p = p.split("?", 1)[0]
        lower_p = raw_p.lower()
        unquoted_p = urllib.parse.unquote(raw_p).lower()
        for bad in _FORBIDDEN_PATH_FRAGMENTS:
            if bad in lower_p or bad in unquoted_p:
                raise ExternalClientError(403, "READ_ONLY_FORBIDDEN", "禁止访问受限接口路径", recoverable=False)
        if self.readonly:
            if m not in ("GET", "HEAD") and not (m == "POST" and lower_p in _READONLY_POST_PATHS):
                raise ExternalClientError(403, "READ_ONLY_FORBIDDEN", "只读模式下禁止发送写请求", recoverable=False)
        return m

    @staticmethod
    def _parse_error(status: int, raw: bytes) -> ExternalClientError:
        code = "http_%d" % status
        msg = ""
        recoverable = status >= 500 or status == 429
        try:
            doc = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(doc, dict) and isinstance(doc.get("error"), dict):
                err = doc["error"]
                if err.get("code"):
                    code = str(err["code"])[:100]
                if err.get("message"):
                    msg = str(err["message"])[:300]
                if "recoverable" in err:
                    recoverable = bool(err["recoverable"])
        except ValueError:
            pass
        return ExternalClientError(status, code, msg, recoverable=recoverable)

    def _build_target(self, path: str, query: Optional[Dict[str, Any]] = None) -> str:
        if not query:
            return self.base + path
        pairs = [(str(k), str(v)) for k, v in query.items() if v is not None and str(v) != ""]
        if not pairs:
            return self.base + path
        sep = "&" if "?" in path else "?"
        return self.base + path + sep + urllib.parse.urlencode(pairs)

    def call_json(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        body: Any = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 20.0,
        include_expected: bool = True,
    ) -> Any:
        """Issue one JSON request without proxies or redirects. Never escalates tokens on 403."""
        m = self._guard_request(method, path)
        target = self._build_target(path, query)
        h = self._headers(headers, accept="application/json", include_expected=include_expected)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            h["Content-Type"] = "application/json"
        conn = self._conn(timeout)
        try:
            conn.request(m, target, body=data, headers=h)
            resp = conn.getresponse()
            status = resp.status
            if 300 <= status < 400:
                raise ExternalClientError(status, "REDIRECT_FORBIDDEN", "外部服务返回重定向，已拒绝跟随", recoverable=False)
            raw = resp.read(JSON_MOST + 1)
        except ExternalClientError:
            raise
        except (OSError, http.client.HTTPException) as e:
            raise ExternalDown(type(e).__name__)
        finally:
            conn.close()
        if status >= 400:
            raise self._parse_error(status, raw)
        if len(raw) > JSON_MOST:
            raise ExternalDown("response exceeds 8 MiB limit")
        if not raw.strip():
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ExternalDown("response is not valid JSON")

    def get_json(
        self,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 20.0,
        include_expected: bool = True,
    ) -> Any:
        return self.call_json("GET", path, query=query, headers=headers, timeout=timeout, include_expected=include_expected)

    def post_json(
        self,
        path: str,
        body: Dict[str, Any],
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 20.0,
        include_expected: bool = True,
    ) -> Any:
        return self.call_json("POST", path, body=body, headers=headers, timeout=timeout, include_expected=include_expected)

    def get_media(
        self,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        max_bytes: int = MEDIA_MOST,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = 60.0,
    ) -> Tuple[str, bytes]:
        """Stream binary media with strict cap <= min(max_bytes, 25 MiB). No redirects, no proxy."""
        m = self._guard_request("GET", path)
        cap = max(1, min(int(max_bytes or MEDIA_MOST), MEDIA_MOST))
        target = self._build_target(path, query)
        h = self._headers(headers, accept="*/*", include_expected=True)
        conn = self._conn(timeout)
        try:
            conn.request(m, target, headers=h)
            resp = conn.getresponse()
            status = resp.status
            if 300 <= status < 400:
                raise ExternalClientError(status, "REDIRECT_FORBIDDEN", "媒体下载返回重定向，已拒绝跟随", recoverable=False)
            if status >= 400:
                raise self._parse_error(status, resp.read(65536))
            ctype = str(resp.getheader("Content-Type") or "application/octet-stream")
            try:
                content_len = int(resp.getheader("Content-Length") or -1)
            except ValueError:
                content_len = -1
            if content_len > cap:
                raise ExternalClientError(413, "TOO_LARGE", "媒体超过允许的大小上限", recoverable=False)
            buf = bytearray()
            while True:
                chunk = resp.read(min(256 * 1024, cap - len(buf) + 1))
                if not chunk:
                    break
                buf += chunk
                if len(buf) > cap:
                    raise ExternalClientError(413, "TOO_LARGE", "媒体超过允许的大小上限", recoverable=False)
            return ctype, bytes(buf)
        except ExternalClientError:
            raise
        except (OSError, http.client.HTTPException) as e:
            raise ExternalDown(type(e).__name__)
        finally:
            conn.close()

    def events(
        self,
        path: str = "/v1/events",
        *,
        last_event_id: str = "",
        stop: Optional[threading.Event] = None,
        hold: Optional[Callable[[Optional[http.client.HTTPConnection]], None]] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: float = STREAM_IDLE,
        keepalives: bool = False,
    ) -> Iterator[Tuple[str, str, str]]:
        """Stream SSE events as (event_type, event_id, data_str) tuples.

        Yields (EVENT_OPEN, "", "") immediately after HTTP 200 headers are accepted.
        Comment lines yield (EVENT_KEEPALIVE, "", "") when keepalives=True.
        """
        m = self._guard_request("GET", path)
        extra = dict(headers or {})
        if last_event_id:
            extra["Last-Event-ID"] = last_event_id
        h = self._headers(extra, accept="text/event-stream", include_expected=True)
        conn = self._conn(timeout)
        if hold is not None:
            hold(conn)
        try:
            try:
                conn.request(m, self.base + path, headers=h)
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as e:
                raise ExternalDown(type(e).__name__)
            if 300 <= resp.status < 400:
                raise ExternalClientError(resp.status, "REDIRECT_FORBIDDEN", "事件流返回重定向，已拒绝跟随", recoverable=False)
            if resp.status >= 400:
                raise self._parse_error(resp.status, resp.read(65536))
            yield EVENT_OPEN, "", ""
            ev_name, ev_id, data_lines = "", "", []
            while stop is None or not stop.is_set():
                try:
                    raw = resp.readline(SSE_LINE_MOST + 1)
                except (OSError, ValueError, AttributeError, http.client.HTTPException) as e:
                    raise ExternalDown(type(e).__name__)
                if not raw:
                    if data_lines:
                        yield ev_name or "message", ev_id, "\n".join(data_lines)
                    return
                if len(raw) > SSE_LINE_MOST:
                    raise ExternalDown("SSE line exceeds limit")
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        yield ev_name or "message", ev_id, "\n".join(data_lines)
                    ev_name, ev_id, data_lines = "", "", []
                    continue
                if line.startswith(":"):
                    if keepalives:
                        yield EVENT_KEEPALIVE, "", ""
                    continue
                field, _, value = line.partition(":")
                if value.startswith(" "):
                    value = value[1:]
                if field == "event":
                    ev_name = value
                elif field == "id":
                    ev_id = value
                elif field == "data":
                    data_lines.append(value)
        finally:
            if hold is not None:
                hold(None)
            conn.close()


class ExternalWriteClient:
    """Strictly isolated write-only HTTP/1.1 client holding ONLY hub_write_token.

    Security invariants:
    - Completely separate from ExternalClient (read client): never holds or reads hub_read_token,
      and ExternalClient never holds or escalates to hub_write_token.
    - Static route allowlist: only explicit Phase 2B/2C write routes are permitted. Forbidden paths
      (/auth/session, /members/entities, DELETE /v1/messages/:id, POST /v1/conversations/:id/images)
      are permanently blocked client-side.
    - Every write MUST carry Authorization: Bearer <hub_write_token>, X-OpenMate-Expected-User,
      X-OpenMate-Client-Id (plus X-OpenMate-Account and X-OpenMate-Expected-Tenant when bound),
      and client_id in body (POST/PATCH) or query (DELETE/binary upload).
    - Direct http.client connection only: no proxies, no 3xx redirects, no retries, JSON cap <= 8 MiB.
    """

    def __init__(
        self,
        url: str,
        write_token: str,
        *,
        account_slot: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
    ):
        raw_url = url or ""
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw_url) or " " in raw_url.strip():
            raise BadSetting("address")
        try:
            parsed = urllib.parse.urlsplit(raw_url.strip())
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise BadSetting("address")
        if (parsed.scheme not in ("http", "https") or not host or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise BadSetting("address")
        if any(c.isspace() or ord(c) < 0x21 or c in "%[]" for c in host):
            raise BadSetting("address")
        if not _HOST_RE.match(host) and not is_loopback(host):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                raise BadSetting("address")
        if parsed.scheme == "http" and not is_loopback(host):
            raise BadSetting("insecure")
        if not _TOKEN_RE.match(write_token or ""):
            raise BadSetting("write_token")
        slot = (account_slot or "").strip()
        if slot and not _SLOT_RE.match(slot):
            raise BadSetting("account_slot")

        self.https = parsed.scheme == "https"
        self.host = host
        self.port = port or (443 if self.https else 80)
        self.base = parsed.path.rstrip("/")
        self._write_token = write_token
        self._lock = threading.Lock()
        self._account_slot = slot
        self._expected_user = (expected_user or "").strip()
        self._expected_tenant = (expected_tenant or "").strip()

    def set_expected_identity(self, user_id: str, tenant_id: str = "", account_slot: Optional[str] = None) -> None:
        with self._lock:
            self._expected_user = (user_id or "").strip()
            self._expected_tenant = (tenant_id or "").strip()
            if account_slot is not None:
                self._account_slot = account_slot.strip()

    def clear_expected_identity(self) -> None:
        with self._lock:
            self._expected_user = ""
            self._expected_tenant = ""

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.https:
            return http.client.HTTPSConnection(
                self.host, self.port, timeout=timeout, context=ssl.create_default_context()
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout)

    def _guard_write_path(self, method: str, path: str) -> str:
        m = (method or "").upper()
        p = path or ""
        if not p.startswith("/") or "?" in p or "#" in p or any(ord(c) < 0x20 or ord(c) == 0x7F for c in p):
            raise ExternalClientError(400, "REJECTED", "非法写入请求路径", recoverable=False)
        lower_p = p.lower()
        unquoted_p = urllib.parse.unquote(p).lower()
        for bad in _FORBIDDEN_PATH_FRAGMENTS:
            if bad in lower_p or bad in unquoted_p:
                raise ExternalClientError(403, "READ_ONLY_FORBIDDEN", "禁止访问受限接口路径", recoverable=False)
        if "/../" in unquoted_p or unquoted_p.endswith("/.."):
            raise ExternalClientError(400, "REJECTED", "非法写入请求路径", recoverable=False)
        if not any(rm == m and rx.fullmatch(p) for rm, rx in _PHASE_2C_WRITE_ROUTES):
            raise ExternalClientError(403, "UNSUPPORTED_WRITE_OP", "写入客户端拒绝不在白名单内的写路由", recoverable=False)
        return m

    def _build_target(self, path: str, query: Optional[Dict[str, Any]] = None) -> str:
        if not query:
            return self.base + path
        pairs = [(str(k), str(v)) for k, v in query.items() if v is not None and str(v) != ""]
        if not pairs:
            return self.base + path
        return self.base + path + "?" + urllib.parse.urlencode(pairs)

    def _write_headers(
        self,
        *,
        client_id: str,
        expected_user: str = "",
        expected_tenant: str = "",
        account_slot: str = "",
        content_type: str = "",
    ) -> Tuple[str, Dict[str, str]]:
        cid = str(client_id or "").strip()
        if not cid or not _CLIENT_ID_RE.fullmatch(cid):
            raise ExternalClientError(400, "INVALID_CLIENT_ID", "缺少合法的确定性 client_id", recoverable=False)
        with self._lock:
            eff_slot = (account_slot or self._account_slot or "").strip()
            eff_user = (expected_user or self._expected_user or "").strip()
            eff_tenant = (expected_tenant or self._expected_tenant or "").strip()
        if not eff_user:
            raise ExternalClientError(409, "IDENTITY_MISMATCH", "写请求缺少必填的预期用户身份头", recoverable=False)
        headers = {
            "Authorization": "Bearer " + self._write_token,
            "Accept": "application/json",
            "User-Agent": "openmate-feishu",
            "X-OpenMate-Expected-User": eff_user,
            "X-OpenMate-Client-Id": cid,
        }
        if content_type:
            headers["Content-Type"] = content_type
        if eff_slot:
            headers["X-OpenMate-Account"] = eff_slot
        if eff_tenant:
            headers["X-OpenMate-Expected-Tenant"] = eff_tenant
        return cid, headers

    def _send_once(
        self,
        method: str,
        target: str,
        data: Optional[bytes],
        headers: Dict[str, str],
        timeout: float,
    ) -> Tuple[int, Any]:
        conn = self._conn(timeout)
        try:
            conn.request(method, target, body=data, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            if 300 <= status < 400:
                raise ExternalClientError(status, "REDIRECT_FORBIDDEN", "写入接口返回重定向，已拒绝跟随", recoverable=False)
            raw = resp.read(JSON_MOST + 1)
        except ExternalClientError:
            raise
        except (OSError, http.client.HTTPException) as e:
            raise ExternalDown(type(e).__name__)
        finally:
            conn.close()
        if status >= 400:
            raise ExternalClient._parse_error(status, raw)
        if len(raw) > JSON_MOST:
            raise ExternalDown("response exceeds 8 MiB limit")
        if not raw.strip():
            return status, {}
        try:
            return status, json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ExternalDown("response is not valid JSON")

    def write_json(
        self,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        *,
        method: str = "POST",
        query: Optional[Dict[str, Any]] = None,
        client_id: str,
        expected_user: str = "",
        expected_tenant: str = "",
        account_slot: str = "",
        timeout: float = 20.0,
    ) -> Tuple[int, Any]:
        """Execute one allowlisted write request (POST/PATCH JSON or DELETE with query). Never retries."""
        m = self._guard_write_path(method, path)
        if m == "POST" and _FILE_UPLOAD_PATH_RE.fullmatch(path):
            raise ExternalClientError(400, "REJECTED", "文件上传必须使用二进制流接口", recoverable=False)
        ctype = "application/json" if m in ("POST", "PATCH") else ""
        cid, headers = self._write_headers(
            client_id=client_id,
            expected_user=expected_user,
            expected_tenant=expected_tenant,
            account_slot=account_slot,
            content_type=ctype,
        )
        q = dict(query or {})
        data: Optional[bytes] = None
        if m in ("POST", "PATCH"):
            payload = dict(body or {})
            payload["client_id"] = cid
            data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        else:
            q["client_id"] = cid
        target = self._build_target(path, q)
        return self._send_once(m, target, data, headers, timeout)

    def write_binary(
        self,
        path: str,
        data: bytes,
        *,
        query: Dict[str, Any],
        content_type: str = "application/octet-stream",
        client_id: str,
        expected_user: str = "",
        expected_tenant: str = "",
        account_slot: str = "",
        timeout: float = 120.0,
    ) -> Tuple[int, Any]:
        """Execute one allowlisted binary file upload (POST /v1/conversations/:id/files). Never retries."""
        m = self._guard_write_path("POST", path)
        if not _FILE_UPLOAD_PATH_RE.fullmatch(path):
            raise ExternalClientError(403, "UNSUPPORTED_WRITE_OP", "二进制流仅允许用于文件发送路由", recoverable=False)
        if not isinstance(data, (bytes, bytearray)) or len(data) <= 0:
            raise ExternalClientError(400, "REJECTED", "上传文件内容不能为空", recoverable=False)
        if len(data) > FILE_UPLOAD_MOST:
            raise ExternalClientError(413, "TOO_LARGE", "上传文件超过 30 MiB 上限", recoverable=False)
        cid, headers = self._write_headers(
            client_id=client_id,
            expected_user=expected_user,
            expected_tenant=expected_tenant,
            account_slot=account_slot,
            content_type=(content_type or "application/octet-stream"),
        )
        q = dict(query or {})
        q["client_id"] = cid
        target = self._build_target(path, q)
        return self._send_once(m, target, bytes(data), headers, timeout)
