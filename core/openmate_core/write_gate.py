"""Unified write entry policy gate and confirmation-scope verification for OpenMate Core.

Pure Python 3.9+ standard library.

Responsibilities:
1. Single policy source of truth across all write entry points:
   - Confirmed user tools (actions.describe / actions.do)
   - Manual Messages UI sends (messaging_ui)
   - /agent implicit writes (ack/done reactions, progress edits, recall ack)
   - Automatic replies (auto_reply direct vs draft-only downgrade)
   - Document comment auto-replies
   - Channel bridge sends and take-back recalls/edits
   - Outbound sends and Inbox manual replies
2. Confirmation-scope binding (confirm_scopes):
   - Binds each described confirmation card to (tool_name, args_digest, account_id, tenant_id,
     backend_id, backend_gen, policy_mode, expires_at).
   - Invalidates cards immediately across account switches, tenant changes, backend switches,
     or backend generation bumps.
3. Full backwards compatibility for legacy backends (LarkAgentX, WeChat, FixtureBackend) while
   enforcing fail-closed confirm_only / read_only policies on external backends.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import time
import uuid
from typing import Any, Callable, Dict, FrozenSet, Optional, Sequence

from .backend import SendRejected
from .wire import RPCError

CONFIRM_SCOPE_TTL = 24 * 3600.0  # matches card validity window

PHASE_2B_ALLOWED_OP_KINDS: FrozenSet[str] = frozenset((
    "create_dm",
    "send_text",
    "send_reply",
))

PHASE_2C_ALLOWED_OP_KINDS: FrozenSet[str] = frozenset((
    "create_dm",
    "send_text",
    "send_reply",
    "send_thread_reply",
    "send_image",
    "send_file",
    "edit",
    "recall",
    "react",
    "unreact",
    "mark_read",
))

IM_TOOL_OP_KINDS: Dict[str, str] = {
    "edit": "edit",
    "recall": "recall",
    "react": "react",
    "mark_read": "mark_read",
    "mail_reply": "mail_reply",
}


@dataclass(frozen=True)
class WritePolicy:
    """Policy governing which write sources and operation kinds are permitted."""

    mode: str = "legacy"  # "legacy" | "read_only" | "confirm_only" | "controlled_auto"
    allow_confirmed_tools: bool = True
    allow_messaging_manual: bool = True
    allow_agent_implicit_writes: bool = True
    #: the marks on a request (taken, done, failed) where the other implicit writes are off: one the user wrote
    #: themself, or one answered by 自动代答 in a group it is on for
    allow_request_reactions: bool = True
    allow_auto_reply: bool = True
    allow_doc_auto_reply: bool = True
    allow_channel_writes: bool = True
    allow_outbound_writes: bool = True
    allow_inbox_writes: bool = True
    require_confirm_scope: bool = False
    require_exact_card_binding: bool = False
    allowed_op_kinds: Optional[FrozenSet[str]] = None  # None means unrestricted (legacy)


LEGACY_POLICY = WritePolicy(
    mode="legacy",
    allow_confirmed_tools=True,
    allow_messaging_manual=True,
    allow_agent_implicit_writes=True,
    allow_auto_reply=True,
    allow_doc_auto_reply=True,
    allow_channel_writes=True,
    allow_outbound_writes=True,
    allow_inbox_writes=True,
    require_confirm_scope=False,
    allowed_op_kinds=None,
)

READ_ONLY_POLICY = WritePolicy(
    mode="read_only",
    allow_confirmed_tools=False,
    allow_messaging_manual=False,
    allow_agent_implicit_writes=False,
    allow_request_reactions=False,
    allow_auto_reply=False,
    allow_doc_auto_reply=False,
    allow_channel_writes=False,
    allow_outbound_writes=False,
    allow_inbox_writes=False,
    require_confirm_scope=True,
    allowed_op_kinds=frozenset(),
)

CONFIRM_ONLY_2B_POLICY = WritePolicy(
    mode="confirm_only",
    allow_confirmed_tools=True,
    allow_messaging_manual=True,
    allow_agent_implicit_writes=False,
    allow_request_reactions=False,
    allow_auto_reply=False,
    allow_doc_auto_reply=False,
    allow_channel_writes=False,
    allow_outbound_writes=False,
    allow_inbox_writes=True,
    require_confirm_scope=True,
    allowed_op_kinds=PHASE_2B_ALLOWED_OP_KINDS,
)

CONFIRM_ONLY_2C_POLICY = WritePolicy(
    mode="confirm_only",
    allow_confirmed_tools=True,
    allow_messaging_manual=True,
    allow_agent_implicit_writes=False,
    allow_request_reactions=False,
    allow_auto_reply=False,
    allow_doc_auto_reply=False,
    allow_channel_writes=False,
    allow_outbound_writes=False,
    allow_inbox_writes=True,
    require_confirm_scope=True,
    allowed_op_kinds=PHASE_2C_ALLOWED_OP_KINDS,
)

CONTROLLED_AUTO_POLICY = WritePolicy(
    mode="controlled_auto",
    allow_confirmed_tools=True,
    allow_messaging_manual=True,
    allow_agent_implicit_writes=False,
    allow_request_reactions=True,
    allow_auto_reply=True,
    allow_doc_auto_reply=False,
    allow_channel_writes=False,
    allow_outbound_writes=False,
    allow_inbox_writes=True,
    require_confirm_scope=True,
    allowed_op_kinds=PHASE_2C_ALLOWED_OP_KINDS,
)

CONFIRM_ONLY_POLICY = CONFIRM_ONLY_2C_POLICY


@dataclass(frozen=True)
class WriteScope:
    """Identity and backend generation scope bound to write_journal rows and confirm_scopes."""

    account_id: str
    tenant_id: str
    backend_id: str
    backend_gen: int
    policy_mode: str
    account_slot: str = ""


def _canonical(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(v) for v in value), key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False))
    return str(value)


def canonical_digest(payload: Any) -> str:
    raw = json.dumps(_canonical(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def args_digest(tool_name: str, args: Optional[Dict[str, Any]]) -> str:
    return canonical_digest({"tool": str(tool_name or ""), "args": dict(args or {})})


def make_card_key(tool_name: str, digest: str, scope: WriteScope) -> str:
    """Unique per-describe card key so each approval card can be atomically bound and consumed once."""
    seed = "%s\x00%s\x00%s\x00%s\x00%s\x00%s\x00%d\x00%s\x00%s" % (
        str(tool_name or ""),
        str(digest or ""),
        scope.account_id,
        scope.tenant_id,
        scope.account_slot,
        scope.backend_id,
        int(scope.backend_gen),
        scope.policy_mode,
        uuid.uuid4().hex,
    )
    return "card:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def policy_for(app: Any) -> WritePolicy:
    """Resolve the active WritePolicy for app's backend and platform."""
    if app is None:
        return READ_ONLY_POLICY
    platform = getattr(app, "platform", None)
    backend = getattr(app, "backend", None)
    if getattr(platform, "readonly_mode", False) or getattr(backend, "readonly_mode", False):
        return READ_ONLY_POLICY
    if backend is not None:
        getter = getattr(backend, "write_policy", None)
        if callable(getter):
            pol = getter()
            if isinstance(pol, WritePolicy):
                return pol
        if getattr(backend, "forbids_account_switch", False) or getattr(backend, "backend_id", "") == "external":
            # Fail closed for external backends that did not explicitly advertise a policy.
            return CONFIRM_ONLY_2B_POLICY
    return LEGACY_POLICY


