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
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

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
)

from .client import (
    BadSetting,
    EVENT_OPEN,
    ExternalClient,
    ExternalClientError,
    ExternalDown,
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

log = logging.getLogger("openmate.feishu.external")

PROTOCOL_VERSION = 1
MEMBERS_CACHE_TTL = 300.0
CHAT_META_CACHE_TTL = 300.0
BUFFER_LIMIT = 5000
READONLY_MSG = "当前外部飞书后端处于只读模式（Phase 2A），禁止执行写操作"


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


class ExternalBackend(Backend):
    """Thread-safe neutral read-only Feishu backend over protocol v1 HTTP/1.1 + SSE."""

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
        if not self.hub_url:
            raise BackendError("还没有配置外部飞书服务地址（hub_url）", "config")
        # Validate URL early without needing secrets yet (secrets are attached by core right after make_backend).
        self._validate_url_and_slot()

        self._lock = threading.Lock()
        self._client: Optional[ExternalClient] = None
        self._client_token: str = ""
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

    # ------------------------------------------------------------------ Phase 2A strict read-only write guards

    def send(self, chat_id: str, text: str, reply_to: Optional[str] = None, root: Optional[str] = None,
             to_chat: bool = False, **kwargs: Any) -> str:
        raise SendRejected(READONLY_MSG, status=403)

    def send_image(self, chat_id: str, path: str, **kwargs: Any) -> str:
        raise SendRejected(READONLY_MSG, status=403)

    def send_file(self, chat_id: str, data: bytes, name: str, mime: str, **kwargs: Any) -> str:
        raise SendRejected(READONLY_MSG, status=403)

    def edit(self, chat_id: str, message_id: str, text: str, **kwargs: Any) -> None:
        raise SendRejected(READONLY_MSG, status=403)

    def recall(self, chat_id: str, message_id: str, **kwargs: Any) -> None:
        raise SendRejected(READONLY_MSG, status=403)

    def react(self, chat_id: str, message_id: str, reaction: str, **kwargs: Any) -> None:
        raise SendRejected(READONLY_MSG, status=403)

    def unreact(self, chat_id: str, message_id: str, reaction: str, **kwargs: Any) -> None:
        raise SendRejected(READONLY_MSG, status=403)

    def mark_read(self, chat_id: str, message_id: str, position: int, **kwargs: Any) -> bool:
        raise SendRejected(READONLY_MSG, status=403)

    def create_chat(self, user_id: str, **kwargs: Any) -> str:
        raise SendRejected(READONLY_MSG, status=403)

    def reply_doc_comment(self, doc_url: str, comment_id: str, text: str) -> str:
        raise SendRejected(READONLY_MSG, status=403)


def create(config: Dict[str, Any], data_dir: str) -> ExternalBackend:
    return ExternalBackend(config, data_dir)
