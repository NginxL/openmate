"""/agent and a card that waits for the owner. A command Persona holds for the owner's approval keeps the tool call
waiting a while; unanswered by then, the call gets a non-final result that ends the turn, the card stays waiting, and
its outcome (approved, denied, expired) comes as a later message that starts the next turn. The turn that ended on the
card has no answer in its last words: nothing is posted and the one reply stays free (on WeChat, which answers once),
and the turn after the outcome answers as usual, a picture with it too."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import contextlib
import os
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import fast, stamp, wait_until
from test_agent import SUFFIX, agent, ask, replies, running
from test_wechat_platform import wechat

from openmate_core.hub import HubError

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

# The tool result Persona gives a command its approval card holds when the owner has not answered in time: Persona's
# approval.WaitingText (github.com/nwverse/persona, server/internal/approval/approval.go, commit f22a94312d), plus what
# its runtime adds for a command (server/internal/node/assistant_runtime.go). Only the transcript's look: what the
# extension goes by is the hub's count of the cards waiting in the session and the waiting cards themselves.
WAITING = ("The owner has not answered this approval yet. Nothing changed. End this turn now. The card stays pending in "
           "the Persona app and web, where the owner can still allow or deny it, even without a notification; do not "
           "retry the tool or create another approval. A later message will report its outcome. "
           "The command was not executed.")
# What Persona gives the tool call when the owner asked a question about its card: approval.ClarifyingText (same file).
CLARIFYING = ("The owner asked a question about this approval. It is not an approval decision and nothing changed. The "
              "question arrives as a separate owner message; answer it then. The original approval card remains valid "
              "and is still pending; do not retry the tool or create another approval. A later message reports its "
              "outcome.")
STUCK = "还卡在审批卡上：读本机保存的会长账号文件去公会站登录。这张卡还没批，所以还没做。批了之后我写好名单、截图回复一次。"


class CardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="openmate-card-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def picture(self):
        p = os.path.join(self.tmp, "members.png")
        with open(p, "wb") as f:
            f.write(PNG)
        return p

    def start(self, h, text="/agent 把接龙成员写到群公告的成员里面，然后截图看下成员列表"):
        run = running(h, ask(h, text))
        return run, run["session_id"]

    @staticmethod
    def raise_card(h, run, ix="ix-approval-1", at=None):
        """Persona holds a command for the owner's approval in the run's conversation: the card waits."""
        sid = run["session_id"]
        with h.http.lock:
            s = h.http.sessions[sid]
            s["pending_interactions"] = int(s.get("pending_interactions") or 0) + 1
            h.http.interactions.append({"id": ix, "kind": "permission", "tool_name": "Bash", "machine_id": run["machine_id"],
                                        "session_id": sid, "created_at": stamp(at)})

    @staticmethod
    def end_card(h, run, ix="ix-approval-1"):
        sid = run["session_id"]
        with h.http.lock:
            s = h.http.sessions[sid]
            s["pending_interactions"] = int(s.get("pending_interactions") or 0) - 1
            if s["pending_interactions"] <= 0:
                s.pop("pending_interactions")
            h.http.interactions[:] = [i for i in h.http.interactions if i["id"] != ix]

    @classmethod
    def stuck_items(cls, h, run):
        """The turn that ends on the card: the command's tool call gave up waiting, the Agent says it waits."""
        sid = run["session_id"]
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        cls.raise_card(h, run)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)

    def stuck_turn(self, h, run):
        self.stuck_items(h, run)
        return wait_until(lambda: (lambda r: r if r.get("card_hold") else None)(h.app.store.run_get(run["id"])),
                          what="the run held for the card")

    @staticmethod
    def outcome(h, run, word):
        """The card ended: Persona tells the conversation, which starts the next turn."""
        sid = run["session_id"]
        h.http.sessions[sid]["working"] = True
        h.http.add(sid, "user", "text", "Approval ix-approval-1 is %s and is no longer pending." % word)

    def test_a_turn_ended_on_a_waiting_card_posts_nothing_and_keeps_the_reply(self):
        h = wechat(self)
        run, sid = self.start(h)
        n = len(h.sent())
        held = self.stuck_turn(h, run)
        time.sleep(0.4)  # many polls: still nothing
        self.assertEqual(len(h.sent()), n, "the words about the card are no answer: nothing posted")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(cur["state"], "running")
        self.assertFalse(cur.get("fallback"), "the one reply is not taken")
        self.assertIsNone(h.app.store.send_get("agent:%s:fallback" % run["id"]))
        self.assertFalse(held.get("last_text"), "its words are not kept as the answer")

    def test_approved_then_the_answer_with_its_picture_goes(self):
        h = wechat(self)
        h.world.images_ok = True
        run, sid = self.start(h)
        n = len(h.sent())
        self.stuck_turn(h, run)
        self.end_card(h, run)
        self.outcome(h, run, "approved")
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_2")
        h.http.add(sid, "user", "tool_result", "ok", tool_use_id="toolu_2")
        out = h.tool("agent_reply", request=run["id"], text="接龙 25 人已写进成员名录，见截图。", image=self.picture())
        self.assertIn("图片也发出了", out)
        self.assertEqual(len(h.world.images), 1)
        h.http.add(sid, "assistant", "text", "已回复。")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="done")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("接龙 25 人已写进成员名录，见截图。"), texts)
        self.assertNotIn("还卡在审批卡上", "".join(texts))

    def test_denied_or_expired_the_next_turn_answers_once(self):
        for word, last in (("denied", "审批被拒了：没有登录公会站，也没写入任何数据。"),
                           ("expired", "审批卡过期了：没有登录公会站，也没写入任何数据。要做的话请再发一次。")):
            with self.subTest(word):
                h = wechat(self)
                run, sid = self.start(h)
                n = len(h.sent())
                self.stuck_turn(h, run)
                self.end_card(h, run)
                self.outcome(h, run, word)
                h.http.add(sid, "assistant", "text", last)
                h.http.end_turn(sid)
                wait_until(lambda: len(h.sent()) > n, what="the answer")
                time.sleep(0.3)
                texts = [s["text"] for s in h.sent()[n:]]
                self.assertEqual(len(texts), 1, texts)
                self.assertTrue(texts[0].startswith(last), texts)
                cur = h.app.store.run_get(run["id"])
                self.assertEqual((cur["state"], cur["fallback"]), ("done", "sent"))

    def test_a_card_that_never_ends_still_gets_its_notice(self):
        h = _wechat_with(self, fast(agent_approval_wait=0.6))
        run, sid = self.start(h)
        n = len(h.sent())
        self.stuck_turn(h, run)
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        # in the user's own words (it goes out as theirs, in front of the group), no count of hours
        self.assertTrue(texts[0].startswith("这个请求在等我本人确认一步操作，超过一天没有处理，先不等了。"), texts)
        self.assertNotIn("要你", texts[0])
        self.assertNotIn("小时", texts[0])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "timeout")

    def test_a_question_while_held_that_ends_on_the_same_card_stays_held(self):
        h = wechat(self)
        run, sid = self.start(h)
        n = len(h.sent())
        first = self.stuck_turn(h, run)["card_hold"]
        # the owner writes into the conversation meanwhile; the card still waits, and the turn says so again
        h.http.sessions[sid]["working"] = True
        h.http.add(sid, "user", "text", "怎么样了")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        again = wait_until(lambda: (lambda r: r if r.get("card_resumed") and r.get("card_hold", 0) > first else None)(
            h.app.store.run_get(run["id"])), what="went on, then held again")
        self.assertFalse(again.get("last_text"))
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n)
        self.end_card(h, run)
        self.outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("写好了"))

    def test_the_hub_cannot_say_then_nothing_goes_till_it_can(self):
        h = wechat(self)
        run, sid = self.start(h)
        n = len(h.sent())
        h.http.interactions_status = 503
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        self.raise_card(h, run)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="unsure")
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")
        h.http.interactions_status = None  # the hub answers again: the card waits, so it is held
        wait_until(lambda: h.app.store.run_get(run["id"]).get("card_hold"), what="held")
        self.assertFalse(h.app.store.run_get(run["id"]).get("card_unsure"))
        self.assertEqual(len(h.sent()), n)

    def test_the_conversation_goes_on_before_the_hub_can_say(self):
        h = wechat(self)
        run, sid = self.start(h)
        n = len(h.sent())
        h.http.interactions_status = 503
        self.stuck_items(h, run)
        wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="unsure")
        with h.http.lock:  # the hub answers again just as the card ends and its outcome starts the next turn
            h.http.interactions_status = None
            self.end_card(h, run)
            self.outcome(h, run, "approved")
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "the words about the card are not posted once the conversation went on")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(cur["state"], "running")
        self.assertFalse(cur.get("card_unsure"))
        h.http.add(sid, "assistant", "text", "开始写名单……")
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "nor the next turn's half-written words")
        h.http.add(sid, "assistant", "text", "写好了：名单已更新。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了：名单已更新。"))

    def test_held_across_a_restart(self):
        h = wechat(self)
        run, sid = self.start(h)
        n = len(h.sent())
        self.stuck_turn(h, run)
        import openmate_wechat

        h = h.restart(platform=openmate_wechat.platform())  # (restart keeps no platform: WeChat's again)
        h.wait_ok()
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n)
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(cur["state"], "running")
        self.assertTrue(cur.get("card_hold"))
        self.end_card(h, run)
        self.outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("写好了。"))

    def test_a_hub_that_never_lists_the_cards_holds_while_the_row_counts_one(self):
        h = wechat(self)
        run, sid = self.start(h)
        n = len(h.sent())
        h.http.interactions_status = 403  # refused for good: whose the waiting card is cannot be told
        self.stuck_turn(h, run)
        time.sleep(0.2)
        self.assertEqual(len(h.sent()), n)
        self.end_card(h, run)
        self.outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("写好了。"))