def current_scope(app: Any) -> WriteScope:
    """Capture the current (account_id, tenant_id, backend_id, backend_gen, policy_mode) tuple."""
    pol = policy_for(app)
    backend = getattr(app, "backend", None)
    store = getattr(app, "store", None)
    acct = getattr(app, "account", None)
    account_id = str(
        (getattr(acct, "id", "") if acct is not None else "")
        or getattr(app, "_owner", "")
        or (store.meta_get("account_id") if store is not None else "")
        or ""
    ).strip()
    backend_id = str(getattr(backend, "backend_id", "default") or "default").strip()
    tenant_id = ""
    account_slot = ""
    if backend is not None:
        tenant_id = str(getattr(backend, "bound_tenant_id", "") or getattr(backend, "_bound_tenant_id", "") or "").strip()
        account_slot = str(getattr(backend, "bound_account_slot", "") or "").strip()
    if store is not None and hasattr(store, "account_lock_get"):
        lock = store.account_lock_get(backend_id)
        if lock is not None:
            if not tenant_id:
                tenant_id = str(lock.get("remote_tenant_id") or "").strip()
            if not account_slot:
                account_slot = str(lock.get("hub_slot") or "").strip()
    backend_gen = int(getattr(app, "backend_generation", 0) or 0)
    if store is not None:
        raw_gen = store.meta_get("backend_gen")
        if raw_gen is not None and str(raw_gen).strip():
            try:
                backend_gen = int(raw_gen)
            except ValueError:
                pass
    return WriteScope(
        account_id=account_id,
        tenant_id=tenant_id,
        backend_id=backend_id,
        backend_gen=backend_gen,
        policy_mode=pol.mode,
        account_slot=account_slot,
    )


