"""The live link's watch (linkwatch.py): a link down a long time is told once, and back for good once; a blip is not; a
link up for a moment before it really comes back is the same fault; a restart neither starts over nor tells it twice;
signing out, or another account signing in, ends it untold; the hub's answer is final, a failing hub is asked a few
times; without the notify scope only the status says it; an expired sign-in is told at once."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import os
import sys
import threading
import time
import unittest
from unittest.mock import patch

from harness import ROOT, Harness, fast, wait_until
from openmate_core import linkwatch
from openmate_core.backend import Account, BackendError
from openmate_core.fixture import FixtureBackend, FixtureWorld
from openmate_core.platform import Timing

NOTIFY = ["agents.control", "agents.read", "assistant.ask", "kb.read", "notify"]
OTHER = Account("user_example_other", "另一个示例用户")


def wechat():
    if os.path.join(ROOT, "extensions", "openmate-wechat") not in sys.path:
        sys.path.insert(0, os.path.join(ROOT, "extensions", "openmate-wechat"))
    import openmate_wechat
    from openmate_wechat import hub

    return openmate_wechat, hub


def asking_for_notify(h):
    """This run's manifest with notify asked for (as the release that asks for it will have it)."""
    perms = dict(h.app.manifest.get("permissions") or {})
    perms["hub"] = sorted(set(perms.get("hub") or []) | {"notify"})
    h.app.manifest = dict(h.app.manifest, permissions=perms)


def timing(**kw):
    base = dict(link_alert_after=0.4, link_alert_stable=0.3, link_alert_check=0.05)
    if "link_alert_user_after" in Timing.__dataclass_fields__:
        base.update(link_alert_user_after=0.2)
    else:  # older code has none: a reason only the user can mend is urgent at once there
        kw.pop("link_alert_user_after", None)
    base.update(kw)
    return fast(**base)


def alerts(h):
    with h.http.lock:
        return [r["body"] for r in h.http.requests if r["path"] == "/api/v1/notify"]


def down(h, why="网络不通"):
    h.world.listen_error = BackendError(why, "unreachable")
    h.world.drop()
    wait_until(lambda: h.app.link in ("down", "connecting") and h.world.listener is None, what="down")


def up(h):
    h.world.listen_error = None
    wait_until(lambda: h.app.link == "up", timeout=8, what="up")


def note(h, state, why=""):
    """The open connection says the link is state now (no reconnect: as a service's own down / up notices are)."""
    with h.world.lock:
        h.world.link_notes.append((state, why))
    wait_until(lambda: h.app.link == state, what=state)


class Busy:
    """The done loop busy elsewhere (a done round's request, say): its looks wait while busy is set."""

    def __init__(self, h):
        self.free = threading.Event()
        self.free.set()
        self.real = h.app.link_watch.tick
        self.h = h

    def tick(self):
        self.free.wait(5)
        self.real()

    def begin(self):
        self.free.clear()
        self.h.app._done_wake.set()  # it takes up a look, and waits there
        time.sleep(0.1)

    def end(self):
        self.free.set()