def marked_outcome(h, run, word, ix="ix-approval-1"):
    """The card's outcome as the hub hands it out: Persona's marker on its first line (prompts.ApprovalResultMarker)
    and the hub's mark on the item (hub.withInjected). It starts the next turn."""
    sid = run["session_id"]
    head = ('<persona-approval-result>{"id":"%s","status":"%s","kind":"approval","summary":"Bash"}'
            '</persona-approval-result>' % (ix, word))
    with h.http.lock:
        h.http.sessions[sid]["working"] = True
        h.http.add(sid, "user", "text", head + "\nApproval %s is %s and is no longer pending." % (ix, word),
                   injected={"kind": "system", "state": "approval_" + word, "line": "审批结果：" + word})


def held(h, run):
    return wait_until(lambda: (lambda r: r if r.get("card_hold") else None)(h.app.store.run_get(run["id"])),
                      what="the run held for the card's outcome")


class AnsweredAsTheTurnEndsTest(unittest.TestCase):
    """The owner answers the card after Persona let its tool call go and before the extension reads the end of the
    turn (a review of PR #67, P1): no card waits by then, yet its outcome is still to come, queued behind the turn,
    and starts the next one. The turn's words only said the card waits: nothing is posted, the one reply stays free,
    and the next turn answers."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="openmate-card-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    @staticmethod
    def raced(h, run, result=WAITING, outcome=None, **kw):
        """In one read: the tool call let go while its card waits, the words about it, the owner's answer, the end of
        the turn (and, with `outcome`, the outcome's message right after it)."""
        sid = run["session_id"]
        with h.http.lock:
            h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
            CardTest.raise_card(h, run)
            h.http.add(sid, "user", "tool_result", result, tool_use_id="toolu_1", **kw)
            h.http.add(sid, "assistant", "text", STUCK)
            CardTest.end_card(h, run)  # answered now: no card waits when the extension reads the end of the turn
            h.http.end_turn(sid)
            if outcome:
                marked_outcome(h, run, outcome)

    def test_approved_then_the_answer_with_its_picture_goes(self):
        h = wechat(self)
        h.world.images_ok = True
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面，然后截图"))
        sid = run["session_id"]
        n = len(h.sent())
        self.raced(h, run)
        cur = held(h, run)
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "the words about the card are no answer: nothing posted")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(cur["state"], "running")
        self.assertFalse(cur.get("fallback"), "the one reply is not taken")
        self.assertTrue(cur.get("card_owed"))
        marked_outcome(h, run, "approved")
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_2")
        h.http.add(sid, "user", "tool_result", "ok", tool_use_id="toolu_2")
        out = h.tool("agent_reply", request=run["id"], text="接龙 25 人已写进成员名录，见截图。",
                     image=CardTest.picture(self))
        self.assertIn("图片也发出了", out)
        self.assertEqual(len(h.world.images), 1)
        h.http.add(sid, "assistant", "text", "已回复。")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="done")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("接龙 25 人已写进成员名录，见截图。"), texts)
        self.assertNotIn("还卡在审批卡上", "".join(texts))
        self.assertFalse(h.app.store.run_get(run["id"]).get("card_owed"))

    def test_denied_or_expired_the_next_turn_answers_once(self):
        for word, last in (("denied", "审批被拒了：没有登录公会站，也没写入任何数据。"),
                           ("expired", "审批卡过期了：没有登录公会站，也没写入任何数据。要做的话请再发一次。")):
            with self.subTest(word):
                h = wechat(self)
                run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
                sid = run["session_id"]
                n = len(h.sent())
                self.raced(h, run)
                held(h, run)
                time.sleep(0.2)
                self.assertEqual(len(h.sent()), n)
                marked_outcome(h, run, word)
                h.http.add(sid, "assistant", "text", last)
                h.http.end_turn(sid)
                wait_until(lambda: len(h.sent()) > n, what="the answer")
                time.sleep(0.3)
                texts = [s["text"] for s in h.sent()[n:]]
                self.assertEqual(len(texts), 1, texts)
                self.assertTrue(texts[0].startswith(last), texts)
                cur = h.app.store.run_get(run["id"])
                self.assertEqual((cur["state"], cur["fallback"]), ("done", "sent"))

    def test_the_outcome_read_together_with_the_end_of_the_turn(self):
        """The outcome's message already follows the end of the turn when the extension reads it: the turn under way
        is the outcome's, and its end answers."""
        h = wechat(self)
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        self.raced(h, run, outcome="approved")
        wait_until(lambda: h.app.store.run_get(run["id"])["last_seq"] >= h.http.sessions[sid]["items"][-1]["seq"],
                   what="read")
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n)
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(cur["state"], "running")
        self.assertFalse(cur.get("last_text"), "the words before the outcome are not kept to be posted")
        self.assertFalse(cur.get("card_owed"))
        h.http.add(sid, "assistant", "text", "开始写名单……")
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "nor the next turn's half-written words")
        h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了：接龙 25 人已在成员名录里。"), texts)

    def test_a_hook_error_around_the_words_too(self):
        """A PreToolUse hook's error that wraps Persona's words (Persona's nonFinalApprovalResult takes it so)."""
        h = wechat(self)
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        self.raced(h, run, result="PreToolUse:Bash hook error: " + WAITING, is_error=True)
        held(h, run)
        time.sleep(0.2)
        self.assertEqual(len(h.sent()), n)
        marked_outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("写好了。"))

    def test_the_hub_cannot_say_for_long_the_outcome_still_owed_holds(self):
        """The session's row cannot be read for agent_hub_wait: no card is known to wait, but the outcome is owed."""
        from unittest.mock import patch

        from openmate_core.hub import HubError

        h = _wechat_with(self, fast(agent_hub_wait=0.5))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        with patch.object(h.app.hub, "session_row", side_effect=HubError(503, "busy")):
            self.raced(h, run)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            held(h, run)
            time.sleep(0.2)
            self.assertEqual(len(h.sent()), n)
        marked_outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("写好了。"))

    def test_a_question_about_the_card_then_answered_as_that_turn_ends(self):
        """The owner asks about the card (Persona's ClarifyingText to the tool call; the question comes as an owner's
        message, the conversation answers it) and approves just before that turn ends: the answer to the question is
        not the request's, and the outcome is still owed."""
        h = wechat(self)
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        with h.http.lock:
            h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
            CardTest.raise_card(h, run)
            h.http.add(sid, "user", "tool_result", CLARIFYING, tool_use_id="toolu_1")
            h.http.add(sid, "assistant", "text", "主人对审批卡有个问题，等问题来了再回答。")
            h.http.end_turn(sid)
        first = held(h, run)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            h.http.add(sid, "assistant", "text", "是上周从公会站导出的会长账号文件。")
            CardTest.end_card(h, run)
            h.http.end_turn(sid)
        again = wait_until(lambda: (lambda r: r if r.get("card_resumed") and r.get("card_hold", 0) > first else None)(
            h.app.store.run_get(run["id"])), what="went on, then held again")
        self.assertTrue(again.get("card_owed"), "the owner's question is not the card's outcome")
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n)
        marked_outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)

    def test_feishu_held_too_then_answered_through_the_tool(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 把名单写进成员页"))
        sid = run["session_id"]
        self.raced(h, run)
        held(h, run)
        time.sleep(0.3)
        self.assertEqual(answers(h), [], "no answer posted")
        self.assertFalse(any("还卡在审批卡上" in s["text"] for s in h.sent()))
        marked_outcome(h, run, "approved")
        h.tool("agent_reply", request=run["id"], text="名单写好了。")
        h.http.add(sid, "assistant", "text", "已回复")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="done")
        time.sleep(0.2)
        self.assertEqual([s["text"] for s in answers(h)], ["名单写好了。\n\n" + SUFFIX])


class SignalTest(unittest.TestCase):
    """What the extension goes by: Persona's own words in the tool call's result, and the marked outcome message."""

    def test_a_tool_call_let_go_while_its_card_waits(self):
        from openmate_core.agent import _card_left_waiting

        def result(text, **kw):
            return dict({"role": "user", "kind": "tool_result", "text": text}, **kw)

        for it, want in ((result(WAITING), True),
                         (result(WAITING[:-len(" The command was not executed.")]), True),
                         (result("\n" + CLARIFYING + "\n"), True),
                         (result("PreToolUse:Bash hook error: " + WAITING, is_error=True), True),
                         (result("PreToolUse:Bash hook error: " + WAITING), False),  # not an error: not the hook's
                         (result("PreToolUse:Bash hook error: 群公告已更新", is_error=True), False),
                         (result(WAITING[:-len(" The command was not executed.")] + "!"), False),  # not its words
                         (result("群公告已更新"), False),
                         ({"role": "assistant", "kind": "text", "text": WAITING}, False),
                         ({"role": "user", "kind": "text", "text": WAITING}, False)):
            with self.subTest(it):
                self.assertEqual(_card_left_waiting(it), want)

    def test_the_cards_outcome(self):
        from openmate_core.agent import _card_outcome

        def text(t, **kw):
            return dict({"role": "user", "kind": "text", "text": t}, **kw)

        marker = '<persona-approval-result>{"id":"ix-1","status":"%s","kind":"%s","summary":"Bash"}</persona-approval-result>\n'
        for it, want in ((text("…", injected={"kind": "system", "state": "approval_denied", "line": "…"}), True),
                         (text("…", injected={"kind": "system", "state": "approval_question_invalidated"}), False),
                         (text("…", injected={"kind": "task_notice", "state": "done"}), False),
                         (text(marker % ("approved", "approval") + "Approval ix-1 is approved and is no longer pending."),
                          True),
                         (text(marker % ("invalidated", "question") + "Question ix-1 was cancelled."), False),
                         (text("Approval ix-1 is expired and is no longer pending. Ask again if still wanted."), True),
                         (text("Approval ix-1 is no longer pending. Its one-time continuation was already consumed or "
                               "is no longer available."), True),
                         (text("怎么样了"), False),
                         ({"role": "assistant", "kind": "text", "text": "Approval ix-1 is approved and is no longer "
                                                                         "pending."}, False)):
            with self.subTest(it):
                self.assertEqual(_card_outcome(it), want)


