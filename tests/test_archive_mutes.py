"""archive.changes says whether each Feishu group is muted (larkx #1626): the hub keeps a muted group's messages only
by the owner's own rules, and treats a group without "muted" as a normal one, so a group not surely normal goes as
muted (fail closed). A state not known, or stale, is asked of the service before the batch goes. WeChat: as before
(its backend reads no mute states)."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import unittest

from harness import wait_until
from test_inbox_topics import CHATTER, DM_A, TEAM, mutes, signed_in, things


def batches(h) -> dict:
    """{chat id: the chat as archive.changes hands it over}, from the start."""
    out, cursor = {}, ""
    for _ in range(50):
        page = h.c("archive.changes", cursor=cursor, limit=100)
        out.update({b["chat"]["id"]: b["chat"] for b in page["batches"]})
        cursor = page.get("next") or cursor
        if not page.get("more"):
            return out
    raise AssertionError("archive.changes never ended")


def settled(h) -> None:
    """The Inbox's own background rounds of mute reads (started by reading it) are over: none asks or writes a state
    after this. The Inbox is read again meanwhile: a round begun before both groups were stored asks about one only, and
    the other is asked about by the next read after that round."""
    wait_until(lambda: things(h) and len(mutes(h, [TEAM, CHATTER])) == 2 and h.app._mutes_by is None,
               what="the Inbox's mute rounds")


class ArchiveMuteTest(unittest.TestCase):
    def test_a_muted_group_goes_as_muted_and_a_normal_one_as_not(self):
        h = signed_in(self, mute_ok=True, mutes={CHATTER: True, TEAM: False})
        b = batches(h)
        self.assertIs(b[CHATTER].get("muted"), True)
        self.assertIs(b[TEAM].get("muted"), False)
        self.assertNotIn("muted", b[DM_A], "a direct chat says nothing")

    def test_a_state_never_read_is_asked_before_the_batch_goes(self):
        h = signed_in(self, mute_ok=True, mutes={TEAM: False})
        settled(h)
        h.app.store.set_mute(TEAM, "unknown", h.app.store.meta_get("account_id"), now=1.0)  # long ago, unknown
        asked = len(h.world.mute_asked)
        self.assertIs(batches(h)[TEAM].get("muted"), False, "read now: normal")
        self.assertGreater(len(h.world.mute_asked), asked)
        self.assertEqual(mutes(h, [TEAM])[TEAM][0], "normal", "kept for the Inbox too")

    def test_a_state_that_cannot_be_read_fails_closed(self):
        h = signed_in(self, mute_ok=True)
        settled(h)
        h.world.mute_fail = True
        h.app.store.set_mute(CHATTER, "normal", h.app.store.meta_get("account_id"), now=1.0)  # stale
        b = batches(h)
        self.assertIs(b[TEAM].get("muted"), True, "not known: muted, so the hub never takes the whole group")
        self.assertIs(b[CHATTER].get("muted"), True, "a stale normal that cannot be read again is not trusted")

    def test_a_fresh_state_is_not_asked_again(self):
        h = signed_in(self, mute_ok=True, mutes={CHATTER: True, TEAM: False})
        settled(h)  # (its own reads would be counted as the archive's)
        asked = len(h.world.mute_asked)
        batches(h)
        self.assertEqual(h.world.mute_asked[asked:], [], "the Inbox read them just now")
        for c in (TEAM, CHATTER):
            h.app.store.set_mute(c, "normal", h.app.store.meta_get("account_id"), now=1.0)  # both stale
        batches(h)
        self.assertEqual(sorted(h.world.mute_asked[asked:]), sorted([TEAM, CHATTER]), "stale: each asked once")
        batches(h)
        self.assertEqual(len(h.world.mute_asked), asked + 2, "the archive's own read is kept")

    def test_a_group_not_read_yet_waits_for_a_later_read(self):
        import openmate_core.app as appmod

        h = signed_in(self, mute_ok=True, mutes={CHATTER: True, TEAM: False})
        settled(h)
        owner = h.app.store.meta_get("account_id")
        for c in (TEAM, CHATTER):
            h.app.store.set_mute(c, "normal", owner, now=1.0)  # both stale
        most = appmod.ARCHIVE_MUTE_MOST
        appmod.ARCHIVE_MUTE_MOST = 1
        self.addCleanup(setattr, appmod, "ARCHIVE_MUTE_MOST", most)
        first = h.c("archive.changes", cursor="", limit=100)
        self.assertEqual(len([b for b in first["batches"] if b["chat"]["id"] in (TEAM, CHATTER)]), 1,
                         "one group read now; the other's messages wait")
        self.assertTrue(first["more"])
        b = batches(h)  # from the start again: both read by now
        self.assertIs(b[CHATTER].get("muted"), True)
        self.assertIs(b[TEAM].get("muted"), False)

    def test_offline_a_stale_state_waits(self):
        h = signed_in(self, mute_ok=True, mutes={CHATTER: True, TEAM: False})
        settled(h)
        h.app.store.set_mute(TEAM, "normal", h.app.store.meta_get("account_id"), now=1.0)  # stale
        h.app.link = "down"  # cannot be asked now
        page = h.c("archive.changes", cursor="", limit=100)
        self.assertNotIn(TEAM, {b["chat"]["id"] for b in page["batches"]}, "a stale normal is not trusted")
        self.assertFalse(page["more"], "read again later, not at once")

    def test_without_mute_states_nothing_is_said(self):
        h = signed_in(self)  # a backend that reads no mute states (as WeChat's)
        b = batches(h)
        self.assertNotIn("muted", b[TEAM])
        self.assertNotIn("muted", b[CHATTER])


if __name__ == "__main__":
    unittest.main()
