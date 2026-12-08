"""inbox_read_reply (Feishu, off by default): a direct chat's or an @'s Inbox item whose newest line, someone else's,
the user has read (as the service says: Backend.my_reads) and then spoke after in the same chat, somewhere else in it
(the main stream, another topic), hands that as the user's reply (owner_response kind "reply", no done: the hub
decides). Not read, not known, or switched off: nothing, as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest

from harness import Harness, wait_until

TEAM = "chat_example_team"


def things(h):
    return {t["thread"]: t for t in h.c("inbox.collect")["things"]}


def ready(test, **cfg):
    h = Harness(test, config=cfg)
    h.sign_in()
    wait_until(lambda: len(things(h)) >= 4, what="the seeded chats")
    return h


def asked_topic(h, read=None):
    """Someone @s the user in a topic of the team group; then the user says something in the group's main stream."""
    root = h.world.push(TEAM, "user_example_a", "发布计划", ago=30)
    ask = h.world.push(TEAM, "user_example_b", "@示例用户 这个你能看下吗", root_id=root.id, thread_id=root.id,
                       parent_id=root.id, placement="thread", at_me=True, ago=20)
    if read is not None:
        h.world.read_by_me[ask.id] = read
    thread = "%s:%s" % (TEAM, root.id)
    wait_until(lambda: things(h).get(thread), what="the topic's item")
    mine = h.world.push(TEAM, "me", "我下午统一回复大家", ago=10)
    wait_until(lambda: h.app.store.message(TEAM, mine.id), what="mine kept")
    return thread, ask, mine


class ReadReplyTest(unittest.TestCase):
    def test_read_and_then_said_in_the_chat_is_the_reply(self):
        h = ready(self, inbox_read_reply=True)
        thread, ask, mine = asked_topic(h, read=True)
        t = wait_until(lambda: (lambda x: x if x and x.get("owner_response") else None)(things(h).get(thread)),
                       what="the evidence")
        r = t["owner_response"]
        self.assertEqual((r["kind"], r["text"], r["position"], r["on"]), ("reply", "我下午统一回复大家", mine.id, ask.id))
        self.assertNotIn("done", t, "evidence, not done: the hub decides")
        self.assertEqual(t["last"], ask.id)
        self.assertIn([ask.id], h.world.reads_asks)
        self.assertTrue(h.hub.changed("inbox"), "the Inbox is told to read again once it is known")

    def test_not_read_or_not_known_is_no_evidence(self):
        for read in (False, None):
            with self.subTest(read=read):
                h = ready(self, inbox_read_reply=True)
                thread, ask, _ = asked_topic(h, read=read)
                wait_until(lambda: things(h) and [ask.id] in h.world.reads_asks, what="asked")
                self.assertNotIn("owner_response", things(h)[thread])
                n = len(h.world.reads_asks)
                things(h)
                self.assertEqual(len(h.world.reads_asks), n, "not asked again at once (read_retry)")

    def test_a_failed_read_is_no_evidence(self):
        h = ready(self, inbox_read_reply=True)
        h.world.reads_fail = True
        thread, ask, _ = asked_topic(h, read=True)
        wait_until(lambda: things(h) and [ask.id] in h.world.reads_asks, what="asked")
        time.sleep(0.1)
        self.assertNotIn("owner_response", things(h)[thread])

    def test_nothing_said_after_it_asks_nothing(self):
        h = ready(self, inbox_read_reply=True)
        root = h.world.push(TEAM, "user_example_a", "发布计划")
        ask = h.world.push(TEAM, "user_example_b", "@示例用户 看下", root_id=root.id, thread_id=root.id,
                           parent_id=root.id, placement="thread", at_me=True)
        h.world.read_by_me[ask.id] = True
        thread = "%s:%s" % (TEAM, root.id)
        wait_until(lambda: things(h).get(thread), what="the topic's item")
        time.sleep(0.1)
        self.assertNotIn("owner_response", things(h)[thread])
        self.assertEqual(h.world.reads_asks, [], "read only what the user spoke after")

    def test_no_backend_the_inbox_reads_what_is_kept(self):
        # codex review: with no backend (still starting, or it could not be made) inbox.collect stays as it is
        h = ready(self, inbox_read_reply=True)
        thread, ask, _ = asked_topic(h, read=True)
        backend, h.app.backend = h.app.backend, None
        try:
            got = things(h)
        finally:
            h.app.backend = backend
        self.assertIn(thread, got)
        self.assertNotIn("owner_response", got[thread])


class ReadReplyOffTest(unittest.TestCase):
    def test_off_by_default(self):
        h = ready(self)
        thread, _, _ = asked_topic(h, read=True)
        time.sleep(0.1)
        self.assertNotIn("owner_response", things(h)[thread])
        self.assertEqual(h.world.reads_asks, [], "never asked")


if __name__ == "__main__":
    unittest.main()
