"""message_retention_days (Feishu, larkx #1606): local messages older than that are deleted apart from the knowledge
base's archive; while it reads (archive.changes lately) only what it has read goes. 0, the default, keeps them all.
Each chat keeps its newest message (a catch-up reads back to it). WeChat has no such setting: nothing is deleted."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest

from harness import Harness, wait_until

DAY = 86400.0


def signed(test, **config) -> Harness:
    h = Harness(test, config=config)
    h.sign_in()
    wait_until(lambda: h.app.store.message_count() >= 8, what="the seeded messages")
    return h


def counts(h) -> dict:
    out: dict = {}
    for r in h.app.store.archive_rows(0, 100000):
        out[r["chat_id"]] = out.get(r["chat_id"], 0) + 1
    return out


class RetentionTest(unittest.TestCase):
    def test_off_by_default_keeps_everything(self):
        h = signed(self)
        n = h.app.store.message_count()
        h.app._started_at -= 2 * DAY
        self.assertEqual(h.app.prune_messages(before=time.time() + DAY), 0)
        self.assertEqual(h.app.store.message_count(), n)

    def test_old_messages_go_and_each_chat_keeps_its_newest(self):
        h = signed(self, message_retention_days=30)
        before = counts(h)
        h.app._started_at -= 2 * DAY  # long since the start, and the knowledge base never read: no archive
        gone = h.app.prune_messages(before=time.time() + DAY)
        self.assertEqual(gone, sum(before.values()) - len(before))
        self.assertEqual(counts(h), {c: 1 for c in before}, "one a chat: a catch-up still reads back to it")
        self.assertEqual(h.app.prune_messages(before=time.time() + DAY), 0)

    def test_messages_inside_the_window_stay(self):
        h = signed(self, message_retention_days=30)
        n = h.app.store.message_count()
        h.app._started_at -= 2 * DAY
        self.assertEqual(h.app.prune_messages(), 0, "none is 30 days old")
        self.assertEqual(h.app.store.message_count(), n)

    def test_just_turned_on_waits_to_see_whether_the_knowledge_base_reads(self):
        h = signed(self, message_retention_days=30)
        n = h.app.store.message_count()
        self.assertEqual(h.app.prune_messages(before=time.time() + DAY), 0)
        self.assertEqual(h.app.store.message_count(), n)

    def test_while_the_knowledge_base_reads_only_what_it_read_goes(self):
        h = signed(self, message_retention_days=30)
        rows = h.app.store.archive_rows(0, 1000)
        mid = sorted(r["seq"] for r in rows)[len(rows) // 2]
        h.c("archive.changes", cursor=str(mid), limit=100)  # the knowledge base has every message up to mid
        later = {r["seq"] for r in rows if r["seq"] > mid}
        h.app.prune_messages(before=time.time() + DAY)
        left = {r["seq"] for r in h.app.store.archive_rows(0, 1000)}
        self.assertTrue(later <= left, "not read by the knowledge base yet: kept")
        self.assertLess(len(left), len(rows), "read and old: gone")

    def test_once_the_knowledge_base_stopped_reading_every_old_one_goes(self):
        h = signed(self, message_retention_days=30)
        h.c("archive.changes", cursor="0", limit=100)
        h.app._archive_seen = (0, time.time() - 7 * 3600)  # its last read: past archive_idle
        before = counts(h)
        h.app.prune_messages(before=time.time() + DAY)
        self.assertEqual(counts(h), {c: 1 for c in before})

    def test_wechat_has_no_such_setting(self):
        import test_wechat_platform  # noqa: F401  (puts openmate-wechat on the path)
        import openmate_wechat

        h = Harness(self, config={"message_retention_days": 1}, platform=openmate_wechat.platform())
        self.assertEqual(h.app._retention_days(), 0, "a setting WeChat's manifest lacks is never acted on")


if __name__ == "__main__":
    unittest.main()