class UnchangedTest(unittest.TestCase):
    def test_a_card_approved_within_its_first_wait_is_no_hold(self):
        """Approved while its tool call still waited: the call has its real result, no outcome message is owed, and
        the turn's last words are the answer as before."""
        h = wechat(self)
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        with h.http.lock:
            h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
            CardTest.raise_card(h, run)
            CardTest.end_card(h, run)
            h.http.add(sid, "user", "tool_result", "群公告已更新", tool_use_id="toolu_1")
            h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
            h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the fallback")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了：接龙 25 人已在成员名录里。"))
        cur = h.app.store.run_get(run["id"])
        self.assertFalse(cur.get("card_hold") or cur.get("card_owed"))

    def test_an_earlier_requests_outcome_does_not_drop_this_answer(self):
        """The outcome of a card an earlier request waited on comes after this request's turn: this one owes none, so
        its last words are its answer as before."""
        h = wechat(self)
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        with h.http.lock:
            h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
            h.http.end_turn(sid)
            marked_outcome(h, run, "approved", "ix-old")
        wait_until(lambda: len(h.sent()) > n, what="the fallback")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("总结：周五前更新接口文档。"))

    def test_no_card_the_last_words_are_the_answer_as_before(self):
        h = wechat(self)
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the fallback")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].startswith("总结：周五前更新接口文档。"))
        self.assertEqual(h.http.interactions_asked(), 0, "no card waits: the waiting cards are not read")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["state"], cur["fallback"]), ("done", "sent"))
        with self.assertRaises(Exception) as e:
            h.tool("agent_reply", request=run["id"], text="再说一次")
        self.assertIn("只回复一次", str(e.exception))

    def test_an_earlier_requests_card_does_not_hold_this_one(self):
        h = wechat(self)
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        CardTest.raise_card(h, run, "ix-old", at=time.time() - 3600)  # raised an hour before this request
        n = len(h.sent())
        h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the fallback")
        self.assertTrue(h.sent()[-1]["text"].startswith("总结：周五前更新接口文档。"))
        self.assertFalse(h.app.store.run_get(run["id"]).get("card_hold"))

    def test_a_card_the_hub_does_not_show_holds(self):
        h = wechat(self)
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        h.http.sessions[sid]["pending_interactions"] = 1  # counted in the row, not listed (a private card)
        n = len(h.sent())
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"]).get("card_hold"), what="held")
        time.sleep(0.2)
        self.assertEqual(len(h.sent()), n)


class RowUnreadableTest(unittest.TestCase):
    def test_no_card_and_a_row_that_cannot_be_read_still_answers(self):
        from unittest.mock import patch

        from openmate_core.hub import HubError

        h = _wechat_with(self, fast(agent_hub_wait=0.5))
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        with patch.object(h.app.hub, "session_row", side_effect=HubError(503, "busy")):
            h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
            h.http.end_turn(sid)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            self.assertEqual(len(h.sent()), n)
            # the hub cannot say for agent_hub_wait: as before, the last words are the answer
            wait_until(lambda: len(h.sent()) > n, what="the fallback")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("总结：周五前更新接口文档。"))
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["state"], cur["fallback"]), ("done", "sent"))
        self.assertFalse(cur.get("card_unsure"))


class FeishuTest(unittest.TestCase):
    """Feishu edits messages and takes more than one reply: held the same way, and the answer after it goes."""

    def test_held_then_answered_through_the_tool(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 把名单写进成员页，然后截图"))
        sid = run["session_id"]
        h.tool("agent_reply", request=run["id"], text="开始写名单", progress=True)
        progress = h.app.store.run_get(run["id"]).get("progress_id")
        self.assertTrue(progress)
        CardTest.raise_card(h, run)
        h.http.add(sid, "user", "tool_result", WAITING)
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"]).get("card_hold"), what="held")
        time.sleep(0.3)
        self.assertEqual(answers(h, progress), [], "no answer posted")
        self.assertFalse(any("还卡在审批卡上" in s["text"] for s in h.sent()))
        CardTest.end_card(h, run)
        CardTest.outcome(h, run, "approved")
        h.tool("agent_reply", request=run["id"], text="名单写好了。")
        h.http.add(sid, "assistant", "text", "已回复")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="done")
        time.sleep(0.2)
        self.assertEqual([s["text"] for s in answers(h, progress)], ["名单写好了。\n\n" + SUFFIX])

    def test_a_card_comes_before_the_work_it_handed_out(self):
        """Feishu waits for the work a conversation handed out (agent_task_wait): a card waiting is checked first, so
        the turn after its outcome is still followed and its last words answer."""
        h = agent(self)
        run = running(h, ask(h, "/agent 把名单写进成员页"))
        sid = run["session_id"]
        todo = h.http.add_todo("todo-1", sid, [("mac-agent", "agent-1")])
        CardTest.stuck_items(h, run)
        held = wait_until(lambda: (lambda r: r if r.get("card_hold") else None)(h.app.store.run_get(run["id"])),
                          what="held")
        time.sleep(0.3)
        self.assertFalse(held.get("awaiting"))
        self.assertFalse(any("还卡在审批卡上" in s["text"] for s in h.sent()), "neither as the answer nor as progress")
        CardTest.end_card(h, run)
        todo["done_at"] = stamp()
        CardTest.outcome(h, run, "denied")
        h.http.add(sid, "assistant", "text", "审批被拒了，没有写名单。")
        h.http.end_turn(sid)
        wait_until(lambda: answers(h), what="the answer")
        time.sleep(0.2)
        self.assertEqual([s["text"] for s in answers(h)], ["审批被拒了，没有写名单。\n\n" + SUFFIX])


class InstructionsTest(unittest.TestCase):
    """PR #67 review, P2-1: a reply through the tool that says the card waits takes WeChat's one reply, and the
    turn's end then holds nothing (repro R3). Only what the conversation is told can keep it from that."""

    def test_the_agent_is_told_to_end_the_turn_while_a_command_waits(self):
        for make in (wechat, agent):
            with self.subTest(make.__name__):
                h = make(self)
                running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
                prompt = h.http.starts()[-1]["body"]["prompt"]
                line = next((l for l in prompt.split("\n") if "等我审批" in l), "")
                self.assertIn("不要调用 %s_agent_reply" % h.app.cid, line)
                self.assertIn("直接结束这一轮", line)
                self.assertIn("审批有结果后", line)


class PutOffTest(unittest.TestCase):
    """PR #67 review, P2-2 and P2-9: the hub cannot say at a turn's end whether a card waits (card_unsure)."""

    def test_a_system_item_meanwhile_is_no_new_turn(self):
        """A recap (Claude Code's away_summary), a retry's or a compaction's notice after the turn: the last words stay
        the answer (repro R2: nothing was ever posted)."""
        from unittest.mock import patch

        from openmate_core.hub import HubError

        h = _wechat_with(self, fast(agent_hub_wait=30.0))
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        with patch.object(h.app.hub, "session_row", side_effect=HubError(503, "busy")):
            h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
            h.http.end_turn(sid)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            h.http.add(sid, "system", "recap", "回顾：总结了接口文档的安排。")
            h.http.add(sid, "system", "notice", "API 出错，正在重试")
            wait_until(lambda: h.app.store.run_get(run["id"])["last_seq"] >= h.http.sessions[sid]["items"][-1]["seq"],
                       what="read")
            time.sleep(0.2)
            cur = h.app.store.run_get(run["id"])
            self.assertTrue(cur.get("card_unsure"), "still put off")
            self.assertEqual(cur["last_text"]["text"], "总结：周五前更新接口文档。")
            self.assertEqual(len(h.sent()), n)
        wait_until(lambda: len(h.sent()) > n, what="the answer once the hub says")
        time.sleep(0.2)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("总结：周五前更新接口文档。"), texts)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "done")

    def test_the_hub_is_asked_again_no_more_than_every_few_seconds(self):
        """Each ask may take two reads of up to 15 s, in the one poll every running request is read by."""
        from unittest.mock import patch

        from openmate_core.hub import HubError

        h = _wechat_with(self, fast(agent_hub_wait=30.0, agent_card_reask=0.5))
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        asked = []

        def refuse(*a, **kw):
            asked.append(time.monotonic())
            raise HubError(503, "busy")

        with patch.object(h.app.hub, "session_row", side_effect=refuse):
            h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
            h.http.end_turn(sid)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            start = len(asked)
            time.sleep(1.2)  # 24 polls
            more = len(asked) - start
        self.assertGreaterEqual(more, 1, "asked again")
        self.assertLessEqual(more, 4, "every agent_card_reask (0.5 s), not at every poll (0.05 s): %d" % more)