def _op_kinds_list(op_kinds: Any) -> Sequence[str]:
    if isinstance(op_kinds, str):
        return (op_kinds,)
    return tuple(str(k) for k in op_kinds if k)


def _check_source_allowed(policy: WritePolicy, source: str, has_user_confirmation: bool) -> Optional[str]:
    if policy.mode == "read_only":
        return "当前外部后端处于只读模式（或未配置写入密钥 hub_write_token），禁止执行写操作"
    src = str(source or "").strip().lower()
    if src == "tool":
        if not policy.allow_confirmed_tools:
            return "当前写入模式禁止通过写工具外发"
        if policy.require_confirm_scope and not has_user_confirmation:
            return "外部后端强制逐条确认，未获用户确认禁止执行写操作"
    elif src == "messaging_ui":
        if not policy.allow_messaging_manual:
            return "当前外部后端模式禁止在消息页发送"
    elif src == "agent_implicit":
        if not policy.allow_agent_implicit_writes:
            return "当前外部后端模式禁止 Agent 静默表情、编辑进度或撤回动作"
    elif src == "agent_auto":
        if not policy.allow_auto_reply:
            return "当前外部后端模式禁止自动代答免确认直发，请改用草稿确认卡"
    elif src == "agent_doc":
        if not policy.allow_doc_auto_reply:
            return "当前外部后端模式禁止文档评论自动代答"
    elif src == "agent":
        if policy.mode != "legacy" and not policy.allow_auto_reply:
            return "当前外部后端模式禁止免确认自动外发，请通过确认卡发送"
    elif src == "channel":
        if not policy.allow_channel_writes:
            return "当前外部后端模式禁止渠道自动外发或撤回编辑"
    elif src == "outbound":
        if not policy.allow_outbound_writes:
            return "当前外部后端模式禁止免确认外发通道"
    elif src == "inbox":
        if not policy.allow_inbox_writes:
            return "当前外部后端模式禁止收件箱发送"
    elif policy.mode != "legacy":
        return "未知写入来源（%s），已拒绝执行" % (src or "empty")
    return None


def _check_op_allowed(policy: WritePolicy, op_kinds: Sequence[str]) -> Optional[str]:
    if policy.allowed_op_kinds is None:
        return None
    for op in op_kinds:
        if op not in policy.allowed_op_kinds:
            return "当前外部后端（%s）暂未开放「%s」写入操作，未发出" % (policy.mode, op)
    return None


