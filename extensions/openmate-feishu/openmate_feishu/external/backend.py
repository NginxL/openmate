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
import base64
import hashlib
import http.client
import json
import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from openmate_core import views, write_gate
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
from openmate_core.paging import page_floor
from openmate_core.store import deterministic_client_id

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
    parse_timestamp,
)
from . import write_guard
from .rich import rich_text, rich_words

log = logging.getLogger("openmate.feishu.external")

PROTOCOL_VERSION = 1
MEMBERS_CACHE_TTL = 300.0
CHAT_META_CACHE_TTL = 300.0
CACHE_MAX = 512
CURSOR_FLUSH_INTERVAL = 2.0
FRAME_ATTEMPTS = 3
OP_CONFIG_CACHE_TTL = 60.0
BUFFER_LIMIT = 5000
HISTORY_WINDOWS = 20  # empty ones passed over in one read
READONLY_MSG = "当前外部飞书后端处于只读模式（或未配置写入密钥 hub_write_token），禁止执行写操作"


def _url_hash(url: str) -> str:
    return "sha256:" + hashlib.sha256((url or "").strip().encode("utf-8")).hexdigest()[:24]


def _cache_put(cache: dict, key: Any, value: Any) -> None:
    # Refresh insertion order when replacing an entry so a fresh read survives eviction.
    cache.pop(key, None)
    cache[key] = value
    if len(cache) > CACHE_MAX:
        cache.pop(next(iter(cache)))


def _unsent(message: str, *, status: int, code: str, kind: str = "unreachable") -> SendRejected:
    """Refused by a check made before the write. kind: what the check failed with (BackendError.kind): asked again only
    where that may pass, never a refusal."""
    error = SendRejected(message, status=status, code=code, unsent=True)
    error.transient = kind in ("unreachable", "rate_limited", "unknown")
    return error


def _translate_error(err: Exception) -> BackendError:
    if isinstance(err, BackendError):
        return err
    if isinstance(err, ExternalDown):
        return BackendError("外部飞书服务暂时连不上（%s）" % (str(err) or "连接中断"), "unreachable")
    if isinstance(err, ExternalClientError):
        code = err.code.upper()
        if err.status == 401 or code == "AUTH_REQUIRED":
            return CredentialsExpired("外部飞书服务认证已失效，请先在外部服务侧重新登录")
        if code == "CURSOR_EXPIRED":
            return BackendError(err.message or "外部服务的分页已失效，请重新读取", "unreachable")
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
        if err.status == 409 and code == "TARGET_UNVERIFIED":  # it could not check the message answered: nothing written
            return _unsent("暂时无法核验目标消息状态，未发出", status=409, code=code)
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


def _place_live(msg: Message, kind: str, topic: bool) -> None:
    """Where a live message shows (Message.placement), as the core reads it: "chat" for any message in a plain group's
    main stream, not only one that quotes another, "" in a direct chat and a topic group. The service leaves an
    ordinary main-stream message's placement empty, which the core takes for "not known" and answers in a thread
    opened on the request even where agent_reply_in_thread is off."""
    if kind == "dm" or topic:
        msg.placement = ""
    elif (kind == "group" and not msg.placement and not msg.root_id and not msg.thread_id
            and msg.thread_position is None and int(msg.position or 0) > 0):
        msg.placement = "chat"