class LinkAlertTest(unittest.TestCase):
    def signed_in(self, **kw):
        kw.setdefault("timing", timing())
        kw.setdefault("scopes", NOTIFY)
        h = Harness(self, **kw)
        h.sign_in()
        return h

    def test_a_blip_is_not_told(self):
        h = self.signed_in(timing=timing(link_alert_after=3.0))  # a blip, however slow this machine is now
        down(h)
        time.sleep(0.15)
        up(h)
        time.sleep(0.8)
        self.assertEqual(alerts(h), [])
        self.assertIsNone(h.app.link_watch._fault, "up for good: the fault is over")
        self.assertEqual(h.app.store.meta_get(linkwatch.META), "")

    def test_a_look_that_fails_does_not_spin_the_loop(self):
        h = self.signed_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="the first catch-up")
        calls = []

        def broken():
            calls.append(time.monotonic())
            raise RuntimeError("a look that fails")

        with patch.object(h.app.link_watch, "tick", side_effect=broken), self.assertLogs("openmate", "ERROR"):
            h.app.link_watch._due = time.monotonic() - 10  # a look long due
            h.app._done_wake.set()
            wait_until(lambda: calls, what="the failed look")
            time.sleep(0.5)
        self.assertLess(len(calls), 5, "rested a check period (at least a second) after it failed, never spun")
        self.assertTrue(h.app.ready.is_set())

    def test_without_done_marks_the_loop_waits_for_the_watch_only(self):
        class NoMarks(FixtureBackend):
            done_marks = False

        world = FixtureWorld()
        h = self.signed_in(world=world, timing=timing(done_check=0.05),
                           backend_factory=lambda cfg, data: NoMarks(world))
        wait_until(lambda: h.app._catchup_done.is_set(), what="the first catch-up")
        looks = []
        real = h.app.link_watch.tick

        def tick():
            looks.append(time.monotonic())
            real()

        with patch.object(h.app.link_watch, "tick", side_effect=tick):
            h.app._done_wake.set()
            time.sleep(0.6)  # done_check is long past: nothing of its own to wait for, a link up wants no look
        self.assertLess(len(looks), 10, "the loop spun with nothing to wait for")
        self.assertTrue(h.app.ready.is_set())

    def test_down_a_long_time_is_told_once_and_back_for_good_once(self):
        h = self.signed_in()
        down(h, "连不上飞书的实时消息服务")
        wait_until(lambda: alerts(h), what="the alert")
        self.assertIn("已断开约", h.status()["error"])
        time.sleep(0.5)
        alert, = alerts(h)
        self.assertEqual(alert["id"], "openmate-link-" + h.cid)
        self.assertEqual(alert["title"], "飞书连不上了")
        self.assertIn("连不上飞书的实时消息服务", alert["body"])
        self.assertEqual(alert["push_level"], "P1")
        up(h)
        wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
        time.sleep(0.5)
        self.assertEqual(len(alerts(h)), 2)
        back = alerts(h)[1]
        self.assertEqual((back["id"], back["title"], back["push_level"]), (alert["id"], "飞书已恢复连接", "P2"))
        self.assertEqual(h.status()["state"], "ok")

    def test_up_for_a_moment_before_it_really_comes_back_is_the_same_fault(self):
        h = self.signed_in(timing=timing(link_alert_stable=1.5))  # the moment up stays well short of it
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        busy = Busy(h)
        seen = threading.Event()

        def tick():
            busy.tick()
            if not seen.is_set() and h.app.link == "up":
                # a look saw it up: the loop busy from here on, by this look itself, so the moment up is one look's
                # (well short of link_alert_stable) however late this test's own thread comes to take it down again
                busy.free.clear()
                seen.set()

        with patch.object(h.app.link_watch, "tick", side_effect=tick):
            h.world.listen_error = None  # up a moment, down again at once (as the WeChat sign-ins did)
            self.assertTrue(seen.wait(5), "up a moment, seen by a look")
            down(h)
            busy.end()
        time.sleep(0.7)  # down again past link_alert_after: still the one fault, told once
        self.assertEqual([a["title"] for a in alerts(h)], ["飞书连不上了"])
        up(h)
        wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
        time.sleep(0.4)
        self.assertEqual([a["title"] for a in alerts(h)], ["飞书连不上了", "飞书已恢复连接"])

    def test_a_restart_while_down_tells_neither_the_alert_nor_the_recovery_twice(self):
        h = self.signed_in()
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        h2 = h.restart()  # still down: the listener's error stays
        wait_until(lambda: h2.app.link_watch._fault is not None, what="the kept fault")
        time.sleep(0.7)
        self.assertEqual(len(alerts(h2)), 1)
        up(h2)
        wait_until(lambda: len(alerts(h2)) == 2, what="the recovery")
        time.sleep(0.4)
        self.assertEqual([a["title"] for a in alerts(h2)], ["飞书连不上了", "飞书已恢复连接"])

    def test_only_the_time_down_counts(self):
        h = self.signed_in(timing=timing(link_alert_after=2.5, link_alert_stable=30.0))
        watch = h.app.link_watch

        def looked():  # up, and looked at since its last change: all the time down so far is counted
            with watch._mu:
                return watch._up_now is True and watch._last is not None and watch._last >= watch._edge

        def counted():
            with watch._mu:
                return (watch._fault or {}).get("down", 0.0)

        # the sign-in's own moments not up may have begun the fault (link_alert_stable keeps it): counted from here on
        wait_until(looked, what="the sign-in's link looked at")
        before = counted()
        changes = []  # (up, when): the link's changes as the app makes them
        saw = watch.saw

        def seen(state):  # told once the watch has taken the change in
            at = time.monotonic()
            saw(state)
            changes.append((state == "up", at))

        with patch.object(watch, "saw", side_effect=seen):
            note(h, "down", "网络抖了一下")
            wait_until(lambda: h.app.link_watch._fault, what="the fault, seen by a look")
            note(h, "up")
            for _ in range(5):  # down a moment, up a while: one fault (never up for link_alert_stable), mostly up
                time.sleep(0.25)
                n = len(changes)
                with h.world.lock:  # down and up again in one go: its moment down is not this test's thread's pace
                    h.world.link_notes += [("down", "网络抖了一下"), ("up", "")]
                wait_until(lambda: [up for up, _ in changes[n:]] == [False, True], what="the blip, as the app made it")
            time.sleep(0.25)
            wait_until(lambda: h.app.link == "up", what="up")
        wait_until(looked, what="the last blip looked at")
        # A blip's moment down is the app's own time taking the link up again (its locks, its store), and so is the
        # sign-in's: a few ms here, on CI's 3-CPU macOS VMs much more (1.22 s in all once, 2026-12-14). So the time it
        # was not up is taken from the app's own changes, and link_alert_after is well above what those come to.
        not_up, went = 0.0, None
        for up, at in changes:
            if not up and went is None:
                went = at
            elif up and went is not None:
                not_up, went = not_up + at - went, None
        self.assertEqual(alerts(h), [], "down well under link_alert_after in all, up the rest of the time")
        self.assertIsNotNone(watch._fault, "still the one fault")
        self.assertLessEqual(counted() - before, not_up + 0.05, "only the time down counts, none of the 1.5 s up between")
        note(h, "down", "这次真的断了")
        wait_until(lambda: alerts(h), timeout=8, what="the alert, once down long enough")
        self.assertGreaterEqual(watch._fault["down"], 2.5)

    def test_a_blip_between_two_looks_starts_the_time_up_over(self):
        h = self.signed_in(timing=timing(link_alert_stable=0.6))
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        busy = Busy(h)
        held = threading.Event()

        def tick():
            busy.tick()
            if not held.is_set() and h.app.link_watch._up >= 0.4:
                # up 0.4 s of the 0.6 by the looks (at most 0.55: one look adds 3 checks at most): the loop busy from
                # here on, by this look itself, so no look can see it back for good before the blip, however late
                # this test's own thread comes to it
                busy.free.clear()
                held.set()

        with patch.object(h.app.link_watch, "tick", side_effect=tick):
            up(h)
            self.assertTrue(held.wait(5), "up 0.4 s of the 0.6, looked at all along")
            note(h, "down", "又断了一下")  # down and up again while the loop does something else
            note(h, "up")
            with h.app.lock, h.app.link_watch._mu:  # (the link and the watch's edge are set under the app's lock)
                self.assertTrue(h.app.link_watch._up_now)
                blip = h.app.link_watch._edge  # when it came up again, as the watch counts from: not this thread's
            busy.end()
            wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
            back = time.monotonic()
        self.assertEqual(alerts(h)[1]["title"], "飞书已恢复连接")
        self.assertGreaterEqual(back - blip, 0.5, "back for good only once up link_alert_stable since the blip")

    def test_signing_out_and_in_again_between_two_looks_ends_the_fault_untold(self):
        h = self.signed_in()
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        busy = Busy(h)
        with patch.object(h.app.link_watch, "tick", side_effect=busy.tick):
            busy.begin()
            h.world.listen_error = None
            h.c("logout")
            h.sign_in()  # the same account again, before the watch looks
            busy.end()
            time.sleep(1.0)  # up well past link_alert_stable
        self.assertEqual(len(alerts(h)), 1, "a link signed out and in again here has no recovery to tell")
        self.assertIsNone(h.app.link_watch._fault)

    def test_signing_out_here_ends_it_untold(self):
        h = self.signed_in()
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        h.world.listen_error = None
        h.c("logout")
        time.sleep(0.6)
        self.assertEqual(len(alerts(h)), 1, "no recovery for a link signed out here")
        self.assertIsNone(h.app.link_watch._fault)
        h.sign_in()
        time.sleep(0.6)
        self.assertEqual(len(alerts(h)), 1)

    def test_another_account_signing_in_ends_the_fault_of_the_one_before_untold(self):
        h = self.signed_in()
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        h.world.listen_error = None
        h.world.me = OTHER
        h.sign_in()
        wait_until(lambda: h.app.account is not None and h.app.account.id == OTHER.id, what="the other account")
        time.sleep(0.8)
        self.assertEqual(len(alerts(h)), 1, "the other account's link up is not the first one's recovery")
        self.assertIsNone(h.app.link_watch._fault)

    def test_what_the_hub_says_is_final(self):
        h = self.signed_in()
        h.http.notify_answers = [(200, {"sent": False, "reason": "muted"})]
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        time.sleep(0.6)
        self.assertEqual(len(alerts(h)), 1, "muted: not asked again")
        up(h)
        time.sleep(0.8)
        self.assertEqual(len(alerts(h)), 1, "never delivered: no recovery either")

    def test_a_failing_hub_is_asked_a_few_times_then_not(self):
        h = self.signed_in()
        h.http.notify_answers = [(503, {"error": "offline", "code": "manager_offline"})] * 5
        with patch.object(linkwatch, "RETRY_AFTER", 0.1):
            down(h)
            wait_until(lambda: len(alerts(h)) == linkwatch.TRIES, what="the tries")
            time.sleep(0.6)
        self.assertEqual(len(alerts(h)), linkwatch.TRIES)

    def test_an_alert_whose_fate_is_not_known_is_not_sent_again(self):
        answers = {"the relay lost the hub's answer": (502, {"error": "lost", "code": "hub_unreachable"}),
                   "an answer that says nothing of delivery": (200, {})}
        for case, answer in answers.items():
            with self.subTest(case=case):
                h = self.signed_in()
                h.http.notify_answers = [answer] * 5
                with patch.object(linkwatch, "RETRY_AFTER", 0.1):
                    down(h)
                    wait_until(lambda: alerts(h), what="the alert")
                    time.sleep(0.6)
                    self.assertEqual(len(alerts(h)), 1, "it may have reached the user: never sent twice")
                    up(h)
                    wait_until(lambda: len(alerts(h)) == 2, what="the recovery (it may have been told)")
                h.close()

    def test_sends_whose_fate_is_not_known_count_in_the_hour(self):
        h = self.signed_in()
        h.http.notify_answers = [(502, {"error": "lost", "code": "hub_unreachable"})] * 10
        with patch.object(linkwatch, "SENDS_PER_HOUR", 2), patch.object(linkwatch, "RETRY_AFTER", 0.1):
            down(h)
            wait_until(lambda: alerts(h), what="the alert")
            up(h)
            wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
            down(h)
            time.sleep(1.0)
            up(h)
            time.sleep(0.6)
        self.assertEqual(len(alerts(h)), 2, "two asked in this hour, whatever became of them")

    def test_an_alert_whose_answer_is_lost_to_a_shutdown_is_not_sent_again_after_it(self):
        h = self.signed_in()
        real = h.app.hub.request

        def request(method, path, *a, **kw):
            out = real(method, path, *a, **kw)
            if path == "/api/v1/notify":
                h.app.closing.set()  # the extension is stopped while the hub's answer is on its way
            return out

        with patch.object(h.app.hub, "request", side_effect=request):
            down(h)
            wait_until(lambda: alerts(h), what="the alert")
            time.sleep(0.2)
        h2 = h.restart()  # still down: the listener's error stays
        wait_until(lambda: h2.app.link_watch._fault is not None, what="the kept fault")
        time.sleep(0.8)
        self.assertEqual(len(alerts(h2)), 1, "asked of the hub before the end: told, not again")

    def test_a_refused_scope_is_not_asked_again(self):
        h = self.signed_in()
        h.http.notify_answers = [(403, {"error": "missing scope notify"})]
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        up(h)
        time.sleep(0.6)
        down(h)  # a second fault, after the first ended
        time.sleep(0.8)
        self.assertEqual(len(alerts(h)), 1)

    def test_at_most_so_many_in_an_hour(self):
        h = self.signed_in()
        with patch.object(linkwatch, "SENDS_PER_HOUR", 2):
            down(h)
            wait_until(lambda: alerts(h), what="the alert")
            up(h)
            wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
            down(h)
            time.sleep(0.8)
            up(h)
            time.sleep(0.6)
        self.assertEqual([a["title"] for a in alerts(h)], ["飞书连不上了", "飞书已恢复连接"])

    def test_without_the_notify_scope_only_the_status_says_it(self):
        for case in ("not granted", "not asked"):
            with self.subTest(case=case):
                h = Harness(self, timing=timing(), scopes=NOTIFY if case == "not asked" else None)
                if case == "not asked":
                    h.app.manifest = dict(h.app.manifest, permissions={"hub": ["agents.read"]})
                h.sign_in()
                with self.assertLogs("openmate", "WARNING") as logs:
                    down(h)
                    wait_until(lambda: "已断开约" in h.status().get("error", ""), what="the status")
                    time.sleep(0.5)
                self.assertEqual(alerts(h), [])
                self.assertEqual(sum("no notify permission" in line for line in logs.output), 1)
                h.world.listen_error = None
                h.close()

    def test_wechat_asks_for_the_scope_and_says_it_once_granted(self):
        openmate_wechat, hub = wechat()
        for granted in (True, False):
            with self.subTest(granted=granted):
                h = Harness(self, timing=timing(), platform=openmate_wechat.platform(), scopes=NOTIFY if granted else None)
                self.assertIn("notify", h.app.manifest["permissions"]["hub"])
                h.sign_in()
                down(h, "连不上 AgentWechat（refused）")
                if granted:
                    wait_until(lambda: alerts(h), what="the alert")
                    self.assertEqual((alerts(h)[0]["title"], alerts(h)[0]["push_level"]), ("微信连不上了", "P1"))
                    up(h)
                    wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
                    down(h, hub.SIGNED_OUT)  # a second fault, one only the user can mend
                    wait_until(lambda: len(alerts(h)) == 3, what="the urgent alert")
                    self.assertEqual([(a["title"], a["push_level"]) for a in alerts(h)],
                                     [("微信连不上了", "P1"), ("微信已恢复连接", "P2"), ("微信需要你处理一下", "P0")])
                else:  # an older grant (the permission not approved yet): the status only
                    wait_until(lambda: "已断开约" in h.status().get("error", ""), what="the status")
                    time.sleep(0.3)
                    self.assertEqual(alerts(h), [])
                h.world.listen_error = None
                h.close()

    def test_an_expired_sign_in_is_told_at_once(self):
        h = self.signed_in(timing=timing(link_alert_after=30.0))  # a long wait for a link down: not for this
        h.world.expired = True
        wait_until(lambda: h.app.link == "expired", what="expired")
        wait_until(lambda: alerts(h), timeout=3, what="the alert")
        alert, = alerts(h)
        self.assertEqual(alert["title"], "飞书需要重新登录")
        self.assertEqual(alert["push_level"], "P0", "only the user can mend it: urgent")

    def test_an_alert_the_hub_holds_for_the_digest_is_told(self):
        h = self.signed_in()
        h.http.notify_answers = [(200, {"sent": False, "held": True, "reason": "ln_p1_held"})]
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        time.sleep(0.5)
        self.assertEqual(len(alerts(h)), 1, "held: the user sees it in the digest, not asked again")
        up(h)
        wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
        back = alerts(h)[1]
        self.assertEqual((back["title"], back["push_level"]), ("飞书已恢复连接", "P2"))

    def test_down_by_itself_then_needing_the_user_is_told_again_urgently(self):
        h = self.signed_in()
        down(h)
        wait_until(lambda: alerts(h), what="the alert")
        h.world.expired = True  # signed out there for good meanwhile: only the user can mend it now
        wait_until(lambda: len(alerts(h)) == 2, what="the urgent alert")
        time.sleep(0.4)
        first, second = alerts(h)
        self.assertEqual((first["title"], first["push_level"]), ("飞书连不上了", "P1"))
        self.assertEqual((second["title"], second["push_level"]), ("飞书需要重新登录", "P0"))
        self.assertEqual(second["id"], first["id"], "in the first one's place on the phone")

    def test_wechat_what_only_the_user_can_mend_is_urgent(self):
        openmate_wechat, hub = wechat()
        cases = [(hub.SIGNED_OUT, "微信需要你处理一下", "P0"), (hub.OTHER_ACCOUNT, "微信需要你处理一下", "P0"),
                 (hub.STUCK, "微信需要你处理一下", "P0"), ("连不上 AgentWechat（refused）", "微信连不上了", "P1"),
                 ("AgentWechat 暂时连不上微信，正在重连", "微信连不上了", "P1")]
        for why, title, level in cases:
            with self.subTest(why=why):
                h = Harness(self, timing=timing(), platform=openmate_wechat.platform(), scopes=NOTIFY)
                asking_for_notify(h)
                h.sign_in()
                down(h, why)
                wait_until(lambda: alerts(h), what="the alert")
                alert, = alerts(h)
                self.assertEqual((alert["title"], alert["push_level"]), (title, level))
                self.assertIn(why, alert["body"])
                h.world.listen_error = None
                h.close()

    def sign_in_while_down(self, h):
        """Scan again; the new link does not come up (its listener's error stays): the steps only, on a thread."""
        out = []

        def run():
            p = h.c("login.step", step="", values={})
            for _ in range(5):
                if p.get("done"):
                    break
                p = h.c("login.step", step=p["step"])
            out.append(p)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(t.join, 10)
        return out

    def test_signing_in_again_long_after_signing_out_counts_only_the_time_down_since(self):
        # astra b 5: signed out a while (longer than three check periods), signed in again, and the new link never
        # comes up: its time down begins at the sign-in, nothing of the time signed out counts (the first look after
        # it used to add three check periods at once: 90 s of production's 600)
        h = self.signed_in(timing=timing(link_alert_after=1.5, link_alert_check=0.2))
        wait_until(lambda: h.app._catchup_done.is_set(), what="the first catch-up")
        h.c("logout")
        time.sleep(1.0)  # signed out: 1 s, more than the 0.6 s three looks may add
        h.world.listen_error = BackendError("网络不通", "unreachable")
        began = time.monotonic()
        self.sign_in_while_down(h)
        wait_until(lambda: alerts(h), timeout=8, what="the alert")
        told = time.monotonic() - began
        self.assertGreaterEqual(told, 1.4, "told after %.2f s down, of 1.5" % told)
        self.assertEqual([(a["title"], a["push_level"]) for a in alerts(h)], [("飞书连不上了", "P1")])


    def test_scanning_again_after_an_expired_sign_in_is_not_told_twice(self):
        # astra b, new: the sign-in expired (told at once, P0); the user scans again, and while the new sign-in is
        # saved (before its link starts) the old link still says expired: never a second "sign in again"
        h = self.signed_in(timing=timing(link_alert_after=30.0))
        h.world.expired = True
        wait_until(lambda: alerts(h), timeout=3, what="the alert")
        h.world.expired = False
        real = h.app._save_credentials

        def slow(creds):
            time.sleep(0.6)  # the hub's secrets take a while (the watch looks every 0.05 s meanwhile)
            return real(creds)

        with patch.object(h.app, "_save_credentials", side_effect=slow):
            h.sign_in()
        time.sleep(0.6)  # up for good since
        self.assertEqual([(a["title"], a["push_level"]) for a in alerts(h)], [("飞书需要重新登录", "P0")],
                         "the old sign-in's expired, still shown while the new one is saved, is no new fault")
        self.assertIsNone(h.app.link_watch._fault)
    def test_an_alert_not_written_down_before_a_shutdown_is_not_sent(self):
        # astra b 7: the extension is stopped just before the alert is written down as being sent: it is not sent
        # (the run after this one tells it, once), and nothing of it is counted in the hour
        h = self.signed_in()
        w = h.app.link_watch
        real = w._save

        def save():
            if w._fault is not None and w._fault.get("told") == linkwatch.SENDING:
                h.app.closing.set()  # stopped now: the store takes nothing more
            return real()

        with patch.object(w, "_save", side_effect=save):
            down(h)
            wait_until(lambda: h.app.closing.is_set(), what="the stop")
            time.sleep(0.3)
            asked, counted = len(alerts(h)), list(w._sends)
        h2 = h.restart()  # still down: the listener's error stays
        wait_until(lambda: alerts(h2), what="the alert, after the restart")
        time.sleep(0.6)
        self.assertEqual([(a["title"], a["push_level"]) for a in alerts(h2)], [("飞书连不上了", "P1")], "told once")
        self.assertEqual(asked, 0, "not written down as being sent: never asked of the hub")
        self.assertEqual(counted, [], "nor counted in the hour")

    def test_an_alert_that_cannot_be_written_down_is_not_sent(self):
        # the store will not take it (its placeholder): not sent either, tried again later (a few times), as an alert
        # certainly not delivered is
        h = self.signed_in()
        w = h.app.link_watch
        real = w._save
        broken = [True]

        def save():
            if broken[0] and w._fault is not None and w._fault.get("told") == linkwatch.SENDING:
                with patch.object(h.app.store, "meta_set", side_effect=OSError("disk full")):
                    return real()
            return real()

        with patch.object(w, "_save", side_effect=save), patch.object(linkwatch, "RETRY_AFTER", 0.3):
            down(h)
            wait_until(lambda: w._fault is not None and w._fault["tries"] >= 1, what="a try not made")
            self.assertEqual(alerts(h), [])
            broken[0] = False
            wait_until(lambda: alerts(h), what="the alert, once it can be written down")
            time.sleep(0.4)
        self.assertEqual(len(alerts(h)), 1)

    def wechat_told_p1(self, user_after):
        openmate_wechat, hub = wechat()
        h = Harness(self, timing=timing(link_alert_user_after=user_after), platform=openmate_wechat.platform(),
                    scopes=NOTIFY)
        asking_for_notify(h)
        h.sign_in()
        down(h, "连不上 AgentWechat（refused）")
        wait_until(lambda: alerts(h), what="the alert")
        self.assertEqual([(a["title"], a["push_level"]) for a in alerts(h)], [("微信连不上了", "P1")])
        return h, hub

    def test_a_moment_not_signed_in_does_not_make_a_told_fault_urgent(self):
        # Fable b 2: AgentWechat restarting says "not signed in" for a few seconds; a fault told at P1 is not made a
        # P0 by that: only once a reason only the user can mend lasted link_alert_user_after (60 s)
        h, hub = self.wechat_told_p1(user_after=1.5)
        busy = Busy(h)
        moment = threading.Event()

        def tick():
            busy.tick()
            f = h.app.link_watch._fault
            if not moment.is_set() and f is not None and f.get("need") == "user":
                # the first look that saw it not signed in (a reason only the user can mend): the loop busy from here
                # on, by this look itself, so the moment stays well short of link_alert_user_after however late this
                # test's own thread comes to sign it in again. (Not a time not signed in counted by the looks: each
                # reconnect shows connecting a moment, and a look that sees it starts that count over.)
                busy.free.clear()
                moment.set()

        with patch.object(h.app.link_watch, "tick", side_effect=tick):
            h.world.listen_error = BackendError(hub.SIGNED_OUT, "unreachable")
            self.assertTrue(moment.wait(5), "not signed in, for a moment")
            up(h)
            busy.end()
        wait_until(lambda: len(alerts(h)) == 2, what="the recovery")
        time.sleep(0.3)
        self.assertEqual([(a["title"], a["push_level"]) for a in alerts(h)],
                         [("微信连不上了", "P1"), ("微信已恢复连接", "P2")])

    def test_not_signed_in_for_a_while_makes_a_told_fault_urgent(self):
        h, hub = self.wechat_told_p1(user_after=0.6)
        h.world.listen_error = BackendError(hub.SIGNED_OUT, "unreachable")
        wait_until(lambda: h.app.link_reason == hub.SIGNED_OUT, what="not signed in")
        since = time.monotonic()
        wait_until(lambda: len(alerts(h)) == 2, what="the urgent alert")
        self.assertGreaterEqual(time.monotonic() - since, 0.5, "only once it lasted link_alert_user_after")
        first, second = alerts(h)
        self.assertEqual((second["title"], second["push_level"]), ("微信需要你处理一下", "P0"))
        self.assertEqual(second["id"], first["id"])
        h.world.listen_error = None


if __name__ == "__main__":
    unittest.main()