class WriteGate:
    """Central write policy guard for describe-time and execute-time checks."""

    @staticmethod
    def check_describe(
        app: Any,
        *,
        tool_name: str,
        op_kinds: Any,
        args: Dict[str, Any],
        source: str = "tool",
        describe_params: Optional[Dict[str, Any]] = None,
        run_backend_check: bool = True,
        extra_check: Optional[Callable[[], None]] = None,
    ) -> WriteScope:
        """Validate whether a confirmation card may be generated. Raises RPCError on denial."""
        if getattr(app, "_switching", False):
            raise RPCError("正在切换后端，暂不生成确认卡，请稍后再试", "switching")
        policy = policy_for(app)
        if policy.mode == "read_only":
            raise RPCError("当前外部后端处于只读模式（或未配置写入密钥 hub_write_token），禁止生成写入确认卡", "read_only")
        src_err = _check_source_allowed(policy, source, has_user_confirmation=True)
        if src_err:
            raise RPCError(src_err, "write_forbidden")
        ops = _op_kinds_list(op_kinds)
        op_err = _check_op_allowed(policy, ops)
        if op_err:
            raise RPCError(op_err, "unsupported")
        backend = getattr(app, "backend", None)
        if run_backend_check and backend is not None:
            checker = getattr(backend, "check_write_describe", None)
            if callable(checker):
                for op in ops:
                    try:
                        checker(op, dict(describe_params if describe_params is not None else args))
                    except SendRejected as e:
                        raise RPCError("不能生成确认卡：%s" % (e.message or "当前后端不支持该写入参数"), e.code or "rejected")
        if extra_check is not None:
            extra_check()
        return current_scope(app)

    @staticmethod
    def record_confirm_scope(
        app: Any,
        *,
        tool_name: str,
        args: Dict[str, Any],
        scope: Optional[WriteScope] = None,
        ttl: float = CONFIRM_SCOPE_TTL,
        now: Optional[float] = None,
        host_card_id: str = "",
    ) -> Optional[dict]:
        """Persist a signed confirmation scope binding after actions.describe succeeds."""
        store = getattr(app, "store", None)
        if store is None or not hasattr(store, "confirm_scope_put"):
            return None
        ts = float(now if now is not None else time.time())
        sc = scope if scope is not None else current_scope(app)
        dig = args_digest(tool_name, args)
        ckey = make_card_key(tool_name, dig, sc)
        exp = ts + float(ttl)
        store.confirm_scope_put(
            ckey,
            tool_name,
            dig,
            account_id=sc.account_id,
            tenant_id=sc.tenant_id,
            account_slot=sc.account_slot,
            backend_id=sc.backend_id,
            backend_gen=sc.backend_gen,
            policy_mode=sc.policy_mode,
            expires_at=exp,
            now=ts,
            host_card_id=str(host_card_id or "").strip(),
        )
        return {
            "card_key": ckey,
            "host_card_id": str(host_card_id or "").strip(),
            "tool_name": tool_name,
            "args_digest": dig,
            "scope": sc,
            "expires_at": exp,
        }

    @staticmethod
    def verify_confirm_scope(
        app: Any,
        *,
        tool_name: str,
        args: Dict[str, Any],
        request_id: str = "",
        card_id: str = "",
        scope: Optional[WriteScope] = None,
        now: Optional[float] = None,
    ) -> None:
        """Atomically verify and consume one confirm_scopes card bound to request_id (and optional card_id).

        - When card_id is provided: ONLY that exact card (by card_key or host_card_id) may be consumed; an old
          request can never steal a newer card with identical parameters.
        - In modes with require_confirm_scope=True (WeChat Hub, WeChat native, Feishu external confirm_only/controlled_auto):
          * An unexpired, unconsumed card matching (account_id, tenant_id, account_slot, backend_id, backend_gen,
            policy_mode, tool_name, args_digest) is atomically bound to request_id so one describe CANNOT be replayed.
          * Retrying the SAME request_id after a definite failure reuses its bound card cleanly.
          * Missing, mismatched, already-consumed, or expired cards are strictly rejected.
        - In legacy mode (require_confirm_scope=False, e.g. FixtureBackend / legacy Feishu tests without describe):
          * Explicit card_id is still strictly verified; missing/consumed cards without card_id keep legacy tests
            compatible while scope mismatches are strictly rejected.
        """
        store = getattr(app, "store", None)
        if store is None or not hasattr(store, "confirm_scope_claim"):
            return
        policy = policy_for(app)
        sc = scope if scope is not None else current_scope(app)
        ts = float(now if now is not None else time.time())
        dig = args_digest(tool_name, args)
        cid = str(card_id or "").strip()
        strict = bool(policy.require_confirm_scope or cid)
        exact_card = bool(getattr(policy, "require_exact_card_binding", False))
        status, _, reasons = store.confirm_scope_claim(
            tool_name,
            dig,
            account_id=sc.account_id,
            tenant_id=sc.tenant_id,
            account_slot=sc.account_slot,
            backend_id=sc.backend_id,
            backend_gen=sc.backend_gen,
            policy_mode=sc.policy_mode,
            request_id=request_id,
            card_id=cid,
            require_exact_card=exact_card,
            now=ts,
        )
        if status == "ok":
            return
        if status == "missing":
            if strict:
                raise RPCError("没有找到与当前账号和后端匹配的确认卡签名，未发出：请重新生成确认卡并确认",
                               "confirm_scope_missing")
            return
        if status == "mismatch":
            why = "、".join(dict.fromkeys(reasons)) or "上下文已变化"
            raise RPCError("这张确认卡已失效（%s），未发出：请重新生成确认卡并确认" % why,
                           "confirm_scope_mismatch")
        if status == "consumed":
            if strict:
                raise RPCError("这张确认卡已经使用过了，不能用新的请求重复执行，未发出：如需再次发送，请重新生成确认卡并确认",
                               "confirm_scope_consumed")
            return
        raise RPCError("这张确认卡已过期，未发出：请重新生成确认卡并确认", "confirm_scope_expired")

    @staticmethod
    def check_execute(
        app: Any,
        *,
        op_kinds: Any,
        source: str,
        tool_name: str = "",
        args: Optional[Dict[str, Any]] = None,
        request_id: str = "",
        card_id: str = "",
        chat_id: str = "",
        has_user_confirmation: bool = False,
        verify_scope: bool = True,
        now: Optional[float] = None,
    ) -> WriteScope:
        """Enforce write policy and confirmation scope before executing any remote write.

        Raises SendRejected for policy/mode denials and RPCError for invalid confirmation scopes.
        """
        if getattr(app, "_switching", False):
            raise SendRejected("正在切换后端，这条操作未发出，请稍后再试", status=409, code="BACKEND_SWITCHING")
        policy = policy_for(app)
        src_err = _check_source_allowed(policy, source, has_user_confirmation=has_user_confirmation)
        if src_err:
            raise SendRejected(src_err, status=403, code="WRITE_POLICY_FORBIDDEN")
        src = str(source or "").strip().lower()
        if policy.mode == "controlled_auto" and src == "agent_auto":
            store = getattr(app, "store", None)
            allowlist = set(store.autoreply_chats()) if (store is not None and hasattr(store, "autoreply_chats")) else set()
            cid = str(chat_id or "").strip()
            if not cid or cid not in allowlist:
                raise SendRejected(
                    "当前群不在自动代答白名单内，受控自动模式（controlled_auto）拒绝自动外发",
                    status=403,
                    code="AUTOREPLY_CHAT_NOT_ALLOWED",
                )
        ops = _op_kinds_list(op_kinds)
        op_err = _check_op_allowed(policy, ops)
        if op_err:
            raise SendRejected(op_err, status=403, code="UNSUPPORTED_WRITE_OP")
        sc = current_scope(app)
        if verify_scope and src == "tool" and tool_name and args is not None:
            WriteGate.verify_confirm_scope(
                app, tool_name=tool_name, args=args, request_id=request_id, card_id=card_id, scope=sc, now=now
            )
        return sc


