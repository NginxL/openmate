"""The live link's watch (linkwatch.py): a link down a long time is told once, and back for good once; a blip is not; a
link up for a moment before it really comes back is the same fault; a restart neither starts over nor tells it twice;
signing out, or another account signing in, ends it untold; the hub's answer is final, a failing hub is asked a few
times; without the notify scope only the status says it; an expired sign-in is told at once."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest
from unittest.mock import patch

from harness import Harness, fast, wait_until
from openmate_core import linkwatch
from openmate_core.backend import Account, BackendError
from openmate_core.fixture import FixtureBackend, FixtureWorld

NOTIFY = ["agents.control", "agents.read", "assistant.ask", "kb.read", "notify"]
OTHER = Account("user_example_other", "另一个示例用户")


def timing(**kw):
    base = dict(link_alert_after=0.4, link_alert_stable=0.3, link_alert_check=0.05)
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
        h.world.listen_error = None  # up a moment, down again at once (as the WeChat sign-ins did)
        wait_until(lambda: h.app.link == "up", what="up a moment")
        down(h)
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

    def test_an_expired_sign_in_is_told_at_once(self):
        h = self.signed_in(timing=timing(link_alert_after=30.0))  # a long wait for a link down: not for this
        h.world.expired = True
        wait_until(lambda: h.app.link == "expired", what="expired")
        wait_until(lambda: alerts(h), timeout=3, what="the alert")
        alert, = alerts(h)
        self.assertEqual(alert["title"], "飞书需要重新登录")


if __name__ == "__main__":
    unittest.main()
