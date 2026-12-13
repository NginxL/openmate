"""Telling the user when the live link stays down.

A fault begins when the link of a signed-in account is not up (connecting, down, error or expired) and ends only once
the link has stayed up for Timing.link_alert_stable without a break: a link that comes up for a moment and drops again
(as a WeChat sign-in did twice, a minute before it really came back) is still the same fault. Only the time it is not up
counts, and only while this computer is awake: each look adds at most a few check periods, so a lid closed for hours is
not hours down, and the moments up inside a fault are not down either.

- Not up for link_alert_after (10 minutes) of that time, and not up now: one alert (POST /api/v1/notify, scope notify).
- Expired with nothing that will try it again (the user has to sign in again): the alert goes at once; a refused
  sign-in the link will restore again later (SignInRefused) waits as a link down does, and is said as one.
- How urgent (the user's call, 2026-12-13): P0 for what only the user can mend (an expired sign-in nothing tries
  again, at once; a reason the platform names in link_needs_user once it lasted link_alert_user_after down: WeChat not
  signed in in AgentWechat, another account there, a message stuck there), P1 for a link that mends itself (the
  network, the service, a sign-in re-check still to come) and for such a reason that has not lasted yet (AgentWechat
  restarting says "not signed in" for a few seconds). A fault told at P1 that comes to need the user is told once
  more, at P0.
- Once an alert reached the user (sent, or held by the hub's push grading for the user's digest), the link back up for
  good is said once (P2), with how long it was down.
- The fault is kept in the store's meta (its account, start, time down, whether it was told), so a restart neither
  starts the clock again nor tells it twice. Another account signed in here, signing out here, or signing in here again
  (the same account too) ends it untold.
- Without the notify scope (the manifest does not ask for it, or the hub did not grant it) nothing is sent: the status
  says how long the link has been down, and the log says it once.

The app says each change of the link as it happens (saw): a link that went down and up again between two looks (the
done loop busy elsewhere) is never taken for one that stayed up, and its time down is counted. The done loop looks
(tick) before it skips its round for a link that is not up. A send happens outside every lock, with a short timeout.

A send whose fate is not known is never sent again: the alert is written down as being sent (SENDING) before it is
asked of the hub (and not asked when that cannot be written: stopping, the store failing), so a restart while its
answer is on the way (or lost) takes it as told; an answer that breaks off,
times out, or says nothing about delivery is taken as told too. Only a send the hub certainly never got (not
connected, the manager offline) is tried again, TRIES times at most. At most SENDS_PER_HOUR go out in any hour,
counted from before each is asked: those that may have reached the user count, those certainly not delivered (refused,
muted, no device, never sent) do not. The hub's own answer (muted, no device) is final.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime
from typing import List, Optional

from .hub import HubError

log = logging.getLogger("openmate")

META = "link_alert"
NOTIFY_WAIT = 10.0  # one send waits this long for the hub
SENDS_PER_HOUR = 6  # alerts and recoveries together, in any hour
TRIES = 3  # an alert the hub could not be asked to deliver is tried this many times in one fault
RETRY_AFTER = 120.0  # …this much more time down apart
SAVE_EVERY = 60.0  # the fault's time down is written at least this often while it lasts
_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

# told: what became of the alert in this fault: not yet; the hub took it (or may have: its answer was lost); it will
# not be (declined, no permission, gave up); asked of the hub, the answer not in yet (a restart takes it as told)
UNTOLD, TOLD, NOT_TOLD, SENDING = 0, 1, 2, 3


def _code(v: object) -> str:
    s = str(v or "")
    return s if _CODE.fullmatch(s) else "unknown"


class LinkWatch:
    def __init__(self, app):
        self.app = app
        self._mu = threading.Lock()  # a leaf: nothing else is taken, and nothing waits, while it is held
        self._loaded = False
        # account, since (wall clock), down (time not up), kind, reason, need ("signin", "user" or ""), told, level
        # (that of the alert told or tried), tries, retry_at, session
        self._fault: Optional[dict] = None
        self._epoch: Optional[int] = None  # the account generation the fault began in (this run only)
        self._sends: List[float] = []  # when an alert or a recovery went out (wall clock), the last hour's
        self._up = 0.0  # awake time up without a break, in this fault
        self._last: Optional[float] = None  # monotonic time of the last look
        self._saved_down = 0.0
        self._due: Optional[float] = None  # monotonic time the next look is wanted (None: only on a change)
        self._noted_quiet = False  # "no notify permission" said once in the log for this fault
        self._refused = False  # the hub refused the scope in this run: no more asking
        # the link as the app said it (saw), between two looks
        self._up_now: Optional[bool] = None  # up when it was last said (None: not said yet)
        self._edge = 0.0  # monotonic time it last went up, or down
        self._not_up = 0.0  # time not up in spans that ended since the last look
        self._session = 0  # sign-outs and sign-ins here in this run: a fault begun before one of them is over
        self._ended = False  # a fault session_over ended: its end is written at the next look
        # a sign-in here: the app's link generation then (the link before it, still showing what it last said); no
        # fault begins while it is the app's, only once the sign-in's own link starts (or anything else moves it on)
        self._hold: Optional[int] = None

    # ---------------------------------------------------------------- what the app says

    def saw(self, state: str) -> None:
        """The link is state now (the app, as it changes it). Cheap, under any lock of the app's."""
        now = time.monotonic()
        up = state == "up"
        with self._mu:
            self._edge_to(up, now)

    def _edge_to(self, up: bool, now: float) -> None:
        # under _mu: a span not up that ends now is counted, up to the last look at least
        if self._up_now is not None and up == self._up_now:
            return
        if up and self._up_now is False:
            self._not_up += max(0.0, now - (self._edge if self._last is None else max(self._edge, self._last)))
        self._up_now, self._edge = up, now

    def session_over(self, hold: Optional[int] = None) -> None:
        """Signed out here, or signed in here (again): the fault going on, if any, is over untold, at once, and nothing
        counted before now counts in the next one: its time down begins now (the next look adds nothing of the time
        signed out, nor of anything before it). A fault kept from the run before, not read yet, is over too.

        hold: a sign-in's, the app's link generation as it begins. Until the sign-in's own link starts (the generation
        moves on), the link still shows what the one before it last said (an expired sign-in, say): nothing of it is
        taken for a new fault, which would tell the user to sign in again while they are doing just that."""
        now = time.monotonic()
        with self._mu:
            self._session += 1
            self._hold = hold
            if self._fault is not None:
                self._fault = None
                self._ended = True
            self._not_up = self._up = 0.0
            self._last = self._edge = now

    # ---------------------------------------------------------------- reads

    def due(self) -> Optional[float]:
        """Seconds until the watch wants another look (None: no fault, a change of the link wakes the loop)."""
        with self._mu:
            if self._due is None:
                return None
            return max(0.0, self._due - time.monotonic())

    def rest(self) -> None:
        """A look failed: the next one after a check period (a look that keeps failing never spins the loop)."""
        with self._mu:
            self._due = time.monotonic() + max(1.0, self.app.timing.link_alert_check)

    def down_for(self) -> float:
        """How long (awake time not up) the link has been down in the fault going on now; 0 when none or up now."""
        with self._mu:
            f = self._fault
            return float(f["down"]) if f is not None and not self._up_now else 0.0

    def can_notify(self) -> bool:
        app = self.app
        perms = app.manifest.get("permissions") or {}
        named = perms.get("hub")
        asked = "notify" in named if isinstance(named, list) else perms.get("hub_api") is True
        granted = app.hub_scopes is None or "notify" in app.hub_scopes  # None: an older hub that does not say
        return bool(asked and granted and app.hub.available and not self._refused)

    # ---------------------------------------------------------------- the look

    def tick(self) -> None:
        """One look at the link (the done loop's thread only): begin, go on with or end the fault, and send what is
        due, outside every lock."""
        app = self.app
        t = app.timing
        with app.lock:
            if app.closing.is_set() or app.store is None:
                return
            state, reason = app.link, app.link_reason
            active = app.signed_in and app.connector_on and state != "idle" and bool(app._owner)
            owner, epoch = app._owner, app._account_epoch
            link_gen = app._gen
            recheck_at = app.signin_recheck_at  # when the saved sign-in is checked again (None: it is not)
            expired_final = state == "expired" and recheck_at is None  # nothing will try it again
            needs = tuple(n for n in (getattr(app.platform, "link_needs_user", ()) or ()) if n)
        # what mends it: the user signing in again, the user otherwise, or the link itself (the network, a re-check)
        need = "signin" if expired_final else ("user" if state not in ("up", "expired") and reason and any(
            reason.startswith(n) for n in needs) else "")
        if not self._loaded:
            self._load(owner)
        now, wall = time.monotonic(), time.time()
        save = send = None
        with self._mu:
            up = state == "up"
            self._edge_to(up, now)  # a change the app did not say (none should be) is taken as made now
            cap = 3 * t.link_alert_check  # a look long after the one before (asleep, or busy): this much at most
            since = now if self._last is None else max(self._edge, self._last)
            elapsed = 0.0 if self._last is None else min(max(0.0, now - self._last), cap)
            down_dt = min(self._not_up + (0.0 if up else max(0.0, now - since)), elapsed)
            self._not_up = 0.0
            self._last = now
            if self._ended:  # ended by a sign-out or a sign-in here since the last look
                self._ended = False
                save = "end"
            if self._hold is not None and self._hold != link_gen:
                self._hold = None  # the sign-in's own link started (or a logout, a sign-in let go, moved it on)
            if self._hold is not None:
                active = False  # what the link shows is the one before the sign-in's: no fault of this session
            f = self._fault
            if f is not None and self._epoch is None:
                self._epoch = epoch  # kept from the run before: this run's generation from now on
            if f is not None and f.get("session") is None:
                f["session"] = self._session  # kept from the run before: this run's sign-ins from now on
            if f is not None and (not active or f["account"] != owner or (self._epoch is not None and self._epoch != epoch)
                                  or f["session"] != self._session):
                self._fault, f = None, None  # signed out or in here, another account, or the connector off: untold
                save = "end"
            if not active:
                self._due = None
            elif up:
                if f is None:
                    self._due = None
                else:
                    f["down"] += down_dt  # down and up again since the last look: that time down counts
                    # up without a break since it last came up, never longer (a blip unseen by the looks restarts it)
                    self._up = min(self._up + elapsed, now - self._edge)
                    if self._up >= t.link_alert_stable:
                        self._fault = None
                        save = "end"
                        if f["told"] == TOLD:
                            send = ("recovered", f)
                        self._due = None
                    else:
                        self._due = now + min(t.link_alert_check, t.link_alert_stable - self._up)
            else:
                if f is None:
                    f = self._fault = {"account": owner, "since": wall, "down": down_dt, "kind": state,
                                       "reason": reason, "need": need, "told": UNTOLD, "level": "", "tries": 0,
                                       "retry_at": 0.0, "session": self._session, "recheck_at": recheck_at or 0.0,
                                       "need_for": 0.0}
                    self._epoch, self._noted_quiet = epoch, False
                    self._saved_down = 0.0
                    save = "fault"
                else:
                    f["down"] += down_dt
                    # time down with a reason only the user can mend, since it was first seen (one seen anew at this
                    # look counts from here: the time before it was another reason's)
                    f["need_for"] = float(f.get("need_for") or 0.0) + down_dt if need == f["need"] == "user" else 0.0
                    f["kind"], f["reason"], f["need"] = state, reason, need
                    f["recheck_at"] = recheck_at or 0.0
                    if f["down"] - self._saved_down >= SAVE_EVERY:
                        save = "fault"
                self._up = 0.0
                user_after = max(0.0, t.link_alert_user_after)
                urgent = need == "signin" or (need == "user" and f["need_for"] >= user_after)
                if urgent and f["told"] != UNTOLD and f["level"] == "P1":
                    # told (or tried) as a link that mends itself, it needs the user now: told again, urgently
                    f.update(told=UNTOLD, tries=0, retry_at=0.0)
                    save = "fault"
                wait = 0.0 if expired_final else t.link_alert_after
                if f["told"] == UNTOLD and f["down"] >= max(wait, f["retry_at"]):
                    f["level"] = "P0" if urgent else "P1"
                    send = ("down", f)
                nxt = t.link_alert_check
                if need == "user" and not urgent:  # looked at again as it comes to have lasted
                    nxt = min(nxt, max(0.01, user_after - f["need_for"]))
                self._due = now + nxt
        if send is not None:
            kind, f = send
            if kind == "down":
                outcome = self._alert(f)
                with self._mu:
                    if self._fault is f:
                        if outcome == "failed":  # certainly not delivered: again later, a few times
                            f["told"] = UNTOLD
                            f["tries"] += 1
                            f["retry_at"] = f["down"] + RETRY_AFTER
                            if f["tries"] >= TRIES:
                                f["told"] = NOT_TOLD
                                log.warning("link alert: gave up after %d tries", f["tries"])
                        else:  # sent, held, or not known (it may have reached the user): never again
                            f["told"] = NOT_TOLD if outcome == "declined" else TOLD
                        save = save or "fault"
            else:
                self._recovered(f)  # the fault's end is written before it is asked (_send): never said twice
                save = "end"
        if save is not None:
            self._save()

    # ---------------------------------------------------------------- sends

    def _alert(self, f: dict) -> str:
        """'sent', 'held' (the hub keeps it for the user's digest: told), 'unknown' (it may have gone: told),
        'declined' (it will not be: no permission, muted, too many this hour) or 'failed' (certainly not sent: again
        later)."""
        app = self.app
        name = app.platform.name
        minutes = max(1, int(f["down"] // 60))
        if not self.can_notify():
            if not self._noted_quiet:
                self._noted_quiet = True
                log.warning("link %s for %ds: no notify permission, only the status says it", f["kind"], int(f["down"]))
            return "declined"
        if f["need"] == "signin":
            title = "%s需要重新登录" % name
            body = "%s的登录失效了：%s。重新登录之前收不到新消息，/agent 和自动代答也不工作。" % (
                name, self._why(f) or "需要重新扫码登录")
        elif f["kind"] == "expired":
            # a refused sign-in the link checks again by itself (SignInRefused): not known to be gone yet, so never
            # "sign in again" (the refusal's own words); if the last check is refused too, that is told then (P0)
            at = float(f.get("recheck_at") or 0.0)
            when = "会在 %s 自动再确认一次" % self._clock(at) if at > time.time() else "正在自动再确认"
            title = "%s连不上了" % name
            body = ("从 %s 起%s没有接受保存的登录，已经约 %d 分钟。扩展%s（也可以退出后重新扫码）：确认通过就会自动"
                    "恢复，仍不通过会再提醒你重新登录。这段时间收不到新消息，/agent 和自动代答也不工作。") % (
                self._clock(f["since"]), name, minutes, when)
        elif f["need"] == "user":
            title = "%s需要你处理一下" % name
            body = "从 %s 起%s连不上：%s。已经约 %d 分钟，处理好之前收不到新消息，/agent 和自动代答也不工作。" % (
                self._clock(f["since"]), name, self._why(f), minutes)
        else:
            title = "%s连不上了" % name
            body = "从 %s 起连不上%s（%s），已经约 %d 分钟，扩展在自动重连。这段时间收不到新消息，/agent 和自动代答也不工作。" % (
                self._clock(f["since"]), name, self._why(f) or "连接断开了", minutes)
        outcome = self._send(title, body, f["level"], f)
        if outcome in ("sent", "held", "unknown"):
            log.warning("link %s for %ds: the user was told (%s%s)", f["kind"], int(f["down"]), f["level"],
                        {"held": ", held for the digest", "unknown": ", it may have reached them: not sent again"}
                        .get(outcome, ""))
        return outcome

    def _recovered(self, f: dict) -> None:
        app = self.app
        name = app.platform.name
        minutes = max(1, int(round(f["down"] / 60.0)))
        body = "%s从 %s 起断开约 %d 分钟，现在已经稳定连上；断开期间的消息会自动补读。" % (
            name, self._clock(f["since"]), minutes)
        if self.can_notify() and self._send("%s已恢复连接" % name, body, "P2") in ("sent", "held", "unknown"):
            log.info("link back for good after %d min down: the user was told", minutes)

    def _send(self, title: str, body: str, level: str, alert: Optional[dict] = None) -> str:
        """POST /api/v1/notify: 'sent', 'held', 'unknown' (it may have gone), 'declined' (it will not be) or 'failed'
        (certainly not sent). Counted in the hour's sends before it is asked, and so is alert (the fault's) written
        down as SENDING: a restart meanwhile never sends either again; when that cannot be written it is not asked
        at all ('failed'). Only a send certainly not delivered is taken back off the count."""
        wall = time.time()
        with self._mu:
            self._sends = [at for at in self._sends if 0 <= wall - at < 3600.0]
            if len(self._sends) >= SENDS_PER_HOUR:
                log.warning("link alert: %d sent in the last hour already, this one is not", len(self._sends))
                return "declined"
            self._sends.append(wall)
            if alert is not None and self._fault is alert:
                alert["told"] = SENDING
        if not self._save():  # before it is asked: its answer may never be read (a shutdown, a kill)
            # not written down (stopping, or the store would not take it): a restart would not know it was asked, so
            # it is not asked; certainly not delivered, so not one of the hour's (an alert is tried again later)
            with self._mu:
                if wall in self._sends:
                    self._sends.remove(wall)
                if alert is not None and self._fault is alert and alert["told"] == SENDING:
                    alert["told"] = UNTOLD
            log.info("link alert not sent: it could not be written down as being sent first")
            return "failed"
        outcome = self._ask(title, body, level)
        if outcome in ("failed", "declined"):  # certainly not delivered: not one of the hour's
            with self._mu:
                if wall in self._sends:
                    self._sends.remove(wall)
        return outcome

    def _ask(self, title: str, body: str, level: str) -> str:
        try:
            result = self.app.hub.request("POST", "/api/v1/notify", {
                "id": ("openmate-link-" + self.app.cid)[:56], "title": title[:120], "body": body[:1000],
                "push_level": level}, timeout=NOTIFY_WAIT)
        except HubError as e:
            if e.status in (400, 401, 403, 404, 405, 422):  # the hub will not take it however often it is asked
                if e.status in (401, 403):
                    self._refused = True
                log.warning("link alert refused by the hub: HTTP %d %s", e.status, _code(e.code))
                return "declined"
            if e.unsent:  # never reached the hub (not connected, the manager offline): again later
                log.info("link alert not sent: HTTP %d %s", e.status, _code(e.code))
                return "failed"
            # timed out, broke off, or the relay lost the hub's answer: it may have been delivered
            log.info("link alert sent, its fate not known: HTTP %d %s", e.status, _code(e.code))
            return "unknown"
        except Exception as e:  # noqa: BLE001 (whatever it is, the watch goes on; never sent twice)
            log.info("link alert sent, its fate not known: %s", type(e).__name__)
            return "unknown"
        if isinstance(result, dict) and result.get("sent") is True:
            return "sent"
        if isinstance(result, dict) and result.get("sent") is False:
            if result.get("held") is True:  # the hub's push grading keeps it for the user's digest: seen later
                log.info("link alert held by the hub: %s", _code(result.get("reason")))
                return "held"
            log.info("link alert not delivered: %s", _code(result.get("reason")))  # muted, no device: the hub's call
            return "declined"
        log.info("link alert sent, the hub's answer says nothing of its delivery")  # empty, or another shape
        return "unknown"

    def _why(self, f: dict) -> str:
        from .app import loggable  # (app imports this module)

        return loggable(str(f.get("reason") or ""))[:200]

    def _clock(self, at: float) -> str:
        try:
            return datetime.fromtimestamp(at, self.app.tz).strftime("%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return "之前"

    # ---------------------------------------------------------------- kept in the store

    def _load(self, owner: str) -> None:
        self._loaded = True
        store = self.app.store
        try:
            raw = store.meta_get(META)
            doc = json.loads(raw) if raw else {}
        except Exception as e:  # noqa: BLE001
            log.info("link alert: the kept state could not be read (%s)", type(e).__name__)
            return
        if not isinstance(doc, dict) or doc.get("v") != 1:
            return
        sends = doc.get("sends")
        f = doc.get("fault")
        with self._mu:
            if isinstance(sends, list):
                self._sends = [float(at) for at in sends if isinstance(at, (int, float))][-SENDS_PER_HOUR:]
            if self._session:
                f = None  # signed out or in here since this run began: that fault is over
                self._ended = True
            if (isinstance(f, dict) and f.get("account") == owner and owner
                    and isinstance(f.get("since"), (int, float)) and isinstance(f.get("down"), (int, float))
                    and f.get("told") in (UNTOLD, TOLD, NOT_TOLD, SENDING)):
                # the session is this run's (None: taken at the next look), as the generation is
                self._fault = {"account": owner, "since": float(f["since"]), "down": float(f["down"]),
                               "kind": str(f.get("kind") or "down"), "reason": str(f.get("reason") or ""),
                               # asked of the hub when the run before ended: it may have reached the user
                               "need": str(f.get("need") or ""), "told": TOLD if f["told"] == SENDING else f["told"],
                               "level": str(f.get("level") or ""), "tries": int(f.get("tries") or 0),
                               "retry_at": float(f.get("retry_at") or 0.0), "session": None,
                               "recheck_at": float(f.get("recheck_at") or 0.0),
                               "need_for": float(f.get("need_for") or 0.0)}
                self._saved_down = self._fault["down"]

    def _save(self) -> bool:
        """The fault and the hour's sends written to the store: False when they were not (stopping, or the store
        failing)."""
        app = self.app
        with self._mu:
            f = dict(self._fault) if self._fault is not None else None
            if f is not None:
                f["reason"] = str(f["reason"])[:200]
                f.pop("session", None)  # this run's count only
                self._saved_down = f["down"]
            doc = {"v": 1, "fault": f, "sends": list(self._sends)}
        with app._done_mu:  # never after the store closed, nor in the middle of an account switch's wipe
            if app.closing.is_set() or app.store is None:
                return False
            try:
                if f is None and not doc["sends"]:
                    app.store.meta_delete(META)
                else:
                    app.store.meta_set(META, json.dumps(doc, ensure_ascii=False, separators=(",", ":")))
            except Exception as e:  # noqa: BLE001
                log.info("link alert: the state could not be kept (%s)", type(e).__name__)
                return False
        return True
