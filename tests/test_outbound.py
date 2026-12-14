"""Persona's outbound sends (outbound.py, capability outbound_send): prepare answers an "as yourself" option and
never sends; send goes out only as the option's account, once per request_key, with an honest outcome; WeChat, which
does not declare the capability, is as it was."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import sys
import time
import unittest

from harness import CID, ROOT, Harness, HubSideError, wait_until

sys.path.insert(0, os.path.join(ROOT, "extensions", "openmate-wechat"))
import openmate_wechat  # noqa: E402

TEAM, TEAM_OC = "chat_example_team", "oc_0a1b2c3d4e5f60718293a4b5c6d7e8f9"
DM_A, DM_A_OC = "chat_example_dm_a", "oc_ffeeddccbbaa99887766554433221100"
ME = "user_example_me"
OPTION = "user:" + ME
MEMBERS = [{"id": "user_example_a", "name": "示例同事甲", "real_name": "示例同事甲", "kind": "user"},
           {"id": "user_example_b", "name": "示例同事乙", "real_name": "示例同事乙", "kind": "user"},
           {"id": ME, "name": "示例用户", "real_name": "示例用户", "kind": "user"}]


def signed(test, **kw) -> Harness:
    h = Harness(test, **kw)
    with h.world.lock:
        h.world.chats[TEAM].open_id = TEAM_OC  # the service says each chat's open-platform id with the chat
        h.world.chats[DM_A].open_id = DM_A_OC
        h.world.members[TEAM] = [dict(m) for m in MEMBERS]
    h.sign_in()
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
    wait_until(lambda: h.app.store.chat_of_open_id(TEAM_OC) == TEAM, what="open ids kept")
    return h


def prepare(h: Harness, **p) -> dict:
    p.setdefault("channel", "lark")
    p.setdefault("text", "周会改到四点")
    return h.c("outbound.prepare", **p)


def send(h: Harness, **p) -> dict:
    p.setdefault("channel", "lark")
    p.setdefault("text", "周会改到四点")
    p.setdefault("option_key", OPTION)
    p.setdefault("request_key", "req-1")
    return h.c("outbound.send", **p)


class AutoAnswerTest(unittest.TestCase):
    """Persona's outbound send quoting an automatic reply's request: one answer to that @, whichever way (r17 #2)."""

    def setUp(self):
        from test_agent import running

        self.h = h = signed(self, config={"agent": True})
        h.app.store.autoreply_set(TEAM, True)
        self.msg = h.world.push(TEAM, "user_example_b", "@示例用户 能承诺周五上线吗？", at_me=True)
        self.run = running(h, self.msg)

    def answers(self):
        return [x for x in self.h.sent() if x["chat"] == TEAM and (
            x["reply_to"] == self.msg.id or "周五" in x["text"])]

    def test_after_the_runs_own_answer_an_outbound_reply_to_it_is_refused_and_others_go(self):
        h = self.h
        h.tool("agent_reply", request=self.run["id"], text="周五可以上线。")
        out = send(h, target=TEAM_OC, reply_to=self.msg.id, text="周五没问题。", request_key="req-quote")
        self.assertEqual(out["outcome"], "refused", out)
        self.assertEqual(len(self.answers()), 1)
        other = h.world.history[TEAM][-3]
        for key, extra in (("req-plain", {}), ("req-other", {"reply_to": other.id})):  # not that @: as before
            self.assertEqual(send(h, target=TEAM_OC, text="周会改到四点", request_key=key, **extra)["outcome"], "sent")

    def test_an_outbound_reply_takes_the_answer_from_the_run_and_a_draft(self):
        h = self.h
        args = {"chat": TEAM, "reply_to": self.msg.id, "text": "周五可以上线。"}
        h.c("actions.describe", name=CID + "_send", args=args)  # a draft waiting for its card
        self.assertEqual(send(h, target=TEAM_OC, reply_to=self.msg.id, text="周五没问题。")["outcome"], "sent")
        with self.assertRaisesRegex(HubSideError, "已经批准发出"):
            h.tool("agent_reply", request=self.run["id"], text="周五可以上线。")
        with self.assertRaisesRegex(HubSideError, "已经批准发出"):
            h.c("actions.do", name=CID + "_send", request_id="card-1", args=args)
        self.assertEqual(len(self.answers()), 1)


class GuestAutoAnswerTest(unittest.TestCase):
    def test_a_guests_at_answered_by_an_outbound_send_gets_no_direct_reply(self):
        from test_agent import running

        h = signed(self, config={"agent": True, "auto_reply_full": False})
        h.app.store.autoreply_set(TEAM, True)
        msg = h.world.push(TEAM, "user_example_b", "@示例用户 能承诺周五上线吗？", at_me=True)
        run = running(h, msg)
        self.assertTrue(run.get("guest"))
        self.assertEqual(send(h, target=TEAM_OC, reply_to=msg.id, text="周五没问题。")["outcome"], "sent")
        with self.assertRaisesRegex(HubSideError, "已经批准发出"):
            h.tool("agent_reply", request=run["id"], text="周五可以上线。")
        self.assertEqual(len([x for x in h.sent() if x["chat"] == TEAM and "周五" in x["text"]]), 1)

    def test_an_outbound_send_that_surely_failed_leaves_the_at_as_it_was(self):
        from test_agent import running

        h = signed(self, config={"agent": True})
        h.app.store.autoreply_set(TEAM, True)
        msg = h.world.push(TEAM, "user_example_b", "@示例用户 能承诺周五上线吗？", at_me=True)
        run = running(h, msg)
        h.world.send_fail = "rejected"
        self.assertEqual(send(h, target=TEAM_OC, reply_to=msg.id, text="周五没问题。")["outcome"], "refused")
        self.assertIsNone(h.app.store.answer_holder(TEAM, msg.id), "nobody held it before: nobody holds it now")
        h.tool("agent_reply", request=run["id"], text="周五可以上线。")
        self.assertEqual(len([x for x in h.sent() if x["chat"] == TEAM and "周五" in x["text"]]), 1)


class PrepareTest(unittest.TestCase):
    def setUp(self):
        self.h = signed(self)

    def test_a_chat_by_its_open_id_gets_the_as_yourself_option_and_nothing_is_sent(self):
        res = prepare(self.h, target=TEAM_OC)
        self.assertTrue(res["supported"])
        (opt,) = res["options"]
        self.assertEqual(opt["option_key"], OPTION)
        self.assertEqual(opt["identity"], "user")
        self.assertEqual(opt["chat_scope"], "group")
        self.assertEqual(opt["resolved_target"], TEAM)
        self.assertEqual(opt["resolved_name"], "示例项目群")
        self.assertFalse(opt.get("disabled"))
        self.assertIn("示例用户", opt["label"])
        self.assertIn("示例项目群", opt["detail"])
        self.assertNotIn("canonical_target", res, "the target is the shared id already")
        dm = prepare(self.h, target=DM_A_OC)["options"][0]
        self.assertEqual((dm["chat_scope"], dm["resolved_target"]), ("owner_dm", DM_A))
        self.assertEqual(self.h.sent(), [], "prepare never sends")

    def test_other_channels_are_not_this_connectors(self):
        for channel in ("wechat", "slack", ""):
            self.assertEqual(prepare(self.h, channel=channel, target=TEAM_OC), {"supported": False})
        self.assertTrue(prepare(self.h, channel="larkcli", target=TEAM_OC)["supported"])

    def test_a_chat_it_does_not_know_is_a_disabled_option_with_its_reason(self):
        opt = prepare(self.h, target="oc_00000000000000000000000000000000")["options"][0]
        self.assertTrue(opt["disabled"])
        self.assertIn("认不出这个会话", opt["unavailable_reason"])
        self.assertNotIn("resolved_target", opt)
        for bad in ("chat_nobody_knows", "../etc", ""):
            self.assertTrue(prepare(self.h, target=bad)["options"][0]["disabled"], bad)

    def test_an_open_id_learnt_from_the_service_later_is_found_by_reading_the_recent_chats(self):
        oc = "oc_11112222333344445555666677778888"
        with self.h.world.lock:
            self.h.world.chats["chat_example_chatter"].open_id = oc
        opt = prepare(self.h, target=oc)["options"][0]
        self.assertFalse(opt.get("disabled"), opt)
        self.assertEqual(opt["resolved_target"], "chat_example_chatter")

    def test_the_chat_by_its_own_id_names_its_shared_one(self):
        res = prepare(self.h, target=TEAM)
        self.assertEqual(res["canonical_target"], TEAM_OC)
        self.assertEqual(res["options"][0]["resolved_target"], TEAM)

    def test_mentions_are_real_ats_of_one_member_each(self):
        res = prepare(self.h, target=TEAM_OC, text="@示例同事乙 周会改到四点",
                      mentions=[{"ref": "ou_7d8a6e6df7621556ce0d21922b676706", "name": "示例同事乙"}])
        opt = res["options"][0]
        self.assertFalse(opt.get("disabled"), opt)
        self.assertIn("@ 示例同事乙", opt["detail"])
        for mentions, words in (([{"ref": "ou_x", "name": "不在群里的人"}], "找不到"),
                                ([{"ref": "all", "name": "所有人"}], "所有人"),
                                ([{"ref": "ou_me", "name": "示例用户"}], "你自己"),
                                ([{"ref": "ou_x"}], "名字")):
            opt = prepare(self.h, target=TEAM_OC, text="@x 你好", mentions=mentions)["options"][0]
            self.assertTrue(opt["disabled"], mentions)
            self.assertIn(words, opt["unavailable_reason"])
        with self.h.world.lock:
            self.h.world.members[TEAM].append({"id": "user_example_b2", "name": "示例同事乙", "kind": "user"})
        opt = prepare(self.h, target=TEAM_OC, text="@示例同事乙 在吗",
                      mentions=[{"ref": "ou_y", "name": "示例同事乙"}])["options"][0]
        self.assertTrue(opt["disabled"], "two members by that name: which one is not known")
        self.assertIn("不止一个", opt["unavailable_reason"])

    def test_a_reply_into_a_thread_it_cannot_place_fails_closed(self):
        for reply_to in ("om_dc13264520392913993dd051dba21dcf", "cross-channel-reply", ""):
            opt = prepare(self.h, target=TEAM_OC, reply_to=reply_to, reply_in_thread=True)["options"][0]
            self.assertTrue(opt["disabled"], reply_to)
            self.assertIn("话题", opt["unavailable_reason"])

    def test_a_quote_it_cannot_place_goes_as_a_new_message_and_says_so(self):
        opt = prepare(self.h, target=TEAM_OC, reply_to="om_dc13264520392913993dd051dba21dcf")["options"][0]
        self.assertFalse(opt.get("disabled"))
        self.assertIn("不引用原消息", opt["hint"])

    def test_a_reply_to_a_message_of_another_chat_is_refused(self):
        other = self.h.app.store.messages_before("chat_example_chatter", None, 1)[0]["id"]
        for in_thread in (False, True):
            opt = prepare(self.h, target=TEAM_OC, reply_to=other, reply_in_thread=in_thread)["options"][0]
            self.assertTrue(opt["disabled"])
            self.assertIn("不在这个会话里", opt["unavailable_reason"])

    def test_a_reply_to_one_of_its_own_messages_there_is_fine(self):
        mid = self.h.app.store.messages_before(TEAM, None, 1)[0]["id"]
        opt = prepare(self.h, target=TEAM_OC, reply_to=mid, reply_in_thread=True)["options"][0]
        self.assertFalse(opt.get("disabled"), opt)
        self.assertNotIn("hint", opt)
        opt = prepare(self.h, target=TEAM_OC, reply_to=mid)["options"][0]
        self.assertFalse(opt.get("disabled"), opt)
        self.assertIn("新消息", opt["hint"], "a plain quote goes as a new message, as the hub dispatches it")
        dm = self.h.app.store.messages_before(DM_A, None, 1)[0]["id"]
        opt = prepare(self.h, target=DM_A_OC, reply_to=dm, reply_in_thread=True)["options"][0]
        self.assertTrue(opt["disabled"], "a direct chat has no topics")

    def test_the_sender_picker_asks_with_no_text(self):
        opt = prepare(self.h, target=TEAM_OC, text="")["options"][0]
        self.assertFalse(opt.get("disabled"), "which senders there are, before anything is written")
        self.assertEqual(opt["resolved_target"], TEAM)

    def test_a_numeric_reply_it_cannot_check_is_refused(self):
        for in_thread in (False, True):
            opt = prepare(self.h, target=TEAM_OC, reply_to="7301234567890123456", reply_in_thread=in_thread)["options"][0]
            self.assertTrue(opt["disabled"], "which chat it is in cannot be checked: never posted elsewhere")
            self.assertIn("没法确认", opt["unavailable_reason"])

    def test_an_incomplete_member_list_never_guesses_by_name(self):
        with self.h.world.lock:
            for m in self.h.world.members[TEAM]:
                m["partial"] = True
        opt = prepare(self.h, target=TEAM_OC, text="@示例同事乙 在吗",
                      mentions=[{"ref": "ou_y", "name": "示例同事乙"}])["options"][0]
        self.assertTrue(opt["disabled"])
        self.assertIn("一部分", opt["unavailable_reason"])
        opt = prepare(self.h, target=TEAM_OC, text="@示例同事乙 在吗",
                      mentions=[{"ref": "user_example_b", "name": "示例同事乙"}])["options"][0]
        self.assertFalse(opt.get("disabled"), "by its own id: that very member")
        opt = prepare(self.h, target=TEAM_OC, text="@某人 在吗", mentions=[{"ref": "7001", "name": "示例同事乙"}])["options"][0]
        self.assertTrue(opt["disabled"], "a native id not in the chat is never replaced by a namesake")

    def test_what_openmate_would_take_as_a_command_is_not_sent_as_the_user(self):
        for text in ("/stop", "/停止", "/agent 帮我看看", "@示例同事乙 /agent 帮忙"):
            opt = prepare(self.h, target=TEAM_OC, text=text)["options"][0]
            self.assertTrue(opt["disabled"], text)
            self.assertIn("命令", opt["unavailable_reason"])
        self.assertFalse(prepare(self.h, target=TEAM_OC, text="请用 /agent 试试")["options"][0].get("disabled"))

    def test_mentions_go_where_the_hub_found_them_or_not_at_all(self):
        with self.h.world.lock:
            self.h.world.members[TEAM].append({"id": "user_example_c", "name": "Alice", "kind": "user"})
        opt = prepare(self.h, target=TEAM_OC, text="你好", mentions=[{"ref": "ou_c", "name": "Alice"}])["options"][0]
        self.assertTrue(opt["disabled"], "never put in front of the approved text")
        for text in ("```\n@Alice\n```\n", "`@Alice`", "[@Alice](HTTPS://example.org)", "@Alice１", "@Alice_2"):
            opt = prepare(self.h, target=TEAM_OC, text=text, mentions=[{"ref": "ou_c", "name": "Alice"}])["options"][0]
            self.assertTrue(opt["disabled"], "no @ there for the hub either: %r" % text)
        with self.h.world.lock:
            self.h.world.members[TEAM].append({"id": "user_example_q", "name": "Alice[QA]", "kind": "user"})
        text = "@Alice[QA](https://x.org) 和 @Alice[QA]"
        res = send(self.h, target=TEAM_OC, text=text, mentions=[{"ref": "ou_q", "name": "Alice[QA]"}], request_key="qa")
        self.assertEqual(self.h.sent()[-1]["mentions"], [("user_example_q", "Alice[QA]", text.rindex("@"))], res)
        for text in ("```\n@Alice\n", "请@Alice今天看下", "@Alice，你好", "@Alice\U0001b001"):  # an unclosed fence is prose
            opt = prepare(self.h, target=TEAM_OC, text=text, mentions=[{"ref": "ou_c", "name": "Alice"}])["options"][0]
            self.assertFalse(opt.get("disabled"), text)
        opt = prepare(self.h, target=TEAM_OC, text="@AliceSmith 和 @Alice", mentions=[{"ref": "ou_c", "name": "Alice"}])
        self.assertFalse(opt["options"][0].get("disabled"))
        opt = prepare(self.h, target=TEAM_OC, text="@示例同事甲 在吗",
                      mentions=[{"ref": "user_example_b", "name": "示例同事甲"}])["options"][0]
        self.assertTrue(opt["disabled"], "that id is someone else: never shown as one and sent to another")
        with self.h.world.lock:
            self.h.world.members[TEAM] += [{"id": "user_example_d", "name": "Annette", "kind": "user"},
                                           {"id": "user_example_e", "name": "Ann", "kind": "user"}]
        opt = prepare(self.h, target=TEAM_OC, text="@Annette 和 @Ann",
                      mentions=[{"ref": "ou_d", "name": "Annette"}, {"ref": "ou_e", "name": "Ann"}])["options"][0]
        self.assertFalse(opt.get("disabled"), opt)
        opt = prepare(self.h, target=TEAM_OC, text="@Alice 和 @示例同事乙",
                      mentions=[{"ref": "ou_1", "name": "Alice"}, {"ref": "ou_2", "name": "示例同事乙"}])["options"][0]
        self.assertFalse(opt.get("disabled"), opt)
        with self.h.world.lock:
            self.h.world.members[TEAM].append({"id": "user_example_f", "name": "小甲", "real_name": "Bobby", "kind": "user"})
        opt = prepare(self.h, target=TEAM_OC, text="@小甲 和 @Bobby",
                      mentions=[{"ref": "ou_3", "name": "小甲"}, {"ref": "ou_4", "name": "Bobby"}])["options"][0]
        self.assertTrue(opt["disabled"], "two people approved, one found: never one @ for both")
        self.assertIn("同一个人", opt["unavailable_reason"])

    def test_empty_or_too_long_text(self):
        self.assertTrue(prepare(self.h, target=TEAM_OC, text="  ")["options"][0]["disabled"])
        self.assertIn("太长", prepare(self.h, target=TEAM_OC, text="字" * 8001)["options"][0]["unavailable_reason"])


class PrepareSignedOutTest(unittest.TestCase):
    def test_not_signed_in_is_a_disabled_option(self):
        h = Harness(self)
        res = prepare(h, target=TEAM_OC)
        (opt,) = res["options"]
        self.assertTrue(res["supported"])
        self.assertTrue(opt["disabled"])
        self.assertIn("登录", opt["unavailable_reason"])
        self.assertEqual(opt["identity"], "user")


class SendTest(unittest.TestCase):
    def setUp(self):
        self.h = signed(self)

    def test_sent_once_as_the_user_with_its_message_ref(self):
        res = send(self.h, target=TEAM_OC, resolved_target=TEAM)
        self.assertEqual(res["outcome"], "sent")
        (s,) = self.h.sent()
        self.assertEqual((s["chat"], s["text"], s["reply_to"], s["root"], s["rich"]), (TEAM, "周会改到四点", None, None, False))
        self.assertEqual(s["account"], ME, "the backend checks the account where it takes the session")
        self.assertEqual(res["message_ref"], s["id"])
        self.assertEqual(res["recall_action"], "outbound_send")
        self.assertEqual(res["target"], {"chat_id": TEAM})
        again = send(self.h, target=TEAM_OC, resolved_target=TEAM)
        self.assertEqual(again["outcome"], "already_delivered")
        self.assertEqual(again["message_ref"], s["id"])
        self.assertEqual(len(self.h.sent()), 1, "one request_key sends once")

    def test_mentions_become_real_ats(self):
        res = send(self.h, target=TEAM_OC, text="@示例同事乙 周会改到四点",
                   mentions=[{"ref": "ou_7d8a6e6df7621556ce0d21922b676706", "name": "示例同事乙"}])
        self.assertEqual(res["outcome"], "sent")
        (s,) = self.h.sent()
        self.assertEqual(s["text"], "@示例同事乙 周会改到四点")
        self.assertEqual(s["mentions"], [("user_example_b", "示例同事乙", 0)])

    def test_an_at_inside_an_e_mail_address_is_no_at(self):
        res = send(self.h, target=TEAM_OC, text="alice@示例同事乙.com，@示例同事乙 请看",
                   mentions=[{"ref": "ou_b", "name": "示例同事乙"}])
        self.assertEqual(res["outcome"], "sent")
        (s,) = self.h.sent()
        self.assertEqual(s["mentions"], [("user_example_b", "示例同事乙", len("alice@示例同事乙.com，"))])

    def test_the_same_request_on_its_way_waits_for_its_outcome(self):
        import threading
        with self.h.world.lock:
            self.h.world.send_delay = 0.5
        out = []
        t = threading.Thread(target=lambda: out.append(send(self.h, target=TEAM_OC)))
        t.start()
        wait_until(lambda: self.h.app.store.send_get("outbound:req-1") is not None, what="the first claimed")
        second = send(self.h, target=TEAM_OC)
        t.join(5)
        self.assertEqual(out[0]["outcome"], "sent")
        self.assertEqual(second, out[0], "the very outcome of the one on its way")
        self.assertEqual(len(self.h.sent()), 1)

    def test_no_new_message_id_is_unknown(self):
        mid = self.h.app.store.messages_before(TEAM, None, 1)[0]["id"]
        backend = self.h.app.backend
        real = backend.send
        backend.send = lambda *a, **kw: (real(*a, **kw), mid)[1]  # the service answers with the parent's id
        self.addCleanup(setattr, backend, "send", real)
        res = send(self.h, target=TEAM_OC, reply_to=mid, reply_in_thread=True)
        self.assertEqual(res["outcome"], "unknown")
        self.assertNotIn("message_ref", res, "the parent is never the ref")
        self.assertEqual(send(self.h, target=TEAM_OC, reply_to=mid, reply_in_thread=True)["outcome"], "unknown",
                         "never sent again")

    def test_a_not_now_refusal_is_unavailable(self):
        from openmate_core.backend import SendRejected

        backend = self.h.app.backend
        real = backend.send

        def busy(*a, **kw):
            raise SendRejected("飞书限流了", 429)

        backend.send = busy
        self.addCleanup(setattr, backend, "send", real)
        self.assertEqual(send(self.h, target=TEAM_OC)["outcome"], "unavailable")
        backend.send = real
        self.assertEqual(send(self.h, target=TEAM_OC)["outcome"], "sent", "the same request may go later")

    def test_never_as_another_account(self):
        for key in ("user:user_example_other", "user", "bot", ""):
            res = send(self.h, target=TEAM_OC, option_key=key, request_key="req-" + key)
            self.assertEqual(res["outcome"], "refused", key)
            self.assertIn("身份", res["reason"])
        self.assertEqual(self.h.sent(), [])

    def test_a_target_that_is_not_the_one_prepared_is_refused(self):
        res = send(self.h, target=TEAM_OC, resolved_target=DM_A)
        self.assertEqual(res["outcome"], "refused")
        self.assertEqual(send(self.h, target="oc_00000000000000000000000000000000", request_key="r2")["outcome"],
                         "refused")
        self.assertEqual(send(self.h, target=TEAM_OC, channel="wechat", request_key="r3")["outcome"], "refused")
        self.assertEqual(send(self.h, target=TEAM_OC, request_key="")["outcome"], "refused")
        self.assertEqual(self.h.sent(), [])

    def test_a_thread_reply_it_cannot_place_is_refused_never_a_stray_message(self):
        for reply_to in ("om_dc13264520392913993dd051dba21dcf", "cross-channel-reply"):
            res = send(self.h, target=TEAM_OC, reply_to=reply_to, reply_in_thread=True, request_key="t-" + reply_to)
            self.assertEqual(res["outcome"], "refused")
        self.assertEqual(self.h.sent(), [])

    def test_an_at_where_the_hub_found_it(self):
        with self.h.world.lock:
            self.h.world.members[TEAM].append({"id": "user_example_c", "name": "Alice", "kind": "user"})
        text = "[@Alice](HTTPS://x.org) @AliceSmith @Alice１ 和 @Alice"
        res = send(self.h, target=TEAM_OC, text=text, mentions=[{"ref": "ou_c", "name": "Alice"}])
        self.assertEqual(res["outcome"], "sent")
        (s,) = self.h.sent()
        self.assertEqual(s["mentions"], [("user_example_c", "Alice", text.rindex("@Alice"))])
        self.assertEqual(s["text"], text, "the approved text as it was")

    def test_a_quote_it_cannot_place_goes_as_a_new_message(self):
        res = send(self.h, target=TEAM_OC, reply_to="om_dc13264520392913993dd051dba21dcf")
        self.assertEqual(res["outcome"], "sent")
        (s,) = self.h.sent()
        self.assertEqual((s["reply_to"], s["root"]), (None, None))

    def test_a_reply_into_its_own_messages_thread(self):
        mid = self.h.app.store.messages_before(TEAM, None, 1)[0]["id"]
        res = send(self.h, target=TEAM_OC, reply_to=mid, reply_in_thread=True)
        self.assertEqual(res["outcome"], "sent")
        (s,) = self.h.sent()
        self.assertEqual((s["reply_to"], s["root"]), (mid, mid))
        self.assertNotEqual(res["message_ref"], mid, "the parent is never the ref")
        self.assertEqual(res["target"], {"chat_id": TEAM, "thread_root": mid})
        other = self.h.app.store.messages_before("chat_example_chatter", None, 1)[0]["id"]
        self.assertEqual(send(self.h, target=TEAM_OC, reply_to=other, request_key="x")["outcome"], "refused")

    def test_an_unknown_outcome_is_unknown_and_never_sent_again(self):
        with self.h.world.lock:
            self.h.world.send_fail = "uncertain"
        res = send(self.h, target=TEAM_OC)
        self.assertEqual(res["outcome"], "unknown")
        self.assertNotIn("message_ref", res)
        again = send(self.h, target=TEAM_OC)
        self.assertEqual(again["outcome"], "unknown", "the same request is not sent a second time")
        self.assertEqual(self.h.sent(), [])

    def test_a_refusal_is_refused_and_the_same_request_may_go_later(self):
        with self.h.world.lock:
            self.h.world.send_fail = "rejected"
        res = send(self.h, target=TEAM_OC)
        self.assertEqual(res["outcome"], "refused")
        self.assertIn("拒绝", res["reason"])
        self.assertEqual(send(self.h, target=TEAM_OC)["outcome"], "sent")
        self.assertEqual(len(self.h.sent()), 1)

    def test_signed_out_is_unavailable(self):
        self.h.c("logout")
        res = send(self.h, target=TEAM_OC)
        self.assertEqual(res["outcome"], "unavailable")
        self.assertEqual(self.h.sent(), [])


class StoreTest(unittest.TestCase):
    def test_outbound_keys_outlive_the_journals_prune(self):
        h = signed(self)
        self.assertEqual(send(h, target=TEAM_OC)["outcome"], "sent")
        h.app.store.send_claim("action:old", "x")
        h.app.store.send_finish("action:old", "done", {})
        h.app.store.sends_prune(time.time() + 1)
        self.assertIsNone(h.app.store.send_get("action:old"))
        self.assertEqual(send(h, target=TEAM_OC)["outcome"], "already_delivered", "never sent a second time")
        self.assertEqual(len(h.sent()), 1)

    def test_another_accounts_sign_in_forgets_the_open_ids(self):
        h = signed(self)
        self.assertEqual(h.app.store.open_id_of(TEAM), TEAM_OC)
        h.app.store.wipe_account_data("user_example_other")
        self.assertEqual(h.app.store.chat_of_open_id(TEAM_OC), "")
        self.assertEqual(h.app.store.open_ids_known(), 0)


class WeChatTest(unittest.TestCase):
    def test_wechat_declares_nothing_and_answers_as_before(self):
        with open(os.path.join(ROOT, "extensions", "openmate-wechat", "persona-extension.json"), encoding="utf-8") as f:
            caps = json.load(f)["contributes"]["connectors"][0]["capabilities"]
        self.assertNotIn("outbound_send", caps)
        h = Harness(self, platform=openmate_wechat.platform())
        self.assertIsNone(h.app.outbound)
        for method in ("outbound.prepare", "outbound.send"):
            with self.assertRaises(HubSideError) as e:
                h.c(method, channel="lark", target=TEAM_OC, text="x", option_key=OPTION, request_key="k")
            self.assertEqual(e.exception.code, "unknown_method")
        self.assertEqual(h.platform.outbound_channels, ())


if __name__ == "__main__":
    unittest.main()
