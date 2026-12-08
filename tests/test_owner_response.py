"""What the user did in the service after a thing's newest messages goes to the hub as evidence (owner_response,
larkx #1603): the reply itself on a replied thing; else the user's own reaction (read by the done check, which reads
only direct chats and @s of the user) on one of its newest unanswered messages. The hub decides what it means."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import unittest

from harness import wait_until
from test_done import ServiceDoneTest

DM = "chat_example_dm_a"


def thing(h, thread=DM):
    return next((t for t in h.c("inbox.collect")["things"] if t["thread"] == thread), None)


class OwnerResponseTest(unittest.TestCase):
    ready = ServiceDoneTest.ready
    rounds_after = ServiceDoneTest.rounds_after

    def test_a_reply_carries_the_reply(self):
        h = self.ready()
        last = thing(h)["last"]
        h.world.push(DM, "me", "好的，", parent_id=last)
        h.world.push(DM, "me", "下午发你")
        t = wait_until(lambda: (lambda x: x if x and x.get("done") == "replied" else None)(thing(h)), what="replied")
        r = t["owner_response"]
        self.assertEqual((r["kind"], r["text"]), ("reply", "好的，\n下午发你"))
        self.assertEqual(r["position"], t["last"])
        self.assertNotIn("on", r, "the newest one quotes nothing")

    def test_a_reaction_of_mine_on_an_unanswered_message(self):
        h = self.ready()
        t = thing(h)
        self.assertNotIn("owner_response", t)
        n = h.app.done_rounds
        h.world.react_as_me(t["last"], kind="THUMBSUP")
        self.rounds_after(h, n, "the push's round")
        t = wait_until(lambda: (lambda x: x if x and x.get("owner_response") else None)(thing(h)), what="evidence")
        self.assertEqual(t["owner_response"], {"kind": "reaction", "reaction": "THUMBSUP", "on": t["last"],
                                               "position": "reaction:%s:THUMBSUP" % t["last"]})
        self.assertNotIn("done", t, "a reaction is evidence, not done: the hub decides")

    def test_the_agent_s_own_thinking_mark_is_no_evidence(self):
        h = self.ready()
        t = thing(h)
        n = h.app.done_rounds
        h.world.react_as_me(t["last"], kind="THINKING")
        self.rounds_after(h, n, "the push's round")
        self.assertNotIn("owner_response", thing(h))


class WechatOwnerResponseTest(unittest.TestCase):
    def test_wechat_s_things_carry_none(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        last = wait_until(lambda: thing(h), what="the item")["last"]
        h.world.push(DM, "me", "好的", parent_id=last)
        t = wait_until(lambda: (lambda x: x if x and x.get("done") == "replied" else None)(thing(h)), what="replied")
        self.assertNotIn("owner_response", t)


if __name__ == "__main__":
    unittest.main()