class HeldWordsTest(unittest.TestCase):
    """PR #67 review, P2-3, P2-4 and P2-5: what a run held for a card does when no turn after it answers."""

    ANSWER = "群公告里的成员名录已经和接龙对上了，共 25 人。另外起草了一张改名单的提案卡，要不要改你定。"

    def proposal_turn(self, h, run):
        """The turn's last words are the answer itself, beside a card that needs no answer to it (a proposal)."""
        sid = run["session_id"]
        CardTest.raise_card(h, run, "ix-proposal-1")
        h.http.add(sid, "assistant", "text", self.ANSWER)
        h.http.end_turn(sid)
        return held(h, run)

    def test_the_words_go_out_with_the_notice(self):
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 对一下群公告里的成员名录"))
        n = len(h.sent())
        self.proposal_turn(h, run)
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "nothing while it waits")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("这个请求在等我本人确认一步操作，超过一天没有处理，先不等了。"), texts)
        self.assertIn(self.ANSWER, texts[0], "the words of the turn are not lost")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["state"], cur["timeout_notice"]), ("timeout", "done"))
        with self.assertRaises(Exception) as e:
            h.tool("agent_reply", request=run["id"], text="再说一次")
        self.assertIn("只回复一次", str(e.exception))

    def test_a_card_gone_with_no_turn_after_it_stops_the_wait_early(self):
        """The card got its outcome but no turn came of it (the conversation deleted, the message refused, its
        computer away): not a day of waiting, and the words say what happened."""
        h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.4))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        time.sleep(0.8)
        self.assertEqual(len(h.sent()), n, "the card still waits: still held")
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")
        gone = time.monotonic()
        CardTest.end_card(h, run)
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        self.assertGreaterEqual(time.monotonic() - gone, 0.4)
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("这个请求要我本人确认的那一步已经有了结果，但之后一直没有继续，先不等了。"), texts)
        self.assertNotIn("超过一天", texts[0])
        self.assertIn(STUCK, texts[0])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "timeout")

    def test_a_card_gone_then_its_turn_comes_is_no_early_end(self):
        h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.6))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        CardTest.end_card(h, run)
        wait_until(lambda: h.app.store.run_get(run["id"]).get("card_gone_since"), what="seen gone")
        CardTest.outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        time.sleep(0.8)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "done")

    def test_a_card_the_hub_cannot_tell_of_is_not_gone(self):
        """Review of this change: the hub refuses the conversation's row (403, 404), lists no such conversation, or
        the conversation's computer is away (its cards not shown meanwhile): whether the card waits is not known, so
        the wait goes on, no early end."""
        for how in ("403", "404", "missing", "offline"):
            with self.subTest(how):
                h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.3))
                run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
                sid = run["session_id"]
                n = len(h.sent())
                CardTest.stuck_items(h, run)
                held(h, run)
                if how == "offline":
                    with h.http.lock:
                        h.http.sessions[sid]["offline"] = True
                    CardTest.end_card(h, run)
                    away = contextlib.nullcontext()
                elif how == "missing":
                    away = patch.object(h.app.hub, "session_row", return_value=None)
                else:
                    away = patch.object(h.app.hub, "session_row", side_effect=HubError(int(how), "refused"))
                with away:
                    time.sleep(1.2)  # agent_hold_gone four times over, the card asked after every 0.05 s
                    cur = h.app.store.run_get(run["id"])
                    self.assertEqual(len(h.sent()), n, "no notice")
                    self.assertEqual(cur["state"], "running")
                    self.assertFalse(cur.get("card_gone_since"))
                h.close()

    def test_the_conversation_is_read_before_the_wait_is_given_up(self):
        """The answer came while nothing read the conversation (the extension stopped, the hub out of reach; here: a
        held run reads it only now and then) and the deadline went by meanwhile: the answer goes, not the notice."""
        h = _wechat_with(self, fast(agent_approval_wait=1.0, agent_hold_poll=30.0))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        time.sleep(0.2)  # its first read while held is behind it: the next one is 30 s away
        CardTest.end_card(h, run)
        CardTest.outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="something posted past the deadline")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了：接龙 25 人已在成员名录里。"), texts)
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["state"], cur["fallback"]), ("done", "sent"))


class ClockTest(unittest.TestCase):
    """PR #67 review, P2-8: whether a card is this request's goes by the request's own time in its conversation (the
    clock of the computer the conversation is on, which raises its cards too), not by this computer's clock."""

    def test_the_conversations_clock_behind_this_ones(self):
        h = wechat(self)
        h.http.item_skew = -120.0  # the sessions' computer is two minutes behind
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        CardTest.raise_card(h, run, at=time.time() - 115.0)  # five seconds after the request, by that clock
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        cur = held(h, run)
        self.assertGreater(cur["asked_ts"], 0)
        time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "this request's card: nothing posted")

    def test_the_conversations_clock_ahead_of_this_ones(self):
        h = wechat(self)
        h.http.item_skew = 120.0  # two minutes ahead
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        CardTest.raise_card(h, run, "ix-old", at=time.time() + 60.0)  # a minute before the request, by that clock
        n = len(h.sent())
        h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("总结：周五前更新接口文档。"))
        self.assertFalse(h.app.store.run_get(run["id"]).get("card_hold"))


class FollowUpTest(unittest.TestCase):
    """PR #67 review, P2-7: a follow-up in the thread of a request held for its card goes on in that conversation
    (Feishu): it takes the wait over, so the turn after the card's outcome answers, under the follow-up, and the words
    that only say the card waits are not posted. No message more than before: one answer to the follow-up."""

    @staticmethod
    def asked_long_ago(h, text, ago=300.0):
        """A request asked `ago` seconds back (here and in its conversation), held for the card its turn raised then:
        a follow-up comes minutes after the card, as the owner's would."""
        h.http.item_skew = -ago  # its message in the conversation (asked_ts)
        msg = ask(h, text)
        run = running(h, msg)
        h.http.item_skew = 0.0
        with h.app.agent._lock(run["id"]):  # and here (created)
            cur = h.app.store.run_get(run["id"])
            cur["created"] -= ago
            h.app.store.run_put(cur)
        sid = run["session_id"]
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        CardTest.raise_card(h, run, at=time.time() - ago + 5.0)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        held(h, run)
        return msg, run, sid

    def test_the_follow_up_takes_over_the_wait(self):
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first, run1, sid = self.asked_long_ago(h, "/agent 把名单写进成员页")
        follow = ask(h, "/agent 批了吗？", root_id=first.id)
        run2 = running(h, follow)
        self.assertEqual(run2["session_id"], sid)
        wait_until(lambda: h.app.store.run_get(run1["id"])["state"] == "done", what="the first one superseded")
        h.http.add(sid, "assistant", "text", "还在等审批卡，批了之后我写好名单再回复。")
        h.http.end_turn(sid)
        held(h, run2)
        time.sleep(0.3)
        self.assertEqual(answers(h), [], "the words about the card are no answer")
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了，成员页已更新。")
        h.http.end_turn(sid)
        wait_until(lambda: answers(h), what="the answer")
        time.sleep(0.3)
        got = answers(h)
        self.assertEqual([s["text"] for s in got], ["名单写好了，成员页已更新。\n\n" + SUFFIX])
        self.assertEqual(got[0]["reply_to"], follow.id, "under the follow-up")
        self.assertEqual(h.app.store.run_get(run2["id"])["state"], "done")

    def test_a_turn_that_ended_before_the_follow_up_answers_its_own_request(self):
        """The card's outcome came, and the turn after it ended, after the earlier request was last read and before
        the follow-up: that turn answers the earlier request (read before the follow-up takes over), under it; the
        follow-up's turn answers the follow-up. Review of this change: the earlier answer was lost (with the turn's
        turn_duration item, and without one: only the session's status tells, once quiet for agent_settle)."""
        for ends in ("end_turn", "finish"):
            with self.subTest(ends):
                self.ended_before_the_follow_up(ends)

    def ended_before_the_follow_up(self, ends):
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0, agent_settle=0.3))
        first, run1, sid = self.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.2)  # read once while held: the next read is 30 s away
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了。")
        getattr(h.http, ends)(sid)
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        run2 = running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(answers(h)) >= 2, what="the answers")
        time.sleep(0.3)
        got = answers(h)
        self.assertEqual([(s["text"], s["reply_to"]) for s in got],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])
        self.assertEqual(h.app.store.run_get(run1["id"])["fallback"], "sent")
        cur = h.app.store.run_get(run2["id"])
        self.assertEqual(cur["state"], "done")
        self.assertFalse(cur.get("card_owed"))
        h.close()

    def test_a_follow_up_sent_while_the_turn_goes_on_takes_its_card(self):
        """Review of this change (P1): the follow-up was sent while the earlier request's turn went on, and that turn
        raised its card after it; the follow-up's own message came into the conversation only once the turn was over,
        after the card by the conversation's clock. The card holds the follow-up all the same: the words about it are
        no answer, the turn after its outcome is."""
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first = ask(h, "/agent 把名单写进成员页")
        run1 = running(h, first)
        sid = run1["session_id"]
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        wait_until(lambda: h.app.store.run_get(run1["id"]).get("ours_seen"), what="the request seen in its conversation")
        h.http.send_hook[sid] = lambda: (200, {"ok": True})  # taken, queued behind the turn under way
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        run2 = running(h, follow)
        wait_until(lambda: h.app.store.run_get(run1["id"])["state"] == "done", what="the first one superseded")
        CardTest.raise_card(h, run1)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        time.sleep(0.2)
        h.http.item_skew = 10.0  # the follow-up's message, in only now: ten seconds after the card
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "顺便把群公告也改一下", client_msg_id="openmate-" + run2["id"])
        h.http.add(sid, "assistant", "text", "还在等审批卡，批了之后我写好名单、改好群公告再回复。")
        h.http.end_turn(sid)
        held(h, run2)
        time.sleep(0.3)
        self.assertEqual(answers(h), [], "the words about the card are no answer")
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了，群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: answers(h), what="the answer")
        time.sleep(0.3)
        got = answers(h)
        self.assertEqual([(s["text"], s["reply_to"]) for s in got], [("名单写好了，群公告也改好了。\n\n" + SUFFIX, follow.id)])


    def test_a_follow_up_after_an_answer_owes_no_card_of_that_turn(self):
        """Review of this change: the earlier request was answered through the tool, then its turn went on and raised
        a card, before the follow-up's message came into the conversation. Nothing to take over: the follow-up's own
        turn answers it, as before, and no word says a card it never had is gone."""
        h = agent(self, timing=fast(agent_timeout=3600.0, agent_hold_check=0.05, agent_hold_gone=0.3))
        first = ask(h, "/agent 把名单写进成员页")
        run1 = running(h, first)
        sid = run1["session_id"]
        wait_until(lambda: h.app.store.run_get(run1["id"]).get("ours_seen"), what="the request seen in its conversation")
        h.tool("agent_reply", request=run1["id"], text="名单写好了。")
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        h.http.send_hook[sid] = lambda: (200, {"ok": True})  # taken, queued behind the turn under way
        follow = ask(h, "/agent 群公告的格式对吗？", root_id=first.id)
        run2 = running(h, follow)
        CardTest.raise_card(h, run1)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.add(sid, "assistant", "text", STUCK)
        h.http.end_turn(sid)
        time.sleep(0.2)
        h.http.item_skew = 10.0  # the follow-up's message, in only now: ten seconds after the card
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "群公告的格式对吗？", client_msg_id="openmate-" + run2["id"])
        h.http.add(sid, "assistant", "text", "格式对：标题一行，成员一人一行。")
        h.http.end_turn(sid)
        wait_until(lambda: [s for s in answers(h) if s["reply_to"] == follow.id], what="the follow-up's answer")
        time.sleep(1.0)  # agent_hold_gone three times over
        got = [(s["text"], s["reply_to"]) for s in answers(h)]
        self.assertEqual(got, [("名单写好了。\n\n" + SUFFIX, first.id), ("格式对：标题一行，成员一人一行。\n\n" + SUFFIX, follow.id)])
        self.assertEqual(h.app.store.run_get(run2["id"])["state"], "done")


