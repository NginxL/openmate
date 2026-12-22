"""Run the locally installed lark-cli with one concurrency budget per extension process."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from typing import Callable, Optional

from openmate_core.drain import FINISH, OPEN, Gate

log = logging.getLogger("openmate.larkcli")
TIMEOUT = 25
MISSING = "没找到 lark-cli：先在这台电脑上安装飞书 lark-cli，或在扩展设置里填它的路径（lark_cli）"
CALENDAR_SCOPE = "calendar:calendar.event:read"
BIN_RETRY = 300
_SLOTS = threading.BoundedSemaphore(2)
_SCOPE = re.compile(r"\b[a-z][a-z0-9_.]*:(?:[a-z][a-z0-9_.]*:)*(?:readonly|read|list|search)\b")
_AUTH_REASONS = frozenset({
    "missing_scope", "missing_scopes", "invalid_token", "token_invalid", "token_expired", "expired_token",
    "invalid_access_token", "access_token_invalid", "access_token_expired",
    "not_authenticated", "unauthenticated", "not_logged_in", "not_signed_in", "login_required", "login_expired",
})
_AUTH_MESSAGE = re.compile(
    r"\b(?:missing (?:required )?scopes?|(?:invalid|expired) (?:(?:access|refresh) )?token|"
    r"token (?:is |has )?(?:invalid|expired)|not (?:logged in|signed in|authenticated)|(?:log ?in|sign ?in) required)\b"
)
# A paging token or cursor gone stale ("page token is invalid", "invalid page_token", "cursor expired") says nothing
# about the sign-in: such a message never reads as auth, even when it also says "token is invalid".
_PAGING_MESSAGE = re.compile(r"page[ _-]?token|\bcursor\b")
WAKE_JUMP = 30.0  # the wall clock ran this much further than the monotonic one since the last look: this computer slept
WAKE_QUIET = 30.0  # …and no lark-cli process starts for this long after that is noticed
# Only these shortcuts return individually identifiable results in a failed envelope.
_BATCH_RESULTS = {"minutes +detail": ("minutes", "minute_token"), "vc +detail": ("meetings", "meeting_id"),
                  "mail +messages": ("messages", "message_id")}
_MAIL_TOP_LEVEL = {
    "mail +triage": {"messages"},
    "mail +reply": {"message_id", "draft_id", "automation_send_disable_reason", "automation_send_disable_reference"},
    "mail +reply-all": {"message_id", "draft_id", "automation_send_disable_reason", "automation_send_disable_reference"},
}


def _command_size(args):
    return 3 if tuple(args[:2]) in (("drive", "metas"), ("minutes", "minutes"),
                                    ("approval", "tasks"), ("mail", "user_mailboxes")) else 2


class CalendarError(Exception):
    def __init__(self, message: str, kind: str = "failed", *, refused: bool = False, scope: str = ""):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.refused = refused
        self.scope = scope


class CallStats:
    def __init__(self, interval=3600):
        self.interval = interval
        self.lock = threading.Lock()
        self.calls = {}

    def record(self, command, elapsed, failed):
        with self.lock:
            if not self.calls:
                timer = threading.Timer(self.interval, self.flush)
                timer.daemon = True
                timer.start()
            count, failures, total, slowest = self.calls.get(command, (0, 0, 0.0, 0.0))
            self.calls[command] = count + 1, failures + int(failed), total + elapsed, max(slowest, elapsed)

    def flush(self):
        with self.lock:
            calls, self.calls = self.calls, {}
        if calls:
            log.info("lark-cli: %s", "; ".join(
                "%s calls=%d failures=%d total=%.2fs max=%.2fs" % (name, *stats)
                for name, stats in sorted(calls.items())))


_STATS = CallStats()


class Wake:
    """Whether this computer has just woken. The monotonic clock stands still while it sleeps (mach_absolute_time on
    macOS, CLOCK_MONOTONIC on Linux) and the wall clock does not, so their difference jumps by the time asleep.

    On 2026-12-10 a lark-cli started right after a wake was killed by a timeout while the network was still coming
    back; 19 seconds later the profile's token refresh was refused (HTTP 400) and lark-cli cleared the user sign-in.
    So for WAKE_QUIET after a wake is noticed, no lark-cli process starts: call() answers "timeout" (refused: nothing
    ran), looking again once it has its slot, right before the process would start (a sleep while it waited for one).
    The sync loops look every 15 seconds (look_awake), so a wake is noticed within about that long; they hold their
    rounds while it is quiet and run them as soon as it is over (a round the quiet cut short too)."""

    def __init__(self, wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self.wall, self.mono = wall, mono
        self.lock = threading.Lock()
        self.offset: Optional[float] = None
        self.quiet_until = float("-inf")

    def look(self) -> float:
        """The seconds lark-cli should not start for yet (within WAKE_QUIET of a noticed wake), 0.0 when it may."""
        with self.lock:
            mono = self.mono()
            offset = self.wall() - mono
            if self.offset is not None and offset - self.offset > WAKE_JUMP:
                self.quiet_until = mono + WAKE_QUIET
                log.info("this computer woke (about %ds asleep): no lark-cli for %ds", int(offset - self.offset),
                         int(WAKE_QUIET))
            self.offset = offset
            return max(0.0, self.quiet_until - mono)


_WAKE = Wake()


def look_awake() -> float:
    """A cheap look for a wake (no process): the sync loops call it on each of their turns. The seconds of quiet left
    (0.0: lark-cli may start)."""
    return _WAKE.look()


def _json_object(output):
    try:
        data = json.loads(output or "")
        return data if isinstance(data, dict) else None
    except ValueError:
        # Progress and warning lines can surround a single pretty-printed JSON error on stderr.
        decoder = json.JSONDecoder()
        for start in re.finditer(r"(?m)^\s*(?=\{)", output or ""):
            try:
                data, _ = decoder.raw_decode(output, start.end())
            except ValueError:
                continue
            if isinstance(data, dict) and ("ok" in data or "error" in data):
                return data
        return None


def _batch_payload(command, payload):
    keys = _BATCH_RESULTS.get(command)
    if keys is None or not isinstance(payload, dict):
        return None
    field, id_field = keys
    items = payload.get(field)
    if isinstance(items, list) and any(isinstance(item, dict) and item.get(id_field) for item in items):
        return payload
    return None


def doc_content(data) -> str:
    if isinstance(data, str):
        return data.strip()
    if isinstance(data, dict):
        document = data.get("document")
        for src in (data, document if isinstance(document, dict) else {}):
            for key in ("markdown", "content", "text", "body"):
                value = src.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return ""


class LarkCLI:
    def __init__(self, config: dict, run: Callable = subprocess.run, store=None, gate: Gate = OPEN):
        self.gate = gate
        self.setting = str(config.get("lark_cli") or "").strip()
        self.profile = str(config.get("lark_cli_profile") or "").strip()
        self._run = run
        self._bin: Optional[str] = None
        self._bin_retry_at = 0.0
        self._bin_lock = threading.Lock()
        self._store = store
        self._user = None
        self._user_lock = threading.Lock()

    def bin(self, timeout: float = 15) -> str:
        deadline = time.monotonic() + timeout
        if not self._bin_lock.acquire(timeout=max(timeout, 0.0)):
            raise CalendarError("找 lark-cli 超时了", "timeout", refused=True)
        try:
            now = time.monotonic()
            if self._bin:
                return self._bin
            if self._bin == "" and now < self._bin_retry_at:
                return ""
            remaining = deadline - now
            if remaining <= 0:
                raise CalendarError("找 lark-cli 超时了", "timeout", refused=True)
            self._bin = self._find_bin(remaining)
            if not self._bin:
                self._bin_retry_at = time.monotonic() + BIN_RETRY
            return self._bin
        finally:
            self._bin_lock.release()

    def _find_bin(self, timeout: float) -> str:
        name = self.setting or "lark-cli"
        if os.path.isabs(name):
            path = name if os.access(name, os.X_OK) else ""
        else:
            path = shutil.which(name) or ""
            if not path:
                try:
                    out = self._run([os.environ.get("SHELL") or "/bin/zsh", "-lc", "command -v " + shlex.quote(name)],
                                    capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL).stdout or ""
                except OSError:
                    out = ""
                lines = [line.strip() for line in out.splitlines() if line.strip()]
                path = lines[-1] if lines and os.path.isabs(lines[-1]) else ""
        return path

    def login_hint(self, scope="") -> str:
        profile = " --profile " + shlex.quote(self.profile) if self.profile else ""
        return "lark-cli%s auth login%s" % (profile, " --scope " + shlex.quote(scope) if scope else "")

    def _error(self, data) -> CalendarError:
        err = data.get("error")
        if isinstance(err, str):
            err = {"message": err}
        err = err if isinstance(err, dict) else {}
        reasons = {str(err.get(k) or "").strip().lower() for k in ("type", "subtype")}
        message = str(err.get("message") or "").lower()
        if reasons & {"permission_denied", "forbidden"} or any(
                phrase in message for phrase in ("lacks permission", "no permission", "no read permission")):
            return CalendarError("lark-cli 没有读取权限", "permission", refused=True)
        missing = err.get("missing_scopes") or data.get("missing_scopes")
        signed_out = bool(_AUTH_MESSAGE.search(message)) and not _PAGING_MESSAGE.search(message)
        if missing or reasons & _AUTH_REASONS or signed_out:
            scope = " ".join(dict.fromkeys(_SCOPE.findall(str(missing or err.get("hint") or err.get("message") or ""))))
            return CalendarError("还没授权：在这台电脑上运行 %s，按提示在飞书里确认" % self.login_hint(scope),
                                 "auth", refused=True, scope=scope)
        detail = " ".join(sorted(reasons))
        words = detail + " " + message
        if any(w in words for w in ("permission", "forbidden", "no access", "access denied")):
            return CalendarError("lark-cli 没有读取权限", "permission", refused=True)
        if "timeout" in words or "timed out" in words:
            return CalendarError("lark-cli 超时了，稍后会再试", "timeout")
        refused = "authorization" in reasons or any(w in detail for w in ("validation", "invalid", "not_found"))
        return CalendarError("lark-cli 调用失败", refused=refused)

    def call(self, args, timeout: float = TIMEOUT):
        """Return data from the CLI envelope, or the top-level auth status object."""
        # a drain waits for it: lark-cli killed while it renews its token is what signs the profile out (Wake)
        with self.gate.unit("lark-cli", FINISH) as ok:
            if not ok:
                raise CalendarError("扩展正在关闭", "timeout", refused=True)
            return self._call(args, timeout)

    def _call(self, args, timeout: float):
        if _WAKE.look():
            raise CalendarError("电脑刚唤醒，lark-cli 稍后再试", "timeout", refused=True)
        began = time.monotonic()
        deadline = began + timeout
        command = " ".join(args[:_command_size(args)])
        failed = True
        acquired = False
        try:
            try:
                b = self.bin(min(deadline - time.monotonic(), 15))
            except subprocess.TimeoutExpired:
                raise CalendarError("找 lark-cli 超时了", "timeout", refused=True) from None
            if not b:
                raise CalendarError(MISSING, "missing", refused=True)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CalendarError("找 lark-cli 超时了", "timeout", refused=True)
            acquired = _SLOTS.acquire(timeout=remaining)
            remaining = deadline - time.monotonic()
            if not acquired or remaining <= 0:
                raise CalendarError("lark-cli 等候执行超时了", "timeout", refused=True)
            if _WAKE.look():  # asleep while it waited for its slot: still no process right after the wake
                raise CalendarError("电脑刚唤醒，lark-cli 稍后再试", "timeout", refused=True)
            cmd = [b] + (["--profile", self.profile] if self.profile else []) + list(args)
            env = dict(os.environ)
            env["PATH"] = os.path.dirname(b) + os.pathsep + env.get("PATH", "")
            try:
                p = self._run(cmd, capture_output=True, text=True, timeout=remaining, env=env, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                raise CalendarError("lark-cli 超时了，稍后会再试", "timeout") from None
            except OSError:
                self._bin = None
                raise CalendarError("lark-cli 启动不了", "missing", refused=True) from None
            data = _json_object(p.stdout)
            if not getattr(p, "returncode", 0) and data is not None:
                if data.get("ok"):
                    failed = False
                    if "data" not in data and data.keys() & _MAIL_TOP_LEVEL.get(command, ()):
                        return data
                    return data.get("data")
                if list(args[:2]) == ["auth", "status"] and "identities" in data:
                    failed = False
                    return data
                if "ok" not in data and not data.get("error") and data.keys() & _MAIL_TOP_LEVEL.get(command, ()):
                    failed = False
                    return data
            reports = [report for report in (data, _json_object(p.stderr)) if report]
            if command == "mail +messages":
                for report in reports:
                    if report.get("ok") is False:
                        payload = _batch_payload(command, report.get("data"))
                        if payload is not None:
                            return payload
            for report in reports:
                if report.get("error") or report.get("missing_scopes"):
                    raise self._error(report)
            for report in reports:
                if report.get("ok") is False:
                    payload = _batch_payload(command, report.get("data"))
                    if payload is not None:
                        return payload
            if any(report.get("ok") is False for report in reports):
                raise CalendarError("lark-cli 调用失败")
            raise CalendarError("lark-cli 的回答看不懂（版本不对？）")
        finally:
            if acquired:
                _SLOTS.release()
            _STATS.record(command, time.monotonic() - began, failed)

    def read(self, args, timeout: float = TIMEOUT):
        n = _command_size(args)
        return self.call([*args[:n], "--as", "user", *args[n:], "--format", "json"], timeout)

    def read_doc(self, doc: str) -> str:
        return doc_content(self.read(["docs", "+fetch", "--doc", doc, "--doc-format", "markdown"]))

    def fetch_doc(self, doc_url: str, most: int) -> str:
        if doc_url:
            try:
                return self.read_doc(doc_url)[:most]
            except CalendarError:
                pass
        return ""

    def add_reply(self, doc_url: str, comment_id: str, text: str) -> str:
        if not doc_url or not comment_id or not text.strip():
            raise CalendarError("缺文档链接、评论 id 或内容")
        content = json.dumps([{"type": "text", "text": text}], ensure_ascii=False)
        try:
            data = self.read(["drive", "+add-reply", "--url", doc_url, "--comment-id", comment_id, "--content", content])
        except CalendarError as e:
            if e.kind == "auth":
                raise CalendarError("还没授权回复文档评论：在这台电脑上运行 %s，按提示在飞书里确认" %
                                    self.login_hint(), "auth") from None
            if e.kind == "missing":
                raise CalendarError("没找到 lark-cli，回复不了文档评论", "missing") from None
            if e.refused:
                raise CalendarError("lark-cli 回复评论失败（%s）" % e.message) from None
            raise CalendarError("%s；回复可能已经发出，请到文档里看一下" % e.message, "uncertain") from None
        return str(data.get("reply_id") or data.get("id") or "") if isinstance(data, dict) else ""

    def _identity(self):
        status = self.call(["auth", "status"], 20)
        identities = status.get("identities") if isinstance(status, dict) else None
        user = identities.get("user") if isinstance(identities, dict) else None
        return user if isinstance(user, dict) and user.get("available") else {}

    def user_name(self) -> str:
        # Document replies check again before sending, even when the meeting worker has a cached identity.
        try:
            return str(self._identity().get("userName") or "").strip()
        except CalendarError:
            return ""

    def user_open_id(self, refresh: bool = False) -> str:
        with self._user_lock:
            if self._user is None or refresh:
                self._user = None
                user = self._identity()
                owner = str(user.get("openId") or "").strip()
                if self._store is not None and self._store.meta_get("lark_cli_open_id") != owner:
                    self._store.meta_set("lark_cli_open_id", owner)
                self._user = user
            return str(self._user.get("openId") or "").strip()

    @property
    def cached_user_name(self) -> str:
        return str((self._user or {}).get("userName") or "").strip()

    def agenda(self, start, end):
        try:
            data = self.read(["calendar", "+agenda", "--start", start.isoformat(), "--end", end.isoformat()])
        except CalendarError as e:
            if e.kind == "auth":
                raise CalendarError("还没授权读日程：在这台电脑上运行 %s，按提示在飞书里确认" %
                                    self.login_hint(CALENDAR_SCOPE), "auth") from None
            if e.kind == "timeout":
                raise CalendarError("lark-cli 读日程超时了，稍后会再试", "timeout") from None
            raise
        if isinstance(data, dict):
            data = data.get("items") or data.get("events")
        return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []
