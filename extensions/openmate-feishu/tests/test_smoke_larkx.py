"""Against a real LarkAgentX, without the network: runs only when OPENMATE_LARKX_PYTHON names the Python it is
installed in (at the pinned commit), e.g.

    OPENMATE_LARKX_PYTHON=/path/to/larkx-venv/bin/python scripts/test.sh

It imports the real larkx under that interpreter, builds the backend, maps messages made with LarkAgentX's own
protobuf classes, and starts the real launcher, which must re-execute itself there and come up not signed in.
Nothing here signs in, sends or connects to Feishu.
"""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EXT_DIR = os.path.dirname(HERE)
ROOT = os.path.dirname(os.path.dirname(EXT_DIR))
LAUNCHER = os.path.join(EXT_DIR, "bin", "openmate-feishu")
PYTHON = os.environ.get("OPENMATE_LARKX_PYTHON", "")

INSIDE = r'''
import asyncio, json, os, queue, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from openmate_feishu import larkagentx, pin
out = {"commit": pin.verify(larkagentx.DEFAULT_COMMIT)}
data = sys.argv[3]
b = larkagentx.create({"larkx_python": sys.executable, "region": "feishu"}, data)
out["backend"] = type(b).__name__
out["regions"] = [larkagentx.LarkXBackend(b.lx, r).region.label for r in ("feishu", "lark")]
P, dec = b.lx.P, b.lx.decoders
tc = P.TextContent()
for i, (tag, prop) in enumerate([(1, P.TextProperty(content="请看 ")), (5, P.AtProperty(userId="7001", content="@我")),
                                 (5, P.AtProperty(userId="all", content="@所有人"))]):
    k = "e%d" % i
    tc.richText.elementIds.append(k)
    tc.richText.elements.dictionary[k].tag = tag
    tc.richText.elements.dictionary[k].property = prop.SerializeToString()
summary, content = dec.decode_message_content(4, tc.SerializeToString())
m = b._message({"msg_id": "71", "chat_id": "900", "msg_type": 4, "from_id": "7002", "content": summary,
                "content_data": content, "position": 12, "create_time": 1763000000, "root_id": "90", "anchor": "90",
                "scope": "topic", "at_me": True}, "7001", None)
out["text"] = [m.type, m.text, m.at_me, m.at_all, m.root_id, m.mine]
ic = P.ImageContent()
ic.imageV2.imageKey = "img_v3_example"
v = ic.imageV2.variants.add(); v.type = 1; v.size.width = 640; v.size.height = 480
s2, d2 = dec.decode_message_content(5, ic.SerializeToString())
img = b._message({"msg_id": "72", "chat_id": "900", "msg_type": 5, "from_id": "7001", "content": s2, "content_data": d2,
                  "position": 13, "create_time": 1763000001}, "7001", None)
out["image"] = [img.type, img.text, img.mine, img.media[0].kind, img.media[0].width, larkagentx.parse_ref(img.media[0].ref)]
pc = P.PostContent(); pc.title = "周报"; pc.text = "本周完成"
s3, d3 = dec.decode_message_content(2, pc.SerializeToString())
out["post"] = b._message({"msg_id": "73", "chat_id": "900", "msg_type": 2, "from_id": "7002", "content": s3,
                          "content_data": d3, "position": 14}, "7001", None).text
pkt = b.lx.builders.build_send_message_packet("你好", "900", "rid", root_id="90", thread_chat=False)
req = P.PutMessageRequest(); req.ParseFromString(pkt.payload)
out["send"] = [req.chatId, req.rootId, req.parentId, req.isReplyInThread]
pkt = b.lx.builders.build_send_message_packet("你好", "900", "rid", root_id="85", thread_chat=True)
req.ParseFromString(pkt.payload)
out["quote"] = [req.rootId, req.parentId, req.isReplyInThread]
from larkx.proto import gateway, lark_all_pb2 as LA
push = LA.feed.PushFeedCardsRequest(); push.type = 2
c = push.cards.add(); c.id = "900"; c.type = 1; c.updateTime = 1763000000; c.updateTimeMs = 1763000000500
c = push.cards.add(); c.id = "901"; c.type = 4  # a thread's card
out["pushed_done"] = larkagentx.pushed_done(push.SerializeToString())
push = LA.feed.PushFeedCardsRequest(); push.type = 1
c = push.cards.add(); c.id = "900"; c.type = 1
out["pushed_inbox"] = larkagentx.pushed_done(push.SerializeToString())
out["push_cmd"] = gateway.resolve_cmd("feed.PushFeedCardsRequest")[0] == larkagentx.PUSH_FEED_CARDS_CMD
cmd, req_cls, resp_cls = gateway.resolve_cmd("feed.PullFeedCardsByIdsRequest")
req = gateway.request_from_dict(req_cls, {"feedCardIdentities": [{"id": "900", "type": larkagentx.FEED_CHAT[0]}]})
out["ask"] = [cmd, [[i.id, i.type] for i in req.feedCardIdentities]]
resp = resp_cls()
c = resp.cards["900"]; c.id = "900"; c.type = 1; c.feedType = 2; c.updateTime = 1763000003
c = resp.cards["902"]; c.id = "902"; c.type = 1; c.feedType = 1
d = gateway.response_to_dict(resp_cls, resp.SerializeToString())
out["answer"] = larkagentx.done_cards(list(d["cards"].values()), None, {"900", "902"})
from openmate_core.backend import Account
me = Account("7001", "我")
b._me = me
b._groups_owner = "7001"
b._groups = [larkagentx.Chat(id="910", kind="group", name="旧名", members=3)]; b._groups_join = {"910": 1}
pc = LA.chats.PushChatsRequest()
c = pc.chats["910"]; c.id = "910"; c.type = 2; c.name = "改过的名字"
c = pc.chats["914"]; c.id = "914"; c.type = 2; c.name = "新建的群"
c = pc.chats["911"]; c.id = "911"; c.type = 1; c.name = "某人"
pc.inValidChatIds.append("912")
b._pushed_chats(pc.SerializeToString(), me)
out["pushed_groups"] = [[g.id, g.name, g.kind, g.members] for g in b._groups] + [list(b._groups_pending)]
b._me = None
cmd, req_cls, resp_cls = gateway.resolve_cmd("chats.PullGroupChatsRequest")
req = gateway.request_from_dict(req_cls, {"type": larkagentx.GROUPS_JOINED, "count": larkagentx.GROUPS_PAGE, "updateTime": 0})
resp = resp_cls(); resp.chatIds.extend(["910", "913"]); resp.hasMore = True; resp.nextUpdateTime = 77; resp.chatJoinTimes["910"] = 5
d = gateway.response_to_dict(resp_cls, resp.SerializeToString())
out["groups_page"] = [cmd, req.type, req.count, d["chatIds"], d["hasMore"], d["nextUpdateTime"], d["chatJoinTimes"]]
cmd, req_cls, resp_cls = gateway.resolve_cmd("chats.PullChatsByIdsRequest")
req = gateway.request_from_dict(req_cls, {"chatIds": ["910"]})
resp = resp_cls(); g = resp.chats["910"]; g.id = "910"; g.type = 2; g.name = "新建的群"; g.joinTimeMs = 5000; g.isDissolved = False
d = gateway.response_to_dict(resp_cls, resp.SerializeToString())
out["group_info"] = [cmd, list(req.chatIds), larkagentx.group_alive(d["chats"]["910"]), d["chats"]["910"]["joinTimeMs"]]
heard, own, changed = [], [], []
b.on_reacted, b.on_own_reactions = heard.append, own.append
b.on_reactions_changed = changed.append
pr = LA.reactions.PushReactions()
mr = pr.messageReactions.add(); mr.messageId = "71"
r = mr.reactions.add(); r.type = "DONE"; r.userIds.append("7001"); r.count = 1
mr = pr.messageReactions.add(); mr.messageId = "72"
r = mr.reactions.add(); r.type = "OK"; r.userIds.append("7002")
b._pushed_reactions(pr.SerializeToString(), me)
cmd, req_cls, resp_cls = gateway.resolve_cmd("reactions.PullReactionsRequest")
req = gateway.request_from_dict(req_cls, {"messageIds": ["71", "73"]})
resp = resp_cls(); st = resp.selfReactionStatus.add(); st.userId = "7001"; st.messageId = "73"; st.reactionType = "DONE"
st.nanoUpdateTime = 1763000000000000000
out["reactions"] = [heard, cmd, list(req.messageIds), larkagentx.reacted_by(gateway.response_to_dict(resp_cls, resp.SerializeToString()), "7001")]
out["reactions_changed"] = changed
resp = resp_cls(); mr = resp.messageReactions.add(); mr.messageId = "71"
r = mr.reactions.add(); r.type = "DONE"; r.userIds.extend(["7001", "7002"]); r.count = 2
out["reaction_counts"] = larkagentx.reaction_tally(gateway.response_to_dict(resp_cls, resp.SerializeToString()), "7001",
                                                     {"71", "73"})
cmd, req_cls, resp_cls = gateway.resolve_cmd("messages.PutReadMessagesRequest")
req = gateway.request_from_dict(req_cls, {"chatId": "910", "maxPosition": 40, "messageIds": ["71"]})
out["mark_read"] = [own, cmd, req.chatId, req.maxPosition, list(req.messageIds)]
# the fourth alignment round's reads, through the real request and answer types: a field a request does not have
# fails the strict parse here (LarkAgentX's own request_from_dict would drop it without a word)
from google.protobuf import json_format as jf


class Gateway:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def api(self, name, data=None, raw=None):
        _, req_cls, resp_cls = gateway.resolve_cmd(name)
        req = jf.ParseDict(data, req_cls())
        self.asked.append(name)
        return gateway.response_to_dict(resp_cls, self.answers[name].SerializeToString())


_, _, resp_cls = gateway.resolve_cmd("usearch.UniversalSearchRequest")
found = resp_cls(); found.header.hasMore = True; found.header.paginationToken = "tok-2"
found.header.storageInfo.isNeedColdData = True
it = found.results.add(); it.type = 5; it.titleHighlighted = "<em>张三</em>"; it.summaryHighlighted = "明天<em>上线</em>"
mm = it.resultMeta.messageMeta; mm.id = "71"; mm.chatId = "910"; mm.fromId = "7002"; mm.position = 9; mm.createTime = 1763000000
it = found.results.add(); it.type = 7; dm = it.resultMeta.docMeta; dm.token = "doxA1"; dm.type = 22
dm.url = "https://example.feishu.cn/docx/doxA1"; it.titleHighlighted = "<em>周报</em>模板"
it = found.results.add(); it.type = 8; wm = it.resultMeta.wikiMeta; wm.token = "wikB2"; wm.spaceName = "团队空间"
wm.url = "https://example.feishu.cn/wiki/wikB2"; it.titleHighlighted = "周报汇总"
_, _, resp_cls = gateway.resolve_cmd("messages.PullMessageReadStateRequest")
receipts = resp_cls(); st = receipts.readStates["71"]; st.readCount = 2; st.unreadCount = 1
st.readUserIds.extend(["7002", "7003"]); st.unreadUserIds.append("7004")
_, _, resp_cls = gateway.resolve_cmd("chats.PullChatsByIdsRequest")
positions = resp_cls(); g = positions.chats["910"]; g.id = "910"; g.type = 2; g.readPosition = 38; g.lastMessagePosition = 40
positions.unauthorizedChatIds.append("911")
_, _, resp_cls = gateway.resolve_cmd("feed.PullFeedCardsByIdsRequest")
cards = resp_cls(); fc = cards.cards["910"]; fc.id = "910"; fc.type = 1; fc.feedType = 2; fc.updateTimeMs = 1763000000500
gw = Gateway({"usearch.UniversalSearchRequest": found, "messages.PullMessageReadStateRequest": receipts,
              "chats.PullChatsByIdsRequest": positions, "feed.PullFeedCardsByIdsRequest": cards})
b._signed_in = lambda: (gw, me)
first = b.search_messages("上线", chat="910", sender="7002", at_user="7001", since=1762000000, until=1763000001)
again = b.search_messages("上线", chat="910", cursor=first["next"])
everything = b.search_messages("", sender="7001", all_history=True)
docs = b.search_docs("周报", limit=5)
out["usearch"] = [first["hits"], first["more"], len(again["hits"]), len(everything["hits"]),
                  [(d["token"], d["kind"], d["doc_type"], d["title"]) for d in docs["hits"]]]
out["read_receipts"] = b.message_read_state("910", "71")
out["read_states"] = b.chat_read_states(["910", "911"])
out["read_asked"] = gw.asked
del b._signed_in
pm = LA.messages.PushMessagesRequest()
x = pm.messages["81"]; x.id = "81"; x.rootId = "80"; x.threadId = "80"; x.threadMessageType = 2
x.syncToChatMessageType = 2; x.syncToChatRelatedMessageId = 82; x.syncToChatThreadRootId = 80
x = pm.messages["83"]; x.id = "83"; x.rootId = "80"; x.threadId = "80"; x.threadMessageType = 2; x.sendToChat = True
x = pm.messages["84"]; x.id = "84"; x.rootId = "80"; x.threadId = "80"; x.threadMessageType = 2
x = pm.messages["85"]; x.id = "85"
x = pm.messages["86"]; x.id = "86"; x.rootId = "80"; x.parentId = "80"; x.threadMessageType = 0
x = pm.messages["87"]; x.id = "87"; x.status = 3; x.editVersion = 2  # an edited message
x = pm.messages["88"]; x.id = "88"; x.editVersion = 1
x = pm.messages["89"]; x.id = "89"; x.createTimeMs = 1763000000000; x.editTimeMs = 1763000060000  # edited a minute on
x = pm.messages["90"]; x.id = "90"; x.createTimeMs = 1763000000000; x.editTimeMs = 1763000000000
x = pm.messages["91"]; x.id = "91"; x.status = 1  # as sent: surely not an edit
x = pm.messages["92"]; x.id = "92"; x.status = 2; x.chatId = "900"; x.channelId = "901"
x = pm.messages["93"]; x.status = 2; x.channelId = "900"  # a deletion can name only the map key and channel
marks = larkagentx.pushed_threads(pm.SerializeToString())
E = LA.entities.RichTextElement
cb = E.CodeBlockProperty(); cb.content = "SELECT 1"
v2 = E.CodeBlockV2Property(); ln = v2.contents.add(); ln.contents.add().content = "a = 1"
ln = v2.contents.add(); ln.contents.add().content = "b = 2"
tp = b.lx.P.TextProperty(); tp.content = " /stop"
ap = b.lx.P.AtProperty(); ap.userId = "7001"; ap.content = "@我"
rich = {"elementIds": ["a", "t", "c1", "c2"], "elements": {"dictionary": {
    "a": {"tag": 5, "property": ap.SerializeToString()}, "t": {"tag": 1, "property": tp.SerializeToString()},
    "c1": {"tag": 31, "property": cb.SerializeToString()}, "c2": {"tag": 37, "property": v2.SerializeToString()}}}}
out["code_cut"] = [larkagentx.rich_after_mentions(rich, b.lx.P), larkagentx.rich_text(rich, b.lx.P)]
ind = E.CodeBlockProperty(); ind.content = "    def a():\n        pass"
first = {"elementIds": ["a", "c"], "elements": {"dictionary": {
    "a": {"tag": 5, "property": ap.SerializeToString()}, "c": {"tag": 31, "property": ind.SerializeToString()}}}}
out["code_first"] = larkagentx.rich_after_mentions(first, b.lx.P)
out["pushed_threads"] = [[k, marks[k], larkagentx.synced_mark(marks[k])] for k in sorted(marks)]
push = LA.messages.PushMessagesRequest()
x = push.messages["201"]; x.status = 2; x.channelId = "900"
x = push.messages["202"]; x.id = "202"; x.status = 1; x.chatId = "900"; x.fromId = "7002"; x.type = 4
x.content = tc.SerializeToString()
packet = P.Packet(cmd=larkagentx.PUSH_CMD, payload=push.SerializeToString())
frame = P.Frame(payload=packet.SerializePartialToString())
inbox = queue.Queue()
asyncio.run(b._frame(None, None, frame.SerializePartialToString(), inbox))
out["recall_push"] = [list(inbox.get_nowait()["recalled"]), inbox.get_nowait()["msg_id"], inbox.empty()]
from google.protobuf import json_format as _jf
counted = LA.messages.PushMessagesRequest()
counted.messages["301"].id = "301"
counted.messages["302"].id = "302"
counted.channelInvisibleMessages.add()
cards = LA.feed.PushFeedCardsRequest()
cards.cards.add()
cards.cards.add()
seen = LA.entities.Message(isVisible=True, isVisibleV2=False, setContentGray=True)
seen.status = 1
seen.aiInfo.SetInParent()
flags = larkagentx.entity_flags(_jf.MessageToDict(seen))
out["live_counts"] = [larkagentx.push_counts(counted.SerializeToString()),
                      larkagentx.feed_card_count(cards.SerializeToString()),
                      {k: flags[k] for k in ("isVisible", "isVisibleV2", "status", "aiInfo", "setContentGray")}]
pkt = b.lx.builders.build_send_message_packet("也发到群里", "900", "rid", root_id="80", thread_chat=False)
pkt = larkagentx.also_to_chat(pkt, "81", "sync")
lr = LA.messages.PutMessageRequest(); lr.ParseFromString(pkt.payload)
pr = P.PutMessageRequest(); pr.ParseFromString(pkt.payload)  # what LarkAgentX's own classes still read in it
out["also_to_chat"] = [lr.chatId, lr.rootId, lr.parentId, lr.isReplyInThread, lr.syncToChat, lr.sendToChat,
                       pr.content.richText.innerText, pkt.cmd]
pkt = larkagentx.also_to_chat(b.lx.builders.build_send_message_packet("旧标记", "900", "rid", root_id="80"), "83", "send")
lr = LA.messages.PutMessageRequest(); lr.ParseFromString(pkt.payload)
out["also_to_chat_send"] = [lr.parentId, lr.syncToChat, lr.sendToChat]
docs = {"elementIds": ["d"], "elements": {"dictionary": {"d": {"tag": 22, "property": b"", "childIds": ["p"]},
        "p": {"tag": 3, "property": b"", "childIds": ["t"]}, "t": {"tag": 1, "property": tp.SerializeToString()}}}}
out["docs_block"] = [larkagentx.rich_text(docs, b.lx.P), larkagentx.rich_after_mentions(docs, b.lx.P)]
from openmate_core.textutil import mention_spans
text, spans = mention_spans("请 @张三 看", [("7001", "张三"), ("7002", "李四")])
pkt = b.lx.builders.build_send_message_packet(text, "900", "rid", root_id="80", thread_chat=True)
pkt = larkagentx.with_mentions(pkt, text, spans)
lr = LA.messages.PutMessageRequest(); lr.ParseFromString(pkt.payload)
pr = P.PutMessageRequest(); pr.ParseFromString(pkt.payload)
rt = lr.content.richText
els = []
for k in rt.elementIds:
    el = rt.elements.dictionary[k]
    if el.tag == E.AT:
        ap = E.AtProperty(); ap.ParseFromString(el.property); els.append(["at", ap.userId, ap.content])
    else:
        tp = E.TextProperty(); tp.ParseFromString(el.property); els.append(["text", tp.content])
back = {"elementIds": list(rt.elementIds), "elements": {"dictionary": {k: {"tag": rt.elements.dictionary[k].tag,
        "property": rt.elements.dictionary[k].property} for k in rt.elementIds}}}
out["mentions"] = [els, [rt.elements.dictionary[k].tag for k in rt.atIds], list(lr.atUserIdList), rt.innerText,
                   pr.content.richText.innerText, larkagentx.rich_text(back, b.lx.P), lr.rootId, lr.isReplyInThread,
                   len(set(rt.elementIds)) == len(rt.elementIds), pkt.cmd]
from openmate_core import markup
src = "**结论**：看 [文档](https://example.com/d)\n- 一项 @张三\n- 二项\n\n3. 三\n\n改 `a.py`\n\n```py\nx = 1\n```"
text, spans = mention_spans(src, [("7001", "张三"), ("7002", "李四")], markup.no_mentions(src), markup.FRONT_END)
tree = larkagentx.post_tree(text, spans)
pkt = larkagentx.as_post(b.lx.builders.build_send_message_packet(text, "900", "rid", root_id="80"), tree)
lr = LA.messages.PutMessageRequest(); lr.ParseFromString(pkt.payload)
pr = P.PutMessageRequest(); pr.ParseFromString(pkt.payload)
rt = lr.content.richText
d = rt.elements.dictionary
def shape(k):
    el = d[k]
    kids = [shape(c) for c in el.childIds]
    if el.tag == E.TEXT:
        tp = E.TextProperty(); tp.ParseFromString(el.property); return ["text", tp.content, dict(el.style)]
    if el.tag == E.AT:
        ap = E.AtProperty(); ap.ParseFromString(el.property); return ["at", ap.userId, ap.content]
    if el.tag == E.A:
        an = E.AnchorProperty(); an.ParseFromString(el.property)
        return ["a", an.href, an.content, an.textContent, an.isCustom, an.scene]
    if el.tag == 49:
        mp = E.MarkdownProperty(); mp.ParseFromString(el.property); return ["md", mp.content]
    if el.tag == E.OL:
        op = E.OLProperty(); op.ParseFromString(el.property); return ["ol", op.start, kids]
    return [E.Tag.Name(el.tag), el.HasField("property"), el.property.hex(), kids]
back = {"elementIds": list(rt.elementIds), "elements": {"dictionary": {k: {"tag": d[k].tag, "property": d[k].property,
        "childIds": list(d[k].childIds)} for k in d}}}
out["formatted"] = [lr.type, lr.chatId, lr.rootId, lr.parentId, lr.isReplyInThread, list(lr.atUserIdList),
               [shape(k) for k in rt.elementIds], [d[k].tag for k in rt.atIds], [d[k].tag for k in rt.anchorIds],
               [d[k].tag for k in rt.markdownIds], [[x.name, x.value] for x in rt.elements.styles],
               {k: list(v.styleIds) for k, v in rt.elements.styleRefs.items()}, rt.innerText, rt.version,
               larkagentx.rich_text(back, b.lx.P), larkagentx.tree_words(tree), pr.content.richText.innerText, pkt.cmd]
import types
from larkx import client as lxc
sent_headers = []


class _Answer:
    content = b"ok"

    def raise_for_status(self):
        pass


headered = isinstance(lxc.requests, larkagentx._HeaderedRequests)  # put in place when the backend loaded LarkAgentX
if not headered:  # never a real post from this offline test
    raise SystemExit("LarkAgentX's client module has no _HeaderedRequests")
real_requests = lxc.requests._real
lxc.requests._real = types.SimpleNamespace(post=lambda url, headers=None, **kw: sent_headers.append(dict(headers)) or _Answer())
fake_auth = types.SimpleNamespace(region=types.SimpleNamespace(gateway_url="https://gateway.invalid/", web_origin="https://web.invalid"),
                                  cookies={}, gateway_app_id="1")
fake_client = types.SimpleNamespace(auth=fake_auth)
fake_client._gateway_post = lambda p: lxc.LarkClient._gateway_post(fake_client, p)
pkt = b.lx.builders.build_send_message_packet("x", "900", "rid")
posted = [fake_client._gateway_post(pkt), larkagentx.newer_post(fake_client, pkt), fake_client._gateway_post(pkt)]
# newer_api: LarkClient.api through the same posts, the card ask only as a newer client
empty = P.Packet(); empty.cmd = 1109003
_Answer.content = empty.SerializeToString()
fake_client.api = lambda name, data=None, raw=None: lxc.LarkClient.api(fake_client, name, data, raw)
before = len(sent_headers)
api_answers = [fake_client.api(larkagentx.CARDS_ASK, {"bizId": [{"bizId": "402"}], "bizType": 1}),
               larkagentx.newer_api(fake_client, larkagentx.CARDS_ASK, {"bizId": [{"bizId": "402"}], "bizType": 1}),
               fake_client.api(larkagentx.CARDS_ASK, {"bizId": [{"bizId": "402"}], "bizType": 1})]
out["newer_api"] = [[h.get("x-command-version") for h in sent_headers[before:]],
                    sorted({h.get("x-command") for h in sent_headers[before:]}), [type(a).__name__ for a in api_answers]]
del sent_headers[before:]
# a card's message read again as a newer client (_reread_cards): the real answer, read by LarkClient.api
whole = LA.entities.CardContent(); whole.cardHeader.title = "示例答复"
whole.jsonCard = json.dumps({"body": {"tag": "body", "property": {"elements": [{"tag": "markdown", "property": {"elements": [
    {"tag": "plain_text", "property": {"content": "第 2 步用哪个环境？发送给："}},
    {"tag": "at", "property": {"userID": "ou_example_key"}}]}}]}}}, ensure_ascii=False)
whole.jsonAttachment.atUsers["ou_example_key"].userId = "7001"; whole.jsonAttachment.atUsers["ou_example_key"].content = "示例用户"
reread = LA.messages.PullMessagesByIdsResponse()
x = reread.messages["405"]; x.id = "405"; x.type = 14; x.fromId = "7050"; x.chatId = "900"; x.status = 1
x.createTime = 1764660005; x.content = whole.SerializeToString()
packet = P.Packet(); packet.cmd = 8; packet.payload = reread.SerializeToString()
_Answer.content = packet.SerializeToString()
stand = P.CardContent(); stand.cardHeader.title = "示例答复"; stand.cardId = "7714"
s7, d7 = dec.decode_message_content(14, stand.SerializeToString())
held = b._message({"msg_id": "405", "chat_id": "900", "msg_type": 14, "from_id": "7050", "content": s7, "content_data": d7,
                   "position": 33, "create_time": 1764660005}, "7001", None)
before = len(sent_headers)
b._card_ask_off = time.monotonic() + 60  # (only the reading here)
b._fill_cards(fake_client, [held], "7001")
out["reread"] = [held.text, held.at_me, held.mention_ids, [h.get("x-command-version") for h in sent_headers[before:]],
                 sorted({h.get("x-command") for h in sent_headers[before:]})]
b._card_ask_off = 0.0
del sent_headers[before:]
_Answer.content = b"ok"
lxc.requests._real = real_requests
out["newer_post"] = [headered, [p.decode() for p in posted], [h.get("x-command-version") for h in sent_headers],
                     sorted({h.get("x-web-version") for h in sent_headers}), sorted({h.get("x-command") for h in sent_headers})]
cmd, req_cls, resp_cls = gateway.resolve_cmd("messages.DeleteMessageRequest")  # recall (the 渠道's ended questions)
req = gateway.request_from_dict(req_cls, {"id": "101"})
out["recall"] = [cmd, [f.name for f in req_cls.DESCRIPTOR.fields], req.id]
pkt = larkagentx.as_image(b.lx.builders.build_send_message_packet("[图片]", "900", "rid", root_id="80"), "tok_example")
lr = LA.messages.PutMessageRequest(); lr.ParseFromString(pkt.payload)
out["as_image"] = [lr.type, lr.content.cryptoToken, lr.content.HasField("richText"), lr.chatId, lr.rootId,
                   lr.parentId, lr.isReplyInThread, pkt.cmd]
tc_pkt = b.lx.builders.build_send_message_packet("@张三 新话题", "902", "rid")
tc_pkt = larkagentx.as_new_topic(larkagentx.with_mentions(tc_pkt, "@张三 新话题", [("7001", "张三", 0)]))
lr = LA.messages.PutMessageRequest(); lr.ParseFromString(tc_pkt.payload)
pi_pkt = larkagentx.as_new_topic(larkagentx.as_image(b.lx.builders.build_send_message_packet("[图片]", "902", "rid"),
                                                     "tok_example"))
li = LA.messages.PutMessageRequest(); li.ParseFromString(pi_pkt.payload)
out["as_new_topic"] = [lr.isThreadGroupTopic, lr.chatId, lr.rootId, lr.isReplyInThread, lr.type,
                       list(lr.content.richText.atIds) != [], list(lr.atUserIdList), tc_pkt.cmd,
                       li.isThreadGroupTopic, li.type, li.content.cryptoToken]
fl_pkt = larkagentx.as_file(b.lx.builders.build_send_message_packet("[文件]", "900", "rid"),
                           {"key": "file_v3_example", "name": "周报.pdf", "size": 1234, "mime": "application/pdf"})
lf = LA.messages.PutMessageRequest(); lf.ParseFromString(fl_pkt.payload)
created = LA.pan.CreateFileUploadRequest(fileType=1, fileName="周报.pdf", fileSize=1234)
done = LA.pan.CompleteFileUploadRequest(uploadId="u1", fileType=1, fileName="周报.pdf", mime="application/pdf")
done.partToCrc32[1] = 99
part = LA.pan.UploadFilePartResponse.FromString(LA.pan.UploadFilePartResponse(partId=1, crc32=99).SerializeToString())
_, short_req, short_resp = gateway.resolve_cmd("feed.PullShortcutsRequest")
out["as_file"] = [lf.type, lf.content.fileKey, lf.content.fileName, lf.content.fileSize, lf.content.fileMime,
                  lf.content.HasField("richText"), lf.chatId, fl_pkt.cmd, created.fileSize, dict(done.partToCrc32),
                  [part.partId, part.crc32], LA.pan.CreateFileUploadResponse(uploadId="u1").uploadId,
                  LA.pan.CompleteFileUploadResponse(code=0).code, sorted(f.name for f in short_req.DESCRIPTOR.fields),
                  "shortcuts" in short_resp.DESCRIPTOR.fields_by_name]
def varint(n):
    out = b""
    while True:
        low, n = n & 0x7F, n >> 7
        if not n:
            return out + bytes([low])
        out += bytes([low | 0x80])
def lark_error(code, words, field=1):  # errors.LarkError by hand: its class would load the full definitions
    w = words.encode("utf-8")
    return bytes([field << 3 | 2]) + varint(len(w)) + w + b"\x10" + varint(code & ((1 << 64) - 1))
refused = b.lx.P.Packet(); refused.cmd = 5; refused.status = 3
refused.payload = lark_error(230002, "Bot/User can NOT be out of the chat.\n")
neg = b.lx.P.PutMessageResponse(); neg.message.id = "-1"
negp = b.lx.P.Packet(); negp.cmd = 5; negp.payload = neg.SerializeToString()
okr = b.lx.P.PutMessageResponse(); okr.message.id = "7400000000000000001"
okp = b.lx.P.Packet(); okp.cmd = 5; okp.payload = okr.SerializeToString()

out["refusals"] = [list(larkagentx.put_refusal(refused.SerializeToString())), larkagentx.put_refusal(negp.SerializeToString()),
                   b.lx.builders.decode_put_message_response(negp.SerializeToString()),
                   larkagentx.put_refusal(okp.SerializeToString()),
                   b.lx.builders.decode_put_message_response(okp.SerializeToString()),
                   list(larkagentx.lark_error(lark_error(-7, "没有权限", field=4)))]
token_answer = LA.pan.PutImageResponse(); token_answer.cryptoToken = "t" * 300  # a length of two bytes
out["image_token"] = [larkagentx.image_token(token_answer.SerializeToString()) == "t" * 300,
                      larkagentx.image_token(b"")]
group = b._chat_of("910", {"type": 2, "name": "示例群", "avatar": {"key": "v3_example_group", "urls": []}})
nopic = b._chat_of("911", {"type": 2, "name": "没头像的群", "avatar": {}})
unsaid = b._chat_of("912", {"type": 2, "name": "记录里没有这个字段"})
out["avatars"] = [group.avatar, nopic.avatar, unsaid.avatar, larkagentx.avatar_address(b.region.file_host, "bad key/..")]
import io
from PIL import Image
from openmate_core import modelimages as mi
def jpeg(w, h, turn=1):
    buf = io.BytesIO(); im = Image.new("RGB", (w, h), (200, 30, 30)); ex = im.getexif(); ex[0x0112] = turn
    im.save(buf, "JPEG", exif=ex.tobytes()); return buf.getvalue()
frames = io.BytesIO()
Image.new("RGB", (40, 40), (0, 0, 0)).save(frames, "WEBP", save_all=True,
                                           append_images=[Image.new("RGB", (40, 40), (255, 255, 255))])
small = jpeg(100, 60)
import warnings
with warnings.catch_warnings():  # (Pillow's notice about making an I;16 picture: the test's own, not the code's)
    warnings.simplefilter("ignore", DeprecationWarning)
    deep = Image.new("I;16", (2100, 30))
    for x in range(2100):
        for y in range(30):
            deep.putpixel((x, y), (0, 20000, 60000)[x * 3 // 2100])
    buf = io.BytesIO(); deep.save(buf, "PNG")
drawn = Image.open(io.BytesIO(mi.fit(buf.getvalue())[1])).convert("L")
four = io.BytesIO(); Image.new("RGB", (4, 4)).save(four, "PNG"); no_end = four.getvalue()[:-12]
old_most = Image.MAX_IMAGE_PIXELS; Image.MAX_IMAGE_PIXELS = 10  # (a small picture stands for a bomb)
gif = io.BytesIO(); Image.new("P", (40, 40)).save(gif, "GIF")
bomb = mi._pil_size(gif.getvalue()); Image.MAX_IMAGE_PIXELS = old_most
out["deeper"] = [list(drawn.getextrema()),
                 mi.fit(no_end) is None or mi.fit(no_end)[1] != no_end, bomb[0] > mi.INPUT_PIXELS_MOST]
out["pictures"] = [mi.fit(small)[1] == small, mi.size_of(mi.fit(jpeg(3000, 1000, turn=6))[1]),
                   mi.fit(small[:len(small) // 2]), mi.fit(frames.getvalue())[0],
                   mi.size_of(mi.fit(jpeg(2400, 1200))[1])]
# a bot's newer card (JSON 2.0) in a thread, as Feishu pushes it on its own command (messages.PushTopicMessages)
def pbf(no, v):
    v = v.encode("utf-8") if isinstance(v, str) else v
    n, size = len(v), bytearray()
    while True:
        size.append((n & 0x7F) | (0x80 if n > 0x7F else 0)); n >>= 7
        if not n:
            break
    return bytes([no << 3 | 2]) + bytes(size) + v
card_body = {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "示例答复"}},
             "body": {"elements": [{"tag": "markdown", "content": "第 2 步用哪个环境？\n发送给：<at id=7001></at>"},
                                   {"tag": "button", "text": {"tag": "plain_text", "content": "关闭会话"}}]}}
cc = P.CardContent()
cc.cardHeader.title = "示例答复"
for i, (tag, prop) in enumerate([(1, P.TextProperty(content="[图片]")),
                                 (1, P.TextProperty(content="Upgrade to the latest app version to view the content"))]):
    k = "u%d" % i
    cc.richtext.elementIds.append(k)
    cc.richtext.elements.dictionary[k].tag = tag
    cc.richtext.elements.dictionary[k].property = prop.SerializeToString()
cc.universalCardEntity = pbf(1, "plain_text") + pbf(3, "示例答复") + pbf(4, json.dumps(card_body, ensure_ascii=False))
topic = LA.messages.PushTopicMessages()
x = topic.messages["k301"]; x.id = "301"; x.type = 14; x.fromId = "7050"; x.chatId = "900"; x.chatType = 2
x.rootId = "80"; x.threadId = "80"; x.parentId = "80"; x.createTime = 1764660000; x.status = 1; x.threadMessageType = 2
x.content = cc.SerializeToString(); x.atUserIdList.append(7001)
topic.messagesAtMe["301"] = True
x = topic.messages["k302"]; x.id = "302"; x.status = 2; x.chatId = "900"
ents, at_me = larkagentx.topic_push_entities(topic.SerializeToString())
recalled = []
got = b._topic_push(topic.SerializeToString(), lambda c, m: recalled.append([c, m]))
m = b._message(got[0], "7001", None)
out["topic_push"] = [sorted(ents), at_me, recalled, len(got), m.id, m.type, m.text, m.at_me, m.root_id, m.placement,
                     m.mention_ids]
notice = LA.thread.PushThreadUpdatedNotice(); notice.threadId = "80"; notice.lastMessageId = "303"
out["thread_notice"] = larkagentx.thread_notice(notice.SerializeToString())
inbox = queue.Queue()
for cmd, payload in ((larkagentx.PUSH_TOPIC_CMD, topic.SerializeToString()),
                     (larkagentx.PUSH_THREAD_UPDATED_CMD, notice.SerializeToString())):
    frame = P.Frame(payload=P.Packet(cmd=cmd, payload=payload).SerializePartialToString())
    asyncio.run(b._frame(None, None, frame.SerializePartialToString(), inbox))
out["thread_frames"] = sorted(k for _ in range(2) for k in inbox.get_nowait())
# a card in Feishu's own format with its attachment's @s, and one whose content is kept apart (read with the full classes)
inner = {"body": {"id": "_1", "tag": "body", "property": {"elements": [{"id": "m", "tag": "markdown", "property": {
    "elements": [{"id": "r", "tag": "plain_text", "property": {"content": "第 2 步用哪个环境？发送给："}},
                 {"id": "a", "tag": "at", "property": {"userID": "ou_example_key"}}]}}]}},
         "header": {"id": "h", "tag": "card_header", "property": {"title": {"id": "t", "tag": "plain_text",
                                                                           "property": {"content": "示例答复"}}}}}
full = LA.entities.CardContent()
full.cardHeader.title = "示例答复"
full.jsonCard = json.dumps(inner, ensure_ascii=False)
full.jsonAttachment.atUsers["ou_example_key"].userId = "7001"
full.jsonAttachment.atUsers["ou_example_key"].content = "示例用户"
full.universalHostCardId = "host_example"
full.cardPackInfo.cardText.append("示例卡片文字")
full.cardPackInfo.atUserIds.append(7001)
ex = larkagentx.card_extras(full.SerializeToString())
push = LA.messages.PushMessagesRequest()
x = push.messages["401"]; x.id = "401"; x.type = 14; x.status = 1; x.chatId = "900"; x.fromId = "7050"
x.content = full.SerializeToString()
pmarks = larkagentx.pushed_threads(push.SerializeToString())
s4, d4 = dec.decode_message_content(14, full.SerializeToString())
card = b._message({"msg_id": "401", "chat_id": "900", "msg_type": 14, "from_id": "7050", "content": s4, "content_data": d4,
                   "position": 30, "create_time": 1764660000, "_placement": pmarks["401"]}, "7001", None)
apart = LA.entities.CardContent(); apart.cardHeader.title = "只有标题"; apart.universalHostCardId = "host_2"
s5, d5 = dec.decode_message_content(14, apart.SerializeToString())
b._message({"msg_id": "402", "chat_id": "900", "msg_type": 14, "from_id": "7050", "content": s5, "content_data": d5,
            "position": 31, "create_time": 1764660001,
            "_placement": {"card": larkagentx.card_extras(apart.SerializeToString())}}, "7001", None)
ue = LA.entities.UniversalCardEntity(); ue.bizId = "402"; ue.content.card = json.dumps(inner, ensure_ascii=False)
ue.content.attachment.atUsers["ou_example_key"].userId = "7001"; ue.content.attachment.atUsers["ou_example_key"].content = "示例用户"
cmd, req_cls, resp_cls = gateway.resolve_cmd("entities.BatchPullUniversalCardsByBizRequest")
req = gateway.request_from_dict(req_cls, {"bizId": [{"bizId": "402", "hostCardId": "host_2"}], "bizType": 1})
resp = LA.entities.BatchPullUniversalCardsByBizResponse(); resp.bizResults["402"].card.CopyFrom(ue)
answer = gateway.response_to_dict(resp_cls, resp.SerializeToString())
class Asked:
    def api(self, name, d):
        out["asked"] = [name, d]
        return answer
later = b._message({"msg_id": "402", "chat_id": "900", "msg_type": 14, "from_id": "7050", "content": s5, "content_data": d5,
                    "position": 31, "create_time": 1764660001,
                    "_placement": {"card": larkagentx.card_extras(apart.SerializeToString())}}, "7001", None)
b._fill_cards(Asked(), [later], "7001")
out["full_cards"] = [sorted(ex), ex["at_users"], ex["host"], ex["pack_text"], ex["pack_at"], sorted(pmarks["401"]["card"]),
                     card.text, card.at_me, card.mention_ids, cmd, [b.bizId for b in req.bizId], req.bizType,
                     larkagentx.universal_parts(ue.SerializeToString())["at_users"], later.text, later.at_me]
per = LA.entities.CardContent()
per.cardHeader.title = "示例"
per.jsonCardI18nInfo.i18nJsonCard["zh_cn"] = json.dumps(inner, ensure_ascii=False)
per.attachment.atUsers["ou_example_key"].userId = "7001"; per.attachment.atUsers["ou_example_key"].content = "示例用户"
pex = larkagentx.card_extras(per.SerializeToString())
s6, d6 = dec.decode_message_content(14, per.SerializeToString())
pcard = b._message({"msg_id": "403", "chat_id": "900", "msg_type": 14, "from_id": "7050", "content": s6, "content_data": d6,
                    "position": 32, "create_time": 1764660002, "_placement": {"card": pex}}, "7001", None)
out["per_language"] = [sorted(pex), [f.split(":")[0] for f in pex["fields"]], pcard.text, pcard.at_me]
gc = LA.entities.GeneralCalendarContent()
gc.calendarType = gc.RSVP_CARD
gc.rsvpCardInfo.cardStatus = gc.rsvpCardInfo.UPDATED
gev = gc.rsvpCardInfo.basicEventInfo
gev.summary, gev.description = "示例周会", "不读"
gev.startTime, gev.endTime, gev.startTimezone = 1704067200, 1704070800, "Asia/Shanghai"
gev.meetingRooms.extend(["示例会议室", "示例会议室"])
push = LA.messages.PushMessagesRequest()
x = push.messages["404"]; x.id = "404"; x.type = 18; x.status = 1; x.chatId = "900"; x.fromId = "7050"
x.content = gc.SerializeToString()
cmarks = larkagentx.pushed_threads(push.SerializeToString())
s7, d7 = dec.decode_message_content(18, gc.SerializeToString())
invite = b._message({"msg_id": "404", "chat_id": "900", "msg_type": 18, "from_id": "7050", "content": s7,
                     "content_data": d7, "position": 33, "create_time": 1764660003, "_placement": cmarks["404"]},
                    "7001", None)
out["calendar"] = [cmarks["404"]["calendar"], invite.type, invite.text, larkagentx.general_calendar_text(b"\xff")]
out["files"] = sorted(os.listdir(data))
cache = os.path.join(data, "cache")
cache_entries = os.listdir(cache)
assert (len(cache_entries) == 1 and cache_entries[0].endswith(".pb")
        and os.path.isfile(os.path.join(cache, cache_entries[0]))), cache_entries
out["home"] = os.environ.get("LARKX_HOME") == os.path.join(data, "larkx")

# Both explicit response types above are already roots via the command map. Check the whole existing smoke path.
assert "DESCRIPTOR" not in vars(sys.modules[LA.__name__]), "full lark_all_pb2 loaded during smoke"
assert "sqlalchemy" not in sys.modules, "sqlalchemy loaded during smoke"

from pathlib import Path
from google.protobuf import descriptor_pb2, json_format, message_factory
from protobuf_to_dict import protobuf_to_dict
from openmate_feishu import larkproto
import larkx.proto

assert larkproto.status() == {"installed": True, "fallback": False, "reason": None}
subset_file = LA.messages.PutMessageRequest.DESCRIPTOR.file
command_map = json.loads(Path(larkx.proto.__file__).with_name("cmd_map.json").read_bytes())["by_req"]
roots = (*larkproto.DIRECT_TYPES, *larkproto.API_REQUESTS, *(command_map[name]["resp"] for name in larkproto.API_REQUESTS))
for name in larkproto.API_REQUESTS:
    _, req_cls, resp_cls = gateway.resolve_cmd(name)
    assert req_cls.DESCRIPTOR.file is subset_file, name
    assert resp_cls.DESCRIPTOR.file is subset_file, name
assert not larkproto.status()["fallback"]

old_namespace = LA.messages
assert gateway.resolve_type("abbreviation.AbbreviationEntity").DESCRIPTOR.full_name == "lark.abbreviation.AbbreviationEntity"
full = sys.modules[LA.__name__]
full_file = full.DESCRIPTOR
assert larkproto.status() == {"installed": False, "fallback": True, "reason": "abbreviation"}
assert larkx.proto.lark_all_pb2 is full
assert old_namespace.PutMessageRequest is LA.messages.PutMessageRequest is full.messages.PutMessageRequest
try:
    gateway.resolve_type("messages.NonexistentSmokeType")
except ValueError as exc:
    assert "messages.NonexistentSmokeType" in str(exc)
else:
    raise AssertionError("missing type should raise ValueError")

def same_enum(enum):
    mine, original = descriptor_pb2.EnumDescriptorProto(), descriptor_pb2.EnumDescriptorProto()
    enum.CopyToProto(mine)
    full_file.pool.FindEnumTypeByName(enum.full_name).CopyToProto(original)
    assert mine == original, enum.full_name
    return 1

def same_message(message, namespace=False):
    mine, original = descriptor_pb2.DescriptorProto(), descriptor_pb2.DescriptorProto()
    message.CopyToProto(mine)
    full_file.pool.FindMessageTypeByName(message.full_name).CopyToProto(original)
    if namespace:
        # A top-level namespace keeps its own metadata and only the selected children.
        for index in reversed(range(len(original.nested_type))):
            if original.nested_type[index].name not in message.nested_types_by_name:
                del original.nested_type[index]
        for index in reversed(range(len(original.enum_type))):
            if original.enum_type[index].name not in message.enum_types_by_name:
                del original.enum_type[index]
    assert mine == original, message.full_name
    messages, enums = 1, sum(same_enum(enum) for enum in message.enum_types)
    for child in message.nested_types:
        child_messages, child_enums = same_message(child)
        messages += child_messages
        enums += child_enums
    return messages, enums

counts = [same_message(message, namespace=True) for message in subset_file.message_types_by_name.values()]
out["protocol_types"] = [sum(messages for messages, _ in counts),
                         sum(enums for _, enums in counts) + sum(same_enum(e) for e in subset_file.enum_types_by_name.values()),
                         len(set(roots))]

def scalar(field):
    if field.type == field.TYPE_STRING:
        return "测试-" + field.name
    if field.type == field.TYPE_BYTES:
        return b"\x00\xff" + field.name.encode()
    if field.type == field.TYPE_BOOL:
        return True
    if field.type in (field.TYPE_DOUBLE, field.TYPE_FLOAT):
        return 1.5
    if field.type == field.TYPE_ENUM:
        return field.enum_type.values[-1].number
    return 7

def fill(message, depth=0):
    if depth == 3:
        return
    for field in message.DESCRIPTOR.fields:
        child = field.message_type
        if child is not None and child.GetOptions().map_entry:
            items = getattr(message, field.name)
            key = scalar(child.fields_by_name["key"])
            value = child.fields_by_name["value"]
            if value.message_type is None:
                items[key] = scalar(value)
            else:
                fill(items[key], depth + 1)
        elif field.label == field.LABEL_REPEATED:
            items = getattr(message, field.name)
            if child is None:
                items.append(scalar(field))
            else:
                fill(items.add(), depth + 1)
        elif child is not None:
            fill(getattr(message, field.name), depth + 1)
        else:
            setattr(message, field.name, scalar(field))

for name in dict.fromkeys(roots):
    desc = subset_file.pool.FindMessageTypeByName("lark." + name)
    subset_cls = message_factory.GetMessageClass(desc)
    full_cls = gateway.resolve_type(name)
    assert subset_cls is not full_cls, name
    sample = full_cls()
    fill(sample)
    payload = sample.SerializeToString(deterministic=True)
    original = full_cls.FromString(payload)
    mine = subset_cls.FromString(payload)
    for preserve in (False, True):
        assert json_format.MessageToDict(mine, preserving_proto_field_name=preserve) == json_format.MessageToDict(
            original, preserving_proto_field_name=preserve), name
    assert protobuf_to_dict(mine) == protobuf_to_dict(original), name
    assert mine.SerializeToString(deterministic=True) == original.SerializeToString(deterministic=True) == payload, name
assert "sqlalchemy" not in sys.modules, "full protobuf fallback should not initialize the package"
sys.stdout.write(json.dumps(out, ensure_ascii=False))
'''


@unittest.skipUnless(PYTHON, "set OPENMATE_LARKX_PYTHON to the Python LarkAgentX is installed in")
class RealLarkAgentXTest(unittest.TestCase):
    def test_backend_under_the_real_package(self):
        with tempfile.TemporaryDirectory(prefix="openmate-smoke-") as data:
            res = subprocess.run([PYTHON, "-I", "-B", "-c", INSIDE, os.path.join(ROOT, "core"), EXT_DIR, data],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120, cwd=tempfile.gettempdir())
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace")[-2000:])
        out = json.loads(res.stdout)
        self.assertEqual(out["commit"], "97ad48e69e34bd8c78ee30f795b7c3759dd81659")
        self.assertEqual(out["backend"], "LarkXBackend")
        self.assertEqual(out["regions"], ["飞书", "Lark"])
        self.assertEqual(out["text"], ["TEXT", "请看 @我@所有人", True, True, "90", False])
        self.assertEqual(out["image"], ["IMAGE", "", True, "image", 640, ["image", "900", "72", "img_v3_example"]])
        self.assertEqual(out["post"], "周报\n本周完成")
        self.assertEqual(out["send"], ["900", "90", "90", True], "a thread reply")
        self.assertEqual(out["quote"], ["85", "85", False], "a quote that stays in the main stream")
        self.assertEqual(out["pushed_done"], {"900": 1763000000.5}, "a chat moved to 完成, read from a real push")
        self.assertEqual(out["pushed_inbox"], {}, "back in the inbox: nothing")
        self.assertTrue(out["push_cmd"])
        self.assertEqual(out["ask"], [1009, [["900", 1]]])
        self.assertEqual(out["answer"], {"900": 1763000003.0})
        self.assertEqual(out["pushed_groups"], [["910", "改过的名字", "group", 3], ["914"]],
                         "a real push: renamed (members kept), a new group read again soon")
        self.assertEqual(out["groups_page"], [82, 2, 100, ["910", "913"], True, 77, {"910": 5}])
        self.assertEqual(out["group_info"], [64, ["910"], True, 5000])
        self.assertEqual(out["reactions_changed"], [["71", "72"]], "anyone's change, for the Messages page")
        self.assertEqual(out["reaction_counts"], {"71": [{"key": "DONE", "count": 2, "mine": True}]},
                         "counts and the account's own part, decoded by the real classes")
        self.assertEqual(out["mark_read"][0], [["71"]], "the account's own reaction reaches the archive's listener")
        self.assertEqual(out["mark_read"][2:], ["910", 40, ["71"]], "what LarkAgentX's own mark_read sends")
        self.assertEqual(out["usearch"], [
            [{"id": "71", "chat": "910", "chat_name": "", "sender": "7002", "sender_name": "张三", "position": 9,
              "at": 1763000000.0, "text": "明天上线", "dm": False}], True, 1, 1,
            [["doxA1", "doc", "docx", "周报模板"], ["wikB2", "wiki", "wiki", "周报汇总"]]],
            "Feishu's own search over messages and documents, its requests parsed strictly by the real types")
        self.assertEqual(out["read_receipts"], {"read_count": 2, "unread_count": 1, "read_user_ids": ["7002", "7003"],
                                                "unread_user_ids": ["7004"]})
        self.assertEqual(out["read_states"], {"910": {"unreadable": False, "read_position": 38, "last_position": 40,
                                                      "done": True, "done_at": 1763000000.5},
                                              "911": {"unreadable": True}})
        self.assertEqual(out["read_asked"], ["usearch.UniversalSearchRequest"] * 4 + [
            "messages.PullMessageReadStateRequest", "chats.PullChatsByIdsRequest", "feed.PullFeedCardsByIdsRequest"])
        self.assertIsInstance(out["mark_read"][1], int)
        self.assertEqual(out["reactions"], [[["71"]], 24, ["71", "73"], {"73": 1763000000.0}],
                         "a real push names the message with the account's reaction; a real answer's own status")
        none = {"thread_type": 2, "thread_known": True, "send_to_chat": False, "sync_type": 0, "sync_related": "",
                "sync_root": "", "status": None, "chat_id": "", "edited": None, "at_users": []}
        self.assertEqual(out["pushed_threads"], [
            ["81", dict(none, sync_type=2, sync_related="82", sync_root="80"), "sync"],
            ["83", dict(none, send_to_chat=True), "send"],
            ["84", none, ""],
            ["85", dict(none, thread_type=0, thread_known=False), ""],
            ["86", dict(none, thread_type=0), ""],
            ["87", dict(none, thread_type=0, thread_known=False, status=3, edited=True), ""],
            ["88", dict(none, thread_type=0, thread_known=False, edited=True), ""],
            ["89", dict(none, thread_type=0, thread_known=False, edited=True), ""],
            ["90", dict(none, thread_type=0, thread_known=False), ""],
            ["91", dict(none, thread_type=0, thread_known=False, status=1, edited=False), ""],
            ["92", dict(none, thread_type=0, thread_known=False, status=2, chat_id="900"), ""],
            ["93", dict(none, thread_type=0, thread_known=False, status=2, chat_id="900"), ""]],
            "where pushed messages show, read from a real push; an unset thread kind is told from a quote's 0; edits")
        self.assertEqual(out["recall_push"], [["900", "201"], "202", True])
        self.assertEqual(out["live_counts"], [
            {"messages": 2, "channelInvisibleMessages": 1}, 2,
            {"isVisible": True, "isVisibleV2": False, "status": "NORMAL", "aiInfo": True, "setContentGray": True}],
            "the live link's counts and the empty messages' flags, read from LarkAgentX's own classes")
        self.assertEqual(out["code_cut"], ["/stop\nSELECT 1\n\na = 1\nb = 2", "@我 /stop"],
                         "an @自己 request keeps code blocks (no bare /stop then); the message's text as before")
        self.assertEqual(out["code_first"], "    def a():\n        pass", "a code block first keeps its indents")
        self.assertEqual(out["also_to_chat"], ["900", "80", "81", True, True, False, "也发到群里", 5],
                         "into the thread, also to the chat, quoting the request")
        self.assertEqual(out["also_to_chat_send"], ["83", False, True])
        self.assertEqual(out["docs_block"], [" /stop", "/stop"], "a DOCS block is no document: no [文档] in front")
        self.assertEqual(out["mentions"], [
            [["at", "7002", "@李四"], ["text", " 请 "], ["at", "7001", "@张三"], ["text", " 看"]],
            [5, 5], [7002, 7001], "@李四 请 @张三 看", "@李四 请 @张三 看",
            "@李四 请 @张三 看", "80", False, True, 5], "real @s, read back by LarkAgentX's classes and our own reader")
        bold = {"fontWeight": "bold"}
        words = "@李四\n结论：看 文档 https://example.com/d\n一项 @张三\n二项\n三\n改 `a.py`\n```py\nx = 1\n```"
        self.assertEqual(out["formatted"], [
            2, "900", "80", "80", True, [7002, 7001],
            [["DOCS", True, "", [
                ["P", True, "", [["at", "7002", "@李四"]]],
                ["P", True, "", [["text", "结论", bold], ["text", "：看 ", {}],
                                 ["a", "https://example.com/d", "文档", "文档", True, 3]]],
                ["UL", True, "0800", [["LI", True, "", [["text", "一项 ", {}], ["at", "7001", "@张三"]]],
                                  ["LI", True, "", [["text", "二项", {}]]]]],
                ["ol", 3, [["LI", True, "", [["text", "三", {}]]]]],
                ["md", "改 `a.py`"], ["md", "```py\nx = 1\n```"]]]],
            [5, 5], [6], [49, 49], [["fontWeight", "bold"]], {"fontWeight": [0]}, words, 1, words, words, words, 5],
            "a formatted text: a POST in the place a text would go, its tree as the web client's, read back the same")
        self.assertEqual(out["recall"], [9, ["id"], "101"], "the delete-message request: the message's id alone")
        self.assertEqual(out["reread"], ["示例答复\n第 2 步用哪个环境？发送给：@示例用户", True, ["7001"], ["8.7.11"], ["8"]],
                         "a card with no body read again by its id as a newer client (that post only): its content and @")
        self.assertEqual(out["newer_api"], [["5.7.0", "8.7.11", "5.7.0"], ["1109003"], ["dict", "dict", "dict"]],
                         "the card ask once more as a newer client: that post only, through LarkAgentX's own api")
        self.assertEqual(out["newer_post"], [True, ["ok", "ok", "ok"], ["5.7.0", "8.7.11", "5.7.0"], ["3.9.32"], ["5"]],
                         "LarkAgentX's own post, through the headered requests: a newer command version on that post only")
        self.assertEqual(out["topic_push"], [
            ["k301", "k302"], {"301": True}, [["900", "302"]], 1, "301", "CARD", "示例答复\n第 2 步用哪个环境？\n发送给：",
            True, "80", "thread", ["7001"]],
            "a bot's newer card in a thread, from a real thread push: its entity's words (not the upgrade stand-in, not"
            " its button), @ the account by the push and the entity's @ list; a recalled one goes to on_recalled")
        self.assertEqual(out["thread_notice"], {"threadId": "80", "lastMessageId": "303"})
        self.assertEqual(out["per_language"], [
            ["at_users", "card_id", "fields", "host", "i18n_json"], ["cardHeader", "attachment", "jsonCardI18nInfo"],
            "示例\n示例答复\n第 2 步用哪个环境？发送给：@示例用户", True],
            "a card kept per language, its @s in the other attachment; which fields it has, by name and size")
        users = {"ou_example_key": {"id": "7001", "name": "示例用户"}}
        self.assertEqual(out["full_cards"], [
            ["at_users", "card_id", "fields", "host", "pack_at", "pack_at_all", "pack_json", "pack_text"], users,
            "host_example", ["示例卡片文字"], ["7001"],
            ["at_users", "card_id", "fields", "host", "pack_at", "pack_at_all", "pack_json", "pack_text"],
            "示例答复\n第 2 步用哪个环境？发送给：@示例用户", True, ["7001"], 1109003, ["402"], 1, users,
            "只有标题\n示例答复\n第 2 步用哪个环境？发送给：@示例用户", True],
            "the full classes read what LarkAgentX's leave out of a card: its attachment's @s (an @ of the account), its"
            " host, its pack; a push's marks carry them; a card kept apart is asked for by its message id and read")
        self.assertEqual(out["thread_frames"], ["thread_notice", "topic"], "both thread pushes are read off the loop")
        self.assertEqual(out["as_image"], [5, "tok_example", False, "900", "80", "80", True, 5],
                         "a picture in the thread a text would go to: type IMAGE, only the upload's token")
        self.assertEqual(out["image_token"], [True, ""], "the upload's answer read by its class (a long token too)")
        self.assertEqual(out["as_new_topic"], [True, "902", "", False, 4, True, [7001], 5, True, 5, "tok_example"],
                         "larkx #1755: a new topic of a thread-first group marked so (field 10), its @s and its"
                         " picture kept, no root and no reply-in-thread mark")
        self.assertEqual(out["refusals"], [[3, 230002, "Bot/User can NOT be out of the chat."], None, "-1", None,
                                           "7400000000000000001", [-7, "没有权限"]],
                         "larkx #1755: a packet whose status is not 0 read as a refusal with LarkError's code and"
                         " cleaned words; a negative id is in a packet of status 0 (send() refuses it); an answer"
                         " with an id is no refusal; a code below zero and the user-facing message read too")
        self.assertEqual(out["avatars"], [
            "https://internal-api-lark-file.feishu.cn/static-resource/v1/v3_example_group~?image_size=240x240"
            "&cut_type=&quality=&format=image&sticker_format=.webp", "", None, ""],
            "a group's picture from its record's key; none: \"\" (asked, it has none); a record without the field says"
            " nothing (None: a known picture stays); a key that is no key: none")
        self.assertEqual(out["pictures"], [True, [523, 1568], None, "image/jpeg", [1568, 784]],
                         "with the real Pillow: a whole small one as it is, a phone's portrait upright, a cut-off one"
                         " left out (the hub would drop it), an animated sticker drawn again, a big one drawn smaller")
        self.assertEqual(out["deeper"][0][0] < 30 and out["deeper"][0][1] > 220, True,
                         "a 16-bit picture drawn again keeps its levels (not all white): %r" % (out["deeper"][0],))
        self.assertEqual(out["deeper"][1:], [True, True], "a PNG without its end is not sent as it is; a bomb is"
                                                          " not handed on")
        self.assertEqual(out["files"], ["cache"], "only the protocol cache is written to the data directory")
        self.assertEqual(out["as_file"], [3, "file_v3_example", "周报.pdf", 1234, "application/pdf", False, "900", 5,
                                          1234, {"1": 99}, [1, 99], "u1", 0, ["count", "position", "version"], True],
                         "a file message of its own (send_file) and the upload's and the pinned chats' messages, in"
                         " the slim definitions")
        self.assertEqual(out["protocol_types"], [893, 301, 60])
        invite = "[日程已更新] 示例周会\n2024-01-01 08:00–09:00 Asia/Shanghai\n示例会议室"
        self.assertEqual(out["calendar"], [invite, "GENERAL_CALENDAR", invite, ""],
                         "a calendar invitation read from its own bytes with the pruned classes; bytes that do not read:"
                         " nothing")
        self.assertTrue(out["home"])
        self.assertEqual(res.stderr, b"Loaded full LarkAgentX protobuf definitions for abbreviation\n",
                         "only OpenMate's deliberate protobuf fallback is logged")

    def test_the_launcher_becomes_the_larkx_python(self):
        sys.path.insert(0, os.path.join(ROOT, "tests"))
        from harness import StdioHub

        for commit, state in ((None, "not_signed_in"), ("1" * 40, "not_configured")):
            data = tempfile.mkdtemp(prefix="openmate-smoke-")
            self.addCleanup(shutil.rmtree, data, True)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENMATE_", "PERSONA_", "PYTHON"))}
            env["PERSONA_EXTENSION_DATA"] = data
            p = subprocess.Popen([sys.executable, LAUNCHER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=env)
            try:
                hub = StdioHub(p.stdout, p.stdin)
                config = {"larkx_python": PYTHON}
                if commit:
                    config["larkx_commit"] = commit
                hub.request("initialize", {"protocol": 1, "hub": {}, "extension": {"id": "openmate-feishu", "data_dir": data},
                                           "config": config}, timeout=60)
                deadline = time.monotonic() + 60
                while True:
                    st = hub.request("connector.status", {"contribution": "matefeishu"}, timeout=60)
                    if st["state"] not in ("error", "starting") or time.monotonic() > deadline:  # both pass on their own
                        break
                    time.sleep(0.1)
                self.assertEqual(st["state"], state, st)
                if commit:
                    self.assertIn("版本不对", st["error"])
                cmd = subprocess.run(["ps", "-o", "command=", "-p", str(p.pid)], stdout=subprocess.PIPE,
                                     timeout=10).stdout.decode("utf-8", "replace")
                self.assertIn(PYTHON + " -I -B " + LAUNCHER, cmd)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(5)
                for f in (p.stdin, p.stdout, p.stderr):
                    f.close()


if __name__ == "__main__":
    unittest.main()