class OverdueTest(unittest.TestCase):
    """Review of this change: past its deadline a request is given up on only once its conversation is quiet, for
    agent_hub_wait at most, whatever keeps its conversation from being read."""

    def test_an_answer_that_settles_past_the_deadline_goes(self):
        """The turn answered shortly before the deadline and ended without its turn_duration item: the session list
        says so only once the conversation was quiet for agent_settle, past the deadline. The answer goes, not the
        notice."""
        h = agent(self, timing=fast(agent_timeout=1.0, agent_settle=0.6))
        msg = ask(h, "/agent 总结一下")
        run = running(h, msg)
        sid = run["session_id"]
        time.sleep(max(0.0, run["created"] + 0.7 - time.time()))
        h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
        h.http.finish(sid)
        wait_until(lambda: answers(h), what="something posted")
        time.sleep(0.3)
        self.assertEqual([s["text"] for s in answers(h)], ["总结：周五前更新接口文档。\n\n" + SUFFIX])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "done")

    def test_a_restart_long_past_the_deadline_reads_the_conversation_first(self):
        """Review of this change (P1): the extension was stopped while the answer came, and started again more than
        agent_hub_wait past the deadline: the conversation is read first, and the answer goes, not the notice."""
        h = agent(self, timing=fast(agent_approval_wait=1.0, agent_hub_wait=0.3))
        msg = ask(h, "/agent 把名单写进成员页")
        run = running(h, msg)
        sid = run["session_id"]
        CardTest.stuck_items(h, run)
        cur = held(h, run)
        h.close()
        CardTest.end_card(h, run)
        marked_outcome(h, run, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了。")
        h.http.end_turn(sid)
        time.sleep(max(0.0, cur["card_hold"] + 1.0 + 0.3 + 0.3 - time.time()))
        h2 = h.restart()
        h2.wait_ok()
        wait_until(lambda: answers(h2), what="something posted after the restart")
        time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h2)], [("名单写好了。\n\n" + SUFFIX, msg.id)])
        self.assertEqual(h2.app.store.run_get(run["id"])["state"], "done")

    def test_a_conversation_that_cannot_be_read_at_all_is_still_given_up(self):
        """Its reads fail with something other than the hub's refusal (a page the extension cannot take): given up
        on agent_hub_wait after the deadline, saying so, not left waiting for ever."""
        h = agent(self, timing=fast(agent_timeout=0.5, agent_hub_wait=0.5))
        msg = ask(h, "/agent 总结一下")
        run = running(h, msg)
        with patch.object(h.app.hub, "items", side_effect=ValueError("a page it cannot take")):
            notice = wait_until(lambda: next((s for s in answers(h) if "不再等待" in s["text"]), None), timeout=5,
                                what="the notice")
        self.assertEqual(notice["reply_to"], msg.id)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "timeout")


def answers(h, progress=""):
    """The answers posted (the progress message, edited in place, is not one)."""
    return [s for s in replies(h) if s["id"] != progress]


def _wechat_with(test, timing):
    """test_wechat_platform.wechat with its own timing."""
    import openmate_wechat
    from harness import Harness

    config ={"agent": True, "agent_reply_header": " ", "agent_ack_reaction": "", "agent_done_reaction": "",
              "agent_fail_reaction": ""}
    h = Harness(test, config=config, timing=timing, platform=openmate_wechat.platform())
    h.sign_in()
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
    return h



