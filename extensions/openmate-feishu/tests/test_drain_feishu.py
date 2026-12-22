"""drain (openmate_core/drain.py) in the Feishu adapter and its services: what Feishu was told we have counts until the
core has it, lark-cli is never cut off, the sync rounds hold still between two reads."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import types
import unittest

import test_larkagentx as base
from openmate_core.drain import Gate
from openmate_feishu import larkagentx
from openmate_feishu.larkcli import CalendarError, LarkCLI
from openmate_feishu.meetings import Meetings
from openmate_feishu.sync_worker import SyncWorker

SAFE = {"drained": True, "safe_to_cutover": True, "committing": False}
wait_until = base.wait_until
setUpModule, tearDownModule = base.setUpModule, base.tearDownModule  # the fake LarkAgentX


class DeliveryTest(base.Base):
    def setUp(self):
        super().setUp()
        self.b = self.signed_in()
        self.b.gate = Gate()
        self.b.gate.watch("inbound", self.b.undelivered)
        self.got, self.go, self.stop = [], threading.Event(), threading.Event()

        def take(m):
            self.go.wait(5)
            self.got.append(m.id)

        self.t = threading.Thread(target=self.b.listen_with_recall, args=(take, lambda s, r="": None, self.stop, None),
                                  daemon=True)
        self.t.start()
        self.addCleanup(self.t.join, 5)
        self.addCleanup(self.stop.set)
        self.addCleanup(self.go.set)

    def ask(self, action="status"):
        return self.b.gate.request({"action": action})

    def test_acked_and_not_handed_over_is_not_safe(self):
        from larkx._fake import frame, text_data

        base.S.frames.put(base_frame(frame, text_data, ("601", "602", "603")))
        wait_until(lambda: self.b.undelivered() == 4, what="three in memory, a fourth maybe on its way")
        wait_until(lambda: self.b.undelivered() == 3, what="three, and none after them")
        self.assertEqual(self.ask("drain")["detail"], "inbound=3")
        self.go.set()
        wait_until(lambda: self.ask() == SAFE, what="safe")
        self.assertEqual(self.got, ["601", "602", "603"])

    def test_a_connection_that_ended_leaves_no_count(self):
        from larkx._fake import frame, text_data

        base.S.frames.put(base_frame(frame, text_data, ("611", "612")))
        wait_until(lambda: self.b.undelivered() == 2, what="two in memory")
        self.stop.set()
        self.go.set()
        self.t.join(5)
        self.assertEqual((self.got, self.b.undelivered()), (["611", "612"], 0))

    def test_a_thread_notice_is_waited_for_only_when_it_came_before(self):
        self.addCleanup(setattr, larkagentx, "THREAD_FETCH_WAIT", larkagentx.THREAD_FETCH_WAIT)
        self.addCleanup(setattr, larkagentx, "thread_notice", larkagentx.thread_notice)
        larkagentx.THREAD_FETCH_WAIT = 0.3
        larkagentx.thread_notice = lambda p: {"lastMessageId": p.decode()}
        self.b._thread_notice(b"701", None)
        self.assertEqual(self.ask("drain")["detail"], "inbound=1")
        wait_until(lambda: self.ask() == SAFE, what="its read over")
        self.b._thread_notice(b"702", None)
        self.assertEqual(self.ask(), SAFE)  # a busy group's notices never keep it from being safe


def base_frame(frame, text_data, ids):
    return frame(messages=[base.frame_msg(i, "500", 20 + n, text_data("第 %d 条" % n)) for n, i in enumerate(ids)])


class LarkCliTest(unittest.TestCase):
    def cli(self, gate, hold):
        def run(cmd, **kw):
            hold.wait(5)
            return types.SimpleNamespace(stdout='{"ok": true, "data": {"items": []}}', stderr="", returncode=0)

        return LarkCLI({"lark_cli": "/bin/sh"}, run=run, gate=gate)

    def test_one_running_is_waited_for_and_none_starts(self):
        gate, hold, out = Gate(), threading.Event(), []
        cli = self.cli(gate, hold)
        th = threading.Thread(target=lambda: out.append(cli.read(["calendar", "+agenda"])), daemon=True)
        th.start()
        wait_until(lambda: gate._active, what="running")
        self.assertEqual(gate.request({"action": "drain"})["detail"], "lark-cli=1")
        hold.set(), th.join(5)
        self.assertEqual(gate.request({"action": "status"}), SAFE)
        th = threading.Thread(target=lambda: out.append(cli.read(["calendar", "+agenda"])), daemon=True)
        th.start()
        time.sleep(0.1)
        self.assertEqual((len(out), gate.request({"action": "status"})), (1, SAFE))
        gate.request({"action": "resume"})
        th.join(5)
        self.assertEqual(len(out), 2)

    def test_the_end_of_the_program_is_no_missing_cli(self):
        gate = Gate()
        gate.close()
        with self.assertRaises(CalendarError) as e:
            self.cli(gate, threading.Event()).read(["calendar", "+agenda"])
        self.assertEqual((e.exception.kind, e.exception.refused), ("timeout", True))


class RoundTest(unittest.TestCase):
    """A sync round is counted while it reads or writes, held between two reads, and goes on where it was."""

    def app(self):
        return types.SimpleNamespace(gate=Gate(), config={}, closing=threading.Event(), tz=None,
                                     store=types.SimpleNamespace(meta_get=lambda k: ""))

    def check(self, app, start, read, reads, going):
        th = threading.Thread(target=start, daemon=True)
        th.start()
        wait_until(lambda: len(reads) == 1, what="the first read")
        self.assertFalse(app.gate.request({"action": "drain"})["drained"])
        going.set()
        wait_until(lambda: app.gate.request({"action": "status"}) == SAFE, what="held before the second read")
        self.assertEqual(len(reads), 1)
        app.gate.request({"action": "resume"})
        th.join(5)
        self.assertEqual(len(reads), 2)
        app.gate.request({"action": "drain"})
        th = threading.Thread(target=start, daemon=True)  # the next round waits as a whole
        th.start()
        time.sleep(0.1)
        self.assertEqual((len(reads), app.gate.request({"action": "status"})), (2, SAFE))
        app.closing.set(), app.gate.close(), th.join(5)
        self.assertEqual(len(reads), 2)

    def test_mail_and_approvals(self):
        app, reads, going = self.app(), [], threading.Event()
        cli = types.SimpleNamespace(read=lambda args: (reads.append(args), going.wait(5)))
        w = SyncWorker.__new__(SyncWorker)
        w.setting = "mail"
        SyncWorker.__init__(w, app, cli=cli)
        w._sync = lambda: (w.read(["a"]), w.read(["b"]))
        self.check(app, w.sync, w.read, reads, going)

    def test_meetings(self):
        app, reads, going = self.app(), [], threading.Event()
        cli = types.SimpleNamespace(read=lambda args, timeout: (reads.append(args), going.wait(5), {})[2])
        m = Meetings.__new__(Meetings)
        m.app, m.cli, m._round, m._paused = app, cli, threading.Lock(), None
        m._identity, m._synced, m._notice, m.on_change = ("", ""), False, "", lambda: None
        m._sync = lambda: (m._read(["a"]), m._read(["b"]))
        self.check(app, m.sync, m._read, reads, going)


if __name__ == "__main__":
    unittest.main()
