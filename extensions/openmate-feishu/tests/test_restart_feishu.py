"""The real Feishu adapter (on the fake LarkAgentX) after a restart: an answer that came while the program was away
goes out once the saved sign-in is taken again, not into a refusal before it."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import base64
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))), "tests"))

import test_larkagentx as base  # noqa: E402
from harness import Harness, fast  # noqa: E402
from larkx_fixtures import CREDS, ME, frame_msg, wait_until  # noqa: E402

setUpModule, tearDownModule = base.setUpModule, base.tearDownModule  # the fake LarkAgentX


class RestartTest(base.Base):
    def answered_meanwhile(self):
        """(The harness closed with a request under way, what to start it again with, the request), its answer there."""
        from larkx._fake import frame, text_data

        kw = dict(config={"agent": True, "agent_ack_reaction": "", "meetings": False, "mail": False, "approvals": False},
                  backend_factory=lambda cfg, data: self.backend(),
                  secrets={"matefeishu": base64.b64encode(json.dumps(CREDS).encode()).decode()})
        base.S.chats["500"] = {"id": "500", "type": 2, "name": "示例项目群"}
        h = Harness(self, **kw)
        wait_until(lambda: h.app.link == "up", what="up")
        base.S.frames.put(frame(messages=[frame_msg("801", "500", 20, text_data("/agent 上线时间？"), sender=ME,
                                                    create_time=int(time.time()))]))
        run = wait_until(lambda: h.app.store.runs_in_state(["running"]), what="running")[0]
        h.close()
        h.http.add(run["session_id"], "assistant", "text", "周四上午")
        h.http.end_turn(run["session_id"])
        return h, kw, run

    def test_an_answer_waits_for_the_sign_in(self):
        h, kw, run = self.answered_meanwhile()
        sent = len(base.S.posts)
        base.S.tickets = [OSError("network is unreachable")] * 6  # the network is not back yet
        h2 = h.restart(**kw)
        time.sleep(0.15)
        self.assertEqual((h2.app.store.run_get(run["id"])["state"], len(base.S.posts)), ("running", sent))
        base.S.tickets = []
        wait_until(lambda: h2.app.store.run_get(run["id"])["state"] == "done", what="ended")
        time.sleep(0.3)
        self.assertEqual(len(base.S.posts), sent + 1)

    def test_and_for_one_refused_at_first(self):
        h, kw, run = self.answered_meanwhile()
        sent = len(base.S.posts)
        base.S.tickets = ["expired"] * 3
        h2 = h.restart(timing=fast(signin_rechecks=(0.5,)), **kw)
        wait_until(lambda: h2.app.link == "expired", what="refused")
        set_link = h2.app._set_link

        def slow(gen, state, reason=""):
            if state == "connecting":
                time.sleep(0.3)  # taken at the check, and still shown as expired: sends are refused
            set_link(gen, state, reason)

        h2.app._set_link = slow
        wait_until(lambda: h2.app.store.run_get(run["id"])["state"] == "done", what="ended")
        time.sleep(0.3)
        self.assertEqual(len(base.S.posts), sent + 1)


if __name__ == "__main__":
    unittest.main()