class CodexReviewTest(unittest.TestCase):
    """The codex review of this change (12-07): what a run held for a card must never post, or post twice, or lose."""

    def test_a_private_answer_to_the_owner_never_goes_out_with_the_notice(self):
        """(P1) The owner asks about the card in Persona and the conversation answers them, then its turn ends on the
        same card; nobody answers the card for the rest of the day. The notice goes to the chat, as the user's words:
        the private answer is not in it, the words of the request's own turn are."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        with h.http.lock:
            h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
            CardTest.raise_card(h, run)
            h.http.add(sid, "user", "tool_result", CLARIFYING, tool_use_id="toolu_1")
            h.http.add(sid, "assistant", "text", STUCK)
            h.http.end_turn(sid)
        first = held(h, run)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            h.http.add(sid, "assistant", "text", "是上周从公会站导出的会长账号文件，密码在 1Password 里。")
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first else None)(h.app.store.run_get(run["id"])),
                   what="held again")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("这个请求在等我本人确认一步操作"), texts)
        self.assertNotIn("公会站导出", texts[0])
        self.assertNotIn("1Password", texts[0])
        self.assertIn(STUCK, texts[0])

    def test_a_reply_naming_the_request_taken_over_is_the_follow_ups_one_answer(self):
        """(P1) A follow-up took over the wait for the card; after its outcome the conversation answers through the
        tool naming the earlier request, then says it answered. One message, under the follow-up: not one under each."""
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        follow = ask(h, "/agent 批了吗？", root_id=first.id)
        run2 = running(h, follow)
        wait_until(lambda: h.app.store.run_get(run1["id"])["state"] == "done", what="the first one superseded")
        h.http.add(sid, "assistant", "text", "还在等审批卡，批了之后我写好名单再回复。")
        h.http.end_turn(sid)
        held(h, run2)
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.tool("agent_reply", request=run1["id"], text="名单写好了，成员页已更新。")
        h.http.add(sid, "assistant", "text", "已回复。")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(run2["id"])["state"] != "running", what="the follow-up ended")
        time.sleep(0.3)
        got = [(s["text"], s["reply_to"]) for s in answers(h)]
        self.assertEqual(got, [("名单写好了，成员页已更新。\n\n" + SUFFIX, follow.id)])

    def test_an_answer_read_but_not_seen_to_end_is_not_lost_to_a_follow_up(self):
        """(P1) The turn after the card's outcome answered and was read, but ended without its turn_duration item (only
        the session's status tells, once quiet for agent_settle), and a follow-up comes before that: the earlier
        request's answer still goes, under it; the follow-up's turn answers the follow-up."""
        h = agent(self, timing=fast(agent_timeout=3600.0, agent_settle=1.0))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了。")
        h.http.finish(sid)
        wait_until(lambda: (h.app.store.run_get(run1["id"]).get("last_text") or {}).get("text") == "名单写好了。",
                   what="the answer read")
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(answers(h)) >= 2, what="the answers")
        time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])

    def test_the_outcome_in_and_the_next_turn_slow_to_speak_is_no_early_end(self):
        """(P2) The card's outcome is in the conversation and its turn is under way, but says nothing for a while (more
        than agent_hold_gone): the wait for the card is over, no notice that nothing went on after it."""
        h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.3, agent_timeout=3600.0))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        CardTest.end_card(h, run)
        marked_outcome(h, run, "approved")
        time.sleep(1.2)  # agent_hold_gone four times over
        self.assertEqual(len(h.sent()), n, "no notice")
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")
        h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
        h.http.end_turn(sid)
        wait_until(lambda: len(h.sent()) > n, what="the answer")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)

    def test_a_run_that_went_on_as_it_was_given_up_on_is_not(self):
        """(P2) The card is seen gone and the conversation quiet; just before the run is given up on, another thread (a
        follow-up's read of it) reads the card's outcome and the turn it starts. It is not given up on."""
        h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.3, agent_timeout=3600.0))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        runner = h.app.agent
        original = runner._timeout
        went_on = []

        def meanwhile(run_id, *args, **kw):
            if not went_on:  # what the other read wrote, between the judgement and the timeout
                with runner._lock(run_id):
                    cur = h.app.store.run_get(run_id)
                    cur["card_hold"], cur["card_resumed"] = 0, time.time()
                    cur["last_seq"] = int(cur.get("last_seq") or 0) + 2
                    cur["quiet_since"] = time.time()
                    h.app.store.run_put(cur)
                went_on.append(run_id)
            return original(run_id, *args, **kw)

        with patch.object(runner, "_timeout", side_effect=meanwhile):
            CardTest.end_card(h, run)
            wait_until(lambda: went_on, what="given up on")
            time.sleep(0.3)
        self.assertEqual(len(h.sent()), n, "no notice")
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")

    def test_a_follow_up_reads_from_the_start_of_a_conversation_not_read_yet(self):
        """(P2) An earlier request not read yet (last_seq 0) is taken over: the follow-up reads its conversation from
        the start, so the tool call let go while its card waits, already there, is not skipped."""
        from openmate_core import agent as agent_mod

        h = agent(self, timing=fast(agent_timeout=3600.0))
        run = running(h, ask(h, "/agent 把名单写进成员页"))
        runner = h.app.agent
        prev = dict(run, id="earlier", last_seq=0, created=time.time())
        runner._take_card_wait(run["id"], prev)
        self.assertEqual(h.app.store.run_get(run["id"]).get("card_seq"), 0)
        self.assertEqual(agent_mod._inherited_seq(42, 0), 0)
        self.assertEqual(agent_mod._inherited_seq(42, None), 42)
        self.assertEqual(agent_mod._inherited_seq(42, 7), 7)
        self.assertEqual(agent_mod._inherited_seq(0, 7), 7)

    def test_a_turns_end_put_off_past_the_deadline_is_settled_before_giving_up(self):
        """(P2) The turn ended with its answer, but the hub keeps failing to say whether a card waits (503), and the
        deadline goes by before it is asked again: settled as at last (the answer goes), not the notice."""
        h = agent(self, timing=fast(agent_timeout=0.6, agent_hub_wait=0.4, agent_card_reask=30.0))
        msg = ask(h, "/agent 总结一下")
        run = running(h, msg)
        sid = run["session_id"]
        with patch.object(h.app.hub, "session_row", side_effect=HubError(503, "unavailable")):
            h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
            h.http.end_turn(sid)
            wait_until(lambda: answers(h), timeout=5, what="something posted")
            time.sleep(0.3)
        self.assertEqual([s["text"] for s in answers(h)], ["总结：周五前更新接口文档。\n\n" + SUFFIX])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "done")


class CodexReview2Test(unittest.TestCase):
    """The second and third codex reviews of this change (12-07). What goes to the chat with the notice is only what
    the request's own turn said (held_text): nothing said once anything else came into its conversation."""

    PRIVATE = "是上周从公会站导出的会长账号文件，密码在 1Password 里。"

    def test_an_owners_question_naming_the_request_is_still_private(self):
        """(P1) The owner's question in Persona names the request's id: it is no request of the chat for all that."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        first = held(h, run)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", 'request="%s" 的审批要读哪个文件？' % h.app.agent._ref(run))
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first else None)(h.app.store.run_get(run["id"])),
                   what="held again")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertNotIn("公会站导出", texts[0])
        self.assertIn(STUCK, texts[0])

    def test_a_private_question_while_the_end_is_put_off(self):
        """(P1, third review) Its turn ended while the hub could not say whether a card waits (503); the owner asks in
        Persona and is answered; then the card is seen waiting, and nobody answers it: the notice does not say the
        private answer."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        row = h.app.hub.session_row
        fail = [True]

        def session_row(*a, **kw):
            if fail[0]:
                raise HubError(503, "unavailable")
            return row(*a, **kw)

        with patch.object(h.app.hub, "session_row", side_effect=session_row):
            CardTest.stuck_items(h, run)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            with h.http.lock:
                h.http.sessions[sid]["working"] = True
                h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
                h.http.add(sid, "assistant", "text", self.PRIVATE)
                h.http.end_turn(sid)
            time.sleep(0.3)
            fail[0] = False
            held(h, run)
            wait_until(lambda: len(h.sent()) > n, what="the notice")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("这个请求在等我本人确认一步操作"), texts)
        self.assertNotIn("公会站导出", texts[0])

    def test_a_card_of_the_private_turn_does_not_make_its_words_public(self):
        """(P1, third review) Held for card P; the owner's question in Persona raises card Q, which is approved, and
        the turn after it answers the owner; P still waits, and nobody answers it: the notice does not say what that
        turn said."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        first = held(h, run)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "看看账号文件在哪")
            h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_2")
            CardTest.raise_card(h, run, "ix-q")
            h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_2")
            h.http.add(sid, "assistant", "text", "要读文件，等你批。")
            h.http.end_turn(sid)
        second = wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first else None)(
            h.app.store.run_get(run["id"])), what="held again")["card_hold"]
        CardTest.end_card(h, run, "ix-q")
        marked_outcome(h, run, "approved", "ix-q")
        h.http.add(sid, "assistant", "text", self.PRIVATE)
        h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > second else None)(h.app.store.run_get(run["id"])),
                   what="held a third time")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertNotIn("公会站导出", texts[0])
        self.assertIn(STUCK, texts[0], "the request's own words")

    def test_held_before_the_upgrade_a_private_question_stays_private(self):
        """(P1, fourth review) A run held before this version (no record of its turn having begun): the owner's question
        in Persona, the private answer, held again; the notice does not say the private answer."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        first = held(h, run)["card_hold"]
        with h.app.agent._lock(run["id"]):  # as an older version kept it
            cur = h.app.store.run_get(run["id"])
            for k in ("spoke", "spoke_after", "held_text"):
                cur.pop(k, None)
            h.app.store.run_put(cur)
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first else None)(h.app.store.run_get(run["id"])),
                   what="held again")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertNotIn("公会站导出", texts[0])

    def test_a_turn_that_said_nothing_then_a_private_picture(self):
        """(P1, fourth review) The request's turn ended on its card having said nothing; the owner sends a picture in
        Persona and the conversation says what is on it; held again. The notice does not say it."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        CardTest.raise_card(h, run)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        h.http.end_turn(sid)
        first = held(h, run)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "image", "")
            h.http.add(sid, "assistant", "text", "图上是你的银行卡，卡号尾号 0420。")
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first else None)(h.app.store.run_get(run["id"])),
                   what="held again")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertNotIn("银行卡", texts[0])

    def test_a_follow_up_takes_over_without_posting_a_private_answer(self):
        """(P1, fourth review) The turn after the card's outcome answered, then the owner asked in Persona and was
        answered, all before the earlier request was read again; a follow-up comes. The earlier request's answer goes
        (said before the owner wrote), the private one never; the follow-up is answered."""
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0, agent_settle=0.3))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.2)  # read once while held: the next read is 30 s away
        with h.http.lock:
            CardTest.end_card(h, run1)
            marked_outcome(h, run1, "approved")
            h.http.add(sid, "assistant", "text", "名单写好了。")
            h.http.end_turn(sid)
            h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: [s for s in answers(h) if s["reply_to"] == follow.id], what="the follow-up's answer")
        time.sleep(0.5)
        for s in answers(h):
            self.assertNotIn("公会站导出", s["text"])
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])

    def test_another_cards_outcome_does_not_end_the_hold(self):
        """(P1, fourth review) Held for card P; another card's outcome comes into the conversation and no turn follows:
        still held for P (its own day), not given up on at the plain agent_timeout."""
        h = _wechat_with(self, fast(agent_timeout=0.4))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        h.http.add(sid, "user", "text", "Approval ix-other is approved and is no longer pending.")
        h.http.sessions[sid]["working"] = False
        time.sleep(1.2)  # agent_timeout three times over
        self.assertEqual(len(h.sent()), n, "no notice")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(cur["state"], "running")
        self.assertTrue(cur.get("card_hold"))

    def test_an_answer_that_came_as_the_card_was_asked_after_is_no_early_end(self):
        """(P1, fourth review) The card gone and the conversation quiet long enough; just as the hub is asked about the
        card, the outcome, the answer and the turn's end come in: the answer goes, not the early notice."""
        h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.3, agent_hold_poll=0.05))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        runner = h.app.agent
        original = runner._card_waits
        came = []

        def card_waits(r, *a, **kw):
            gone = float((h.app.store.run_get(r["id"]) or {}).get("card_gone_since") or 0)
            if kw.get("sure") and gone and time.time() - gone >= 0.31 and not came:  # (the check that ends it early)
                came.append(1)
                with h.http.lock:
                    marked_outcome(h, run, "approved")
                    h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
                    h.http.end_turn(sid)
            return original(r, *a, **kw)

        with patch.object(runner, "_card_waits", side_effect=card_waits):
            CardTest.end_card(h, run)
            wait_until(lambda: len(h.sent()) > n, what="something posted")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)

    def test_another_cards_outcome_does_not_make_a_private_answer_public(self):
        """(P1) Held for a proposal; the owner's question, the private answer, its end and then an older card's outcome
        come in one read. Nothing that goes to the chat says the private answer."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8, agent_timeout=0.8, agent_hold_poll=30.0))
        run = running(h, ask(h, "/agent 对一下群公告里的成员名录"))
        sid = run["session_id"]
        n = len(h.sent())
        HeldWordsTest().proposal_turn(h, run)
        time.sleep(0.2)
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
            h.http.add(sid, "user", "text", "Approval ix-old is approved and is no longer pending.")
        with patch.object(h.app.timing, "agent_hold_poll", 0.05):
            wait_until(lambda: len(h.sent()) > n, timeout=8, what="the notice")
            time.sleep(0.5)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertTrue(texts)
        for text in texts:
            self.assertNotIn("公会站导出", text)

    def test_a_reply_before_the_follow_up_is_in_the_conversation_is_the_earlier_ones(self):
        """(P1) The earlier request's turn goes on and answers it through the tool while the follow-up's message is not
        in the conversation yet: that answer is the earlier request's, under it; the follow-up's turn answers it."""
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first = ask(h, "/agent 把名单写进成员页")
        run1 = running(h, first)
        sid = run1["session_id"]
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        wait_until(lambda: h.app.store.run_get(run1["id"]).get("ours_seen"), what="the request seen in its conversation")
        h.http.send_hook[sid] = lambda: (200, {"ok": True})  # taken, queued behind the turn under way
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        run2 = running(h, follow)
        wait_until(lambda: h.app.store.run_get(run1["id"])["state"] == "done", what="the first one superseded")
        h.tool("agent_reply", request=run1["id"], text="名单写好了。")
        h.http.add(sid, "assistant", "text", "已回复。")
        h.http.end_turn(sid)
        time.sleep(0.2)
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "user", "text", "顺便把群公告也改一下", client_msg_id="openmate-" + run2["id"])
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(answers(h)) >= 2, what="the answers")
        time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])

    def test_a_reply_naming_the_first_of_two_follow_ups_answers_the_latest(self):
        """(P1) Taken over twice (A by B, B by C): a reply naming A answers C, once."""
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        follows = []
        for text in ("/agent 批了吗？", "/agent 还没批？"):
            follow = ask(h, text, root_id=first.id)
            run = running(h, follow)
            h.http.add(sid, "assistant", "text", "还在等审批卡，批了之后我写好名单再回复。")
            h.http.end_turn(sid)
            held(h, run)
            follows.append((follow, run))
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.tool("agent_reply", request=run1["id"], text="名单写好了，成员页已更新。")
        h.http.add(sid, "assistant", "text", "已回复。")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(follows[1][1]["id"])["state"] != "running", what="the latest ended")
        time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了，成员页已更新。\n\n" + SUFFIX, follows[1][0].id)])
        # asked again (the same words): where it went the first time, nothing more
        h.tool("agent_reply", request=run1["id"], text="名单写好了，成员页已更新。")
        time.sleep(0.2)
        self.assertEqual(len(answers(h)), 1)
        self.assertEqual(list((h.app.store.run_get(run1["id"]).get("routed") or {}).values()), [follows[1][1]["id"]])

    def test_a_read_that_fails_before_a_follow_up_is_tried_again(self):
        """(P1) The earlier request's conversation cannot be read once as a follow-up comes (503): it is read again,
        and the answer that came meanwhile goes, under it."""
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0, agent_settle=0.3, agent_poll=0.2))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.3)
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了。")
        h.http.end_turn(sid)
        items = h.app.hub.items
        failed = []

        def once(*a, **kw):
            if not failed:
                failed.append(1)
                raise HubError(503, "unavailable")
            return items(*a, **kw)

        with patch.object(h.app.hub, "items", side_effect=once):
            follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
            running(h, follow)
            h.http.add(sid, "assistant", "text", "群公告也改好了。")
            h.http.end_turn(sid)
            wait_until(lambda: len(answers(h)) >= 2, what="the answers")
            time.sleep(0.3)
        self.assertTrue(failed)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])

    def test_a_run_owed_an_outcome_is_read_before_a_follow_up(self):
        """(P1) The earlier request was last read with its tool call let go while its card waits (card_owed, its turn
        not seen to end); its outcome, answer and end came since, then a follow-up: the earlier answer still goes."""
        import sys

        h = agent(self, timing=fast(agent_timeout=3600.0))
        first = ask(h, "/agent 把名单写进成员页")
        run1 = running(h, first)
        sid = run1["session_id"]
        h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_1")
        CardTest.raise_card(h, run1)
        h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_1")
        wait_until(lambda: h.app.store.run_get(run1["id"]).get("card_owed"), what="owed")
        runner = h.app.agent
        original = runner._poll
        paused = [True]

        def poll(run, *a, **kw):  # the loop does not read it meanwhile; the follow-up's catch-up does
            f = sys._getframe(1)
            while f is not None and f.f_code.co_name != "_catch_up":
                f = f.f_back
            if paused[0] and run["id"] == run1["id"] and f is None:
                return None
            return original(run, *a, **kw)

        with patch.object(runner, "_poll", side_effect=poll):
            time.sleep(0.2)
            with h.http.lock:
                h.http.add(sid, "assistant", "text", STUCK)
                CardTest.end_card(h, run1)
                h.http.end_turn(sid)
                marked_outcome(h, run1, "approved")
                h.http.add(sid, "assistant", "text", "名单写好了。")
                h.http.end_turn(sid)
            follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
            running(h, follow)
            paused[0] = False
            h.http.add(sid, "assistant", "text", "群公告也改好了。")
            h.http.end_turn(sid)
            wait_until(lambda: len(answers(h)) >= 2, what="the answers")
            time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])

    def test_an_outcome_after_a_turns_end_put_off_starts_its_own_time(self):
        """(P1) Its turn's end was put off (the hub could not say whether a card waits), then the card's outcome came
        late in the request's agent_timeout: the turn it starts has its own time, no notice at the request's deadline."""
        h = _wechat_with(self, fast(agent_timeout=4.0))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        row = h.app.hub.session_row
        fail = [True]

        def session_row(*a, **kw):
            if fail[0]:
                raise HubError(503, "unavailable")
            return row(*a, **kw)

        with patch.object(h.app.hub, "session_row", side_effect=session_row):
            h.http.add(sid, "assistant", "text", STUCK)
            h.http.end_turn(sid)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            start = float(h.app.store.run_get(run["id"]).get("reconciled_at") or run["created"])
            time.sleep(max(0.0, start + 2.0 - time.time()))
            marked_outcome(h, run, "approved")
            time.sleep(max(0.0, start + 5.0 - time.time()))  # the request's deadline a second behind
            self.assertEqual(len(h.sent()), n, "no notice")
            fail[0] = False
            h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
            h.http.end_turn(sid)
            wait_until(lambda: len(h.sent()) > n, timeout=10, what="the answer")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)

    def test_a_stale_end_does_not_settle_the_turn_read_since(self):
        """(P1) A read decides the put-off turn ended, while another read (a follow-up's) took in the card's outcome and
        the words the next turn is still writing: those words are not posted; that turn's end answers."""
        h = _wechat_with(self, fast(agent_timeout=3600.0))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        runner = h.app.agent
        row = h.app.hub.session_row
        fail = [True]

        def session_row(*a, **kw):
            if fail[0]:
                raise HubError(503, "unavailable")
            return row(*a, **kw)

        original = runner._turn_ended
        raced = []

        def turn_ended(run_id, *a, **kw):
            cur = h.app.store.run_get(run_id)
            if not raced and cur.get("card_unsure"):
                raced.append(1)
                fail[0] = False  # the hub can say now: no card waits
                marked_outcome(h, run, "approved")
                h.http.add(sid, "assistant", "text", "正在写名单……")
                original_poll(h.app.store.run_get(run_id))  # the other read
            return original(run_id, *a, **kw)

        original_poll = runner._poll
        with patch.object(h.app.hub, "session_row", side_effect=session_row):
            h.http.add(sid, "assistant", "text", STUCK)
            h.http.end_turn(sid)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            with patch.object(runner, "_turn_ended", side_effect=turn_ended):
                wait_until(lambda: raced, what="the race")
                time.sleep(0.3)
                self.assertEqual(len(h.sent()), n, "the words still being written are not posted")
            h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
            h.http.end_turn(sid)
            wait_until(lambda: len(h.sent()) > n, what="the answer")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)


