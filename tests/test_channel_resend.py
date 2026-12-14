"""channel.send sends a ref again only when its first try surely did not go out, and only as the account that tried
it first (larkx #1876). Surely not sent (refused before anything went, or the service said no): the journal's place is
given back and the same ref may go. Not known (a timeout, a broken connection, no receipt, a send a restart cut off):
the place is kept and the ref is never sent again. A ref belongs to the account it was first tried under, kept in the
store: another account neither sends what the first could not, nor what it may have sent."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import unittest

from harness import CID, HubSideError
from test_channel import SOLO, channel, send

OTHER = "user_example_other"


def went(h, words):
    return [s for s in h.sent() if words in s["text"]]


class ChannelResendTest(unittest.TestCase):
    def test_a_refused_send_gives_its_place_back_and_the_ref_goes_once(self):
        h = channel(self)
        h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError):
            send(h, ref="r1", text="被拒收的通知", kind="push")
        self.assertIsNone(h.app.store.send_get("channel:%s:r1" % CID), "surely not sent: the place is free")
        out = send(h, ref="r1", text="被拒收的通知", kind="push")
        self.assertEqual(send(h, ref="r1", text="被拒收的通知", kind="push"), out, "and then the same message again")
        self.assertEqual(len(went(h, "被拒收的通知")), 1)

    def test_a_send_refused_before_it_went_gives_its_place_back(self):
        h = channel(self)
        h.app.link = "expired"  # nowhere to send to: refused before the service is asked
        with self.assertRaises(HubSideError) as e:
            send(h, ref="p1", text="还没连上", kind="push")
        self.assertEqual(e.exception.code, "cannot_send")
        h.app.link = "up"
        send(h, ref="p1", text="还没连上", kind="push")
        self.assertEqual(len(went(h, "还没连上")), 1)

    def test_a_timeout_keeps_the_place_and_is_never_sent_again(self):
        h = channel(self)
        h.world.send_fail = "uncertain"
        with self.assertRaises(HubSideError):
            send(h, ref="u1", text="超时的通知", kind="push")
        self.assertEqual(h.app.store.send_get("channel:%s:u1" % CID)["state"], "uncertain")
        for _ in range(2):
            with self.assertRaises(HubSideError) as e:
                send(h, ref="u1", text="超时的通知", kind="push")
            self.assertIn("不确定", e.exception.message)
        h2 = h.restart()
        h2.wait_ok()
        with self.assertRaises(HubSideError):
            send(h2, ref="u1", text="超时的通知", kind="push")
        self.assertEqual(went(h2, "超时的通知"), [], "never a second try")

    def test_a_send_a_restart_cut_off_is_not_sent_again(self):
        h = channel(self)
        self.assertTrue(h.app.store.send_claim("channel:%s:c1" % CID, "channel"))  # as if the program died mid-send
        h2 = h.restart()
        h2.wait_ok()
        with self.assertRaises(HubSideError) as e:
            send(h2, ref="c1", text="发到一半", kind="push")
        self.assertIn("不确定", e.exception.message)
        self.assertEqual(went(h2, "发到一半"), [])

    def test_two_calls_at_once_with_a_lost_receipt_try_once(self):
        h = channel(self)
        h.world.send_delay = 0.3
        h.world.send_fail = "uncertain"
        errors = []

        def call():
            try:
                send(h, ref="l1", text="回执丢了", kind="push")
            except HubSideError as e:
                errors.append(e.message)

        ts = [threading.Thread(target=call) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(len(errors), 2, "the second waits for the first and is refused too")
        self.assertEqual(went(h, "回执丢了"), [], "the one try that may have gone is the only one")

    def test_another_account_never_sends_what_the_first_could_not(self):
        h = channel(self)
        h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError):
            send(h, ref="a1", text="换号前被拒的", kind="push")
        h.app._owner = OTHER  # another account signed in (the binding is stored: a restart keeps it)
        with self.assertRaises(HubSideError) as e:
            send(h, ref="a1", text="换号前被拒的", kind="push")
        self.assertEqual(e.exception.code, "cannot_send")
        self.assertEqual(went(h, "换号前被拒的"), [])

    def test_another_account_never_sends_what_the_first_may_have_sent(self):
        h = channel(self)
        h.world.send_fail = "uncertain"
        with self.assertRaises(HubSideError):
            send(h, ref="a2", text="换号前超时的", kind="push")
        h.app._owner = OTHER
        with self.assertRaises(HubSideError):
            send(h, ref="a2", text="换号前超时的", kind="push")
        self.assertEqual(went(h, "换号前超时的"), [])

    def test_another_account_gets_the_first_one_s_message_and_sends_nothing(self):
        h = channel(self)
        out = send(h, ref="a3", text="换号前发出的", kind="push")
        h.app._owner = OTHER
        self.assertEqual(send(h, ref="a3", text="换号前发出的", kind="push"), out)
        self.assertEqual(len(went(h, "换号前发出的")), 1)
        self.assertEqual(went(h, "换号前发出的")[0]["chat"], SOLO)


if __name__ == "__main__":
    unittest.main()
