"""drain (openmate_core/drain.py) with the real WeChat adapter on a fake AgentWechat: what is read off the hub's log
counts until the core has it, and a request that comes during the drain is taken once, whichever way the drain ends."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import unittest

import test_hub as base
from harness import Harness
from openmate_core.drain import Gate
from openmate_wechat import platform
from openmate_wechat import backend as wb

SAFE = {"drained": True, "safe_to_cutover": True, "committing": False}
FRIEND = "wxid_friend"


class DrainTest(base.Base):
    def until(self, cond, what, timeout=8.0):
        self.assertTrue(base.wait_until(cond, timeout=timeout), what)

    def drain(self, h, action="status"):
        return h.hub.request("drain", {"action": action, "reason": "package_replace", "timeout_ms": 30000})

    def program(self):
        h = Harness(self, platform=platform(), config={"agent": True}, initialize=False,
                    backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, hub_url=self.hub.url))
        h.initialize(secrets={"hub_token": self.hub.token})
        h.sign_in()
        self.until(h.app._catchup_done.is_set, "caught up")
        return h

    def test_what_is_read_off_the_log_counts_until_the_core_has_it(self):
        b = self.signed_in()
        gate = b.gate = Gate()
        gate.watch("inbound", b.undelivered)
        got, go, stop, up = [], threading.Event(), threading.Event(), threading.Event()

        def take(m):
            go.wait(5)
            got.append(m.text)

        t = threading.Thread(target=b.listen, args=(take, lambda s, r: up.set(), stop), daemon=True)
        t.start()
        self.addCleanup(t.join, 5), self.addCleanup(stop.set), self.addCleanup(go.set)
        self.assertTrue(up.wait(5))
        for i in range(3):
            self.hub.message(FRIEND, "第 %d 条" % i)
        self.until(lambda: b.undelivered() >= 5, "read (each with the cursor after it)")
        self.assertIn("inbound=", gate.request({"action": "drain"})["detail"])
        go.set()
        self.until(lambda: gate.request({"action": "status"}) == SAFE, "safe")
        self.assertEqual(got, ["第 0 条", "第 1 条", "第 2 条"])
        self.assertEqual(b.store.get("hub_cursor"), "account-1:%d" % self.hub.cursor())  # and its cursor is kept

    def request_during(self, h):
        self.drain(h, "drain")
        self.until(lambda: self.drain(h) == SAFE, "safe")
        m = self.hub.message(FRIEND, "/agent 帮我看看", direction="outgoing")
        self.until(lambda: h.app.store.held(("message",)), "kept")
        self.until(lambda: self.drain(h) == SAFE, "safe beside it")
        time.sleep(0.2)
        self.assertEqual((h.http.starts(), h.app.store.runs_for_request(FRIEND, m["serverId"])), ([], []))
        return m

    def check_once(self, h, m):
        self.until(lambda: h.http.starts(), "started")
        time.sleep(0.5)
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(len(h.app.store.runs_for_request(FRIEND, m["serverId"])), 1)
        self.assertEqual(h.app.store.held(("message",)), [])

    def test_a_burst_is_read_to_its_end_first(self):
        h = self.program()
        for i in range(40):
            self.hub.message("%d@chatroom" % (i % 4), "第 %d 条" % i, sender=FRIEND)
        m = self.hub.message(FRIEND, "/agent 帮我看看", direction="outgoing")
        self.until(lambda: h.app.backend.undelivered(), "being read")
        self.drain(h, "drain")
        self.until(lambda: self.drain(h) == SAFE, "safe")
        self.assertEqual(h.app.backend.store.get("hub_cursor"), "account-1:%d" % self.hub.cursor())
        h2 = h.restart(platform=platform(), initialize=False,
                       backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, hub_url=self.hub.url))
        h2.initialize(secrets={"hub_token": self.hub.token})
        self.check_once(h2, m)
        got = [r["text"] for i in range(4) for r in h2.app.store.messages_before("%d@chatroom" % i, None, 50)]
        self.assertEqual(sorted(got), sorted("第 %d 条" % i for i in range(40)))

    def test_a_request_then_resume(self):
        h = self.program()
        m = self.request_during(h)
        self.drain(h, "resume")
        self.check_once(h, m)

    def test_a_request_then_the_stop(self):
        h = self.program()
        m = self.request_during(h)
        h2 = h.restart(platform=platform(), initialize=False,
                       backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, hub_url=self.hub.url))
        h2.initialize(secrets={"hub_token": self.hub.token})
        self.check_once(h2, m)
        # what comes with no program there is history, as after every restart before drain
        h2.close()
        gap = self.hub.message(FRIEND, "/agent 没人在的时候发的", direction="outgoing")
        h3 = h2.restart(platform=platform(), initialize=False,
                        backend_factory=lambda cfg, data: wb.WeChatBackend(None, data, hub_url=self.hub.url))
        h3.initialize(secrets={"hub_token": self.hub.token})
        self.until(lambda: h3.app.store.message(FRIEND, gap["serverId"]), "read back")
        self.assertEqual(h3.app.store.runs_for_request(FRIEND, gap["serverId"]), [])


if __name__ == "__main__":
    unittest.main()