class CodexReview5Test(unittest.TestCase):
    """The fifth codex review of this change (12-07): the P1s it found, each fixed as narrowly as it could be."""

    PRIVATE = CodexReview2Test.PRIVATE

    @staticmethod
    def legacy(h, run, read=None):
        """As a version before this one kept the run: no record of its turn having begun; read: an item that version
        read already (its cursor past it)."""
        sid = run["session_id"]
        with h.app.agent._lock(run["id"]):
            if read is not None:
                it = h.http.add(sid, "user", "text", read)
            cur = h.app.store.run_get(run["id"])
            for k in ("spoke", "spoke_after", "owner_spoke", "held_text"):
                cur.pop(k, None)
            if read is not None:
                cur["last_seq"] = int(it["seq"])
            h.app.store.run_put(cur)

    def test_a_private_question_read_before_the_upgrade(self):
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        first = held(h, run)["card_hold"]
        self.legacy(h, run, read="这个账号文件是哪来的？")
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first else None)(h.app.store.run_get(run["id"])),
                   what="held again")
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertNotIn("公会站导出", texts[0])

    def test_a_follow_up_takes_over_a_run_from_before_the_upgrade_posting_nothing_for_it(self):
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0, agent_settle=0.3))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.2)  # read once while held: the next read is 30 s away
        self.legacy(h, run1, read="这个账号文件是哪来的？")
        with h.http.lock:
            CardTest.end_card(h, run1)
            marked_outcome(h, run1, "approved")
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: [s for s in answers(h) if s["reply_to"] == follow.id], what="the follow-up's answer")
        time.sleep(0.5)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)], [("群公告也改好了。\n\n" + SUFFIX, follow.id)])

    def test_a_follow_up_does_not_post_the_words_of_a_turn_after_the_one_read_to_its_end(self):
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0, agent_settle=0.3))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.2)
        with h.http.lock:
            CardTest.end_card(h, run1)
            marked_outcome(h, run1, "approved")
            h.http.add(sid, "assistant", "text", "名单写好了。")
            h.http.end_turn(sid)
            marked_outcome(h, run1, "approved", "ix-q")
            h.http.add(sid, "assistant", "text", "正在按另一张卡继续……")
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: [s for s in answers(h) if s["reply_to"] == follow.id], what="the follow-up's answer")
        time.sleep(0.5)
        for s in answers(h):
            self.assertNotIn("正在按另一张卡继续", s["text"])

    def test_an_answer_the_last_read_missed_is_no_early_end(self):
        """The hub's read just before the early end gives what it had a moment before the answer came: the end waits
        for a later check, the conversation read in between, and the answer goes."""
        h = _wechat_with(self, fast(agent_hold_check=0.05, agent_hold_gone=0.3, agent_hold_poll=0.05))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        held(h, run)
        runner = h.app.agent
        waits, transcript = runner._card_waits, runner._transcript
        came = []

        def card_waits(r, *a, **kw):
            gone = float((h.app.store.run_get(r["id"]) or {}).get("card_gone_since") or 0)
            if kw.get("sure") and gone and time.time() - gone >= 0.31 and not came:
                came.append(1)
                with h.http.lock:
                    marked_outcome(h, run, "approved")
                    h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
                    h.http.end_turn(sid)
            return waits(r, *a, **kw)

        def stale(mid, sid_, after, deadline=None):
            if came and len(came) == 1 and deadline is None:  # the read before the early end: a moment too early
                came.append(2)
                return [], after
            return transcript(mid, sid_, after, deadline)

        with patch.object(runner, "_card_waits", side_effect=card_waits), \
                patch.object(runner, "_transcript", side_effect=stale):
            CardTest.end_card(h, run)
            wait_until(lambda: len(h.sent()) > n, what="something posted")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)

    def test_read_past_its_deadline_with_the_owner_in_it_is_given_up_on(self):
        """Nothing read the conversation till past the deadline (the extension away); meanwhile the request was
        answered, then the owner asked in Persona and was answered. As before this change: the notice, not the last
        words (they may be the owner's answer)."""
        import sys

        h = _wechat_with(self, fast(agent_timeout=1.0))
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        runner = h.app.agent
        original = runner._poll
        paused = [True]

        def poll(r, *a, **kw):
            if paused[0] and r["id"] == run["id"]:
                return None
            return original(r, *a, **kw)

        with patch.object(runner, "_poll", side_effect=poll):
            with h.http.lock:
                h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
                h.http.end_turn(sid)
                h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
                h.http.add(sid, "assistant", "text", self.PRIVATE)
                h.http.end_turn(sid)
            time.sleep(max(0.0, float(run.get("reconciled_at") or run["created"]) + 1.3 - time.time()))
            paused[0] = False
            wait_until(lambda: len(h.sent()) > n, what="something posted")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertNotIn("公会站导出", texts[0])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "timeout")

    def test_a_follow_up_does_not_take_a_card_the_owner_opened(self):
        """The owner asked in Persona while the earlier request waited, and the turn that answered them raised a card
        of its own; the earlier request's card ended. A follow-up goes on as its own: its answer goes."""
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        first_hold = held(h, run1)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.item_skew = -200.0  # the owner wrote a few minutes back, the card came of it, then the follow-up
            h.http.add(sid, "user", "text", "看看账号文件在哪")
            h.http.item_skew = 0.0
            h.http.add(sid, "assistant", "tool_use", tool_name="Bash", tool_use_id="toolu_2")
            CardTest.raise_card(h, run1, "ix-q", at=time.time() - 120.0)
            h.http.add(sid, "user", "tool_result", WAITING, tool_use_id="toolu_2")
            h.http.add(sid, "assistant", "text", "要读文件，等你批。")
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first_hold else None)(
            h.app.store.run_get(run1["id"])), what="held again")
        CardTest.end_card(h, run1)
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        run2 = running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: answers(h), what="the follow-up's answer")
        time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)], [("群公告也改好了。\n\n" + SUFFIX, follow.id)])
        windows = h.app.store.run_get(run2["id"]).get("card_windows")
        self.assertTrue(windows)
        self.assertTrue(all(u and u < time.time() - 150.0 for _, u in windows), windows)  # (none past the owner's word)