class _ExternalReacted(dict):
    """Dict {message_id: positive_timestamp} carrying .types and .unasked for Core's _done_round."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.types: Dict[str, str] = {}
        self.unasked: set = set()


class ExternalBackend(Backend):
    """Thread-safe neutral Feishu backend over protocol v1 HTTP/1.1 + SSE (Phase 2A–2D graded read/write & settle)."""

    backend_id = "external"
    forbids_account_switch = True
    thread_to_chat = False  # to_chat is refused (write_guard): a reply in a thread shows in the thread alone
    supports_client_id = True
    signs_in_elsewhere = True
    feed_positions = False
    reconcile_provider = True
    strict_origin = True
    strict_recall_check = True
    require_reaction_timestamp = True
    auto_settle_by_own_msg = False
    has_mute = True
    archive_mute_fail_closed = True
    has_avatars = False
    reports_recalls = True
    members_fresh = False
    doc_auto_reply_supported = False
    formats_code_beside_at = True
    image_threads = True
    image_max_bytes = write_guard.IMAGE_MAX_BYTES
    topic_groups = True
    render_version = "ext1"

    on_reactions_changed: Optional[Callable[[List[str]], None]] = None
    on_threads_changed: Optional[Callable[[List[Tuple[str, str]], List[str]], None]] = None

    def __init__(self, config: Dict[str, Any], data_dir: str = "", *, clock: Callable[[], float] = time.time):
        self.config = dict(config or {})
        self.data_dir = data_dir
        self._clock = clock
        self.hub_url = str(self.config.get("hub_url") or "").strip()
        self.hub_account = str(self.config.get("hub_account") or "").strip()
        raw_mode = str(self.config.get("hub_write_mode") or "read_only").strip().lower()
        self.hub_write_mode = raw_mode if raw_mode in ("read_only", "confirm_only", "controlled_auto") else "read_only"
        if not self.hub_url:
            raise BackendError("还没有配置外部飞书服务地址（hub_url）", "config")
        # Validate URL early without needing secrets yet (secrets are attached by core right after make_backend).
        self._validate_url_and_slot()

        self._lock = threading.RLock()  # (reentrant: a sign-in is bound only while it is known to be still wanted)
        self._client: Optional[ExternalClient] = None
        self._client_token: str = ""
        self._write_client: Optional[ExternalWriteClient] = None
        self._sign_in = 0  # goes up at each sign-out: what began before one is not finished after it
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
        self._event_stream_id = ""
        self._event_cursor_key = ""
        self._event_cursor_dirty = False
        self._event_cursor_written_at = float("-inf")
        self._failed_frame: Tuple[str, str, str] = ("", "", "")
        self._frame_failures = 0
        self._upstream_state: str = "unknown"
        self._chat_meta: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._members_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
        self._user_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        self._op_config_cache: Optional[Tuple[float, Dict[str, Any]]] = None
        self._cap_overrides: Dict[str, bool] = {}
        self._takes_rich: Optional[bool] = None  # whether the service takes formatted texts; None: not asked yet
        self._active_threads: List[Tuple[str, str]] = []
        self._reads_only_depth = 0
        self.secrets: Dict[str, str] = {}

    def _cap(self, name: str) -> bool:
        if name in self._cap_overrides:
            return bool(self._cap_overrides[name])
        return not self.readonly_mode

    @property
    def can_format(self) -> bool:
        """Whether formatted texts can go out: the service says so (probe_health). Not asked yet (the send tools are
        described before the first connection): yes, a service that cannot refuses one, it never goes out as words."""
        return self._cap("can_format") and self._takes_rich is not False

    @can_format.setter
    def can_format(self, val: bool) -> None:
        self._cap_overrides["can_format"] = bool(val)

    def formatted_words(self, text: str, mentions: list) -> str:
        """Backend.formatted_words: the words as the service reads them back."""
        return rich_words(rich_text(text, [{"user_id": u, "name": n, "offset": at} for u, n, at in mentions or ()]))

    @property
    def can_mention(self) -> bool:
        return self._cap("can_mention")

    @can_mention.setter
    def can_mention(self, val: bool) -> None:
        self._cap_overrides["can_mention"] = bool(val)

    @property
    def can_send_images(self) -> bool:
        return self._cap("can_send_images")

    @can_send_images.setter
    def can_send_images(self, val: bool) -> None:
        self._cap_overrides["can_send_images"] = bool(val)

    @property
    def can_send_files(self) -> bool:
        return self._cap("can_send_files")

    @can_send_files.setter
    def can_send_files(self, val: bool) -> None:
        self._cap_overrides["can_send_files"] = bool(val)

    @property
    def can_recall(self) -> bool:
        return self._cap("can_recall")

    @can_recall.setter
    def can_recall(self, val: bool) -> None:
        self._cap_overrides["can_recall"] = bool(val)

    def _raw_write_token(self) -> str:
        return str((self.secrets or {}).get("hub_write_token") or "").strip()

    def _settle_flag(self, cfg_key: str) -> bool:
        if cfg_key in self._cap_overrides:
            return bool(self._cap_overrides[cfg_key])
        return bool((self.config or {}).get(cfg_key, False))

    @property
    def settle_remote_read(self) -> bool:
        return self._settle_flag("hub_settle_remote_read")

    @settle_remote_read.setter
    def settle_remote_read(self, val: bool) -> None:
        self._cap_overrides["hub_settle_remote_read"] = bool(val)

    @property
    def settle_own_reply(self) -> bool:
        return self._settle_flag("hub_settle_own_reply")

    @settle_own_reply.setter
    def settle_own_reply(self, val: bool) -> None:
        self._cap_overrides["hub_settle_own_reply"] = bool(val)

    @property
    def settle_done_mark(self) -> bool:
        return self._settle_flag("hub_settle_done_mark")

    @settle_done_mark.setter
    def settle_done_mark(self, val: bool) -> None:
        self._cap_overrides["hub_settle_done_mark"] = bool(val)

    @property
    def settle_own_reaction(self) -> bool:
        return self._settle_flag("hub_settle_own_reaction")

    @settle_own_reaction.setter
    def settle_own_reaction(self, val: bool) -> None:
        self._cap_overrides["hub_settle_own_reaction"] = bool(val)

    @property
    def read_states(self) -> bool:
        return self.settle_remote_read

    @read_states.setter
    def read_states(self, val: bool) -> None:
        self.settle_remote_read = bool(val)

    @property
    def read_states_enabled(self) -> bool:
        return self.settle_remote_read or self.settle_done_mark

    @property
    def done_marks(self) -> bool:
        return self.settle_done_mark or self.settle_own_reaction

    @done_marks.setter
    def done_marks(self, val: bool) -> None:
        self.settle_done_mark = bool(val)

    @property
    def effective_write_mode(self) -> str:
        """Resolved write mode ('read_only' | 'confirm_only' | 'controlled_auto').
        Automatically degrades to 'read_only' whenever hub_write_token is missing."""
        mode = str((self.config or {}).get("hub_write_mode") or self.hub_write_mode or "read_only").strip().lower()
        if mode not in ("confirm_only", "controlled_auto"):
            return "read_only"
        if not self._raw_write_token():
            return "read_only"
        return mode

    @property
    def readonly_mode(self) -> bool:
        """Strictly read-only when hub_write_mode is read_only OR hub_write_token is missing."""
        return self.effective_write_mode == "read_only"

    @property
    def bound_tenant_id(self) -> str:
        with self._lock:
            return self._bound_tenant_id

    def write_policy(self) -> write_gate.WritePolicy:
        mode = self.effective_write_mode
        if mode == "controlled_auto":
            return write_gate.CONTROLLED_AUTO_POLICY
        if mode == "confirm_only":
            return write_gate.CONFIRM_ONLY_2C_POLICY
        return write_gate.READ_ONLY_POLICY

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
            previous = self._bound_ids()
            # Never erase an already bound tenant or slot with an empty string.
            binding = (proof.user_id, proof.tenant_id or previous[1], proof.account_slot or previous[2] or self.hub_account)
            if previous[0] and previous != binding:
                self._reset_event_cursor(clear=True)
                self._sign_in += 1
                self._chat_meta.clear()
                self._members_cache.clear()
                self._user_cache.clear()
                self._active_threads.clear()
            self._bound_user_id, self._bound_tenant_id, self._bound_slot = binding
            self._bound_name = proof.display_name or proof.user_id
            self._signed_in = True
            if self._client is not None:
                self._client.set_expected_identity(self._bound_user_id, self._bound_tenant_id, self._bound_slot)
            if self._write_client is not None:
                self._write_client.set_expected_identity(self._bound_user_id, self._bound_tenant_id, self._bound_slot)

    def _load_event_cursor(self, uid: str, tid: str, slot: str) -> None:
        scope = json.dumps((self.hub_url, slot, tid, uid), separators=(",", ":"))
        key = "external.sse." + _url_hash(scope)
        if key == self._event_cursor_key:
            return
        self._event_cursor_key = key
        if not hasattr(self._store, "meta_get"):
            return
        try:
            saved = json.loads(self._store.meta_get(key) or "{}")
            if isinstance(saved, dict):
                self._last_event_id = str(saved.get("event_id") or "")
                self._event_stream_id = str(saved.get("stream_id") or "")
        except Exception:
            log.warning("external SSE cursor could not be loaded")

    def _flush_event_cursor(self, *, force: bool = False) -> None:
        if not self._event_cursor_dirty or not hasattr(self._store, "meta_set"):
            return
        now = float(self._clock())
        if not force and now - self._event_cursor_written_at < CURSOR_FLUSH_INTERVAL:
            return
        self._event_cursor_written_at = now
        try:
            self._store.meta_set(self._event_cursor_key, json.dumps({
                "event_id": self._last_event_id, "stream_id": self._event_stream_id,
            }, separators=(",", ":")))
        except Exception:
            log.warning("external SSE cursor could not be saved")
        else:
            self._event_cursor_dirty = False

    def _reset_event_cursor(self, *, clear: bool) -> None:
        if clear and self._bound_user_id and not self._event_cursor_key:
            self._load_event_cursor(*self._bound_ids())
        if clear and self._event_cursor_key and hasattr(self._store, "meta_set"):
            try:
                self._store.meta_set(self._event_cursor_key, "")
            except Exception:
                log.warning("external SSE cursor could not be cleared")
        else:
            self._flush_event_cursor(force=True)
        self._event_cursor_key = self._last_event_id = self._event_stream_id = ""
        self._event_cursor_dirty = False
        self._event_cursor_written_at = float("-inf")
        self._failed_frame = ("", "", "")
        self._frame_failures = 0

    def _clear_local_state(self, *, clear_cursor: bool) -> None:
        with self._lock:
            self._reset_event_cursor(clear=clear_cursor)
            conn = self._active_conn
            self._active_conn = None
            self._sign_in += 1
            self._signed_in = False
            self._bound_user_id = ""
            self._bound_tenant_id = ""
            self._bound_name = ""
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
        self._note_capabilities(doc)
        up = doc.get("upstream") if isinstance(doc.get("upstream"), dict) else {}
        if up.get("state"):
            with self._lock:
                self._upstream_state = str(up["state"])
        return doc

    def _note_capabilities(self, health: Dict[str, Any]) -> None:
        able = health.get("capabilities")
        self._takes_rich = isinstance(able, list) and "rich_text" in able

    def _ask_capabilities(self) -> None:
        """What the service takes now: it may be another version of it since the last connection. Not answered: as known."""
        try:
            doc = self._require_client().get_json("/v1/health", include_expected=False)
        except (ExternalClientError, ExternalDown, BackendError):
            return
        if isinstance(doc, dict) and doc.get("ok"):
            self._note_capabilities(doc)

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
        self._clear_local_state(clear_cursor=True)

    def close(self) -> None:
        self._closed = True
        self._clear_local_state(clear_cursor=False)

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
        with self._lock:
            sign_in = self._sign_in
        proof = self.verify_identity()
        if not proof.bootstrapped:
            raise BackendError("外部服务正在同步账号身份，暂未建立订阅", "unreachable")
        if proof.session_user_id and proof.session_user_id != proof.user_id:
            raise CredentialsExpired("外部服务会话账号与缓存身份不一致，已停止订阅")
        bound_uid, bound_tid, bound_slot = self._bound_ids()
        if bound_uid and proof.user_id != bound_uid:
            raise CredentialsExpired("外部服务当前账号已变化，已停止订阅以保护本地数据")
        if bound_tid and proof.tenant_id != bound_tid:
            raise CredentialsExpired("外部服务当前租户缺失或已变化，已停止订阅")
        if bound_slot and proof.account_slot != bound_slot:
            raise CredentialsExpired("外部服务当前账号槽位缺失或已变化，已停止订阅")
        if not bound_uid:
            with self._lock:  # (reentrant: _set_bound takes it too)
                if self._sign_in != sign_in or self._closed or stop.is_set():
                    return  # signed out while the service was asked: nobody is signed in again by that
                self._set_bound(proof)
            bound_uid, bound_tid, bound_slot = self._bound_ids()
        self._ask_capabilities()

        connection: Optional[http.client.HTTPConnection] = None

        def hold(conn: Optional[http.client.HTTPConnection]) -> None:
            nonlocal connection
            with self._lock:
                if conn is None:
                    if self._active_conn is connection:
                        self._active_conn = None
                elif self._sign_in == sign_in:
                    self._active_conn = conn
                connection = conn

        # Watch stop event so closing the socket wakes readline immediately.
        done_watching = threading.Event()

        def _stop_watcher() -> None:
            while not done_watching.is_set():
                if stop.wait(0.2):
                    with self._lock:
                        c = connection
                    if c is not None:
                        try:
                            c.close()
                        except Exception:
                            pass
                    return

        watcher = threading.Thread(target=_stop_watcher, name="openmate-ext-sse-stop", daemon=True)
        watcher.start()

        def _dispatch_message_payload(payload: Dict[str, Any], *, history: bool) -> None:
            cid = str(payload.get("chat_id") or "").strip()
            mid = str(payload.get("message_id") or "").strip()
            if mid.startswith("local:"):
                return
            raw_msg = payload.get("message")
            msg: Optional[Message] = None
            if isinstance(raw_msg, dict):
                kind, topic = self._live_chat_kind(cid)
                msg = normalize_message(raw_msg, bound_user_id=bound_uid, chat_topic_mode=topic)
                if msg is not None:
                    _place_live(msg, kind, topic)
            elif cid and mid:
                msg = self.message_detail(cid, mid)
                if msg is not None:
                    _place_live(msg, *self._live_chat_kind(cid))
            if msg is None or msg.is_local_placeholder:
                return
            sec = str(getattr(msg, "security_state", "normal") or "normal")
            if sec in ("recalled", "recalled_retained"):
                on_recalled(msg.chat_id, msg.id)
                self._deliver_history([msg], origin="history_backfill", account=bound_uid)
                return
            if sec != "normal":
                self._deliver_history([msg], origin="history_backfill", account=bound_uid)
                return
            if msg.edited is True:
                msg.origin_hint = "edit_update"
                self._deliver_history([msg], origin="edit_update", account=bound_uid)
                return
            if history:
                self._deliver_history([msg], origin="history_backfill", account=bound_uid)
            else:
                # A replay of a live event is still subject to the store's dedup and freshness checks.
                on_message(msg)

        def _dispatch(ev_type: str, payload: Dict[str, Any]) -> None:
            if ev_type == "resync_required":
                reason = str(payload.get("reason") or "resync_required")
                if self.on_resync_required is not None:
                    self.on_resync_required(reason)
                return

            if ev_type in ("message.upserted", "message.history"):
                _dispatch_message_payload(payload, history=ev_type == "message.history")
                return

            if ev_type == "message.recalled":
                cid = str(payload.get("chat_id") or "").strip()
                mid = str(payload.get("message_id") or "").strip()
                if cid and mid:
                    on_recalled(cid, mid)
                return

            if ev_type == "message.deleted":
                cid = str(payload.get("chat_id") or "").strip()
                mid = str(payload.get("message_id") or "").strip()
                if cid and mid:
                    self._handle_deleted_event(cid, mid, on_recalled, account=bound_uid)
                return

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
                return

            if ev_type == "conversation.updated":
                self._handle_conversation_update(payload)
                return

            if ev_type == "upstream.state":
                new_state = str(payload.get("state") or "offline").strip().lower()
                with self._lock:
                    prev_state = self._upstream_state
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
                with self._lock:
                    self._upstream_state = new_state
                return

        stream_id = ""

        def _advance(ev_id: str) -> None:
            if not ev_id:
                return
            with self._lock:
                if self._sign_in == sign_in and (ev_id, stream_id) != (self._last_event_id, self._event_stream_id):
                    self._last_event_id, self._event_stream_id = ev_id, stream_id
                    self._event_cursor_dirty = True
                    self._flush_event_cursor()

        def _consume(ev_type: str, ev_id: str, payload: Optional[Dict[str, Any]]) -> None:
            frame = (stream_id, ev_id, ev_type)
            try:
                if payload is not None:
                    _dispatch(ev_type, payload)
            except CredentialsExpired:
                raise
            except Exception:
                # Reconnect before retrying: the service may have superseded the frame since we read it.
                with self._lock:
                    if self._sign_in != sign_in:
                        raise
                    if self._failed_frame != frame:
                        self._failed_frame, self._frame_failures = frame, 0
                    self._frame_failures += 1
                    if self._frame_failures < FRAME_ATTEMPTS:
                        raise
                log.exception("external SSE abandoned a frame after repeated failures (%s)", ev_type)
                if self.on_resync_required is not None:
                    try:
                        self.on_resync_required("frame_failed")
                    except Exception:
                        log.exception("external SSE resync callback failed")
            with self._lock:
                if self._sign_in == sign_in and self._failed_frame == frame:
                    self._failed_frame, self._frame_failures = ("", "", ""), 0
            _advance(ev_id)

        pending: List[Tuple[str, str, Optional[Dict[str, Any]]]] = []
        overflow_id: Optional[str] = None
        ready = False
        try:
            with self._lock:
                if self._sign_in != sign_in or self._closed:
                    return
                self._load_event_cursor(bound_uid, bound_tid, bound_slot)
                last_id = self._last_event_id
                headers = {"X-OpenMate-Event-Stream": self._event_stream_id} if last_id and self._event_stream_id else {}
            for ev_type, ev_id, data_str in client.events(
                "/v1/events", last_event_id=last_id, stop=stop, hold=hold, headers=headers,
            ):
                with self._lock:
                    if self._sign_in != sign_in or stop.is_set():
                        return
                if ev_type == EVENT_OPEN:
                    continue
                try:
                    payload = json.loads(data_str) if data_str else {}
                except ValueError:
                    log.info("external SSE dropped invalid JSON frame (%s)", ev_type)
                    payload = None
                if not isinstance(payload, dict):
                    payload = None

                if ev_type == "ready":
                    if payload is None:
                        raise BackendError("外部事件流返回了无效的就绪帧，已断开订阅", "unreachable")
                    r_uid = str(payload.get("user_id") or "").strip()
                    r_tid = str(payload.get("tenant_id") or "").strip()
                    r_slot = str(payload.get("account_slot") or "").strip()
                    if ((bound_uid and r_uid != bound_uid)
                            or (bound_tid and r_tid != bound_tid)
                            or (bound_slot and r_slot != bound_slot)):
                        raise CredentialsExpired("外部事件流返回了缺失或不一致的账号身份，已断开订阅")
                    stream_id = str(payload.get("stream_id") or "")
                    if len(stream_id) > 64 or not stream_id.isascii() or not stream_id.replace("-", "").isalnum():
                        stream_id = ""
                    up_state = str(payload.get("upstream_state") or "offline").strip().lower()
                    if up_state == "live":
                        on_link("up", "")
                    else:
                        on_link("down", "外部服务上游链路状态：%s" % up_state)
                    with self._lock:
                        self._upstream_state = up_state
                    ready = True
                    for queued in pending:
                        with self._lock:
                            if self._sign_in != sign_in or stop.is_set():
                                return
                        _consume(*queued)
                    if overflow_id is not None:
                        if self.on_resync_required is not None:
                            self.on_resync_required("buffer_overflow")
                        _advance(overflow_id)
                    elif not pending and not last_id:
                        _advance(ev_id)
                    pending.clear()
                    overflow_id = None
                    continue

                if ready:
                    _consume(ev_type, ev_id, payload)
                elif len(pending) < BUFFER_LIMIT:
                    pending.append((ev_type, ev_id, payload))
                else:
                    overflow_id = ev_id
        except (ExternalClientError, ExternalDown) as e:
            if not stop.is_set():
                raise _translate_error(e)
        finally:
            done_watching.set()
            with self._lock:
                if self._sign_in == sign_in:
                    self._flush_event_cursor(force=True)
            hold(None)

    def _deliver_history(self, msgs: List[Message], *, origin: str = "history_backfill", account: str = "") -> None:
        if not msgs:
            return
        if self.on_history_checked is not None:
            self.on_history_checked(msgs, live=False, account=account or self._bound_user_id, origin=origin)
        elif self.on_history_for is not None:
            self.on_history_for(msgs, account or self._bound_user_id)
        elif self.on_history is not None:
            self.on_history(msgs)

    def _handle_deleted_event(self, chat_id: str, message_id: str, on_recalled: OnRecalled, *, account: str = "") -> None:
        """Verify message.deleted via GET /v1/messages/:id instead of blindly assuming recall.
        An authoritative 404 NOT_FOUND clears local content with a 'deleted' tombstone; transient errors wait."""
        status, detail = self._fetch_message_detail_status(chat_id, message_id)
        if status == "not_found":
            acct = account or self._bound_user_id or self.core_account
            if self._store is not None and hasattr(self._store, "mark_tombstone"):
                self._store.mark_tombstone(acct, chat_id, message_id, state="deleted", reason="deleted_404")
            else:
                self._deliver_history([Message(
                    id=message_id, chat_id=chat_id, position=0, type="SYSTEM", text="[这条消息已删除]",
                    blocked=True, security_state="deleted",
                )], origin="history_backfill", account=account)
            return
        if status in ("error", "refused"):
            raise BackendError("暂时无法核验已删除的消息", "unreachable")
        if detail is None:
            return
        sec = str(getattr(detail, "security_state", "normal") or "normal")
        if sec in ("recalled", "recalled_retained"):
            on_recalled(chat_id, message_id)
            self._deliver_history([detail], origin="history_backfill", account=account)
        elif sec == "deleted":
            self._deliver_history([detail], origin="history_backfill", account=account)

    # ------------------------------------------------------------------ conversations & metadata

    def _handle_conversation_update(self, payload: Dict[str, Any]) -> None:
        cid = str(payload.get("chat_id") or "").strip()
        reason = str(payload.get("reason") or "meta").strip().lower()
        if reason == "thread_cards":
            targets: List[Tuple[str, str]] = []
            unknown: List[str] = []
            threads = payload.get("threads")
            if isinstance(threads, list):
                for item in threads:
                    if not isinstance(item, dict) or not isinstance(item.get("root_id"), str):
                        continue
                    root = item["root_id"].strip()
                    chat = str(item.get("chat_id") or cid).strip()
                    if root:
                        if chat:
                            targets.append((chat, root))
                        else:
                            unknown.append(root)
            callback = self.on_threads_changed
            if callback is not None and (targets or unknown):
                known = {root for _, root in targets}
                callback(list(dict.fromkeys(targets)), list(dict.fromkeys(root for root in unknown if root not in known)))
            elif self.on_resync_required is not None:
                self.on_resync_required("thread_cards")
            return

        if not cid:
            return
        with self._lock:
            if reason == "members":
                self._members_cache.pop(cid, None)
                if cid in self._chat_meta:
                    self._chat_meta[cid][1].pop("member_count", None)
            elif reason == "meta":
                meta = payload.get("meta")
                if (not isinstance(meta, dict) or meta.get("kind") not in ("dm", "group")
                        or type(meta.get("topic_mode")) is not bool):
                    self._chat_meta.pop(cid, None)
                    return
                entry = self._chat_meta.get(cid)
                current = entry[1] if entry is not None else {}
                update = {"kind": meta["kind"], "topic_mode": meta["topic_mode"]}
                if isinstance(meta.get("name"), str):
                    update["name"] = meta["name"]
                if type(meta.get("member_count")) is int:
                    update["member_count"] = meta["member_count"]
                expired = entry is None or self._clock() - entry[0] >= CHAT_META_CACHE_TTL
                if "member_count" in update and current.get("member_count") != update["member_count"]:
                    self._members_cache.pop(cid, None)
                if expired or payload.get("meta_changed") is True or any(current.get(k) != v for k, v in update.items()):
                    self._remember_chat_meta(cid, {**({} if expired else current), **update})

    def _live_chat_kind(self, chat_id: str) -> Tuple[str, bool]:
        """("dm" | "group" | "" when not known, topic mode) of a live message's chat: what is known of it here, else
        asked. A group's is asked for again once the service said it changed (a group turns topics on and off): what
        the store kept is from before. Never in the way of the message: a failed read leaves what was known."""
        with self._lock:
            entry = self._chat_meta.get(chat_id)
        if entry is not None and entry[1].get("kind") and (self._clock() - entry[0]) < CHAT_META_CACHE_TTL:
            return str(entry[1]["kind"]), bool(entry[1].get("topic_mode", False))
        row = self._store.get_chat(chat_id) if self._store is not None else None
        kind = views.known_kind(row, chat_id)
        topic = kind == "group" and bool(row and row.get("topic"))
        if kind == "dm":
            return kind, topic
        try:
            chat = self.chat_info(chat_id)
            return str(chat.kind or ""), bool(chat.topic)
        except BackendError:
            return kind, topic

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
            _cache_put(self._chat_meta, chat_id, (float(self._clock()), dict(meta)))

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
                if meta.get("last_position"):  # the newest there: a chat with nothing newer is not read again
                    c.last_position = int(meta["last_position"])
                if (self.settle_remote_read or self.settle_done_mark) and meta.get("is_marked_unread"):
                    c.marked_unread = True
                elif self.settle_remote_read and meta.get("remote_read_verified") and meta.get("verified_read_position"):
                    c.read_position = int(meta["verified_read_position"])
                    c.remote_read_verified = True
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
        """Nothing means nothing is older: a page is a window of positions, and one whose messages are all gone is
        passed over (HISTORY_WINDOWS of them at most: what is older is not known then)."""
        for _ in range(HISTORY_WINDOWS):
            page = self.history_page(chat_id, before_position=before_position, tail=(before_position is None), limit=limit)
            if page["items"] or not page["has_older"]:
                return page["items"]
            before = page_floor(page, before_position)
            if before is None:
                break
            before_position, limit = before, 100
        raise BackendError("这个会话更早的消息暂时读不到", "unreachable")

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
        # (asked for by one of its replies, a thread comes with its own first message, and that reply among the others)
        first_id = root_msg.id if root_msg is not None else ""
        seen_ids = {first_id}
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
                m.root_id = first_id or (root_id if m.id != root_id else "")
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
            "sync_state": "partial" if isinstance(doc, dict) and doc.get("synced") is False else "ready",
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
        """Return ('ok', Message|None), ('not_found', None), ('refused', None) or ('error', None) without conflating
        404 with errors, nor a refusal with what may pass."""
        client = self._require_client()
        try:
            doc = client.get_json("/v1/messages/%s" % quote_segment(message_id))
        except ExternalClientError as e:
            if e.status == 404 or e.code.upper() == "NOT_FOUND":
                return "not_found", None
            return ("refused" if _translate_error(e).kind in ("rejected", "config", "expired") else "error"), None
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

    def chat_read_states(self, chat_ids: List[str]) -> Dict[str, dict]:
        """Graded remote-read and verified done-mark lookup (Dimensions 1 & 3).

        - Returns {} immediately when both hub_settle_remote_read and hub_settle_done_mark are False.
        - Remote read_position is emitted ONLY when remote_read_verified=True, not local_read_polluted,
          and not is_marked_unread.
        - When is_marked_unread=True, emits {'marked_unread': True} to veto and reset local read_position.
        - Done state is emitted ONLY when hub_settle_done_mark=True, done_verified=True, not is_marked_unread,
          and (when done=True) done_at > 0.
        """
        allow_read = self.settle_remote_read
        allow_done = self.settle_done_mark
        if not (allow_read or allow_done):
            return {}
        client = self._require_client()
        ids = list(dict.fromkeys(str(c).strip() for c in (chat_ids or []) if str(c).strip()))
        out: Dict[str, dict] = {}
        any_ok = False
        last_err: Optional[Exception] = None
        for cid in ids:
            try:
                doc = client.get_json("/v1/conversations/%s" % quote_segment(cid))
            except ExternalClientError as e:
                if e.status == 401:
                    raise _translate_error(e)
                if e.status in (403, 404):
                    any_ok = True
                    out[cid] = {"unreadable": True}
                    continue
                last_err = e
                continue
            except ExternalDown as e:
                last_err = e
                continue
            if not isinstance(doc, dict):
                continue
            any_ok = True
            _, meta = normalize_conversation(doc)
            self._remember_chat_meta(cid, meta)
            if meta.get("unreadable"):
                out[cid] = {"unreadable": True}
                continue
            st: Dict[str, Any] = {"unreadable": False}
            if meta.get("is_marked_unread"):
                st["marked_unread"] = True
                if allow_done:
                    st["done"] = False
            else:
                if allow_read and meta.get("remote_read_verified") and meta.get("verified_read_position"):
                    st["read_position"] = int(meta["verified_read_position"])
                    if meta.get("last_position"):
                        st["last_position"] = int(meta["last_position"])
                if allow_done and meta.get("done_verified"):
                    if meta.get("done"):
                        done_at = float(meta.get("done_at") or 0.0)
                        if done_at > 0.0:
                            st["done"] = True
                            st["done_at"] = done_at
                    else:
                        st["done"] = False
            out[cid] = st
        if not any_ok and last_err is not None and ids:
            raise _translate_error(last_err)
        return out

    def chat_done_states(self, chat_ids: List[str]) -> Dict[str, Optional[float]]:
        """Graded completion-mark lookup (Dimension 3).

        Active ONLY when hub_settle_done_mark=True. Requires done_verified=True, not is_marked_unread,
        and a positive completion timestamp (done_at > 0) when done=True; refuses timestamp-less done flags.
        """
        if not self.settle_done_mark:
            return {}
        client = self._require_client()
        ids = list(dict.fromkeys(str(c).strip() for c in (chat_ids or []) if str(c).strip()))
        out: Dict[str, Optional[float]] = {}
        any_ok = False
        last_err: Optional[Exception] = None
        for cid in ids:
            try:
                doc = client.get_json("/v1/conversations/%s" % quote_segment(cid))
            except ExternalClientError as e:
                if e.status == 401:
                    raise _translate_error(e)
                last_err = e
                continue
            except ExternalDown as e:
                last_err = e
                continue
            if not isinstance(doc, dict):
                continue
            any_ok = True
            _, meta = normalize_conversation(doc)
            self._remember_chat_meta(cid, meta)
            if meta.get("is_marked_unread"):
                out[cid] = None
                continue
            if not meta.get("done_verified"):
                continue
            if meta.get("done"):
                done_at = float(meta.get("done_at") or 0.0)
                if done_at > 0.0:
                    out[cid] = done_at
            else:
                out[cid] = None
        if not any_ok and last_err is not None and ids:
            raise _translate_error(last_err)
        return out

    def my_reactions(self, message_ids: List[str], ignore: Tuple[str, ...] = ()) -> Dict[str, float]:
        """Graded own-reaction settlement lookup (Dimension 4).

        Active ONLY when hub_settle_own_reaction=True.
        Hard fallback rule: if the external API does NOT supply a precise positive timestamp for the user's
        own reaction (mine_at / reacted_at / my_reacted_at / created_at / timestamp > 0), NEVER fabricate a
        timestamp and NEVER auto-settle based on bare mine / is_mine alone.
        """
        out = _ExternalReacted()
        if not self.settle_own_reaction:
            return out
        client = self._require_client()
        ids = list(dict.fromkeys(str(m).strip() for m in (message_ids or []) if str(m).strip()))
        ignore_set = {str(x).strip().upper() for x in (ignore or ()) if str(x).strip()}
        any_ok = False
        last_err: Optional[Exception] = None
        for mid in ids:
            try:
                doc = client.get_json("/v1/messages/%s/reactions" % quote_segment(mid))
            except ExternalClientError as e:
                if e.status == 401:
                    raise _translate_error(e)
                last_err = e
                out.unasked.add(mid)
                continue
            except ExternalDown as e:
                last_err = e
                out.unasked.add(mid)
                continue
            any_ok = True
            items = doc.get("items") if isinstance(doc, dict) and isinstance(doc.get("items"), list) else []
            best_ts = 0.0
            best_key = ""
            for r in items:
                if not isinstance(r, dict):
                    continue
                if not (bool(r.get("mine")) or bool(r.get("is_mine"))):
                    continue
                key = str(r.get("key") or "").strip()
                if not key or key.upper() in ignore_set:
                    continue
                raw_ts = None
                for field in ("mine_at", "reacted_at", "my_reacted_at", "created_at", "timestamp"):
                    if r.get(field) is not None:
                        raw_ts = r.get(field)
                        break
                ts = parse_timestamp(raw_ts)
                if ts <= 0.0:
                    log.debug(
                        "external my_reactions: skipping mine reaction %s on %s because no precise timestamp was provided",
                        key, mid,
                    )
                    continue
                if ts > best_ts:
                    best_ts = ts
                    best_key = key
            if best_ts > 0.0 and best_key:
                out[mid] = best_ts
                out.types[mid] = best_key
        if not any_ok and last_err is not None and ids:
            raise _translate_error(last_err)
        return out

    # ------------------------------------------------------------------ members & users

    def chat_members(self, chat_id: str, *, fresh: bool = False) -> List[dict]:
        """Read-only group members via GET /v1/conversations/:id/members (never /members/entities)."""
        now = float(self._clock())
        if not fresh:
            with self._lock:
                cached = self._members_cache.get(chat_id)
            if cached is not None and (now - cached[0]) < MEMBERS_CACHE_TTL:
                return [dict(x) for x in cached[1]]

        try:
            roster, partial = self._read_roster(chat_id)
        except ExternalClientError as e:
            if e.code.upper() != "CURSOR_EXPIRED":
                raise _translate_error(e)
            try:  # the group changed while it was read: once more from its first page
                roster, partial = self._read_roster(chat_id)
            except (ExternalClientError, ExternalDown) as again:
                raise _translate_error(again)
        except ExternalDown as e:
            raise _translate_error(e)

        with self._lock:
            meta_entry = self._chat_meta.get(chat_id)
        if meta_entry is not None:
            mc = int(meta_entry[1].get("member_count") or 0)
            if mc > 0 and len(roster) < mc:
                partial = True

        for item in roster:
            item["partial"] = partial
        with self._lock:
            _cache_put(self._members_cache, chat_id, (now, [dict(x) for x in roster]))
        return roster

    def _read_roster(self, chat_id: str) -> Tuple[List[Dict[str, Any]], bool]:
        """The members, and whether some may be missing."""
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
            doc = client.get_json("/v1/conversations/%s/members" % quote_segment(chat_id), query=q)
            if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
                partial = True
                break
            if doc.get("partial"):
                partial = True
            for raw in doc["items"]:
                m = normalize_member(raw, partial=False)
                if m is None:
                    partial = True
                    continue
                if m["id"] not in seen_ids:
                    seen_ids.add(m["id"])
                    roster.append(m)
            has_more = bool(doc.get("has_more"))
            nxt = str(doc.get("next_cursor") or "").strip()
            if has_more and not nxt:
                partial = True
                break
            if not has_more:
                break
            if nxt in seen_cursors:
                partial = True
                break
            seen_cursors.add(nxt)
            cursor = nxt
        else:
            partial = True
        return roster, partial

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
            _cache_put(self._user_cache, key, (now, dict(doc)))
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
            if at_me and ((chat and h["chat"] != chat) or (sender and h["sender"] != sender)):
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

    # ------------------------------------------------------------------ Phase 2B/2C controlled writes

    def invalidate_operation_config_cache(self) -> None:
        with self._lock:
            self._op_config_cache = None

    def operation_config(self, *, fresh: bool = False) -> Dict[str, Any]:
        """Read dynamic edit/recall windows via read-only GET /v1/messages/operation-config (short TTL cache).

        Falls back conservatively to 24h / 4000 chars on any failure; always takes min(local, server).
        """
        now = float(self._clock())
        if not fresh:
            with self._lock:
                cached = self._op_config_cache
            if cached is not None and (now - cached[0]) < OP_CONFIG_CACHE_TTL:
                return dict(cached[1])
        try:
            client = self._require_client()
            doc = client.get_json("/v1/messages/operation-config")
            eff = write_guard.effective_operation_config(doc)
        except (ExternalClientError, ExternalDown, BackendError, OverflowError, ValueError, TypeError):
            return write_guard.effective_operation_config(None)
        with self._lock:
            self._op_config_cache = (now, dict(eff))
        return eff

    def _inspect_chat_for_write(self, chat_id: str, *, fetch_remote: bool = True) -> Tuple[str, bool]:
        """Fail-closed chat kind & topic-mode check before writes.

        Returns (chat_kind, topic_mode) where chat_kind is 'dm', 'group', or ''.
        On actual writes (fetch_remote=True), ALWAYS refreshes via read-only GET /v1/conversations/:id
        and raises SendRejected (fail-closed) whenever the conversation type cannot be verified.
        """
        if not fetch_remote:
            kind = ""
            topic = False
            with self._lock:
                entry = self._chat_meta.get(chat_id)
            if entry is not None:
                kind = str(entry[1].get("kind") or "").strip().lower()
                topic = bool(entry[1].get("topic_mode", False))
            if self._store is not None:
                row = self._store.get_chat(chat_id)
                if row is not None:
                    if not kind:
                        kind = str(row.get("kind") or "").strip().lower()
                    if row.get("topic"):
                        topic = True
            return kind, topic
        try:
            chat = self.chat_info(chat_id)
            return str(chat.kind or "").strip().lower(), bool(chat.topic)
        except BackendError as e:
            status = 404 if e.kind == "not_found" else (403 if e.kind == "rejected" else 503)
            raise _unsent(
                "无法核验目标会话类型（%s），为避免误发已拒绝发送" % (e.message or e.kind),
                status=status,
                code="CHAT_TYPE_UNVERIFIED",
                kind=e.kind,
            )

    def _is_topic_chat_for_write(self, chat_id: str, *, fetch_remote: bool = True) -> bool:
        _, tmode = self._inspect_chat_for_write(chat_id, fetch_remote=fetch_remote)
        return tmode

    def _members_for_mentions(self, chat_id: str, chat_kind: str, *, fetch_remote: bool = True) -> Optional[List[Dict[str, Any]]]:
        """Fail-closed group member roster lookup for real @ mention validation.

        On actual group writes (fetch_remote=True, chat_kind != 'dm'), failure to read the roster raises
        SendRejected rather than falling open to None; empty or partial rosters are returned verbatim so
        write_guard.validate_mentions rejects them fail-closed.
        """
        if chat_kind == "dm" or not chat_id:
            return None
        if not fetch_remote:
            with self._lock:
                cached = self._members_cache.get(chat_id)
            return [dict(x) for x in cached[1]] if cached is not None else None
        try:
            return self.chat_members(chat_id)
        except BackendError as e:
            status = 404 if e.kind == "not_found" else (403 if e.kind == "rejected" else 503)
            raise _unsent(
                "无法获取群成员列表以核验 @ 身份（%s），已拒绝发送" % (e.message or e.kind),
                status=status,
                code="MENTION_MEMBERS_UNVERIFIED",
                kind=e.kind,
            )

    def _inspect_reply_target(self, chat_id: str, target_id: str, *, fetch_remote: bool = True) -> Tuple[Any, bool, bool]:
        """Return (target_msg, target_tombstoned, target_missing) using only read-scoped checks.

        During actual writes (fetch_remote=True), ALWAYS refreshes via read-only GET /v1/messages/:id
        after fast-rejecting obvious local tombstones/blocks/wrong-chat rows, and merges thread indicators
        from both local and remote views so no thread or recall state is ever missed.
        """
        acct = self._bound_user_id or self.core_account
        local_row = None
        if self._store is not None:
            if hasattr(self._store, "is_tombstoned") and self._store.is_tombstoned(acct, chat_id, target_id):
                return None, True, False
            local_row = self._store.message(chat_id, target_id)
            if local_row is not None:
                # Fast-reject if local record already proves blocked/recalled/system.
                if local_row.get("blocked") or str(local_row.get("type") or "").upper() == "SYSTEM":
                    return local_row, False, False
            else:
                # Also check if target_id exists in a DIFFERENT local chat (wrong-chat guard).
                other_row = self._store.find_message(target_id)
                if other_row is not None and str(other_row.get("chat_id") or "") != chat_id:
                    return other_row, False, False
        if not fetch_remote:
            return local_row, False, False
        status, detail = self._fetch_message_detail_status(chat_id, target_id)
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
                if not detail.at and float(local_row.get("at") or 0) > 0:
                    detail.at = float(local_row["at"])
            return detail, False, False
        # Remote verification failed -> fail closed (do not send blindly).
        raise _unsent("暂时无法核验目标消息状态，未发出", status=503, code="REPLY_TARGET_UNVERIFIED",
                      kind="rejected" if status == "refused" else "unreachable")

    def check_write_describe(self, op_kind: str, params: Dict[str, Any]) -> None:
        """Pre-confirmation validation called by write_gate.check_describe before showing a confirmation card."""
        if self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        if op_kind not in write_guard.PHASE_2C_ALLOWED_OPS:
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
        if op_kind == "send_image":
            if bool(params.get("to_chat", False)):
                raise SendRejected(
                    "当前外部后端不支持将图片同时同步到群主流（to_chat=True），未发出",
                    status=403,
                    code="UNSUPPORTED_TO_CHAT",
                )
            img_path = str(params.get("image_path") or "").strip()
            if img_path:
                write_guard.validate_image_file(img_path)
            return
        if op_kind == "send_file":
            if bool(params.get("to_chat", False)):
                raise SendRejected(
                    "当前外部后端不支持将文件同时同步到群主流（to_chat=True），未发出",
                    status=403,
                    code="UNSUPPORTED_TO_CHAT",
                )
            return
        if op_kind == "edit":
            chat_id = str(params.get("chat_id") or params.get("chat") or "").strip()
            mid = str(params.get("message_id") or "").strip()
            text = params.get("text")
            t_msg, t_tomb, t_miss = (None, False, False)
            if chat_id and mid:
                t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, mid, fetch_remote=False)
            write_guard.validate_edit_request(
                chat_id=chat_id,
                message_id=mid,
                text=text if isinstance(text, str) else "",
                expected_sender_id=uid,
                op_config=self.operation_config(),
                now=float(self._clock()),
                target_msg=t_msg,
                target_tombstoned=t_tomb,
                target_missing=t_miss,
            )
            return
        if op_kind == "recall":
            chat_id = str(params.get("chat_id") or params.get("chat") or "").strip()
            mid = str(params.get("message_id") or "").strip()
            t_msg, t_tomb, t_miss = (None, False, False)
            if chat_id and mid:
                t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, mid, fetch_remote=False)
            write_guard.validate_recall_request(
                chat_id=chat_id,
                message_id=mid,
                expected_sender_id=uid,
                op_config=self.operation_config(),
                now=float(self._clock()),
                target_msg=t_msg,
                target_tombstoned=t_tomb,
                target_missing=t_miss,
            )
            return
        if op_kind in ("react", "unreact"):
            chat_id = str(params.get("chat_id") or params.get("chat") or "").strip()
            mid = str(params.get("message_id") or "").strip()
            key = params.get("key")
            t_msg, t_tomb, t_miss = (None, False, False)
            if chat_id and mid:
                t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, mid, fetch_remote=False)
            write_guard.validate_reaction_request(
                chat_id=chat_id,
                message_id=mid,
                key=key if isinstance(key, str) else "",
                expected_sender_id=uid,
                target_msg=t_msg,
                target_tombstoned=t_tomb,
                target_missing=t_miss,
            )
            return
        if op_kind == "mark_read":
            chat_id = str(params.get("chat_id") or params.get("chat") or "").strip()
            mid = str(params.get("message_id") or "").strip()
            t_msg, t_tomb, t_miss = (None, False, False)
            pos = 1
            if chat_id and mid:
                t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, mid, fetch_remote=False)
                if t_msg is not None:
                    raw_pos = t_msg.get("position") if isinstance(t_msg, dict) else getattr(t_msg, "position", 0)
                    pos = int(raw_pos or 0)
            write_guard.validate_mark_read_request(
                chat_id=chat_id,
                message_id=mid,
                position=pos,
                expected_sender_id=uid,
                target_msg=t_msg,
                target_tombstoned=t_tomb,
                target_missing=t_miss,
            )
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
        ckind, tmode = self._inspect_chat_for_write(chat_id, fetch_remote=False) if chat_id else ("", False)
        t_msg, t_tomb, t_miss = (None, False, False)
        r_msg, r_tomb, r_miss = (None, False, False)
        target_id = reply_to or root
        if chat_id and target_id:
            t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, target_id, fetch_remote=False)
        if chat_id and root and root != target_id:
            r_msg, r_tomb, r_miss = self._inspect_reply_target(chat_id, root, fetch_remote=False)
        members = self._members_for_mentions(chat_id, ckind, fetch_remote=False) if params.get("mentions") else None
        write_guard.validate_send_request(
            chat_id=chat_id,
            text=str(params.get("text") or ""),
            expected_sender_id=uid,
            reply_to=reply_to,
            root=root,
            to_chat=bool(params.get("to_chat", False)),
            mentions=params.get("mentions"),
            rich=bool(params.get("rich", False)),
            editor_type=str(params.get("editor_type") or ""),
            in_thread=bool(params.get("in_thread", False)),
            attachments=params.get("attachments"),
            has_image=bool(params.get("has_image", False)),
            topic_mode=tmode,
            chat_kind=ckind,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
            root_msg=r_msg,
            root_tombstoned=r_tomb,
            root_missing=r_miss,
            members=members,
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
        """Controlled create_dm: POST /v1/conversations/dm with strict peer_id verification."""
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
        editor_type: str = "",
        account: str = "",
        in_thread: bool = False,
        expected_user: str = "",
        expected_tenant: str = "",
        attachments: Any = None,
        before_send: Optional[Callable[[], None]] = None,
        **kwargs: Any,
    ) -> str:
        """Phase 2C controlled send: plain or formatted text (rich: the Markdown subset), main-stream direct quote,
        opening thread, thread reply, topic group send/reply, and unambiguous real @ mentions. NEVER silently
        downgrades."""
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
        # Fast pre-reject hard prohibitions and malformed text/mentions before any network calls (0 HTTP calls).
        if rich and not self.can_format:
            raise SendRejected("外部飞书服务不支持带格式的消息，未发出", status=403, code="UNSUPPORTED_RICH_TEXT")
        if to_chat or rich or str(editor_type or "").strip().lower() == "markdown" or attachments:
            write_guard.validate_send_request(
                chat_id=chat_id,
                text=text,
                expected_sender_id=uid,
                reply_to=reply_to,
                root=root,
                to_chat=bool(to_chat),
                mentions=mentions,
                rich=bool(rich),
                editor_type=editor_type,
                in_thread=bool(in_thread),
                attachments=attachments,
            )
        if mentions:
            write_guard.validate_mentions(
                text if isinstance(text, str) else "",
                mentions,
                expected_sender_id=uid,
                editor_type=editor_type,
            )
        ckind, tmode = self._inspect_chat_for_write(chat_id, fetch_remote=True)
        rep_s = str(reply_to or "").strip() or None
        root_s = str(root or "").strip() or None
        target_id = rep_s or root_s
        t_msg, t_tomb, t_miss = (None, False, False)
        r_msg, r_tomb, r_miss = (None, False, False)
        if target_id:
            t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, target_id, fetch_remote=True)
        if root_s and root_s != target_id:
            r_msg, r_tomb, r_miss = self._inspect_reply_target(chat_id, root_s, fetch_remote=True)
        members = self._members_for_mentions(chat_id, ckind, fetch_remote=True) if mentions else None
        op_kind, validated = write_guard.validate_send_request(
            chat_id=chat_id,
            text=text,
            expected_sender_id=uid,
            reply_to=rep_s,
            root=root_s,
            to_chat=bool(to_chat),
            mentions=mentions,
            rich=bool(rich),
            editor_type=editor_type,
            in_thread=bool(in_thread),
            attachments=attachments,
            topic_mode=tmode,
            chat_kind=ckind,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
            root_msg=r_msg,
            root_tombstoned=r_tomb,
            root_missing=r_miss,
            members=members,
            require_members=bool(mentions and ckind != "dm"),
        )
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        if op_kind == "send_text":
            path = "/v1/conversations/%s/messages" % quote_segment(validated["chat_id"])
            body: Dict[str, Any] = {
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
                "reply_mode": validated["reply_mode"],
                "expected_sender_id": validated["expected_sender_id"],
            }
            if validated["reply_mode"] == "thread" and validated["root_id"]:
                body["expected_root_id"] = validated["root_id"]
        if validated.get("mentions"):
            body["mentions"] = validated["mentions"]
        if validated.get("rich"):
            body["rich"] = validated["rich"]
        if before_send is not None:  # all that is asked first was asked: whether it is still to go
            before_send()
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
            # 404/409 from /replies maps directly to SendRejected; NEVER downgrades to direct or main stream.
            raise _translate_write_error(e)
        mid = write_guard.validate_write_response(
            doc,
            op_kind=op_kind,
            http_status=status,
            expected_chat_id=validated["chat_id"],
        )
        if isinstance(doc, dict) and str(doc.get("root_id") or "").strip():
            self.register_active_thread(validated["chat_id"], str(doc["root_id"]).strip())
        elif op_kind == "send_thread_reply":
            self.register_active_thread(validated["chat_id"], validated.get("root_id") or validated["reply_to"])
        return mid

    def _preupload_image(
        self,
        wclient: ExternalWriteClient,
        img: Dict[str, Any],
        *,
        send_client_id: str,
        chat_id: str,
        uid: str,
        tid: str,
        slot: str,
    ) -> str:
        """Idempotent sharded pre-upload via POST /v1/uploads/images. Returns remote image key."""
        img_sha = hashlib.sha256(img["data"]).hexdigest()
        upload_op_key = "upload-image:%s" % send_client_id
        upload_cid = deterministic_client_id(uid, upload_op_key, 0)
        store = self._store
        backend_gen = 0
        if store is not None and hasattr(store, "meta_get"):
            try:
                backend_gen = int(store.meta_get("backend_gen") or 0)
            except (TypeError, ValueError):
                backend_gen = 0
        wj_claimed = False
        if store is not None and hasattr(store, "write_journal_get"):
            existing = store.write_journal_get(upload_op_key, 0)
            if existing is not None:
                st = str(existing.get("state") or "")
                old_dig = str(existing.get("request_digest") or "")
                if st == "confirmed":
                    if old_dig and old_dig != img_sha:
                        raise SendRejected("图片预上传 client_id 已被用于另一张图片，已拒绝重传", status=409,
                                           code="UPLOAD_DIGEST_MISMATCH")
                    res_key = str((existing.get("result") or {}).get("key") or "").strip()
                    if res_key:
                        return res_key
                elif st in ("pending", "uncertain"):
                    raise UncertainWriteError("上一次图片预上传结果不确定或仍在进行中，拒绝重复上传",
                                              code="IMAGE_UPLOAD_UNCERTAIN")
        if store is not None and hasattr(store, "write_journal_claim"):
            outcome, wrow = store.write_journal_claim(
                upload_op_key,
                0,
                account_id=uid,
                tenant_id=tid,
                backend_id=self.backend_id,
                backend_gen=backend_gen,
                op_kind="upload_image",
                source="upload",
                chat_id=chat_id,
                client_id=upload_cid,
                request_digest=img_sha,
                allow_retry_definite=True,
            )
            if outcome == "confirmed":
                res_key = str((wrow.get("result") or {}).get("key") or "").strip()
                if res_key:
                    return res_key
            if outcome == "digest_mismatch":
                raise SendRejected("图片预上传 client_id 已被用于另一张图片，已拒绝重传", status=409,
                                   code="UPLOAD_DIGEST_MISMATCH")
            if outcome != "claimed":
                raise UncertainWriteError("上一次图片预上传结果不确定或仍在进行中，拒绝重复上传",
                                          code="IMAGE_UPLOAD_UNCERTAIN")
            wj_claimed = True

        body = {
            "client_id": upload_cid,
            "data_base64": base64.b64encode(img["data"]).decode("ascii"),
            "name": img["name"],
            "mime_type": img["mime_type"],
        }
        try:
            up_status, up_doc = wclient.write_json(
                "/v1/uploads/images",
                body,
                client_id=upload_cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
                timeout=60.0,
            )
            key = write_guard.validate_image_upload_response(up_doc, http_status=up_status)
        except UncertainWriteError as e:
            if wj_claimed and store is not None:
                store.write_journal_finish(
                    upload_op_key, 0, "uncertain",
                    http_status=int(e.status or 0), error_code=e.code or "IMAGE_UPLOAD_INVALID",
                    result={"error": e.message},
                )
            raise
        except SendRejected as e:
            if wj_claimed and store is not None:
                store.write_journal_finish(
                    upload_op_key, 0, "failed_definite",
                    http_status=int(e.status or 0), error_code=e.code or "IMAGE_UPLOAD_FAILED",
                    result={"error": e.message},
                )
            raise
        except (ExternalClientError, ExternalDown) as e:
            translated = _translate_write_error(e)
            if isinstance(translated, SendRejected):
                if wj_claimed and store is not None:
                    st = "rejected" if int(getattr(translated, "status", 0) or 0) == 403 else "failed_definite"
                    store.write_journal_finish(
                        upload_op_key, 0, st,
                        http_status=int(getattr(translated, "status", 0) or 0),
                        error_code=str(getattr(translated, "code", "") or "IMAGE_UPLOAD_FAILED"),
                        result={"error": translated.message},
                    )
                raise translated
            if wj_claimed and store is not None:
                store.write_journal_finish(
                    upload_op_key, 0, "uncertain",
                    http_status=int(getattr(translated, "status", 0) or 0),
                    error_code=str(getattr(translated, "code", "") or "IMAGE_UPLOAD_UNCERTAIN"),
                    result={"error": translated.message},
                )
            raise UncertainWriteError(
                "图片预上传结果不确定（%s），不会自动重传" % (translated.message or "外部服务异常"),
                status=int(getattr(translated, "status", 503) or 503),
                code="IMAGE_UPLOAD_UNCERTAIN",
            )
        if wj_claimed and store is not None:
            store.write_journal_finish(
                upload_op_key, 0, "confirmed",
                chat_id=chat_id, http_status=200,
                result={"key": key, "name": img["name"], "size": img["size"]},
            )
        return key

    def send_image(
        self,
        chat_id: str,
        path: str,
        reply_to: Optional[str] = None,
        root: Optional[str] = None,
        to_chat: bool = False,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        in_thread: bool = False,
        **kwargs: Any,
    ) -> str:
        """Phase 2C pre-upload image send (main stream, direct quote, opening thread, thread/topic reply).

        Always validates PNG/JPEG and raw size <= 7.5 MiB, validates target placement first, pre-uploads via
        POST /v1/uploads/images, then posts to /v1/conversations/:id/messages or /v1/messages/:id/replies
        with images=[{id, key, name}] and \\uFFFC<id>\\uFFFC placeholder. NEVER calls /conversations/:id/images.
        """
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
        if to_chat:
            raise SendRejected(
                "当前外部后端不支持将图片同时同步到群主流（to_chat=True），未发出",
                status=403,
                code="UNSUPPORTED_TO_CHAT",
            )
        img = write_guard.validate_image_file(path)

        # Validate chat & target placement BEFORE uploading any bytes.
        ckind, tmode = self._inspect_chat_for_write(chat_id, fetch_remote=True)
        rep_s = str(reply_to or "").strip() or None
        root_s = str(root or "").strip() or None
        target_id = rep_s or root_s
        t_msg, t_tomb, t_miss = (None, False, False)
        r_msg, r_tomb, r_miss = (None, False, False)
        if target_id:
            t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, target_id, fetch_remote=True)
        if root_s and root_s != target_id:
            r_msg, r_tomb, r_miss = self._inspect_reply_target(chat_id, root_s, fetch_remote=True)

        img_id = "img_1"
        placeholder = "\uFFFC%s\uFFFC" % img_id
        op_kind, validated = write_guard.validate_send_request(
            chat_id=chat_id,
            text=placeholder,
            expected_sender_id=uid,
            reply_to=rep_s,
            root=root_s,
            to_chat=bool(to_chat),
            in_thread=bool(in_thread),
            images=[{"id": img_id, "key": "pending", "name": img["name"]}],
            topic_mode=tmode,
            chat_kind=ckind,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
            root_msg=r_msg,
            root_tombstoned=r_tomb,
            root_missing=r_miss,
        )

        cid = str(client_id or "").strip() or str(uuid.uuid4())
        uploaded_key = self._preupload_image(
            wclient, img, send_client_id=cid, chat_id=validated["chat_id"], uid=uid, tid=tid, slot=slot
        )
        images_wire = [{"id": img_id, "key": uploaded_key, "name": img["name"]}]
        if op_kind == "send_text":
            req_path = "/v1/conversations/%s/messages" % quote_segment(validated["chat_id"])
            body: Dict[str, Any] = {
                "client_id": cid,
                "text": placeholder,
                "expected_sender_id": uid,
                "images": images_wire,
            }
        else:
            req_path = "/v1/messages/%s/replies" % quote_segment(validated["reply_to"])
            body = {
                "client_id": cid,
                "chat_id": validated["chat_id"],
                "text": placeholder,
                "reply_mode": validated["reply_mode"],
                "expected_sender_id": uid,
                "images": images_wire,
            }
            if validated["reply_mode"] == "thread" and validated["root_id"]:
                body["expected_root_id"] = validated["root_id"]
        try:
            status, doc = wclient.write_json(
                req_path,
                body,
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        mid = write_guard.validate_write_response(
            doc,
            op_kind="send_image",
            http_status=status,
            expected_chat_id=validated["chat_id"],
        )
        if isinstance(doc, dict) and str(doc.get("root_id") or "").strip():
            self.register_active_thread(validated["chat_id"], str(doc["root_id"]).strip())
        elif op_kind == "send_thread_reply":
            self.register_active_thread(validated["chat_id"], validated.get("root_id") or validated["reply_to"])
        return mid

    def send_file(
        self,
        chat_id: str,
        data: bytes,
        name: str,
        mime: str = "",
        *,
        reply_to: Optional[str] = None,
        root: Optional[str] = None,
        to_chat: bool = False,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> str:
        """Phase 2C controlled file send (<= 30 MiB) via POST /v1/conversations/:id/files."""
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
        # Fast pre-validate size/name/to_chat before issuing any read lookup.
        write_guard.validate_file_request(
            chat_id=chat_id,
            data=data,
            name=name,
            mime=mime,
            expected_sender_id=uid,
            reply_to=reply_to,
            root=root,
            to_chat=bool(to_chat),
        )
        rep_s = str(reply_to or "").strip() or None
        root_s = str(root or "").strip() or None
        t_msg, t_tomb, t_miss = (None, False, False)
        if rep_s or root_s:
            t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, rep_s or root_s or "", fetch_remote=True)
        validated = write_guard.validate_file_request(
            chat_id=chat_id,
            data=data,
            name=name,
            mime=mime,
            expected_sender_id=uid,
            reply_to=rep_s,
            root=root_s,
            to_chat=bool(to_chat),
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        q: Dict[str, Any] = {
            "name": validated["name"],
            "mime_type": validated["mime_type"],
        }
        if validated["reply_to"]:
            q["reply_to"] = validated["reply_to"]
        if validated["root_id"]:
            q["root_id"] = validated["root_id"]
        try:
            status, doc = wclient.write_binary(
                "/v1/conversations/%s/files" % quote_segment(validated["chat_id"]),
                validated["data"],
                query=q,
                content_type="application/octet-stream",
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        return write_guard.validate_write_response(
            doc,
            op_kind="send_file",
            http_status=status,
            expected_chat_id=validated["chat_id"],
        )

    def edit(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> None:
        """Phase 2C dynamic-window message edit via PATCH /v1/messages/:id + mandatory read-back check."""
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
        op_cfg = self.operation_config()
        now = float(self._clock())
        # Fast pre-validate text length before target fetch.
        write_guard.validate_edit_request(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            expected_sender_id=uid,
            op_config=op_cfg,
            now=now,
        )
        t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, message_id, fetch_remote=True)
        validated = write_guard.validate_edit_request(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            expected_sender_id=uid,
            op_config=op_cfg,
            now=now,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        try:
            status, doc = wclient.write_json(
                "/v1/messages/%s" % quote_segment(validated["message_id"]),
                {
                    "client_id": cid,
                    "chat_id": validated["chat_id"],
                    "text": validated["text"],
                    "expected_sender_id": uid,
                },
                method="PATCH",
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        if not isinstance(doc, dict) or doc.get("edited") is False:
            raise UncertainWriteError(
                "外部服务未确认消息编辑成功，结果不确定，请去飞书核对，不会重发",
                status=status,
                code="EDIT_UNCONFIRMED",
            )
        # Mandatory read-back verification via read-only GET /v1/messages/:id.
        rb_status, rb_msg = self._fetch_message_detail_status(validated["chat_id"], validated["message_id"])
        if (rb_status != "ok" or rb_msg is None
                or rb_msg.id != validated["message_id"]
                or rb_msg.chat_id != validated["chat_id"]
                or (rb_msg.text or "").strip() != validated["text"].strip()):
            raise UncertainWriteError(
                "消息编辑后回读内容与目标不一致，结果不确定，请去飞书核对，不会重发",
                status=status,
                code="EDIT_READBACK_MISMATCH",
            )

    def recall(
        self,
        chat_id: str,
        message_id: str,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> None:
        """Phase 2C controlled recall via POST /v1/messages/:id/recall ONLY (never DELETE) + local tombstone."""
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
        op_cfg = self.operation_config()
        now = float(self._clock())
        t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, message_id, fetch_remote=True)
        validated = write_guard.validate_recall_request(
            chat_id=chat_id,
            message_id=message_id,
            expected_sender_id=uid,
            op_config=op_cfg,
            now=now,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        try:
            status, doc = wclient.write_json(
                "/v1/messages/%s/recall" % quote_segment(validated["message_id"]),
                {
                    "client_id": cid,
                    "chat_id": validated["chat_id"],
                    "expected_sender_id": uid,
                },
                method="POST",
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        if not isinstance(doc, dict) or doc.get("recalled") is not True:
            raise UncertainWriteError(
                "外部服务未确认消息已撤回，结果不确定，请去飞书核对，不会重发",
                status=status,
                code="RECALL_UNCONFIRMED",
            )
        if self._store is not None:
            if hasattr(self._store, "mark_tombstone"):
                self._store.mark_tombstone(
                    uid, validated["chat_id"], validated["message_id"], state="recalled", reason="user_recall"
                )
            if hasattr(self._store, "seen_add"):
                self._store.seen_add("recalled:%s:%s" % (validated["chat_id"], validated["message_id"]))

    def _set_reaction(
        self,
        chat_id: str,
        message_id: str,
        reaction: str,
        *,
        active: bool,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
    ) -> None:
        if self.readonly_mode:
            raise SendRejected(READONLY_MSG, status=403, code="READ_ONLY_FORBIDDEN")
        with self._lock:
            sign_in = self._sign_in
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
        # Fast pre-validate key format before any read lookup.
        write_guard.validate_reaction_request(
            chat_id=chat_id, message_id=message_id, key=reaction, expected_sender_id=uid
        )
        t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, message_id, fetch_remote=True)
        validated = write_guard.validate_reaction_request(
            chat_id=chat_id,
            message_id=message_id,
            key=reaction,
            expected_sender_id=uid,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )
        with self._lock:  # a mark is put in the background: signed out, or closed, while its message was read
            same = (self._sign_in == sign_in and not self._closed and self._write_client is wclient
                    and (self._bound_user_id, self._bound_tenant_id) == (bound_uid, bound_tid))
        if not same or not bound_uid:
            raise SendRejected("账号已退出或已更换，表情未发出", status=409, code="IDENTITY_MISMATCH")
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        try:
            if active:
                status, doc = wclient.write_json(
                    "/v1/messages/%s/reactions" % quote_segment(validated["message_id"]),
                    {
                        "client_id": cid,
                        "chat_id": validated["chat_id"],
                        "key": validated["key"],
                        "expected_sender_id": uid,
                    },
                    method="POST",
                    client_id=cid,
                    expected_user=uid,
                    expected_tenant=tid,
                    account_slot=slot,
                )
            else:
                status, doc = wclient.write_json(
                    "/v1/messages/%s/reactions/%s" % (
                        quote_segment(validated["message_id"]), quote_segment(validated["key"])
                    ),
                    None,
                    method="DELETE",
                    query={"chat_id": validated["chat_id"]},
                    client_id=cid,
                    expected_user=uid,
                    expected_tenant=tid,
                    account_slot=slot,
                )
        except (ExternalClientError, ExternalDown) as e:
            raise _translate_write_error(e)
        if not isinstance(doc, dict) or (active and doc.get("added") is False) or (not active and doc.get("added") is True):
            raise UncertainWriteError(
                "外部服务未确认表情回应变更，结果不确定，请去飞书核对，不会重发",
                status=status,
                code="REACTION_UNCONFIRMED",
            )
        # Mandatory read-back via read-only GET /v1/messages/:id/reactions.
        try:
            rb_doc = self._require_client().get_json(
                "/v1/messages/%s/reactions" % quote_segment(validated["message_id"])
            )
        except (ExternalClientError, ExternalDown, BackendError) as e:
            raise UncertainWriteError(
                "表情回应后回读失败（%s），结果不确定，请去飞书核对，不会重发" % (getattr(e, "message", "") or type(e).__name__),
                code="REACTION_READBACK_FAILED",
            )
        items = rb_doc.get("items") if isinstance(rb_doc, dict) else None
        write_guard.validate_reaction_readback(items, key=validated["key"], want_mine=active)

    def react(
        self,
        chat_id: str,
        message_id: str,
        reaction: str,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> None:
        self._set_reaction(
            chat_id, message_id, reaction, active=True,
            client_id=client_id, expected_user=expected_user, expected_tenant=expected_tenant, account=account,
        )

    def unreact(
        self,
        chat_id: str,
        message_id: str,
        reaction: str,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> None:
        self._set_reaction(
            chat_id, message_id, reaction, active=False,
            client_id=client_id, expected_user=expected_user, expected_tenant=expected_tenant, account=account,
        )

    def mark_read(
        self,
        chat_id: str,
        message_id: str,
        position: int,
        *,
        client_id: str = "",
        expected_user: str = "",
        expected_tenant: str = "",
        account: str = "",
        **kwargs: Any,
    ) -> bool:
        """Phase 2C explicit main-stream mark_read: forbids thread replies; requires 200 + remote_confirmed=True."""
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
        # Fast pre-validate position > 0 before any read lookup.
        write_guard.validate_mark_read_request(
            chat_id=chat_id, message_id=message_id, position=position, expected_sender_id=uid
        )
        t_msg, t_tomb, t_miss = self._inspect_reply_target(chat_id, message_id, fetch_remote=True)
        validated = write_guard.validate_mark_read_request(
            chat_id=chat_id,
            message_id=message_id,
            position=position,
            expected_sender_id=uid,
            target_msg=t_msg,
            target_tombstoned=t_tomb,
            target_missing=t_miss,
        )
        cid = str(client_id or "").strip() or str(uuid.uuid4())
        try:
            status, doc = wclient.write_json(
                "/v1/conversations/%s/read-position" % quote_segment(validated["chat_id"]),
                {
                    "client_id": cid,
                    "message_id": validated["message_id"],
                    "position": validated["position"],
                    "expected_sender_id": uid,
                },
                method="POST",
                client_id=cid,
                expected_user=uid,
                expected_tenant=tid,
                account_slot=slot,
            )
        except (ExternalClientError, ExternalDown) as e:
            # 5xx / timeout ALWAYS raises UncertainWriteError (NEVER consults polluted GET /conversations read_position).
            raise _translate_write_error(e)
        return write_guard.validate_mark_read_response(
            doc,
            http_status=status,
            expected_chat_id=validated["chat_id"],
            target_position=validated["position"],
        )

    def reply_doc_comment(self, doc_url: str, comment_id: str, text: str) -> str:
        write_guard.validate_unsupported_op("reply_doc_comment")
        return ""


def create(config: Dict[str, Any], data_dir: str) -> ExternalBackend:
    return ExternalBackend(config, data_dir)
