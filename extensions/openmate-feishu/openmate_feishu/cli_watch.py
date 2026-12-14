"""Telling the user when lark-cli's user sign-in is gone.

Mail, approvals and tasks, meetings and the calendar all read through lark-cli as the user (larkcli.py). When the
profile loses its user sign-in (on 2026-12-10 a token refresh cut short around a sleep left it without one), each of
them pauses quietly: the 今天 page says 「还没授权」 and the log says "paused (auth)", nothing more, for days.

The identity checks report here: SyncWorker.refresh_owner (mail, approvals) and Meetings._set_identity. The user
identity available is "back"; not available, or an auth error from the check, is "gone". Anything else (lark-cli
missing, a timeout, a call that failed) says nothing about the sign-in and is not reported.

- Gone in at least two checks DOWN_AFTER (10 minutes) of awake time apart: one P0 notice, saying what stopped and the
  command that signs in again. Awake time is the monotonic clock between the checks (it stands still while this
  computer sleeps), each step at most MAX_STEP, so a lid closed overnight is not hours gone.
- Once that notice went out (or may have), the sign-in back is said once (P2), with how long it was gone.
- A new fault is not told within COOLDOWN of the last notice of the kind: a sign-in that keeps coming and going is
  told once an hour at most.
- Kept in the store's meta (META), so a restart neither starts the clock again nor tells it twice.
- A send whose fate is not known is never sent again: the notice is written down as told before it is asked of the hub
  (and not asked when that cannot be written). Only a send the hub certainly never got (HubError.unsent) is tried
  again, at a later check, TRIES times at most; one the hub will not take (refused, muted) is final.
- Without the notify scope (the manifest does not ask for it, or the hub did not grant it) nothing is sent; the log
  says it once.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from typing import Callable, Optional

from openmate_core.hub import HubError

log = logging.getLogger("openmate.feishu.larkcli")

META = "lark_cli_signin_alert"
DOWN_AFTER = 600.0  # awake seconds gone, over two checks at least, before the user is told
MAX_STEP = 1800.0  # one step between two checks adds at most this much (two of the slowest check periods)
COOLDOWN = 3600.0  # a new fault's notice waits this long after the last one
NOTIFY_WAIT = 10.0
TRIES = 3
_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
# told: not yet; written down as told (asked of the hub, or about to be); will not be (refused, no permission, gave up)
UNTOLD, TOLD, NOT_TOLD = 0, 1, 2


def _code(v: object) -> str:
    s = str(v or "")
    return s if _CODE.fullmatch(s) else "unknown"


def _number(v: object) -> bool:
    return type(v) in (int, float) and 0 <= v < float("inf")


class CliWatch:
    def __init__(self, app, wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self.app = app
        self.wall, self.mono = wall, mono
        self._mu = threading.Lock()
        self._loaded = False
        self._fault: Optional[dict] = None  # since (wall), down (awake seconds), looks, told, tries
        self._last_alert: Optional[float] = None  # wall clock of the last P0 written down as told
        self._last: Optional[float] = None  # monotonic time of the last "gone" check (this run only)
        self._quiet_said = False  # "not told: no notify permission" said for this fault (this run only)
        self._refused = False  # the hub refused a notice (401, 403): no more asking in this run

    # ---------------------------------------------------------------- what the checks found

    def saw(self, available: bool, hint: str = "") -> None:
        """One identity check's finding: the user sign-in available or gone. hint: the command that signs in again."""
        closing = getattr(self.app, "closing", None)
        if closing is not None and closing.is_set():
            return
        if available:
            self._back()
        else:
            self._gone(hint)

    def _gone(self, hint: str) -> None:
        with self._mu:
            self._load()
            now = self.mono()
            f = self._fault
            if f is None:
                f = self._fault = {"since": self.wall(), "down": 0.0, "looks": 0, "told": UNTOLD, "tries": 0}
                self._quiet_said = False
                log.warning("lark-cli's user sign-in is gone: mail, approvals, meetings and the calendar pause")
            elif self._last is not None:
                f["down"] += min(max(0.0, now - self._last), MAX_STEP)
            self._last = now
            f["looks"] += 1
            due = (f["told"] == UNTOLD and f["looks"] >= 2 and f["down"] >= DOWN_AFTER and f["tries"] < TRIES
                   and (self._last_alert is None or not 0 <= self.wall() - self._last_alert < COOLDOWN))
            send, before = False, self._last_alert
            if due:
                if not self.can_notify():
                    if not self._quiet_said:
                        self._quiet_said = True
                        log.warning("lark-cli's user sign-in gone for %d min: not told (no notify permission)",
                                    int(f["down"] // 60))
                else:
                    f["told"], f["tries"] = TOLD, f["tries"] + 1
                    self._last_alert = self.wall()
                    send = True
            if not self._save() and send:
                # not written down: a restart would not know it was asked, so it is not asked (tried at a later check)
                f["told"], f["tries"], self._last_alert = UNTOLD, f["tries"] - 1, before
                send = False
            since, minutes = f["since"], max(10, int(round(f["down"] / 60.0)))
        if not send:
            return
        outcome = self._ask("飞书 lark-cli 的登录没了", (
            "从 %s 起，lark-cli 的用户登录不可用，已经约 %d 分钟：邮件、审批和任务、会议纪要、日程都停了。"
            "在这台电脑上运行 %s，按提示在飞书里确认；确认后十几分钟内会自动恢复。") % (
            self._clock(since), minutes, hint or "lark-cli auth login"), "P0")
        if outcome in ("failed", "declined"):
            with self._mu:
                if outcome == "failed":
                    self._last_alert = before  # certainly not delivered: no cooldown from it
                if self._fault is f:
                    f["told"] = UNTOLD if outcome == "failed" else NOT_TOLD
                self._save()
        else:
            log.warning("lark-cli's user sign-in gone for %d min: the user was told (P0%s)", minutes,
                        {"held": ", held for the digest", "unknown": ", it may have reached them"}.get(outcome, ""))

    def _back(self) -> None:
        with self._mu:
            self._load()
            f = self._fault
            if f is None:
                return
            self._fault, self._last = None, None
            self._save()
            told = f["told"] == TOLD
            since, minutes = f["since"], max(1, int(round(f["down"] / 60.0)))
        log.info("lark-cli's user sign-in is back after about %d min gone", minutes)
        if told and self.can_notify():
            self._ask("飞书 lark-cli 的登录恢复了", (
                "lark-cli 的用户登录从 %s 起不可用约 %d 分钟，现在已经恢复；邮件、审批、会议会在下一轮同步时补上。") % (
                self._clock(since), minutes), "P2")

    # ---------------------------------------------------------------- the hub

    def can_notify(self) -> bool:
        app = self.app
        perms = (getattr(app, "manifest", None) or {}).get("permissions") or {}
        named = perms.get("hub")
        asked = "notify" in named if isinstance(named, list) else perms.get("hub_api") is True
        scopes = getattr(app, "hub_scopes", None)
        hub = getattr(app, "hub", None)
        return bool(asked and (scopes is None or "notify" in scopes) and hub is not None
                    and getattr(hub, "available", False) and not self._refused)

    def _ask(self, title: str, body: str, level: str) -> str:
        """POST /api/v1/notify: 'sent', 'held', 'unknown' (it may have gone), 'declined' (it will not be) or 'failed'
        (certainly not sent)."""
        cid = str(getattr(self.app, "cid", "") or "feishu")
        try:
            result = self.app.hub.request("POST", "/api/v1/notify", {
                "id": ("openmate-larkcli-" + cid)[:56], "title": title[:120], "body": body[:1000],
                "push_level": level}, timeout=NOTIFY_WAIT)
        except HubError as e:
            if e.status in (400, 401, 403, 404, 405, 422):
                if e.status in (401, 403):
                    self._refused = True
                log.warning("lark-cli sign-in notice refused by the hub: HTTP %d %s", e.status, _code(e.code))
                return "declined"
            if e.unsent:
                log.info("lark-cli sign-in notice not sent: HTTP %d %s", e.status, _code(e.code))
                return "failed"
            log.info("lark-cli sign-in notice sent, its fate not known: HTTP %d %s", e.status, _code(e.code))
            return "unknown"
        except Exception as e:  # noqa: BLE001 (never sent twice: whatever it is, it may have gone)
            log.info("lark-cli sign-in notice sent, its fate not known: %s", type(e).__name__)
            return "unknown"
        if isinstance(result, dict) and result.get("sent") is False:
            if result.get("held") is True:
                return "held"
            log.info("lark-cli sign-in notice not delivered: %s", _code(result.get("reason")))
            return "declined"
        return "sent" if isinstance(result, dict) and result.get("sent") is True else "unknown"

    def _clock(self, at: float) -> str:
        try:
            return datetime.fromtimestamp(at, getattr(self.app, "tz", None)).strftime("%m-%d %H:%M")
        except (OverflowError, OSError, ValueError, TypeError):
            return "之前"

    # ---------------------------------------------------------------- kept in the store (under _mu)

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        store = getattr(self.app, "store", None)
        if store is None:
            return
        try:
            raw = store.meta_get(META)
            doc = json.loads(raw) if raw else {}
        except Exception as e:  # noqa: BLE001
            log.info("lark-cli sign-in watch: the kept state could not be read (%s)", type(e).__name__)
            return
        if not isinstance(doc, dict) or doc.get("v") != 1:
            return
        if _number(doc.get("last_alert")):
            self._last_alert = doc["last_alert"]
        f = doc.get("fault")
        if (isinstance(f, dict) and _number(f.get("since")) and _number(f.get("down"))
                and f.get("told") in (UNTOLD, TOLD, NOT_TOLD)):
            looks, tries = f.get("looks"), f.get("tries")
            self._fault = {"since": f["since"], "down": float(f["down"]),
                           "looks": looks if type(looks) is int and looks >= 0 else 1,
                           "told": f["told"], "tries": tries if type(tries) is int and tries >= 0 else 0}

    def _save(self) -> bool:
        store = getattr(self.app, "store", None)
        if store is None:
            return False
        doc = {"v": 1, "fault": self._fault, "last_alert": self._last_alert}
        try:
            store.meta_set(META, json.dumps(doc, separators=(",", ":")))
        except Exception as e:  # noqa: BLE001 (closed at shutdown, or the disk failing: not told this time)
            log.info("lark-cli sign-in watch: the state could not be written (%s)", type(e).__name__)
            return False
        return True


def report(app, available: bool, cli=None) -> None:
    """What an identity check found (available or gone), told to the app's watch when it has one."""
    watch = getattr(app, "cli_watch", None)
    if watch is None:
        return
    try:
        hint = cli.login_hint() if cli is not None else ""
    except Exception:  # noqa: BLE001
        hint = ""
    try:
        watch.saw(available, hint)
    except Exception as e:  # noqa: BLE001 (the readers go on either way)
        log.info("lark-cli sign-in watch failed (%s)", type(e).__name__)
