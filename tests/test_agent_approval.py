"""/agent and a card that waits for the owner. A command Persona holds for the owner's approval keeps the tool call
waiting a while; unanswered by then, the call gets a non-final result that ends the turn, the card stays waiting, and
its outcome (approved, denied, expired) comes as a later message that starts the next turn. The turn that ended on the
card has no answer in its last words: nothing is posted and the one reply stays free (on WeChat, which answers once),
and the turn after the outcome answers as usual, a picture with it too."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import os
import shutil
import tempfile
import time
import unittest

from harness import fast, stamp, wait_until
from test_agent import SUFFIX, agent, ask, replies, running
from test_wechat_platform import wechat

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
        CardTest.end_card(h, run)
        gone = time.monotonic()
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

    def test_an_outcome_before_the_follow_up_is_owed_no_more(self):
        """The card's outcome came after the earlier request was last read and before the follow-up: the follow-up's
        turn answers as usual."""
        h = agent(self, timing=fast(agent_hold_poll=30.0, agent_timeout=3600.0))
        first, run1, sid = self.asked_long_ago(h, "/agent 把名单写进成员页")
        time.sleep(0.2)  # read once while held: the next read is 30 s away
        CardTest.end_card(h, run1)
        marked_outcome(h, run1, "approved")
        h.http.add(sid, "assistant", "text", "名单写好了。")
        h.http.end_turn(sid)
        follow = ask(h, "/agent 顺便把群公告也改一下", root_id=first.id)
        run2 = running(h, follow)
        h.http.add(sid, "assistant", "text", "群公告也改好了。")
        h.http.end_turn(sid)
        wait_until(lambda: answers(h), what="the answer")
        time.sleep(0.3)
        self.assertEqual([s["text"] for s in answers(h)], ["群公告也改好了。\n\n" + SUFFIX])
        cur = h.app.store.run_get(run2["id"])
        self.assertEqual(cur["state"], "done")
        self.assertFalse(cur.get("card_owed"))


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


if __name__ == "__main__":
    unittest.main()
