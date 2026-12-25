"""A new request's reads are made at the same time: where it starts, its tone card, its context; and the hub is not asked
whether it is there right after it answered."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import unittest

import harness  # noqa: F401  (puts the core on the path)
from openmate_core import placement
from openmate_core.ahead import Ahead
from openmate_core.hub import HubError
from test_agent import agent, ask, reading_of, running, started

GiB = 1 << 30


class AheadTest(unittest.TestCase):
    def test_what_a_call_raised_is_raised_where_it_is_taken(self):
        a = Ahead()
        a.go("bad", lambda: 1 // 0)
        a.go("good", lambda: 7)
        self.assertEqual(a.take("good"), 7)
        with self.assertRaises(ZeroDivisionError):
            a.take("bad")
        self.assertEqual(set(a.took), {"bad", "good"})


class StartAheadTest(unittest.TestCase):
    def health(self, h):
        return [r for r in h.http.requests if r["path"] == "/api/v1/health"]

    def test_the_computer_the_tone_card_and_the_context_are_read_together(self):
        h = agent(self)
        runner = h.app.agent
        together = threading.Barrier(3, timeout=4)  # broken unless all three are under way at once
        met = []

        def meets(fn):
            def call(*a, **kw):
                together.wait()
                met.append(1)
                return fn(*a, **kw)
            return call

        runner._place, runner._with_tone, runner._gather = (meets(f) for f in (runner._place, runner._with_tone, runner._gather))
        ask(h, "/agent 一起读")
        started(h)
        self.assertEqual(len(met), 3)

    def test_no_health_request_right_after_an_answer(self):
        h = agent(self)
        h.http.machine_list = [{"id": "m1", "online": True, "claude_version": "2"}]
        h.app.hub.answered_at = time.time()
        ask(h, "/agent 直接发")
        started(h)
        self.assertEqual(self.health(h), [])

    def test_the_hub_is_asked_when_its_last_answer_is_old_or_was_a_failure(self):
        h = agent(self)
        hub = h.app.hub
        rid = running(h, ask(h, "/agent 一个请求"))["id"]
        runner = h.app.agent
        runner._round = lambda: None  # its polling asks the hub too, and would note the answer
        harness.wait_until(lambda: not runner._polling, what="the polling under way done")
        time.sleep(0.1)
        hub.answered_at = time.time()
        h.http.offline = 1
        with self.assertRaises(HubError):
            hub.assistant_machine()
        self.assertEqual(hub.answered_at, 0.0)
        for at in (0.0, time.time() - 60, time.time() + 600):  # (the clock was set back since)
            before = len(self.health(h))
            hub.answered_at = at
            self.assertTrue(h.app.agent._hub_up(rid, time.time() + 5))
            self.assertEqual(len(self.health(h)), before + 1)

    def test_a_follow_up_goes_on_from_where_the_conversation_was(self):
        h = agent(self)
        m = ask(h, "/agent 第一条")
        run = running(h, m)
        h.http.add(run["session_id"], "assistant", "text", "答")
        ask(h, "/agent 第二条", root_id=m.id)
        harness.wait_until(lambda: any(r["path"].endswith("/messages") for r in h.http.requests), what="the follow-up sent")
        self.assertEqual(len(h.http.starts()), 1)


class SlowHub:
    """The four reads placement makes, each as slow as a hub far away."""

    def __init__(self, load=1.0, home="m1"):
        self.home, self.now, self.load, self.calls = "", home, load, []

    def slow(self, name, value):
        self.calls.append(name)
        time.sleep(0.25)
        return value

    def assistant_machine(self, timeout=0):
        self.home = self.slow("home", self.now)
        return self.home

    def machines(self, timeout=0):
        return self.slow("machines", [{"id": m, "online": True, "claude_version": "2"} for m in ("m1", "m2")])

    def working_sessions(self, timeout=0):
        return self.slow("working", {})

    def machine_metrics(self, mid, timeout=0):
        load = self.load if mid == "m1" else 0.5
        return self.slow("metrics:" + mid, reading_of(8, load, free_gib=8.0, total_gib=16.0))


class PlacementTogetherTest(unittest.TestCase):
    def test_the_reads_are_made_at_once(self):
        hub = SlowHub()
        began = time.monotonic()
        self.assertEqual(placement.choose(hub)[0], "")
        first = time.monotonic() - began
        self.assertEqual(hub.home, "m1")
        began = time.monotonic()
        self.assertEqual(placement.choose(hub)[0], "")  # the computer is known by now: its readings are asked at once
        second = time.monotonic() - began
        self.assertLess(first, 0.9, "two rounds of reads, not four")
        self.assertLess(second, 0.48, "one round")

    def test_a_busy_home_still_gives_way(self):
        hub = SlowHub(load=80.0)
        for _ in range(2):  # unknown, then known
            self.assertEqual(placement.choose(hub)[0], "m2")

    def test_the_assistant_moved_meanwhile(self):
        hub = SlowHub(load=80.0, home="m2")
        hub.home = "m1"  # as last heard: busy, but the assistant is on m2 now, which is not
        self.assertEqual(placement.choose(hub)[0], "")
        self.assertEqual(hub.home, "m2")


if __name__ == "__main__":
    unittest.main()
