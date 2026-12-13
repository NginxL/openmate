"""A sign-in the service refused (SignInRefused): shown as expired, restored again a few times later on (only ever as
the same account, in the same generation), and given up after the last; a logout or a sign-in meanwhile cancels it;
any other expiry is final at once; the link's watch waits for the re-checks before it says "sign in again"."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import unittest

from harness import Harness, fast, wait_until
from openmate_core.backend import Account, CredentialsExpired, RestoreReady, SignInRefused
from openmate_core.fixture import FixtureBackend, FixtureWorld

OTHER = Account("user_example_other", "另一个示例用户")
NOTIFY = ["agents.control", "agents.read", "assistant.ask", "kb.read", "notify"]


class Refusing(FixtureBackend):
    """The fixture, whose service refuses the sign-in's ticket while the world says so. Its restore, as Feishu's, takes
    the session it found and hands over the credentials it renewed: the second step (take) only, after the core's
    checks (prepare_restore)."""

    def __init__(self, world):
        super().__init__(world)
        world.refuse_listen = 0  # the next this many connections are refused (SignInRefused)
        world.refuse_restore = 0  # the next this many restores are
        world.restores = 0  # restores asked for
        world.restore_takes = 0.0  # each restore asks the service this long (Feishu's: a round trip, 2 s refused)
        world.restore_seen = None  # called as each restore begins and as it ends (before its answer is given)
        world.taken = []  # the accounts whose restored session the adapter took
        world.handed = []  # the accounts whose renewed credentials it handed to the core

    def restore(self, credentials):
        return self.prepare_restore(credentials).take()

    def prepare_restore(self, credentials):
        w = self.world
        with w.lock:
            w.restores += 1
            refused = w.refuse_restore > 0
            if refused:
                w.refuse_restore -= 1
        if w.restore_seen is not None:
            w.restore_seen("begin")
        time.sleep(w.restore_takes)
        if w.restore_seen is not None:
            w.restore_seen("end")
        if refused:
            raise SignInRefused()
        if w.expired or not credentials.get("fixture_token"):
            raise CredentialsExpired()
        acct = w.me

        def take():
            self.signed_in = acct
            w.taken.append(acct.id)
            if self.on_credentials is not None:  # renewed on the way (as LarkAgentX fills in an app key)
                w.handed.append(acct.id)
                self.on_credentials(dict(credentials, user=acct.id))
            return acct

        return RestoreReady(acct, take)

    def listen(self, on_message, on_link, stop):
        w = self.world
        with w.lock:
            refused = w.refuse_listen > 0
            if refused:
                w.refuse_listen -= 1
        if refused:
            raise SignInRefused()
        return super().listen(on_message, on_link, stop)


def link_threads():
    return [t for t in threading.enumerate() if t.name == "openmate-link" and t.is_alive()]


class SignInRecheckTest(unittest.TestCase):
    def make(self, rechecks=(0.2, 0.2, 0.2), **kw):
        world = FixtureWorld()
        h = Harness(self, world=world, timing=kw.pop("timing", None) or fast(signin_rechecks=rechecks),
                    backend_factory=lambda cfg, data: Refusing(world), **kw)
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="the first catch-up")
        return h

    def refuse(self, h, connections, restores=0):
        w = h.world
        with w.lock:
            w.refuse_listen, w.refuse_restore = connections, restores
            before = w.restores
        w.drop()  # the connection ends; the next one is refused
        wait_until(lambda: h.app.link == "expired", what="expired")
        return before

    def test_a_refusal_that_passes_comes_back_by_itself(self):
        h = self.make()
        before = self.refuse(h, 1)
        status = h.status()
        self.assertEqual(status["state"], "error")
        self.assertIn("自动再确认一次", status["error"])
        self.assertIsNotNone(h.app.signin_recheck_at)
        h.wait_ok()
        self.assertEqual(h.world.restores, before + 1, "the saved sign-in restored once more")
        self.assertEqual(h.app.account.id, h.world.me.id)
        self.assertIsNone(h.app.signin_recheck_at)

    def test_refused_each_time_it_is_left_expired_after_the_last_check(self):
        h = self.make()
        before = self.refuse(h, 1, restores=100)
        wait_until(lambda: h.world.restores == before + 3 and h.app.signin_recheck_at is None and not link_threads(),
                   timeout=5, what="the last check")
        time.sleep(0.5)
        self.assertEqual(h.world.restores, before + 3, "three checks, then no more")
        self.assertEqual(h.app.link, "expired")
        self.assertNotIn("自动再确认", h.status()["error"])

    def test_checks_start_over_once_the_link_was_up(self):
        h = self.make(rechecks=(0.2,))
        before = self.refuse(h, 1)
        h.wait_ok()
        self.refuse(h, 1)  # refused again later: one more check, not none left
        h.wait_ok()
        self.assertEqual(h.world.restores, before + 2)

    def test_another_expiry_is_final_at_once(self):
        h = self.make()
        before = h.world.restores
        h.world.expired = True  # the fixture's plain CredentialsExpired: signed out there for good
        wait_until(lambda: h.app.link == "expired", what="expired")
        time.sleep(0.6)
        self.assertEqual(h.world.restores, before, "nothing tries it again")
        self.assertIsNone(h.app.signin_recheck_at)
        self.assertNotIn("自动再确认", h.status()["error"])

    def test_signing_out_meanwhile_cancels_the_check(self):
        h = self.make(rechecks=(1.0,))
        before = self.refuse(h, 1)
        h.c("logout")
        time.sleep(1.5)
        self.assertEqual(h.world.restores, before)
        self.assertEqual(h.app.link, "idle")
        self.assertIsNone(h.app.signin_recheck_at)

    def test_signing_in_again_meanwhile_cancels_the_check(self):
        h = self.make(rechecks=(1.0,))
        before = self.refuse(h, 1)
        h.sign_in()  # scanned again while the check waits: the new sign-in's link, not the old restore
        time.sleep(1.5)
        self.assertEqual(h.world.restores, before)
        self.assertEqual(h.app.link, "up")
        self.assertEqual(len(link_threads()), 1)

    def test_a_check_that_finds_another_account_takes_nothing(self):
        h = self.make(rechecks=(1.0,))
        me = h.world.me
        chats = h.app.store._all("SELECT COUNT(*) AS n FROM chats")[0]["n"]
        self.refuse(h, 1)
        h.world.me = OTHER  # the saved sign-in now answers as someone else
        wait_until(lambda: h.app.signin_recheck_at is None and not link_threads(), timeout=5, what="the check")
        self.assertEqual(h.app.link, "expired")
        self.assertEqual(h.world.taken, [], "the adapter never took the other account's session")
        self.assertEqual(h.world.handed, [], "nor handed over its credentials")
        self.assertEqual(h.app.backend.signed_in.id, me.id)
        self.assertEqual(h.app.account.id, me.id)
        self.assertEqual(h.app.store.meta_get("account_id"), me.id, "the store was not handed to the other one")
        self.assertEqual(h.app.store._all("SELECT COUNT(*) AS n FROM chats")[0]["n"], chats, "nothing wiped")

    def test_the_link_watch_waits_for_the_checks_before_it_says_sign_in_again(self):
        h = self.make(rechecks=(0.3, 0.3), scopes=NOTIFY,
                      timing=fast(signin_rechecks=(0.3, 0.3), link_alert_after=30.0, link_alert_stable=0.3,
                                  link_alert_check=0.05))

        def alerts():
            with h.http.lock:
                return [r["body"] for r in h.http.requests if r["path"] == "/api/v1/notify"]

        before = self.refuse(h, 1, restores=100)
        wait_until(lambda: h.world.restores >= before + 1, what="the first check")
        self.assertEqual(alerts(), [], "a check is still to come: not told yet")
        wait_until(lambda: alerts(), timeout=5, what="the alert after the last check")
        alert, = alerts()
        self.assertEqual(alert["title"], "飞书需要重新登录")
        self.assertEqual(alert["push_level"], "P0")
        self.assertEqual(h.world.restores, before + 2)

    def told_while_restoring(self, h, alerts):
        """What had been told as each restore began and as it ended (its answer not given yet)."""
        seen = []
        h.world.restore_seen = lambda stage: seen.append((stage, len(alerts())))
        return seen

    def test_nothing_is_told_while_a_checks_restore_is_out_and_then_takes(self):
        h = self.make(scopes=NOTIFY, timing=fast(signin_rechecks=(0.3,), link_alert_after=30.0, link_alert_stable=0.3,
                                                 link_alert_check=0.05))

        def alerts():
            with h.http.lock:
                return [r["body"] for r in h.http.requests if r["path"] == "/api/v1/notify"]

        h.world.restore_takes = 0.6  # the service's answer takes a while (the look every 0.05 s goes on meanwhile)
        seen = self.told_while_restoring(h, alerts)
        self.refuse(h, 1)  # refused once: the check's restore works, slowly
        h.wait_ok()
        time.sleep(0.6)  # up for good meanwhile
        self.assertEqual(seen, [("begin", 0), ("end", 0)])
        self.assertEqual(alerts(), [], "a refusal that passed by itself is never told, nor its recovery")

    def test_nothing_is_told_before_the_last_checks_restore_is_refused(self):
        h = self.make(scopes=NOTIFY, timing=fast(signin_rechecks=(0.3, 0.3), link_alert_after=30.0,
                                                 link_alert_stable=0.3, link_alert_check=0.05))

        def alerts():
            with h.http.lock:
                return [r["body"] for r in h.http.requests if r["path"] == "/api/v1/notify"]

        h.world.restore_takes = 0.5
        seen = self.told_while_restoring(h, alerts)
        before = self.refuse(h, 1, restores=100)
        wait_until(lambda: alerts(), timeout=8, what="the alert after the last check")
        self.assertEqual(h.world.restores, before + 2)
        self.assertEqual(seen, [("begin", 0), ("end", 0)] * 2, "nothing while a check's restore was out")
        time.sleep(0.3)
        alert, = alerts()
        self.assertEqual((alert["title"], alert["push_level"]), ("飞书需要重新登录", "P0"))

    def test_down_long_with_a_check_still_to_come_is_told_as_a_link_down(self):
        h = self.make(scopes=NOTIFY, timing=fast(signin_rechecks=(30.0,), link_alert_after=0.4, link_alert_stable=0.3,
                                                 link_alert_check=0.05))

        def alerts():
            with h.http.lock:
                return [r["body"] for r in h.http.requests if r["path"] == "/api/v1/notify"]

        self.refuse(h, 1, restores=100)
        wait_until(lambda: alerts(), what="the alert")
        alert, = alerts()
        self.assertEqual((alert["title"], alert["push_level"]), ("飞书连不上了", "P1"), "a check is to come: not yet")
        self.assertIn("自动再确认", alert["body"])

    def test_down_long_with_a_check_still_to_come_never_says_the_sign_in_is_gone(self):
        # astra b 6: the tenth minute's P1, a check still to come, says what is so: the saved sign-in was not taken
        # this time and is checked again by itself; not "飞书登录已失效，需要重新扫码登录" (the refusal's own words)
        h = self.make(scopes=NOTIFY, timing=fast(signin_rechecks=(30.0,), link_alert_after=0.4, link_alert_stable=0.3,
                                                 link_alert_check=0.05))

        def alerts():
            with h.http.lock:
                return [r["body"] for r in h.http.requests if r["path"] == "/api/v1/notify"]

        self.refuse(h, 1, restores=100)
        wait_until(lambda: alerts(), what="the alert")
        alert, = alerts()
        self.assertEqual((alert["title"], alert["push_level"]), ("飞书连不上了", "P1"))
        for gone in ("已失效", "需要重新扫码登录", "需要重新登录"):
            self.assertNotIn(gone, alert["body"])
        self.assertIn("自动再确认", alert["body"])
        self.assertIn("没有接受保存的登录", alert["body"])


if __name__ == "__main__":
    unittest.main()