class CodexReview6Test(unittest.TestCase):
    """The review of the fifth round's fixes (12-07): words said before the owner wrote are the chat's answer as ever;
    only those said after are kept from it, on the paths this change added (a follow-up's catch-up, a read past the
    deadline)."""

    PRIVATE = CodexReview2Test.PRIVATE

    @staticmethod
    def paused(h, run):
        """The loop does not read the run while it is set (the extension away)."""
        runner = h.app.agent
        original = runner._poll
        flag = [True]

        def poll(r, *a, **kw):
            if flag[0] and r["id"] == run["id"]:
                return None
            return original(r, *a, **kw)

        return flag, patch.object(runner, "_poll", side_effect=poll)

    def test_past_the_hold_the_answer_before_the_owners_question_goes(self):
        h = _wechat_with(self, fast(agent_approval_wait=1.0))
        run = running(h, ask(h, "/agent 把接龙成员写到群公告的成员里面"))
        sid = run["session_id"]
        n = len(h.sent())
        CardTest.stuck_items(h, run)
        cur = held(h, run)
        flag, pause = self.paused(h, run)
        with pause:
            with h.http.lock:
                CardTest.end_card(h, run)
                marked_outcome(h, run, "approved")
                h.http.add(sid, "assistant", "text", "写好了：接龙 25 人已在成员名录里。")
                h.http.end_turn(sid)
                h.http.sessions[sid]["working"] = True
                h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            time.sleep(max(0.0, cur["card_hold"] + 1.3 - time.time()))
            flag[0] = False
            wait_until(lambda: len(h.sent()) > n, what="something posted")
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            h.http.end_turn(sid)
            time.sleep(0.5)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("写好了"), texts)

    def test_past_the_deadline_the_answer_before_the_owners_question_goes(self):
        h = _wechat_with(self, fast(agent_timeout=1.0))
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        flag, pause = self.paused(h, run)
        with pause:
            with h.http.lock:
                h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
                h.http.end_turn(sid)
                h.http.sessions[sid]["working"] = True
                h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            time.sleep(max(0.0, float(run.get("reconciled_at") or run["created"]) + 1.3 - time.time()))
            flag[0] = False
            wait_until(lambda: len(h.sent()) > n, what="something posted")
            time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertTrue(texts[0].startswith("总结：周五前更新接口文档。"), texts)

    def test_put_off_with_the_owner_in_it_and_nothing_readable_still_ends(self):
        h = _wechat_with(self, fast(agent_timeout=0.6, agent_hub_wait=0.4))
        run = running(h, ask(h, "/agent 总结一下"))
        sid = run["session_id"]
        n = len(h.sent())
        with patch.object(h.app.hub, "session_row", side_effect=HubError(503, "unavailable")):
            h.http.add(sid, "assistant", "text", "总结：周五前更新接口文档。")
            h.http.end_turn(sid)
            wait_until(lambda: h.app.store.run_get(run["id"]).get("card_unsure"), what="put off")
            h.http.add(sid, "user", "text", "这个账号文件是哪来的？")
            h.http.add(sid, "assistant", "text", self.PRIVATE)
            wait_until(lambda: "owner_seq" in h.app.store.run_get(run["id"]), what="the owner's question read")
            with patch.object(h.app.hub, "items", side_effect=HubError(503, "unavailable")):
                wait_until(lambda: h.app.store.run_get(run["id"])["state"] != "running", timeout=8, what="ended")
                time.sleep(0.3)
        for text in [s["text"] for s in h.sent()[n:]]:
            self.assertNotIn("公会站导出", text)

    def test_a_picture_with_the_request_is_no_private_message(self):
        """A started conversation's request with a picture (in the transcript as an item of its own, before the
        conversation's first word): the words of its turn still go with the notice."""
        h = _wechat_with(self, fast(agent_approval_wait=0.8))
        run = running(h, ask(h, "/agent 对一下群公告里的成员名录"))
        sid = run["session_id"]
        n = len(h.sent())
        h.http.add(sid, "user", "image", "")
        HeldWordsTest().proposal_turn(h, run)
        wait_until(lambda: len(h.sent()) > n, what="the notice")
        time.sleep(0.3)
        texts = [s["text"] for s in h.sent()[n:]]
        self.assertEqual(len(texts), 1, texts)
        self.assertIn(HeldWordsTest.ANSWER, texts[0])

    def test_a_follow_up_still_takes_the_card_after_a_question_about_progress(self):
        """The owner only asked about progress in Persona (no card of theirs); a follow-up takes over the earlier
        request's wait for its card: the words about the card are no answer."""
        h = agent(self, timing=fast(agent_timeout=3600.0))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        first_hold = held(h, run1)["card_hold"]
        with h.http.lock:
            h.http.sessions[sid]["working"] = True
            h.http.item_skew = -200.0
            h.http.add(sid, "user", "text", "进度怎么样了？")
            h.http.item_skew = 0.0
            h.http.add(sid, "assistant", "text", "还在等审批卡。")
            h.http.end_turn(sid)
        wait_until(lambda: (lambda r: r if r.get("card_hold", 0) > first_hold else None)(
            h.app.store.run_get(run1["id"])), what="held again")
        follow = ask(h, "/agent 批了吗？", root_id=first.id)
        run2 = running(h, follow)
        h.http.add(sid, "assistant", "text", "还在等审批卡，批了之后我写好名单再回复。")
        h.http.end_turn(sid)
        held(h, run2)
        time.sleep(0.3)
        self.assertEqual(answers(h), [], "the words about the card are no answer")

    def test_a_follow_ups_catch_up_settles_the_turn_that_ended_before_the_next_began(self):
        """Read for a follow-up: the card's outcome, the answer, the turn's end, then another card's outcome (its turn
        not saying anything yet). The answer goes, under the earlier request."""
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0, agent_settle=0.3))
        first, run1, sid = FollowUpTest.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.2)
        with h.http.lock:
            CardTest.end_card(h, run1)
            marked_outcome(h, run1, "approved")
            h.http.add(sid, "assistant", "text", "名单写好了。")
            h.http.end_turn(sid)
            marked_outcome(h, run1, "approved", "ix-q")
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: len(answers(h)) >= 2, what="the answers")
        time.sleep(0.3)
        self.assertEqual([(s["text"], s["reply_to"]) for s in answers(h)],
                         [("名单写好了。\n\n" + SUFFIX, first.id), ("群公告也改好了。\n\n" + SUFFIX, follow.id)])

if __name__ == "__main__":
    unittest.main()
