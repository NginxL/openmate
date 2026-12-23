"""Neutral read-only ExternalBackend implementing openmate_core.Backend over HTTP/1.1 + SSE (v1).

Phase 2A contract:
- Pure Python 3.9+ standard library, MIT-compatible, zero dependency on LarkAgentX.
- Strict four-tuple identity lock: never switches accounts in place, never triggers store wipes.
- Read-only token only: never escalates on HTTP 403, all write methods raise SendRejected.
- Local-only logout(): never calls remote logout endpoints, never deletes other sealed backend buckets.
- Bidirectional media ref support ('lx1:' and 'ext1:') without bypassing file download permissions.
- Short-handle scoped cursors via CursorStore for arbitrarily long upstream search cursors.
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import json
import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from openmate_core import write_gate
from openmate_core.backend import (
    Account,
    Backend,
    BackendError,
    Chat,
    CredentialsExpired,
    IdentityProof,
    Message,
    OnLink,
    OnMessage,
    OnRecalled,
    Person,
    RecentChatsPage,
    RestoreReady,
    SendRejected,
    UncertainWriteError,
)

from .client import (
    BadSetting,
    EVENT_OPEN,
    ExternalClient,
    ExternalClientError,
    ExternalDown,
    ExternalWriteClient,
    MEDIA_MOST,
    quote_segment,
)
from .cursors import CursorStore
from .media_ref import decode_ref
from .normalize import (
    normalize_conversation,
    normalize_doc_hit,
    normalize_member,
    normalize_message,
    normalize_person,
    normalize_search_hit,
)
from . import write_guard

log = logging.getLogger("openmate.feishu.external")

PROTOCOL_VERSION = 1
MEMBERS_CACHE_TTL = 300.0
CHAT_META_CACHE_TTL = 300.0
BUFFER_LIMIT = 5000
READONLY_MSG = "当前外部飞书后端处于只读模式（或未配置写入密钥 hub_write_token），禁止执行写操作"


def _url_hash(url: str) -> str:
    return "sha256:" + hashlib.sha256((url or "").strip().encode("utf-8")).hexdigest()[:24]


def _translate_error(err: Exception) -> BackendError:
    if isinstance(err, BackendError):
        return err
    if isinstance(err, ExternalDown):
        return BackendError("外部飞书服务暂时连不上（%s）" % (str(err) or "连接中断"), "unreachable")
    if isinstance(err, ExternalClientError):
        code = err.code.upper()
        if err.status == 401 or code == "AUTH_REQUIRED":
            return CredentialsExpired("外部飞书服务认证已失效，请先在外部服务侧重新登录")
        if err.status == 409 or code in ("IDENTITY_MISMATCH", "ACCOUNT_SLOT_MISMATCH"):
            return BackendError(err.message or "外部服务账号或槽位与本地绑定不一致", "config")
        if err.status == 403 or code in ("READ_ONLY_FORBIDDEN", "REJECTED"):
            return BackendError(err.message or "外部服务拒绝了该请求（权限不足或只读受限）", "rejected")
        if err.status == 404 or code == "NOT_FOUND":
            return BackendError(err.message or "外部服务里找不到请求的会话、消息或资源", "not_found")
        if err.status == 413 or code == "TOO_LARGE":
            return BackendError(err.message or "附件超过允许的大小上限", "too_large")
        if err.status == 429:
            return BackendError("外部服务请求过于频繁，请稍后再试", "rate_limited")
        if err.status >= 500 or code in ("UPSTREAM_NOT_READY", "UPSTREAM_ERROR"):
            return BackendError(err.message or "外部服务上游暂未就绪，请稍后再试", "unreachable")
        return BackendError(err.message or ("外部服务返回错误（HTTP %d）" % err.status), "unknown")
    return BackendError("外部飞书服务调用失败", "unknown")


def _translate_write_error(err: Exception) -> BackendError:
    """Translate HTTP/network errors during writes into definite SendRejected vs UncertainWriteError.

    - 400 / 401 / 403 / 404 / 409 (including IDENTITY_MISMATCH) / 413 / 422 -> SendRejected (definite, not sent).
    - Timeout / disconnect / 5xx / 429 / malformed JSON -> UncertainWriteError (NEVER retry automatically).
    """
    if isinstance(err, (SendRejected, UncertainWriteError)):
        return err
    if isinstance(err, ExternalDown):
        return UncertainWriteError(
            "外部服务连接中断或响应超时（%s），结果不确定，请去飞书核对，不会重发" % (str(err) or "连接中断"),
            code=str(err) or "NETWORK_UNCERTAIN",
        )
    if isinstance(err, ExternalClientError):
        code = err.code.upper()
        # Status-first invariant: 5xx, 429, or missing status MUST ALWAYS be UncertainWriteError
        # regardless of any body error code (never release journal claim when upstream may have executed).
        if err.status >= 500 or err.status == 429 or err.status <= 0:
            return UncertainWriteError(
                err.message or ("外部服务返回异常状态（HTTP %d），结果不确定，请去飞书核对，不会重发" % err.status),
                status=err.status,
                code=code or ("HTTP_%d" % err.status),
            )
        if err.status == 409:
            return SendRejected(
                err.message or "外部服务账号或租户身份核验不一致，未发出",
                status=409,
                code=code or "IDENTITY_MISMATCH",
            )
        if err.status == 401:
            return SendRejected(
                err.message or "外部飞书服务写入认证失效，未发出",
                status=401,
                code=code or "AUTH_REQUIRED",
            )
        if err.status == 403:
            return SendRejected(
                err.message or "外部服务拒绝了写请求（权限不足或模式不允许），未发出",
                status=403,
                code=code or "READ_ONLY_FORBIDDEN",
            )
        if err.status == 404:
            return SendRejected(
                err.message or "外部服务里找不到目标会话或消息，未发出",
                status=404,
                code=code or "NOT_FOUND",
            )
        if err.status in (400, 413, 422):
            return SendRejected(
                err.message or ("外部服务校验拒绝了写请求（HTTP %d），未发出" % err.status),
                status=err.status,
                code=code or ("HTTP_%d" % err.status),
            )
        return UncertainWriteError(
            err.message or ("外部服务返回异常状态（HTTP %d），结果不确定，请去飞书核对，不会重发" % err.status),
            status=err.status,
            code=code or ("HTTP_%d" % err.status),
        )
    return UncertainWriteError("外部飞书服务写入结果不确定，请去飞书核对，不会重发", code=type(err).__name__)


class ExternalBackend(Backend):
    """Thread-safe neutral Feishu backend over protocol v1 HTTP/1.1 + SSE (Phase 2A read + Phase 2B controlled write)."""

    backend_id = "external"
    forbids_account_switch = True
    supports_client_id = True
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
    has_avatars = False
    reports_recalls = True
    members_fresh = False
    doc_auto_reply_supported = False
    can_mention = False
    can_format = False
    can_send_images = False
    can_send_files = False
    can_recall = False
    image_threads = False
    topic_groups = True
    render_version = "ext1"

    on_reactions_changed: Optional[Callable[[List[str]], None]] = None

    def __init__(self, config: Dict[str, Any], data_dir: str = "", *, clock: Callable[[], float] = time.time):
        self.config = dict(config or {})
        self.data_dir = data_dir
        self._clock = clock
        self.hub_url = str(self.config.get("hub_url") or "").strip()
        self.hub_account = str(self.config.get("hub_account") or "").strip()
        raw_mode = str(self.config.get("hub_write_mode") or "read_only").strip().lower()
        # Phase 2B caps write mode at confirm_only (read_only by default; controlled_auto stays confirm_only in 2B).
        self.hub_write_mode = "confirm_only" if raw_mode in ("confirm_only", "controlled_auto") else "read_only"
        if not self.hub_url:
            raise BackendError("还没有配置外部飞书服务地址（hub_url）", "config")
        # Validate URL early without needing secrets yet (secrets are attached by core right after make_backend).
        self._validate_url_and_slot()

        self._lock = threading.Lock()
        self._client: Optional[ExternalClient] = None
        self._client_token: str = ""
        self._write_client: Optional[ExternalWriteClient] = None
        self._write_client_token: str = ""
        self._store: Any = None
        self._cursors = CursorStore(clock=clock)
        self._bound_user_id: str = ""
        self._bound_tenant_id: str = ""
        self._bound_slot: str = self.hub_account
        self._bound_name: str = ""
        self._signed_in: bool = False
        self._closed: bool = False
        self._active_conn: Optional[http.client.HTTPConnection] = None
        self._last_event_id: str = ""
        self._upstream_state: str = "unknown"
        self._chat_meta: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._members_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._user_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        self._active_threads: List[Tuple[str, str]] = []
        self._reads_only_depth = 0
        self.secrets: Dict[str, str] = {}

    def _raw_write_token(self) -> str:
        return str((self.secrets or {}).get("hub_write_token") or "").strip()

    @property
    def readonly_mode(self) -> bool:
        """Strictly read-only when hub_write_mode is read_only OR hub_write_token is missing."""
        mode = str((self.config or {}).get("hub_write_mode") or self.hub_write_mode or "read_only").strip().lower()
        if mode not in ("confirm_only", "controlled_auto"):
            return True
        if not self._raw_write_token():
            return True
        return False

    @property
    def bound_tenant_id(self) -> str:
        with self._lock:
            return self._bound_tenant_id

    def write_policy(self) -> write_gate.WritePolicy:
        if self.readonly_mode:
            return write_gate.READ_ONLY_POLICY
        return write_gate.CONFIRM_ONLY_2B_POLICY

    def _validate_url_and_slot(self) -> None:
        try:
            # Dummy valid token solely to validate URL & slot syntax at construction time.
            ExternalClient(self.hub_url, "validation_placeholder", account_slot=self.hub_account, readonly=True)
        except BadSetting as e:
            raise BackendError({
                "insecure": "外部服务地址用 http 时只能是本机回环（127.0.0.1 或 localhost）；远端必须用 https",
                "account_slot": "外部服务账号标识（hub_account）格式不对，只能包含字母、数字、下划线和短横线",
            }.get(e.what, "外部飞书服务地址（hub_url）格式不对，例如 http://127.0.0.1:8082"), "config")

    def attach_store(self, store: Any) -> None:
        self._store = store
        self._cursors.attach_store(store)

    def _read_token(self) -> str:
        token = str((self.secrets or {}).get("hub_read_token") or "").strip()
        if not token:
            raise BackendError("还没有配置外部服务只读密钥（hub_read_token）", "config")
        return token

    def _get_client(self) -> ExternalClient:
        token = self._read_token()
        with self._lock:
            if self._client is not None and self._client_token == token:
                return self._client
            try:
                client = ExternalClient(
                    self.hub_url,
                    token,
                    account_slot=self._bound_slot or self.hub_account,
                    expected_user=self._bound_user_id,
                    expected_tenant=self._bound_tenant_id,
                    readonly=True,
                )
            except BadSetting as e:
                raise BackendError({
                    "token": "外部服务只读密钥（hub_read_token）格式不对",
                    "insecure": "外部服务地址用 http 时只能是本机回环（127.0.0.1 或 localhost）；远端必须用 https",
                    "account_slot": "外部服务账号标识（hub_account）格式不对",
                }.get(e.what, "外部飞书服务配置不对"), "config")
            self._client = client
            self._client_token = token
            return client

    def _require_client(self) -> ExternalClient:
        if self._closed:
            raise BackendError("外部飞书后端已关闭", "unreachable")
        return self._get_client()

    def _get_write_client(self) -> ExternalWriteClient:
        if self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        with self._lock:
            if self._reads_only_depth > 0:
                raise SendRejected("当前处于只读上下文（reads_only），禁止执行写操作", status=403, code="READ_ONLY_FORBIDDEN")
        token = self._raw_write_token()
        if not token:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        with self._lock:
            if self._write_client is not None and self._write_client_token == token:
                return self._write_client
            try:
                wclient = ExternalWriteClient(
                    self.hub_url,
                    token,
                    account_slot=self._bound_slot or self.hub_account,
                    expected_user=self._bound_user_id,
                    expected_tenant=self._bound_tenant_id,
                )
            except BadSetting as e:
                raise SendRejected({
                    "write_token": "外部服务写入密钥（hub_write_token）格式不对，未发出",
                    "insecure": "外部服务地址用 http 时只能是本机回环；远端必须用 https",
                    "account_slot": "外部服务账号标识（hub_account）格式不对",
                }.get(e.what, "外部飞书服务写入配置不对"), status=400, code="BAD_WRITE_SETTING")
            self._write_client = wclient
            self._write_client_token = token
            return wclient

    def _require_write_client(self) -> ExternalWriteClient:
        if self._closed:
            raise SendRejected("外部飞书后端已关闭，未发出", status=503, code="BACKEND_CLOSED")
        return self._get_write_client()

    @contextmanager
    def reads_only(self) -> Iterator[None]:
        with self._lock:
            self._reads_only_depth += 1
        try:
            yield
        finally:
            with self._lock:
                self._reads_only_depth = max(0, self._reads_only_depth - 1)

    def _bound_ids(self) -> Tuple[str, str, str]:
        with self._lock:
            return self._bound_user_id, self._bound_tenant_id, self._bound_slot

    def _set_bound(self, proof: IdentityProof) -> None:
        with self._lock:
            self._bound_user_id = proof.user_id
            # Never erase an already bound tenant or slot with an empty string.
            if proof.tenant_id:
                self._bound_tenant_id = proof.tenant_id
            if proof.account_slot:
                self._bound_slot = proof.account_slot
            elif not self._bound_slot:
                self._bound_slot = self.hub_account
            self._bound_name = proof.display_name or proof.user_id
            self._signed_in = True
            if self._client is not None:
                self._client.set_expected_identity(self._bound_user_id, self._bound_tenant_id, self._bound_slot)
            if self._write_client is not None:
                self._write_client.set_expected_identity(self._bound_user_id, self._bound_tenant_id, self._bound_slot)

    def _clear_local_state(self) -> None:
        with self._lock:
            conn = self._active_conn
            self._active_conn = None
            self._signed_in = False
            self._bound_user_id = ""
            self._bound_tenant_id = ""
            self._bound_name = ""
            self._last_event_id = ""
            self._chat_meta.clear()
            self._members_cache.clear()
            self._user_cache.clear()
            self._active_threads.clear()
            if self._client is not None:
                self._client.clear_expected_identity()
            if self._write_client is not None:
                self._write_client.clear_expected_identity()
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ health & identity

    def probe_health(self) -> Dict[str, Any]:
        client = self._require_client()
        try:
            doc = client.get_json("/v1/health", include_expected=False)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        if not isinstance(doc, dict) or not doc.get("ok"):
            raise BackendError("外部飞书服务健康检查未通过", "unreachable")
        ver = doc.get("protocol_version")
        if ver != PROTOCOL_VERSION:
            raise BackendError("外部飞书服务协议版本不兼容（需要 v%d，收到 %r）" % (PROTOCOL_VERSION, ver), "config")
        up = doc.get("upstream") if isinstance(doc.get("upstream"), dict) else {}
        if up.get("state"):
            with self._lock:
                self._upstream_state = str(up["state"])
        return doc

    def verify_identity(self, *, for_write: bool = False, expected_user: str = "",
                        expected_tenant: str = "") -> IdentityProof:
        if for_write and self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403)
        client = self._require_client()
        extra_headers: Dict[str, str] = {}
        exp_u = (expected_user or self._bound_user_id or self.core_account or "").strip()
        exp_t = (expected_tenant or self._bound_tenant_id or "").strip()
        if exp_u:
            extra_headers["X-OpenMate-Expected-User"] = exp_u
        if exp_t:
            extra_headers["X-OpenMate-Expected-Tenant"] = exp_t
        try:
            doc = client.get_json("/v1/identity", headers=extra_headers or None, include_expected=bool(self._bound_user_id))
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        if not isinstance(doc, dict) or not doc.get("authenticated"):
            raise CredentialsExpired("外部飞书服务尚未登录，请先在外部服务侧完成登录")
        uid = str(doc.get("user_id") or "").strip()
        tid = str(doc.get("tenant_id") or "").strip()
        slot = str(doc.get("account_slot") or "").strip()
        name = str(doc.get("name") or "").strip()
        synced = bool(doc.get("synced", False))
        session_uid = str(doc.get("session_user_id") or "").strip()
        if self.hub_account and slot != self.hub_account:
            raise BackendError("外部服务返回的账号槽位缺失或与配置 hub_account 不一致", "config")
        if not uid:
            raise BackendError("外部服务未返回有效的飞书用户 ID", "unreachable")
        return IdentityProof(
            user_id=uid,
            tenant_id=tid,
            account_slot=slot,
            session_user_id=session_uid,
            bootstrapped=synced,
            display_name=name or uid,
        )

    def _check_against_credentials(self, proof: IdentityProof, credentials: Optional[Dict]) -> None:
        creds = credentials if isinstance(credentials, dict) else {}
        exp_uid = str(creds.get("account_id") or creds.get("user_id") or self.core_account or "").strip()
        exp_tid = str(creds.get("tenant_id") or self._bound_tenant_id or "").strip()
        exp_slot = str(creds.get("hub_slot") or self._bound_slot or self.hub_account or "").strip()
        if exp_uid and proof.user_id != exp_uid:
            raise BackendError("外部服务当前登录账号与已绑定账号不一致，已拒绝接管", "config")
        if exp_tid and proof.tenant_id != exp_tid:
            raise BackendError("外部服务当前租户缺失或与已绑定租户不一致，已拒绝接管", "config")
        if exp_slot and proof.account_slot != exp_slot:
            raise BackendError("外部服务当前槽位缺失或与已绑定槽位不一致，已拒绝接管", "config")

    # ------------------------------------------------------------------ sign-in & restore

    def login_start(self):
        raise BackendError("外部后端模式不需要在扩展内扫码，请先在外部服务侧登录，然后点击连接", "config")

    def login_poll(self, state: str) -> str:
        raise BackendError("外部后端模式不使用扩展内扫码登录", "config")

    def login_finish(self, state: str):
        raise BackendError("外部后端模式不使用扩展内扫码登录", "config")

    def login_direct(self):
        from openmate_core.backend import LoginDone

        self.probe_health()
        proof = self.verify_identity()
        if not proof.bootstrapped:
            raise BackendError("外部服务正在同步账号身份，请稍后再试", "unreachable")
        if proof.session_user_id and proof.session_user_id != proof.user_id:
            raise BackendError("外部服务会话账号与缓存身份不一致，已拒绝接管", "config")
        self._check_against_credentials(proof, self.saved_credentials)
        self._set_bound(proof)
        creds = {
            "account_id": proof.user_id,
            "tenant_id": proof.tenant_id,
            "hub_slot": proof.account_slot,
            "hub_url_hash": _url_hash(self.hub_url),
            "bound_at": float(self._clock()),
        }
        return LoginDone(credentials=creds, account=Account(id=proof.user_id, name=proof.display_name), proof=proof)

    def prepare_restore(self, credentials: Dict) -> RestoreReady:
        self.probe_health()
        creds = credentials if isinstance(credentials, dict) else {}
        exp_uid = str(creds.get("account_id") or creds.get("user_id") or self.core_account or "").strip()
        exp_tid = str(creds.get("tenant_id") or "").strip()
        proof = self.verify_identity(expected_user=exp_uid, expected_tenant=exp_tid)
        if not proof.bootstrapped:
            raise BackendError("外部服务正在同步账号身份，暂未接管", "unreachable")
        if proof.session_user_id and proof.session_user_id != proof.user_id:
            raise BackendError("外部服务会话账号与缓存身份不一致，已拒绝接管", "config")
        self._check_against_credentials(proof, credentials)
        acct = Account(id=proof.user_id, name=proof.display_name)

        def take() -> Account:
            self._set_bound(proof)
            return acct

        def drop() -> None:
            pass

        return RestoreReady(acct, take=take, drop=drop, proof=proof)

    def restore(self, credentials: Dict) -> Account:
        return self.prepare_restore(credentials).take()

    def logout(self) -> None:
        """Unbind locally only. NEVER calls any remote logout endpoint."""
        self._clear_local_state()

    def close(self) -> None:
        self._closed = True
        self._clear_local_state()

    # ------------------------------------------------------------------ live SSE link

    def listen(self, on_message: OnMessage, on_link: OnLink, stop: threading.Event) -> None:
        self.listen_with_recall(on_message, on_link, stop, lambda _c, _m: None)

    def listen_with_recall(
        self,
        on_message: OnMessage,
        on_link: OnLink,
        stop: threading.Event,
        on_recalled: OnRecalled,
    ) -> None:
        client = self._require_client()
        proof = self.verify_identity()
        if not proof.bootstrapped:
            raise BackendError("外部服务正在同步账号身份，暂未建立订阅", "unreachable")
        bound_uid, bound_tid, bound_slot = self._bound_ids()
        if bound_uid and proof.user_id != bound_uid:
            raise CredentialsExpired("外部服务当前账号已变化，已停止订阅以保护本地数据")
        if bound_tid and proof.tenant_id != bound_tid:
            raise CredentialsExpired("外部服务当前租户缺失或已变化，已停止订阅")
        if bound_slot and proof.account_slot != bound_slot:
            raise CredentialsExpired("外部服务当前账号槽位缺失或已变化，已停止订阅")
        if not bound_uid:
            self._set_bound(proof)
            bound_uid, bound_tid, bound_slot = self._bound_ids()

        def hold(conn: Optional[http.client.HTTPConnection]) -> None:
            with self._lock:
                self._active_conn = conn

        # Watch stop event so closing the socket wakes readline immediately.
        done_watching = threading.Event()

        def _stop_watcher() -> None:
            while not done_watching.is_set():
                if stop.wait(0.2):
                    with self._lock:
                        c = self._active_conn
                    if c is not None:
                        try:
                            c.close()
                        except Exception:
                            pass
                    return

        watcher = threading.Thread(target=_stop_watcher, name="openmate-ext-sse-stop", daemon=True)
        watcher.start()

        buffering = False
        buffer_queue: List[Tuple[str, Dict[str, Any]]] = []
        buffer_overflow = False

        def _dispatch_message_payload(payload: Dict[str, Any], *, from_buffer: bool = False) -> None:
            cid = str(payload.get("chat_id") or "").strip()
            mid = str(payload.get("message_id") or "").strip()
            if mid.startswith("local:"):
                return
            raw_msg = payload.get("message")
            msg: Optional[Message] = None
            if isinstance(raw_msg, dict):
                msg = normalize_message(raw_msg, bound_user_id=bound_uid,
                                        chat_topic_mode=self._cached_topic_mode(cid))
            elif cid and mid:
                msg = self.message_detail(cid, mid)
            if msg is None or msg.is_local_placeholder:
                return
            sec = str(getattr(msg, "security_state", "normal") or "normal")
            if sec in ("recalled", "recalled_retained"):
                on_recalled(msg.chat_id, msg.id)
                self._deliver_history([msg], origin="history_backfill")
                return
            if sec != "normal":
                self._deliver_history([msg], origin="history_backfill")
                return
            if msg.edited is True:
                msg.origin_hint = "edit_update"
                self._deliver_history([msg], origin="edit_update")
                return
            if from_buffer and self._store is not None:
                # Already persisted by catch-up / reconcile: keep as history, never flip to live.
                if self._store.message(msg.chat_id, msg.id) is not None:
                    self._deliver_history([msg], origin="history_backfill")
                    return
            on_message(msg)

        def _drain_buffer() -> None:
            nonlocal buffering, buffer_overflow
            queued = list(buffer_queue)
            buffer_queue.clear()
            overflowed = buffer_overflow
            buffer_overflow = False
            buffering = False
            if overflowed and self.on_resync_required is not None:
                self.on_resync_required("buffer_overflow")
            for ev_type, pl in queued:
                if stop.is_set():
                    return
                if ev_type == "message.upserted":
                    _dispatch_message_payload(pl, from_buffer=True)

        try:
            with self._lock:
                last_id = self._last_event_id
            for ev_type, ev_id, data_str in client.events(
                "/v1/events", last_event_id=last_id, stop=stop, hold=hold
            ):
                if stop.is_set():
                    return
                if ev_type == EVENT_OPEN:
                    buffering = True
                    continue
                if ev_id:
                    with self._lock:
                        self._last_event_id = ev_id
                try:
                    payload = json.loads(data_str) if data_str else {}
                except ValueError:
                    log.info("external SSE dropped invalid JSON frame (%s)", ev_type)
                    continue
                if not isinstance(payload, dict):
                    continue

                if ev_type == "ready":
                    r_uid = str(payload.get("user_id") or "").strip()
                    r_tid = str(payload.get("tenant_id") or "").strip()
                    r_slot = str(payload.get("account_slot") or "").strip()
                    if ((bound_uid and r_uid != bound_uid)
                            or (bound_tid and r_tid != bound_tid)
                            or (bound_slot and r_slot != bound_slot)):
                        raise CredentialsExpired("外部事件流返回了缺失或不一致的账号身份，已断开订阅")
                    up_state = str(payload.get("upstream_state") or "live")
                    with self._lock:
                        self._upstream_state = up_state
                    on_link("up", "")
                    _drain_buffer()
                    continue

                if ev_type == "resync_required":
                    reason = str(payload.get("reason") or "resync_required")
                    if self.on_resync_required is not None:
                        self.on_resync_required(reason)
                    continue

                if ev_type == "message.upserted":
                    if buffering:
                        if len(buffer_queue) < BUFFER_LIMIT:
                            buffer_queue.append((ev_type, payload))
                        else:
                            buffer_overflow = True
                    else:
                        _dispatch_message_payload(payload, from_buffer=False)
                    continue

                if ev_type == "message.recalled":
                    cid = str(payload.get("chat_id") or "").strip()
                    mid = str(payload.get("message_id") or "").strip()
                    if cid and mid:
                        on_recalled(cid, mid)
                    continue

                if ev_type == "message.deleted":
                    cid = str(payload.get("chat_id") or "").strip()
                    mid = str(payload.get("message_id") or "").strip()
                    if cid and mid:
                        self._handle_deleted_event(cid, mid, on_recalled)
                    continue

                if ev_type == "reaction.updated":
                    mid = str(payload.get("message_id") or "").strip()
                    if mid:
                        cb = self.on_reactions_changed
                        if cb is not None:
                            try:
                                cb([mid])
                            except Exception:
                                log.exception("on_reactions_changed failed")
                        own_cb = self.on_own_reactions
                        if own_cb is not None:
                            try:
                                own_cb([mid])
                            except Exception:
                                log.exception("on_own_reactions failed")
                    continue

                if ev_type == "conversation.updated":
                    cid = str(payload.get("chat_id") or "").strip()
                    reason = str(payload.get("reason") or "meta").strip().lower()
                    if cid:
                        with self._lock:
                            self._chat_meta.pop(cid, None)
                            if reason == "members":
                                self._members_cache.pop(cid, None)
                    if reason == "thread_cards" and self.on_resync_required is not None:
                        self.on_resync_required("thread_cards")
                    continue

                if ev_type == "upstream.state":
                    new_state = str(payload.get("state") or "offline").strip().lower()
                    with self._lock:
                        prev_state = self._upstream_state
                        self._upstream_state = new_state
                    if new_state != "live":
                        on_link("down", "外部服务上游链路状态：%s" % new_state)
                    elif prev_state != "live":
                        # Verify full identity tuple and bootstrap status on upstream recovery before resuming.
                        re_proof = self.verify_identity()
                        if (not re_proof.bootstrapped
                                or (re_proof.session_user_id and re_proof.session_user_id != re_proof.user_id)
                                or (bound_uid and re_proof.user_id != bound_uid)
                                or (bound_tid and re_proof.tenant_id != bound_tid)
                                or (bound_slot and re_proof.account_slot != bound_slot)):
                            raise CredentialsExpired("外部服务上游重连后账号身份缺失或已变化，已停止订阅")
                        on_link("up", "")
                        if self.on_resync_required is not None:
                            self.on_resync_required("upstream_reconnected")
                    continue
        except (ExternalClientError, ExternalDown) as e:
            if not stop.is_set():
                raise _translate_error(e)
        finally:
            done_watching.set()
            hold(None)

    def _deliver_history(self, msgs: List[Message], *, origin: str = "history_backfill") -> None:
        if not msgs:
            return
        if self.on_history_checked is not None:
            self.on_history_checked(msgs, live=False, account=self._bound_user_id, origin=origin)
        elif self.on_history_for is not None:
            self.on_history_for(msgs, self._bound_user_id)
        elif self.on_history is not None:
            self.on_history(msgs)

    def _handle_deleted_event(self, chat_id: str, message_id: str, on_recalled: OnRecalled) -> None:
        """Verify message.deleted via GET /v1/messages/:id instead of blindly assuming recall.
        An authoritative 404 NOT_FOUND clears local content with a 'deleted' tombstone; transient errors wait."""
        status, detail = self._fetch_message_detail_status(chat_id, message_id)
        if status == "not_found":
            acct = self._bound_user_id or self.core_account
            if self._store is not None and hasattr(self._store, "mark_tombstone"):
                self._store.mark_tombstone(acct, chat_id, message_id, state="deleted", reason="deleted_404")
            else:
                self._deliver_history([Message(
                    id=message_id, chat_id=chat_id, position=0, type="SYSTEM", text="[这条消息已删除]",
                    blocked=True, security_state="deleted",
                )], origin="history_backfill")
            return
        if status != "ok" or detail is None:
            return
        sec = str(getattr(detail, "security_state", "normal") or "normal")
        if sec in ("recalled", "recalled_retained"):
            on_recalled(chat_id, message_id)
            self._deliver_history([detail], origin="history_backfill")
        elif sec == "deleted":
            self._deliver_history([detail], origin="history_backfill")

    # ------------------------------------------------------------------ conversations & metadata

    def _cached_topic_mode(self, chat_id: str) -> bool:
        with self._lock:
            entry = self._chat_meta.get(chat_id)
        if entry is not None and (self._clock() - entry[0]) < CHAT_META_CACHE_TTL:
            return bool(entry[1].get("topic_mode", False))
        return False

    def _remember_chat_meta(self, chat_id: str, meta: Dict[str, Any]) -> None:
        if not chat_id:
            return
        with self._lock:
            self._chat_meta[chat_id] = (float(self._clock()), dict(meta))

    def recent_chats_page(self, limit: int, cursor: Optional[str] = None) -> RecentChatsPage:
        client = self._require_client()
        q: Dict[str, Any] = {"limit": max(1, min(100, int(limit or 20)))}
        if cursor:
            q["cursor"] = cursor
        try:
            doc = client.get_json("/v1/conversations", query=q)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
        chats: List[Chat] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            c, meta = normalize_conversation(raw)
            if c.id:
                self._remember_chat_meta(c.id, meta)
                chats.append(c)
        next_cur = str(doc.get("next_cursor") or "").strip() if isinstance(doc, dict) and doc.get("has_more") else None
        return RecentChatsPage(chats=chats, cursor=next_cur or None, card_types={"chat": len(chats)})

    def recent_chats(self, limit: int) -> List[Chat]:
        return self.recent_chats_page(limit, None).chats

    def chat_info(self, chat_id: str) -> Chat:
        client = self._require_client()
        try:
            doc = client.get_json("/v1/conversations/%s" % quote_segment(chat_id))
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        if not isinstance(doc, dict) or not doc.get("id"):
            raise BackendError("找不到这个飞书会话", "not_found")
        chat, meta = normalize_conversation(doc)
        self._remember_chat_meta(chat.id, meta)
        if chat_id != chat.id:
            self._remember_chat_meta(chat_id, meta)
        return chat

    def chat_mute(self, chat_id: str) -> Optional[bool]:
        """Return True/False ONLY when muted_known is True; return None when muted_known is False (triggers Fail-Closed)."""
        chat = self.chat_info(chat_id)
        if not getattr(chat, "muted_known", False):
            return None
        return bool(chat.muted)

    def topic_mode(self, chat_id: str) -> bool:
        with self._lock:
            entry = self._chat_meta.get(chat_id)
        if entry is not None and (self._clock() - entry[0]) < CHAT_META_CACHE_TTL:
            return bool(entry[1].get("topic_mode", False))
        try:
            chat = self.chat_info(chat_id)
            return bool(chat.topic)
        except BackendError:
            return False

    def pinned_chats(self) -> List[str]:
        """Pinned conversations ordered by pinned_rank_ms descending (separate from message pins)."""
        client = self._require_client()
        pinned: List[Tuple[int, str]] = []
        cursor: Optional[str] = None
        seen = set()
        for _ in range(5):
            q: Dict[str, Any] = {"limit": 100}
            if cursor:
                q["cursor"] = cursor
            try:
                doc = client.get_json("/v1/conversations", query=q)
            except (ExternalClientError, ExternalDown) as e:
                raise _translate_error(e)
            items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                c, meta = normalize_conversation(raw)
                if c.id:
                    self._remember_chat_meta(c.id, meta)
                    if meta.get("pinned"):
                        pinned.append((int(meta.get("pinned_rank_ms") or 0), c.id))
            if not (isinstance(doc, dict) and doc.get("has_more") and doc.get("next_cursor")):
                break
            nxt = str(doc["next_cursor"])
            if nxt in seen:
                break
            seen.add(nxt)
            cursor = nxt
        pinned.sort(key=lambda pair: pair[0], reverse=True)
        out: List[str] = []
        for _, cid in pinned:
            if cid not in out:
                out.append(cid)
        return out

    # ------------------------------------------------------------------ messages & threads

    def history_page(
        self,
        chat_id: str,
        *,
        before_position: Optional[int] = None,
        around_position: Optional[int] = None,
        tail: bool = False,
        limit: int = 100,
    ) -> Dict[str, Any]:
        client = self._require_client()
        q: Dict[str, Any] = {"limit": max(1, min(100, int(limit or 50)))}
        if around_position is not None:
            q["around_position"] = int(around_position)
        elif before_position is not None:
            q["before_position"] = int(before_position)
        else:
            q["tail"] = 1
        try:
            doc = client.get_json("/v1/conversations/%s/messages" % quote_segment(chat_id), query=q)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        raw_items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
        uid = self._bound_user_id
        tmode = self._cached_topic_mode(chat_id)
        msgs: List[Message] = []
        for raw in raw_items:
            m = normalize_message(raw, bound_user_id=uid, chat_topic_mode=tmode)
            if m is not None:
                msgs.append(m)
        msgs.sort(key=lambda m: (int(m.position or 0), float(m.at or 0), m.id))
        return {
            "items": msgs,
            "sync_state": str(doc.get("sync_state") or "").strip() if isinstance(doc, dict) else "",
            "has_older": bool(doc.get("has_older", False)) if isinstance(doc, dict) else False,
            "next_older_cursor": str(doc.get("next_older_cursor") or "") if isinstance(doc, dict) else "",
        }

    def history(self, chat_id: str, before_position: Optional[int] = None, limit: int = 50) -> List[Message]:
        page = self.history_page(chat_id, before_position=before_position, tail=(before_position is None), limit=limit)
        return page["items"]

    def thread_history_page(
        self,
        chat_id: str,
        root_id: str,
        *,
        before_thread_position: Optional[int] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        client = self._require_client()
        q: Dict[str, Any] = {"limit": max(1, min(100, int(limit or 50)))}
        if before_thread_position is not None:
            q["before_thread_position"] = int(before_thread_position)
        try:
            doc = client.get_json("/v1/messages/%s/thread" % quote_segment(root_id), query=q)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        uid = self._bound_user_id
        tmode = self._cached_topic_mode(chat_id)
        root_raw = doc.get("root") if isinstance(doc, dict) else None
        root_msg = normalize_message(root_raw, bound_user_id=uid, chat_topic_mode=tmode) if isinstance(root_raw, dict) else None
        raw_items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
        replies: List[Message] = []
        seen_ids = {root_id}
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            mid = str(raw.get("id") or "").strip()
            if not mid or mid in seen_ids:
                continue
            # Exclude pure main-stream quotes that are not thread replies.
            tmt = str(raw.get("thread_message_type") or raw.get("threadMessageType") or "").strip().lower()
            pos = int(raw.get("position") or 0) if str(raw.get("position") or "0").lstrip("-").isdigit() else 0
            if tmt == "none" and pos > 0:
                continue
            m = normalize_message(raw, bound_user_id=uid, chat_topic_mode=tmode)
            if m is None:
                continue
            if chat_id and m.chat_id and m.chat_id != chat_id:
                continue
            if not m.root_id:
                m.root_id = root_id
            seen_ids.add(m.id)
            replies.append(m)
        replies.sort(key=lambda m: (
            (0, int(m.thread_position)) if isinstance(m.thread_position, int) else (1, 0),
            float(m.at or 0),
            m.id,
        ))
        return {
            "root": root_msg,
            "items": replies,
            "has_older": bool(doc.get("has_older", False)) if isinstance(doc, dict) else False,
            "next_older_cursor": str(doc.get("next_older_cursor") or "") if isinstance(doc, dict) else "",
        }

    def thread_history(self, chat_id: str, root_id: str, limit: int = 50) -> Optional[List[Message]]:
        return self.thread_history_page(chat_id, root_id, limit=limit)["items"]

    def active_thread_targets(self) -> List[Tuple[str, str]]:
        with self._lock:
            return list(self._active_threads)

    def register_active_thread(self, chat_id: str, root_id: str) -> None:
        if not chat_id or not root_id:
            return
        pair = (chat_id, root_id)
        with self._lock:
            if pair not in self._active_threads:
                self._active_threads.append(pair)
                if len(self._active_threads) > 200:
                    self._active_threads = self._active_threads[-200:]

    def topic_cards(
        self,
        chat_id: str,
        root_id: str,
        before: float,
        exclude_id: str = "",
        limit: int = 8,
    ) -> Optional[List[Message]]:
        """Read-only card context for one thread: same chat CARDs only, at <= before, exclude_id omitted,
        root card first, newest replies up to limit, oldest first. NEVER writes to the store."""
        if not chat_id or not root_id or limit <= 0:
            return []
        page = self.thread_history_page(chat_id, root_id, limit=100)
        root_msg = page.get("root")
        root_card: Optional[Message] = None
        if (isinstance(root_msg, Message) and root_msg.chat_id == chat_id and root_msg.type == "CARD"
                and root_msg.id != exclude_id and (not before or root_msg.at <= before)):
            root_card = root_msg
        reply_cards = [
            m for m in (page.get("items") or [])
            if m.chat_id == chat_id and m.type == "CARD" and m.id != exclude_id and m.id != root_id
            and (not before or m.at <= before)
        ]
        reply_cards.sort(key=lambda m: (float(m.at or 0), m.id))
        slots = limit - (1 if root_card is not None else 0)
        chosen = reply_cards[-slots:] if slots > 0 else []
        out = ([root_card] if root_card is not None else []) + chosen
        return out[:limit]

    def _fetch_message_detail_status(self, chat_id: str, message_id: str) -> Tuple[str, Optional[Message]]:
        """Return ('ok', Message|None), ('not_found', None), or ('error', None) without conflating 404 with errors."""
        client = self._require_client()
        try:
            doc = client.get_json("/v1/messages/%s" % quote_segment(message_id))
        except ExternalClientError as e:
            if e.status == 404 or e.code.upper() == "NOT_FOUND":
                return "not_found", None
            return "error", None
        except ExternalDown:
            return "error", None
        if not isinstance(doc, dict):
            return "ok", None
        msg = normalize_message(doc, bound_user_id=self._bound_user_id,
                                chat_topic_mode=self._cached_topic_mode(chat_id))
        if msg is None:
            return "ok", None
        if chat_id and msg.chat_id and msg.chat_id != chat_id:
            return "ok", None
        return "ok", msg

    def message_detail(self, chat_id: str, message_id: str) -> Optional[Message]:
        client = self._require_client()
        try:
            doc = client.get_json("/v1/messages/%s" % quote_segment(message_id))
        except ExternalClientError as e:
            if e.status == 404 or e.code.upper() == "NOT_FOUND":
                return None
            raise _translate_error(e)
        except ExternalDown as e:
            raise _translate_error(e)
        if not isinstance(doc, dict):
            return None
        msg = normalize_message(doc, bound_user_id=self._bound_user_id,
                                chat_topic_mode=self._cached_topic_mode(chat_id))
        if msg is None:
            return None
        if chat_id and msg.chat_id and msg.chat_id != chat_id:
            return None
        return msg

    def quoted_message(self, chat_id: str, message_id: str) -> Optional[Message]:
        return self.message_detail(chat_id, message_id)

    def message_gone(self, chat_id: str, message_id: str) -> Optional[bool]:
        """Conservative recall check:
        - True if explicitly recalled/deleted/dlp_blocked/restricted or 403 (lost membership).
        - None if 404/503/network error (cannot verify; core pauses auto actions when strict_recall_check=True)."""
        client = self._require_client()
        try:
            doc = client.get_json("/v1/messages/%s" % quote_segment(message_id))
        except ExternalClientError as e:
            if e.status == 403:
                return True
            if e.status == 404 or e.status >= 500:
                return None
            return None
        except ExternalDown:
            return None
        if not isinstance(doc, dict):
            return None
        if chat_id and str(doc.get("chat_id") or "").strip() not in ("", chat_id):
            return None
        if any(bool(doc.get(k)) for k in ("recalled", "deleted", "dlp_blocked", "restricted")):
            return True
        return False

    # ------------------------------------------------------------------ reactions & read state (read-only)

    def reaction_counts(self, message_ids: List[str]) -> Dict[str, List[dict]]:
        client = self._require_client()
        out: Dict[str, List[dict]] = {}
        any_ok = False
        last_err: Optional[Exception] = None
        for mid in dict.fromkeys(str(x).strip() for x in (message_ids or []) if str(x).strip()):
            try:
                doc = client.get_json("/v1/messages/%s/reactions" % quote_segment(mid))
            except (ExternalClientError, ExternalDown) as e:
                last_err = e
                if isinstance(e, ExternalClientError) and e.status == 401:
                    raise _translate_error(e)
                continue
            any_ok = True
            items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
            parsed = []
            for r in items:
                if not isinstance(r, dict):
                    continue
                k = str(r.get("key") or "").strip()
                c = int(r.get("count") or 0)
                if k and c > 0:
                    parsed.append({"key": k, "count": c, "mine": bool(r.get("mine", False))})
            out[mid] = parsed
        if not any_ok and last_err is not None and message_ids:
            raise _translate_error(last_err)
        return out

    def message_read_state(self, chat_id: str, message_id: str) -> Optional[dict]:
        client = self._require_client()
        try:
            doc = client.get_json("/v1/messages/%s/read-state" % quote_segment(message_id))
        except ExternalClientError as e:
            if e.status == 404:
                return None
            raise _translate_error(e)
        except ExternalDown as e:
            raise _translate_error(e)
        if not isinstance(doc, dict):
            return None

        def _extract_ids(vals: Any) -> List[str]:
            ids: List[str] = []
            for v in (vals if isinstance(vals, list) else []):
                if isinstance(v, str) and v.strip():
                    ids.append(v.strip())
                elif isinstance(v, dict) and str(v.get("id") or v.get("user_id") or "").strip():
                    ids.append(str(v.get("id") or v.get("user_id")).strip())
            return ids

        read_ids = _extract_ids(doc.get("read_users") or doc.get("read_user_ids"))
        unread_ids = _extract_ids(doc.get("unread_users") or doc.get("unread_user_ids"))
        return {
            "read_count": int(doc.get("read_count") if doc.get("read_count") is not None else len(read_ids)),
            "unread_count": int(doc.get("unread_count") if doc.get("unread_count") is not None else len(unread_ids)),
            "read_user_ids": read_ids,
            "unread_user_ids": unread_ids,
        }

    # ------------------------------------------------------------------ members & users

    def chat_members(self, chat_id: str, *, fresh: bool = False) -> List[dict]:
        """Read-only group members via GET /v1/conversations/:id/members (never /members/entities)."""
        now = float(self._clock())
        if not fresh:
            with self._lock:
                cached = self._members_cache.get(chat_id)
            if cached is not None and (now - cached[0]) < MEMBERS_CACHE_TTL:
                return [dict(x) for x in cached[1]]

        client = self._require_client()
        roster: List[Dict[str, Any]] = []
        seen_ids = set()
        cursor: Optional[str] = None
        seen_cursors = set()
        partial = False
        for _ in range(10):
            q: Dict[str, Any] = {"limit": 500}
            if cursor:
                q["cursor"] = cursor
            try:
                doc = client.get_json("/v1/conversations/%s/members" % quote_segment(chat_id), query=q)
            except (ExternalClientError, ExternalDown) as e:
                raise _translate_error(e)
            if isinstance(doc, dict) and doc.get("partial"):
                partial = True
            items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
            for raw in items:
                m = normalize_member(raw, partial=False)
                if m is not None and m["id"] not in seen_ids:
                    seen_ids.add(m["id"])
                    roster.append(m)
            if not (isinstance(doc, dict) and doc.get("has_more") and doc.get("next_cursor")):
                break
            nxt = str(doc["next_cursor"])
            if nxt in seen_cursors:
                partial = True
                break
            seen_cursors.add(nxt)
            cursor = nxt
        else:
            partial = True

        with self._lock:
            meta_entry = self._chat_meta.get(chat_id)
        if meta_entry is not None:
            mc = int(meta_entry[1].get("member_count") or 0)
            if mc > 0 and len(roster) < mc:
                partial = True

        for item in roster:
            item["partial"] = partial
        with self._lock:
            self._members_cache[chat_id] = (now, [dict(x) for x in roster])
        return roster

    def _fetch_user(self, user_id: str, chat_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        key = (user_id, chat_id or "")
        now = float(self._clock())
        with self._lock:
            cached = self._user_cache.get(key)
        if cached is not None and (now - cached[0]) < MEMBERS_CACHE_TTL:
            return dict(cached[1])
        client = self._require_client()
        q = {"chat_id": chat_id} if chat_id else None
        try:
            doc = client.get_json("/v1/users/%s" % quote_segment(user_id), query=q)
        except ExternalClientError as e:
            if e.status == 404:
                return None
            raise _translate_error(e)
        except ExternalDown as e:
            raise _translate_error(e)
        if not isinstance(doc, dict):
            return None
        with self._lock:
            self._user_cache[key] = (now, dict(doc))
        return doc

    def user_name(self, user_id: str, chat_id: Optional[str] = None) -> str:
        if not user_id:
            return ""
        doc = self._fetch_user(user_id, chat_id)
        if not doc:
            return ""
        return str(doc.get("group_nickname") or doc.get("name") or "").strip()

    def people_kinds(self, user_ids: List[str]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for uid in list(dict.fromkeys(str(u).strip() for u in (user_ids or []) if str(u).strip()))[:50]:
            try:
                doc = self._fetch_user(uid)
            except BackendError:
                continue
            if not doc:
                continue
            kind = str(doc.get("kind") or "").strip().lower()
            if kind in ("bot", "agent", "app"):
                out[uid] = "bot"
            elif kind in ("human", "user", "person"):
                out[uid] = "user"
        return out

    # ------------------------------------------------------------------ search (with short-handle cursors)

    def search(self, query: str, limit: int = 20) -> List[Person]:
        client = self._require_client()
        q = {"query": str(query or "").strip(), "limit": max(1, min(100, int(limit or 20)))}
        try:
            doc = client.get_json("/v1/search/people", query=q)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
        out: List[Person] = []
        for raw in items:
            p = normalize_person(raw)
            if p is not None:
                out.append(p)
        return out

    def search_messages(
        self,
        query: str = "",
        *,
        chat: str = "",
        sender: str = "",
        at_user: str = "",
        since: float = 0,
        until: float = 0,
        cursor: str = "",
        limit: int = 20,
        all_history: bool = False,
    ) -> Optional[dict]:
        q_text = str(query or "").strip()
        at_me = bool(at_user) and (not self._bound_user_id or at_user == self._bound_user_id)
        if not q_text and not at_me:
            # Protocol v1 requires either non-empty query or empty query with at_me=True; fall back to local store.
            return None
        scope = {
            "query": q_text,
            "chat": str(chat or ""),
            "sender": str(sender or ""),
            "at_user": str(at_user or ""),
            "since": int(since * 1000) if since else 0,
            "until": int(until * 1000) if until else 0,
            "all_history": bool(all_history),
        }
        acct = self._bound_user_id or self.core_account
        raw_cursor = ""
        if cursor:
            raw_cursor = self._cursors.get(cursor, account_id=acct, backend_id=self.backend_id,
                                           kind="messages", scope=scope)
        body = {
            "query": q_text,
            "chat_id": str(chat or ""),
            "sender_id": str(sender or ""),
            "at_me": bool(at_me),
            "start_ms": int(since * 1000) if since else 0,
            "end_ms": int(until * 1000) if until else 0,
            "limit": max(1, min(100, int(limit or 20))),
            "cursor": raw_cursor,
        }
        client = self._require_client()
        try:
            doc = client.post_json("/v1/search/messages", body)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        if not isinstance(doc, dict):
            raise BackendError("外部搜索返回格式异常", "unreachable")
        upstream_ok = doc.get("upstream_ok", True)
        if upstream_ok is False:
            # Never silently interpret an upstream search failure as an authoritative empty result.
            raise BackendError("远端搜索服务暂不可用", "unreachable")
        raw_items = doc.get("items") if isinstance(doc.get("items"), list) else []
        hits = []
        for x in raw_items:
            h = normalize_search_hit(x)
            if h is None:
                continue
            if self._store is not None:
                if hasattr(self._store, "is_tombstoned") and self._store.is_tombstoned(acct, h["chat"], h["id"]):
                    continue
                local_row = self._store.message(h["chat"], h["id"])
                if local_row is not None and local_row.get("blocked"):
                    continue
            hits.append(h)
        has_more = bool(doc.get("has_more", False))
        nxt_raw = str(doc.get("next_cursor") or "")
        nxt_handle = ""
        if has_more and nxt_raw:
            nxt_handle = self._cursors.put(nxt_raw, account_id=acct, backend_id=self.backend_id,
                                           kind="messages", scope=scope)
        return {"hits": hits, "next": nxt_handle, "more": has_more}

    def search_docs(self, query: str = "", *, cursor: str = "", limit: int = 20) -> Optional[dict]:
        q_text = str(query or "").strip()
        scope = {"query": q_text}
        acct = self._bound_user_id or self.core_account
        raw_cursor = ""
        if cursor:
            raw_cursor = self._cursors.get(cursor, account_id=acct, backend_id=self.backend_id,
                                           kind="docs", scope=scope)
        q: Dict[str, Any] = {"query": q_text, "limit": max(1, min(100, int(limit or 20)))}
        if raw_cursor:
            q["cursor"] = raw_cursor
        client = self._require_client()
        try:
            doc = client.get_json("/v1/search/documents", query=q)
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_error(e)
        if not isinstance(doc, dict):
            return {"hits": [], "next": "", "more": False}
        raw_items = doc.get("items") if isinstance(doc.get("items"), list) else []
        hits = [h for h in (normalize_doc_hit(x) for x in raw_items) if h is not None]
        has_more = bool(doc.get("has_more", False))
        nxt_raw = str(doc.get("next_cursor") or "")
        nxt_handle = ""
        if has_more and nxt_raw:
            nxt_handle = self._cursors.put(nxt_raw, account_id=acct, backend_id=self.backend_id,
                                           kind="docs", scope=scope)
        return {"hits": hits, "next": nxt_handle, "more": has_more}

    # ------------------------------------------------------------------ media (bidirectional lx1: & ext1:)

    def media(self, ref: str, max_bytes: int) -> Tuple[str, bytes]:
        parsed = decode_ref(ref)
        if parsed is None:
            raise BackendError("媒体引用格式不对，无法下载", "rejected")
        acct = self._bound_user_id or self.core_account
        if self._store is not None:
            if hasattr(self._store, "is_tombstoned") and self._store.is_tombstoned(acct, parsed.chat_id, parsed.message_id):
                raise BackendError("这条已撤回或受限消息的媒体不允许下载", "rejected")
            row = self._store.message(parsed.chat_id, parsed.message_id)
            if row is not None and row.get("blocked"):
                raise BackendError("这条受限或已撤回消息的媒体不允许下载", "rejected")
            if row is None and self.message_gone(parsed.chat_id, parsed.message_id) is True:
                if hasattr(self._store, "mark_tombstone"):
                    self._store.mark_tombstone(acct, parsed.chat_id, parsed.message_id, state="recalled", reason="media_check")
                raise BackendError("这条消息已撤回、删除或无权访问，媒体不允许下载", "rejected")
        cap = max(1, min(int(max_bytes or MEDIA_MOST), MEDIA_MOST))
        client = self._require_client()
        q = {
            "kind": parsed.kind,
            "chat_id": parsed.chat_id,
            "message_id": parsed.message_id,
            "resource_key": parsed.resource_key,
        }
        try:
            return client.get_media("/v1/media", query=q, max_bytes=cap)
        except ExternalClientError as e:
            # Never downgrade a rejected file download (403) to another kind or generic media path.
            if e.status == 403:
                raise BackendError(e.message or "没有权限下载这个附件", "rejected")
            raise _translate_error(e)
        except ExternalDown as e:
            raise _translate_error(e)

    # ------------------------------------------------------------------ Phase 2B controlled writes

    def _is_topic_chat_for_write(self, chat_id: str, *, fetch_remote: bool = True) -> bool:
        """Fail-closed topic-mode check before writes.

        - During describe (fetch_remote=False), consults local metadata/store caches without blocking offline.
        - On actual writes (fetch_remote=True), ALWAYS refreshes via read-only GET /v1/conversations/:id so
          neither stale negative nor stale positive caches can misclassify a group, and raises SendRejected
          (fail-closed) whenever the conversation type cannot be authoritatively verified.
        """
        if not fetch_remote:
            with self._lock:
                entry = self._chat_meta.get(chat_id)
            if entry is not None and bool(entry[1].get("topic_mode", False)):
                return True
            if self._store is not None:
                row = self._store.get_chat(chat_id)
                if row is not None and row.get("topic"):
                    return True
            return False
        try:
            chat = self.chat_info(chat_id)
            return bool(chat.topic)
        except BackendError as e:
            status = 404 if e.kind == "not_found" else (403 if e.kind == "rejected" else 503)
            raise SendRejected(
                "无法核验目标会话类型（%s），为避免误发到话题群已拒绝发送" % (e.message or e.kind),
                status=status,
                code="CHAT_TYPE_UNVERIFIED",
            )

    def _inspect_reply_target(self, chat_id: str, reply_to: str, *, fetch_remote: bool = True) -> Tuple[Any, bool, bool]:
        """Return (target_msg, target_tombstoned, target_missing) using only read-scoped checks.

        During actual writes (fetch_remote=True), local store rows alone are NEVER sufficient to approve a target
        because the messages table omits thread_position/placement and a message may have been recalled after caching:
        we fast-reject obvious local violations, then ALWAYS fetch fresh remote detail via GET /v1/messages/:id and
        merge any thread indicators from both local and remote views.
        """
        acct = self._bound_user_id or self.core_account
        local_row = None
        if self._store is not None:
            if hasattr(self._store, "is_tombstoned") and self._store.is_tombstoned(acct, chat_id, reply_to):
                return None, True, False
            local_row = self._store.message(chat_id, reply_to)
            if local_row is not None:
                # Fast-reject if local record already proves blocked/recalled/thread membership.
                if (local_row.get("blocked")
                        or str(local_row.get("type") or "").upper() == "SYSTEM"
                        or str(local_row.get("root_id") or "").strip()
                        or (str(local_row.get("thread_id") or "").strip()
                            and str(local_row.get("thread_id") or "").strip() != str(local_row.get("id") or reply_to))):
                    return local_row, False, False
            else:
                # Also check if reply_to exists in a DIFFERENT local chat (wrong-chat guard).
                other_row = self._store.find_message(reply_to)
                if other_row is not None and str(other_row.get("chat_id") or "") != chat_id:
                    return other_row, False, False
        if not fetch_remote:
            return local_row, False, False
        status, detail = self._fetch_message_detail_status(chat_id, reply_to)
        if status == "not_found":
            return None, False, True
        if status == "ok":
            if detail is None:
                # Message exists remotely under a different chat_id or failed normalization -> reject.
                return None, False, True
            sec = str(getattr(detail, "security_state", "normal") or "normal").strip().lower()
            if sec != "normal":
                return detail, True, False
            # Merge any local thread indicators so neither local nor remote thread evidence can be lost.
            if local_row is not None:
                if not detail.root_id and str(local_row.get("root_id") or "").strip():
                    detail.root_id = str(local_row["root_id"]).strip()
                if not detail.thread_id and str(local_row.get("thread_id") or "").strip():
                    detail.thread_id = str(local_row["thread_id"]).strip()
            return detail, False, False
        # Remote verification failed transiently -> fail closed (do not send blindly).
        raise SendRejected("暂时无法核验要引用的目标消息状态，未发出", status=503, code="REPLY_TARGET_UNVERIFIED")

    def check_write_describe(self, op_kind: str, params: Dict[str, Any]) -> None:
        """Pre-confirmation validation called by write_gate.check_describe before showing a confirmation card."""
        if self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        if op_kind not in write_guard.PHASE_2B_ALLOWED_OPS:
            write_guard.validate_unsupported_op(op_kind)
        bound_uid, bound_tid, bound_slot = self._bound_ids()
        uid, _, _ = write_guard.validate_identity_binding(
            bound_user_id=bound_uid or self.core_account,
            bound_tenant_id=bound_tid,
            account_slot=bound_slot or self.hub_account,
        )
        if op_kind == "create_dm":
            write_guard.validate_create_dm_request(str(params.get("user_id") or params.get("user") or ""),
                                                   expected_sender_id=uid)
            return
        if op_kind == "send_text" and params.get("user_id") and not params.get("chat_id"):
            # send_dm describe validates text before DM chat_id exists.
            write_guard.validate_send_request(
                chat_id="pending_dm",
                text=str(params.get("text") or ""),
                expected_sender_id=uid,
                rich=bool(params.get("rich", False)),
                has_image=bool(params.get("has_image", False)),
            )
            return
        chat_id = str(params.get("chat_id") or params.get("chat") or "").strip()
        reply_to = str(params.get("reply_to") or "").strip() or None
        root = str(params.get("root") or "").strip() or None
        tmode = self._is_topic_chat_for_write(chat_id, fetch_remote=False) if chat_id else False
        t_msg, t_tomb, t_miss = (None, False, False)
        if chat_id and reply_to:
            t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, reply_to, fetch_remote=False)
        write_guard.validate_send_request(
            chat_id=chat_id,
            text=str(params.get("text") or ""),
            expected_sender_id=uid,
            reply_to=reply_to,
            root=root,
            to_chat=bool(params.get("to_chat", False)),
            mentions=params.get("mentions"),
            rich=bool(params.get("rich", False)),
            in_thread=bool(params.get("in_thread", False)),
            attachments=params.get("attachments"),
            has_image=bool(params.get("has_image", False)),
            topic_mode=tmode,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )

    def create_chat(
        self,
        user_id: str,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> str:
        """Phase 2B controlled create_dm: POST /v1/conversations/dm with strict peer_id verification."""
        if self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        wclient = self._require_write_client()
        bound_uid, bound_tid, bound_slot = self._bound_ids()
        uid, tid, slot = write_guard.validate_identity_binding(
            bound_user_id=bound_uid,
            bound_tenant_id=bound_tid,
            account_slot=bound_slot or self.hub_account,
            expected_user=expected_user,
            expected_tenant=expected_tenant,
            account=account,
        )
        target_uid = write_guard.validate_create_dm_request(user_id, expected_sender_id=uid)
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        try:
            _, doc = wclient.write_json(
                "/v1/conversations/dm",
                {"client_id": cid, "user_id": target_uid},
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        return write_guard.validate_create_dm_response(doc, target_user_id=target_uid)

    def send(
        self,
        chat_id: str,
        text: str,
        reply_to: Optional[str] = None,
        root: Optional[str] = None,
        to_chat: bool = False,
        *,
        client_id: str = "",
        mentions: Any = None,
        rich: bool = False,
        account: str = "",
        in_thread: bool = False,
        expected_user: str = "",
        expected_tenant: str = "",
        attachments: Any = None,
        **kwargs: Any,
    ) -> str:
        """Phase 2B controlled send: only plain send_text and ordinary main-stream send_reply(direct)."""
        if self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        wclient = self._require_write_client()
        bound_uid, bound_tid, bound_slot = self._bound_ids()
        uid, tid, slot = write_guard.validate_identity_binding(
            bound_user_id=bound_uid,
            bound_tenant_id=bound_tid,
            account_slot=bound_slot or self.hub_account,
            expected_user=expected_user,
            expected_tenant=expected_tenant,
            account=account,
        )
        # Fast pre-reject Phase 2C args before issuing any read lookup (0 network calls on rejected features).
        if to_chat or str(root or "").strip() or in_thread or mentions or rich or attachments or kwargs.get("image"):
            write_guard.validate_send_request(
                chat_id=chat_id,
                text=text,
                expected_sender_id=uid,
                reply_to=reply_to,
                root=root,
                to_chat=bool(to_chat),
                mentions=mentions,
                rich=bool(rich),
                in_thread=bool(in_thread),
                attachments=attachments,
                has_image=bool(kwargs.get("image")),
            )
        tmode = self._is_topic_chat_for_write(chat_id, fetch_remote=True)
        t_msg, t_tomb, t_miss = (None, False, False)
        if reply_to:
            t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, str(reply_to).strip(), fetch_remote=True)
        op_kind, validated = write_guard.validate_send_request(
            chat_id=chat_id,
            text=text,
            expected_sender_id=uid,
            reply_to=reply_to,
            root=root,
            to_chat=bool(to_chat),
            mentions=mentions,
            rich=bool(rich),
            in_thread=bool(in_thread),
            attachments=attachments,
            has_image=bool(kwargs.get("image")),
            topic_mode=tmode,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        if op_kind == "send_text":
            path = "/v1/conversations/%s/messages" % quote_segment(validated["chat_id"])
            body = {
                "client_id": cid,
                "text": validated["text"],
                "expected_sender_id": validated["expected_sender_id"],
            }
        else:
            path = "/v1/messages/%s/replies" % quote_segment(validated["reply_to"])
            body = {
                "client_id": cid,
                "chat_id": validated["chat_id"],
                "text": validated["text"],
                "reply_mode": "direct",
                "expected_sender_id": validated["expected_sender_id"],
            }
        try:
            status, doc = wclient.write_json(
                path,
                body,
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        return write_guard.validate_write_response(
            doc,
            op_kind=op_kind,
            http_status=status,
            expected_chat_id=validated["chat_id"],
        )

    def send_image(self, chat_id: str, path: str, **kwargs: Any) -> str:
        write_guard.validate_unsupported_op("send_image")
        return ""

    def send_file(self, chat_id: str, data: bytes, name: str, mime: str, **kwargs: Any) -> str:
        write_guard.validate_unsupported_op("send_file")
        return ""

    def edit(self, chat_id: str, message_id: str, text: str, **kwargs: Any) -> None:
        write_guard.validate_unsupported_op("edit")

    def recall(self, chat_id: str, message_id: str, **kwargs: Any) -> None:
        write_guard.validate_unsupported_op("recall")

    def react(self, chat_id: str, message_id: str, reaction: str, **kwargs: Any) -> None:
        write_guard.validate_unsupported_op("react")

    def unreact(self, chat_id: str, message_id: str, reaction: str, **kwargs: Any) -> None:
        write_guard.validate_unsupported_op("unreact")

    def mark_read(self, chat_id: str, message_id: str, position: int, **kwargs: Any) -> bool:
        write_guard.validate_unsupported_op("mark_read")
        return False

    def reply_doc_comment(self, doc_url: str, comment_id: str, text: str) -> str:
        write_guard.validate_unsupported_op("reply_doc_comment")
        return ""


def create(config: Dict[str, Any], data_dir: str) -> ExternalBackend:
    return ExternalBackend(config, data_dir)