def allows_implicit_agent_write(app: Any, op_kind: str) -> bool:
    """True only when /agent implicit writes (ack/done reactions, progress edits, recall ack) are permitted."""
    if getattr(app, "_switching", False):
        return False
    pol = policy_for(app)
    if not pol.allow_agent_implicit_writes:
        return False
    if pol.allowed_op_kinds is not None and op_kind not in pol.allowed_op_kinds:
        return False
    return True


def allows_request_reaction(app: Any, op_kind: str, *, own_request: bool, auto_chat: str = "") -> bool:
    """True when the mark on a request may be put or taken back: wherever implicit writes are allowed, and, where they
    are not, only by a policy that lets the marks through, only "react" / "unreact", and only on a request the account
    itself wrote (own_request) or one 自动代答 answers in auto_chat, where its answer may be sent too
    (allows_auto_reply_chat). A mark that is on comes off after the group was switched off as well. Nothing else
    implicit goes this way: no edit, no recall, no other message of somebody else's."""
    if allows_implicit_agent_write(app, op_kind):
        return True
    if op_kind not in ("react", "unreact") or getattr(app, "_switching", False):
        return False
    pol = policy_for(app)
    if not pol.allow_request_reactions or (pol.allowed_op_kinds is not None and op_kind not in pol.allowed_op_kinds):
        return False
    if own_request:
        return True
    if not auto_chat:
        return False
    return allows_auto_reply_direct(app) if op_kind == "unreact" else allows_auto_reply_chat(app, auto_chat)


def allows_auto_reply_direct(app: Any) -> bool:
    """True when automatic replies may send directly without per-message confirmation cards."""
    if getattr(app, "_switching", False):
        return False
    pol = policy_for(app)
    return bool(pol.allow_auto_reply)


def allows_auto_reply_chat(app: Any, chat_id: str) -> bool:
    """True when direct auto-reply is allowed for this specific chat_id."""
    if not allows_auto_reply_direct(app):
        return False
    pol = policy_for(app)
    if pol.mode == "controlled_auto":
        store = getattr(app, "store", None)
        if store is None or not hasattr(store, "autoreply_chats"):
            return False
        cid = str(chat_id or "").strip()
        return bool(cid and cid in set(store.autoreply_chats()))
    return True


def allows_doc_auto_reply(app: Any) -> bool:
    if getattr(app, "_switching", False):
        return False
    pol = policy_for(app)
    return bool(pol.allow_doc_auto_reply)


def allows_channel_write(app: Any, op_kind: str) -> bool:
    if getattr(app, "_switching", False):
        return False
    pol = policy_for(app)
    if not pol.allow_channel_writes:
        return False
    if pol.allowed_op_kinds is not None and op_kind not in pol.allowed_op_kinds:
        return False
    return True


def allows_messaging_op(app: Any, op_kind: str) -> bool:
    if getattr(app, "_switching", False):
        return False
    pol = policy_for(app)
    if not pol.allow_messaging_manual:
        return False
    if pol.allowed_op_kinds is not None and op_kind not in pol.allowed_op_kinds:
        return False
    return True


def im_tool_op_kind(app: Any, tool_name: str, args: Optional[Dict[str, Any]] = None) -> str:
    """Map every extension write tool name to a canonical op_kind so NO extension write tool bypasses write_gate."""
    prefix = str(getattr(app, "cid", "") or "") + "_"
    if prefix and tool_name.startswith(prefix):
        suffix = tool_name[len(prefix):]
    else:
        suffix = str(tool_name or "")
    if suffix == "react" and isinstance(args, dict) and args.get("active") is False:
        return "unreact"
    return IM_TOOL_OP_KINDS.get(suffix, "extension:" + suffix)
