"""The Feishu / Lark backend through LarkAgentX (github.com/cv-cat/LarkAgentX, the package `larkx`).

LarkAgentX is installed by the user (the setting larkx_python) at the commit this file is written against
(larkx_commit, checked by pin.verify); it is never shipped with the extension. This module only calls its API:
the QR sign-in (larkx.auth.QrLogin), the session (larkx.auth.LarkAuth, larkx.client.LarkClient), the push
decoding (larkx.proto.decoders), the send packet (larkx.proto.builders), history by position, search, chat and user
lookups, the generic gateway call (LarkClient.api) and media downloads (larkx.media). The live connection is our own
loop over those pieces, so it can say when it is really up and stop when asked.

Credentials: LarkAuth keeps cookies, the device id, the app key, the user id and the CSRF token, and writes them to a
JSON file whenever it changes them. Here its file is _NoDisk: it never exists and what is written is dropped, so the
sign-in lives only in memory and in the dict handed to the core (LoginDone.credentials at sign-in, on_credentials
when LarkAgentX changed it), which the core seals in the hub's connector secrets. LARKX_HOME points into the
extension's data directory, so the only thing LarkAgentX creates on disk is that empty directory. Its loguru output
is switched off (its messages can carry URLs with tickets), and its .env loading is skipped: the settings come from
Persona.

Errors are BackendError with a Chinese sentence and never the text of a library's exception (it can hold a URL with
a ticket or a proxy's password), a token, a cookie or a message body.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import html
import importlib
import json
import logging
import os
import queue
import re
import secrets
import sys
import threading
import time
import types
import zlib
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlsplit

from openmate_core.backend import (Account, Backend, BackendError, Chat, CredentialsExpired, DocMention, LoginDone, LoginQR,
                                   Media, Message, Person, RecentChatsPage, RestoreReady, SendRejected, SignInRefused)
from openmate_core import markup
from openmate_core.textutil import mention_spans, span_pieces

from . import DLP_BLOCKED_TEXT, larkproto, launch, pin  # DLP_BLOCKED_TEXT: a blocked message's note (Message.blocked)
from .richmd import rich_markdown  # a rich text as safe Markdown for the thread page (it reads helpers here lazily)

log = logging.getLogger("openmate.larkx")

DEFAULT_COMMIT = "97ad48e69e34bd8c78ee30f795b7c3759dd81659"
REGION_LABELS = {"feishu": "飞书", "lark": "Lark"}
NO_PYTHON = "还没有设置 LarkAgentX 的 Python（larkx_python）：请先自己安装 LarkAgentX，再在扩展设置里填它的 Python 路径"
SOCKS_MISSING = ("系统代理是 SOCKS 代理，但 LarkAgentX 的 Python 里没有装 python-socks：请在这个 Python 里执行 "
                 "pip install python-socks，或者在扩展设置里填一个 http:// 代理")
REF_PREFIX = "lx1"

# LarkAgentX's message types (larkx.proto.decoders.MSG_TYPE_NAMES) that the core names differently
CORE_TYPES = {"MEDIA": "VIDEO", "SHARE_GROUP_CHAT": "SHARE_CHAT", "SHARE_USER_CARD": "SHARE_USER"}
MEDIA_KINDS = {5: "image", 3: "file", 15: "video", 7: "voice", 10: "sticker"}
IMG_TAG = 2  # RichTextElement.Tag IMG: a picture inside a rich text (a POST's)
MEMBERS_TTL = 300.0  # a chat's members (chat_members) kept this long for a session
MEMBERS_PAGE = 100  # chatters per chats.PullChatChattersRequest…
MEMBERS_PAGES = 20  # …at most this many pages (2000 people and bots; a longer list is marked partial)
TEXT, POST, SYSTEM, CARD = 4, 2, 6, 14
IMAGE = 5
IMAGE_MOST = 10 << 20  # a picture sent (the core checks and copies it first: images.take)
# a file sent (send_file, Persona's Messages page): its message type, at most this big, uploaded in parts this big as
# file type 1 (pan.CompleteFileUploadRequest.FileType); the upload's id is the file's key. After nwverse/persona-extensions
# extensions/larkx/src/larkx_persona/real.py (MESSAGE_FILE, UPLOAD_*) at 4a1d71b580ab9674d455bf4bf9396832a97e6487
FILE = 3
FILE_MOST = 30 << 20
UPLOAD_FILE_TYPE = 1
UPLOAD_PART = 4 << 20
UPLOAD_WAIT = 60
_UPLOAD_KEY = re.compile(r"[\w\-.]{1,200}")  # fullmatch
SHORTCUT_CHAT = 1  # feed.Shortcut.Type CHAT: a chat pinned to the top of the account's feed (置顶)
SHORTCUTS_MOST = 100  # pinned items asked for in one feed.PullShortcutsRequest
MERGE_FORWARD, CALENDAR, SHARE_CALENDAR_EVENT, GENERAL_CALENDAR = 11, 12, 16, 18
# message types whose text an older version read poorly: their chats are read again once (core: render_version)
RENDER_VERSION = "11"  # 7: a text whose content is empty takes the links of its preview hang points; 8: DLP marks;
# 9: a newer card (JSON 2.0) is read from its entity, not from the "upgrade to the latest version" text older clients get;
# 10: a card in Feishu's own format read block by block, and one whose content is kept apart read by its message id;
# 11: a card's links and link buttons with their addresses, its fields and dividers; a calendar invitation
# (GENERAL_CALENDAR) read from its own bytes
DLP_IN_PROGRESS, DLP_BLOCK = (1, "IN_PROGRESS"), (3, "BLOCK")  # Message.ContentState.dlpReviewState
RERENDER_EMPTY = ("TEXT", "POST")  # 6: a text that is only a link (an A element) was read as nothing
RERENDER_TYPES = ("CARD", "CALENDAR", "SHARE_CALENDAR_EVENT", "GENERAL_CALENDAR", "MERGE_FORWARD")
CARD_TEXT_MOST = 4000
TREE_LIST_MOST = 8
# in a card's JSON: what is drawn as text, and what is not (buttons, pickers, styles, links, the other languages)
_CARD_TEXT_KEYS = ("content", "text", "title", "subtitle", "plain_text", "lark_md", "label", "placeholder_text")
_CARD_SKIP_KEYS = {"style", "styles", "color", "font", "action", "actions", "behaviors", "url", "multi_url", "href",
                   "img_key", "image_key", "icon", "token", "payload", "value", "confirm", "extra", "config",
                   "i18n_header", "i18n_elements", "en_us", "ja_jp", "fallback", "tag", "template", "id", "element_id"}
_CARD_SKIP_TAGS = {"button", "action", "overflow", "select_static", "select_person", "multi_select_static",
                   "date_picker", "picker_time", "picker_datetime", "input", "img", "image", "hr", "checker"}
_ID_LIKE = re.compile(r"^[0-9a-fA-F-]{8,}$|^\d+$|^https?://")
# what Feishu puts in a newer card (JSON 2.0) for clients too old to draw it, in place of its content
CARD_TOO_NEW = re.compile(r"(?:\[图片\]\s*)?(?:Upgrade to the latest (?:app )?version to view (?:the|this) content\.?"
                          r"|请升级(?:至|到)最新版本(?:的)?(?:客户端|飞书)?[，,]?\s*(?:以)?查看(?:此|该)?(?:消息|内容)。?)"
                          r"(?:\s*\[图片\])?", re.I)
# a card's Markdown, read as words: an @ (<at id=…>name</at>, its name, else the id), a link as its words and its http(s)
# address without parameters (they may carry tokens: card_link), an image left out, the inline styles' tags and ** dropped
# (bounded: a card full of unclosed "<at " must not take seconds)
_CARD_AT = re.compile(r"<at\b([^<>]{0,300})>(.{0,300}?)</at>|<at\b([^<>]{0,300})/>", re.I | re.S)
_CARD_AT_ID = re.compile(r"\b(?:user_id|open_id|union_id|id)\s*=\s*[\"']?([^\"'\s>/]+)", re.I)
_MD_IMAGE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")
_MD_LINK = re.compile(r"\[([^\]\n]*)\]\(((?:[^()\s]|\([^()\s]*\))+)\)")  # its words, its address
CARD_RULE = "——"  # a card's divider (hr), a line of its own
_MD_STYLE_TAGS = re.compile(r"</?(?:font|text_tag|u|i|b|em|strong|del|s|local_datetime|number_tag|link|person)\b[^>]*>",
                            re.I)
# a link's parameters (they may carry tokens): its path (Chinese in it too) up to a space or a bracket, then its
# parameters up to a space, a bracket, a Chinese character or a full-width mark (the words after it)
_CARD_ACTION_URL = re.compile(r"/lark/card/api/action|//internal-api[.-]")  # a card's button endpoint: no link to read
_URL_PARAMS = re.compile("(https?://[^\\s?#()<>\\[\\]]+)[?#]"
                         "[^\\s()<>\\[\\]\u3000-\u303f\uff00-\uffef\u3400-\u9fff\U00020000-\U0003134f]*")
_LEADING_ID = re.compile(r"^(\s*)(\d{15,20}):", re.M)
_CJK = re.compile(r"[\u3400-\u9fff]")
_ASCII_WORD = re.compile(r"^[A-Za-z0-9_.:#/@%+=-]+$")  # an identifier, a key, a colour or a path: not words
CHAT_P2P = 1
THREAD_REPLY = 2  # entities.Message.ThreadMessageType THREAD_REPLY_MESSAGE: a reply in a thread
READS_ASK_MOST = 50  # messages one my_reads asks about at most
SYNC_TARGET, SYNC_SOURCE = 1, 2  # entities.Message.SyncToChatMessageType: a thread reply's copy in the main stream, the reply
SYNCED_KEEP = 500  # how many messages' "also in the main stream" marks are remembered (a reply copies the request's)
AT_TAG = 5
STATUS_NORMAL, STATUS_DELETED, STATUS_MODIFIED = 1, 2, 3  # entities.Message.Status
CODE_BLOCK_TAGS = (31, 37)  # CODE_BLOCK, CODE_BLOCK_V2: their own properties, not a TextProperty
# DOCS (22) included: the newer rich text's block around its paragraphs (not a document; read "[文档]" before)
BLOCK_TAGS = frozenset((3, 4, 14, 22, 23, 24, 25, 26, 27, 28, 29, 31, 32, 37, 39, 40, 41, 42, 43, 44, 45, 46, 49))
# RichTextElement.Tag: P, FIGURE, DIV, H1-H3, UL, OL, LI, QUOTE, CODE_BLOCK, HR, CODE_BLOCK_V2, TABLE…, COLUMNS, COLUMN,
# H4-H6, MARKDOWN: blocks (a new line where one starts, in an @自己 request); B, I, U, LINK, CODE, A run on in the line
MARKDOWN_TAG = 49  # a block of Markdown the clients render (MarkdownProperty: its source in field 1)
PUSH_CMD = 6
PUSH_DOC_FEED_CMD = 14004  # improto.Command.PUSH_DOC_FEED: a document's notices (comments, @-mentions…)
PUSH_FEED_CARDS_CMD = 1002  # feed.PushFeedCardsRequest: feed cards changed, among them chats moved to 完成 (done)
FEED_DONE = (2, "DONE")  # entities.FeedType of a card in 完成, as a number (protobuf_to_dict) or a name (MessageToDict)
FEED_INBOX = (1, "INBOX")  # …and of one in the message list
FEED_CHAT = (1, "CHAT")  # entities.FeedCard.Type of a chat's card
FEED_TYPE_CODES = {"CHAT": 1, "THREAD": 4, "TOPIC": 7, "APP_CHAT": 8, "MSG_THREAD": 11}
FEED_GONE = (2, 3, "PENDING_DELETE", "DELETED")  # entities.FeedCard.Status of a card on its way out
FEED_UNREAD_AT = (3, "3", "UNREAD_AT")  # entities.PriorityInfo.PriorityMsgType
DONE_ASK_MOST = 50  # chats asked about in one feed.PullFeedCardsByIdsRequest
PUSH_CHATS_CMD = 18  # chats.PushChatsRequest: chats changed (a group made, joined, renamed, left, dissolved)
# a thread's messages may come on their own command, not PUSH_CMD: seen 2026-12-02, a bot's two replies in a thread of
# an ordinary group (the account's own question its root) never came as PUSH_CMD, only the root's change did
PUSH_TOPIC_CMD = 8320  # messages.PushTopicMessages: messages of threads (and which of them @ the account)
PUSH_THREAD_UPDATED_CMD = 8110  # thread.PushThreadUpdatedNotice: a thread's newest message changed (its id)
THREAD_CMDS = (92, 5065, 8104, 8106, 8113, 8115, 8117, 8119, 8122, 8128)  # other thread pushes: noted once, not read
THREAD_FETCH_WAIT = 3.0  # a thread's newest message that no push brought this long after the notice: read by its id
THREAD_FETCH_PER_MINUTE = 20  # at most this many such reads a minute
PUSHED_KEEP = 4000  # ids of messages pushes brought, remembered (a notice of one of them asks for nothing)
THREAD_READ_MOST = 50  # messages of a thread read back at once (thread_history)
CARDS_ASK = "entities.BatchPullUniversalCardsByBizRequest"  # a message's universal card, by its message id
CARDS_REREAD = "messages.PullMessagesByIdsRequest"  # a card's message read again as a newer client (newer_api)
CARD_REREAD_AGAIN = 600.0  # a card read again with no body is not read again before this long (an edit's push may)…
CARD_REREAD_TRIES = 3  # …and at most this often in CARD_ASK_OFF; HTTP errors 3 times in a row: not read again that long
CARD_KEEP = 2000  # cards whose last reading with a body is kept (one read later without it shows that, never less)
CARD_DUE_MOST = 50  # pushed cards (an edit as it goes) left for after their wait, to be read once more then…
CARD_DUE_EVERY = 5.0  # …looked at this often while some are waiting; one that could not be read is tried again
CARD_DUE_AGAIN = 30.0  # this long after…
CARD_DUE_TRIES = 3  # …this many times in all
CARDS_ASK_MOST = 50  # cards asked for at once (CARDS_ASK)
CARD_HOLES_KEEP = 500  # cards read with no words, waiting to be asked for by their message id
CARD_ASK_TRIES = 3  # …asked for at most this often (a failed ask leaves it for the next read)
CARD_PUSH_ASKS_PER_MINUTE = 30  # pushed cards asked for at once as they come, at most this many a minute…
CARD_PUSH_AGAIN = 60.0  # …and the same one (a card edited as it goes) at most this often
CARD_ASK_OFF = 6 * 3600.0  # the service refused asking for cards (an HTTP error) 3 times in a row: not asked this long
CARD_LOCALES = ("zh_cn", "zh-CN", "zh_CN", "en_us", "en-US", "en_US")  # a card kept per language: the one read first
BIZ_MESSAGE = 1  # entities.BizType MESSAGE: a card that is a message's
PUSH_REACTIONS_CMD = 27  # reactions.PushReactions: a message's reactions changed
REACTIONS_ASK_MOST = 50  # messages asked about in one reactions.PullReactionsRequest
GROUPS_JOINED = 2  # chats.PullGroupChatsRequest.Type JOIN: the groups the account is in
GROUPS_PAGE = 100  # group ids per PullGroupChatsRequest…
GROUPS_PAGES = 200  # …at most this many pages (20000 groups)
GROUPS_INFO_MOST = 50  # groups per PullChatsByIdsRequest
GROUPS_EVERY = 6 * 3600.0  # reconcile membership this often while the link is up
GROUPS_DETAILS_EVERY = 24 * 3600.0  # revisit known groups together once a day
GROUPS_MISS_TTL = 3600.0  # a visitor may have joined since the last lookup
GROUPS_SCAN_MAX_AGE = 10 * 60.0
GROUPS_PAGE_TRIES = 3  # after this many failures at one cursor, publish what we can
GROUPS_SPACING = 60.0
GROUPS_BACKOFF_MAX = 15 * 60.0
CHAT_GROUP_TYPES = (2, 3, "GROUP", "TOPIC_GROUP")  # entities.Chat.Type of a group
MENTIONS_MOST = 20  # people one message @-s at most
TOPIC_MODE_KEEP = 2000  # groups in topic mode remembered (_topic_mode)…
TOPIC_MODE_TTL = 3600.0  # …this long (a group may be switched back; a refusal teaches it again)
_READS_ONLY = threading.local()  # LarkXBackend.reads_only: this thread's reads ask nothing that changes things
OPEN_CHAT_ID = re.compile(r"oc_[A-Za-z0-9_-]{1,120}")  # a chat's open-platform id as the service's records say it
TOPIC_REFUSAL = 5801  # the error code of Feishu's refusal of a new message to a group in topic mode
ERROR_WORDS_MOST = 120  # characters of Feishu's own error message said with a refused send (_clean_words)
TOPIC_TOO_OLD = "这个群的消息以话题形式展示，飞书要求更新的客户端才能在里面开新话题，这次没有发出；回复群里已有的话题可以发"
# A group in topic mode takes a new message (as a topic of its own) only from a client whose x-command-version is
# newer than the one LarkAgentX names (5.7.0: refused with TOPIC_REFUSAL, "update to the latest version"); the same
# packet with this one goes through (probed 2026-11-24, Feishu 8.7.x). Only that send carries it (newer_post).
NEWER_COMMAND_VERSION = "8.7.11"
CHAT_NOT_MEMBER = (2, 3, "VISITOR", "THREAD_FOLLOWER")  # entities.Chat.Role of one who only looks in
DOC_MENTION_TYPES = ("MENTION", "COMMENT", "REPLY", "1", "2", "3")  # DocMessage.Type

FIRST_POSITION = 1  # LarkAgentX reads history from position 1 up
HISTORY_ROUNDS = 4  # gaps (recalled messages) are filled by asking for older positions at most this often
CHAT_TTL = 600.0
NAME_TTL = 6 * 3600.0
NAME_MISS_TTL = 600.0
CACHE_PRUNE_INTERVAL = 60.0
QR_LIFE = 300.0
QR_KEEP = 4
WS_MAX = 32 << 20
OPEN_TIMEOUT = 20.0
DELIVER_JOIN = 10.0
DELIVER_BACKLOG = 200  # pushed items waiting this many to be handed to the core: said in the log…
DELIVER_NOTE_EVERY = 60.0  # …at most once a minute, as is each kind of failure in handing one over
DELIVER_DEAD = "处理飞书推送的线程意外停了：重新连接，断开前收到的消息由补读读回"


_TAGS = re.compile(r"</?[a-zA-Z][^>]*>")


# ---------------------------------------------------------------- settings and loading


def proxy_setting(value) -> str:
    """The http_proxy setting, checked: an http:// or https:// proxy, or "" for the system's."""
    s = str(value or "").strip()
    if not s:
        return ""
    u = urlsplit(s)
    try:
        u.port
    except ValueError:
        u = None
    if u is None or u.scheme not in ("http", "https") or not u.hostname:
        raise BackendError("代理只支持 http:// 或 https:// 开头的地址，例如 http://127.0.0.1:7890；留空就用系统设置", "config")
    return s


def use_proxy(url: str, env) -> None:
    """Send this process's requests (requests) and the live connection (websockets) through url. Both read the
    *_proxy variables; wss_proxy wins over a SOCKS proxy in the environment for websockets."""
    for name in ("http_proxy", "https_proxy", "ws_proxy", "wss_proxy"):
        env[name] = url
        env[name.upper()] = url


def _skip_dotenv() -> None:
    """larkx.config loads a .env file from wherever it finds one; the settings come from Persona instead."""
    try:
        import dotenv
    except ImportError:
        return
    dotenv.load_dotenv = lambda *a, **k: False


_extra_headers = threading.local()  # headers this thread's next gateway posts carry (newer_post), else none


class _HeaderedRequests:
    """What LarkAgentX's client module calls `requests`: the requests module itself, except that a post carries the
    headers the calling thread set (newer_post) over the ones LarkAgentX made. Nothing else changes, and no other
    module or thread sees it."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def post(self, *args, **kwargs):
        extra = getattr(_extra_headers, "value", None)
        if extra:
            kwargs["headers"] = dict(kwargs.get("headers") or {}, **extra)
        return self._real.post(*args, **kwargs)


def _headered(client_module) -> None:
    """Put _HeaderedRequests in place of LarkAgentX's client module's requests (once)."""
    real = getattr(client_module, "requests", None)
    if real is not None and not isinstance(real, _HeaderedRequests):
        client_module.requests = _HeaderedRequests(real)


@contextlib.contextmanager
def _as_newer_client():
    """This thread's gateway posts, while it lasts, as a newer client (x-command-version NEWER_COMMAND_VERSION)."""
    old = getattr(_extra_headers, "value", None)
    _extra_headers.value = {"x-command-version": NEWER_COMMAND_VERSION}
    try:
        yield
    finally:
        _extra_headers.value = old


def newer_post(client, pkt):
    """client._gateway_post(pkt) as a newer client: x-command-version NEWER_COMMAND_VERSION on this post only. Only
    for a new message a group in topic mode refused (TOPIC_REFUSAL), once."""
    with _as_newer_client():
        return client._gateway_post(pkt)


def newer_api(client, name: str, data: dict):
    """client.api(name, data) as a newer client, this request only. Only for a card with no body: reading its message
    again by id (CARDS_REREAD: Feishu leaves a newer card's content out for the version LarkAgentX names, the
    "upgrade" stand-in in its place), and asking for it (CARDS_ASK) once more after the gateway refused it to that
    version (the user's choices, 2026-12-03)."""
    with _as_newer_client():
        return client.api(name, data)


def load_larkx(data_dir: str, region: str) -> types.SimpleNamespace:
    """The parts of LarkAgentX this backend calls, imported in this interpreter."""
    os.environ["LARKX_HOME"] = os.path.join(data_dir, "larkx")
    os.environ["LARKX_REGION"] = region
    _skip_dotenv()
    try:
        import requests
        import websockets
        import websockets.exceptions

        try:
            larkproto.stub_package("larkx")
            auth = importlib.import_module("larkx.auth")
            client = importlib.import_module("larkx.client")
            media = importlib.import_module("larkx.media")
            region_mod = importlib.import_module("larkx.region")
            builders = importlib.import_module("larkx.proto.builders")
            decoders = importlib.import_module("larkx.proto.decoders")
            ids = importlib.import_module("larkx.proto.ids")
            proto_pb2 = importlib.import_module("larkx.proto.proto_pb2")
        except Exception:
            # Discard the stub and partially loaded children so the retry runs the normal initializer from scratch.
            for name in tuple(sys.modules):
                if name == "larkx" or name.startswith("larkx."):
                    sys.modules.pop(name, None)
            from larkx import auth, client, media, region as region_mod
            from larkx.proto import builders, decoders, ids
            from larkx.proto import proto_pb2
    except ImportError as e:
        raise BackendError("在 LarkAgentX 的 Python 里导入 LarkAgentX 失败（缺少 %s）：请确认它装在这个 Python 里" % (e.name or "某个模块"), "config")
    except Exception as e:
        raise BackendError("加载 LarkAgentX 时出错（%s）" % type(e).__name__, "unknown")
    try:
        from loguru import logger

        logger.disable("larkx")
    except ImportError:
        pass
    _headered(client)
    larkproto.install(data_dir)
    return types.SimpleNamespace(auth=auth, client=client, media=media, region=region_mod, builders=builders,
                                 decoders=decoders, ids=ids, P=proto_pb2, requests=requests, websockets=websockets)


def create(config: Dict, data_dir: str) -> Backend:
    if not str(config.get("larkx_python") or "").strip():
        raise BackendError(NO_PYTHON, "config")
    why = launch.problem()
    if why:
        raise BackendError(why, "config")
    region = str(config.get("region") or "feishu").strip().lower()
    if region not in REGION_LABELS:
        raise BackendError("区域只能是 feishu（飞书）或 lark（Lark 国际版）", "config")
    commit = str(config.get("larkx_commit") or DEFAULT_COMMIT).strip().lower()
    if not re.match(r"^[0-9a-f]{40}$", commit):
        raise BackendError("LarkAgentX 版本（larkx_commit）要写 40 位的 git 提交号", "config")
    proxy = proxy_setting(config.get("http_proxy"))
    pin.verify(commit)
    if proxy:
        use_proxy(proxy, os.environ)
    from .agenda import LarkCLI

    b = LarkXBackend(load_larkx(data_dir, region), region)
    b.cli = LarkCLI(config)
    return b


# ---------------------------------------------------------------- small helpers


class _NoDisk:
    """LarkAuth's credentials file, which is never on disk: it does not exist, and what LarkAuth writes is dropped
    (owner hears that LarkAgentX changed something, and hands the new credentials to the core)."""

    def __init__(self, owner: "LarkXBackend"):
        self.owner = owner
        self.auth = None

    def exists(self) -> bool:
        return False

    def read_text(self, *a, **k) -> str:
        raise FileNotFoundError("OpenMate keeps no LarkAgentX credentials file")

    def write_text(self, *a, **k) -> int:
        self.owner._auth_saved(self)
        return 0

    def __str__(self) -> str:
        return "（不写入磁盘）"

    __repr__ = __str__


def _int(v, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _for_now(e: Exception) -> Exception:
    """A refusal that says "not now" (the service was not reached; a later try may go): e.temporary."""
    e.temporary = True
    return e


def _packet_only(resp: dict, fields) -> bool:
    """An answer that is the gateway's packet (a status, a command) without any of the request's own fields: not an
    answer. An empty business answer leaves its empty fields out and carries no status."""
    return not any(f in resp for f in fields) and any(k in resp for k in ("status", "cmd", "payloadType", "sid"))


def group_over(info: dict) -> bool:
    """The details say the account's membership is over: dissolved, frozen, deleted, or only looking in."""
    return bool(info.get("isDissolved") or info.get("isFrozen") or info.get("status") not in (None, 0, "NORMAL")
                or info.get("role") in CHAT_NOT_MEMBER)


def group_alive(info: dict) -> bool:
    """A group the account is in and can use: a group's type, normal status, neither dissolved nor frozen, the
    account a member (not one who only looks in)."""
    return (info.get("type") in CHAT_GROUP_TYPES and info.get("status") in (None, 0, "NORMAL")
            and not info.get("isDissolved") and not info.get("isFrozen") and info.get("role") not in CHAT_NOT_MEMBER)


CHAT_CROSS_FIELDS = ("isCrossTenant", "isCrossWithKa", "isCrossTenantV1")  # entities.Chat 41, 125, 149


def chat_reach(info) -> str:
    """Whether a chat's record (entities.Chat, as protobuf_to_dict gives it: a field the record leaves out is absent)
    says it stays inside the account's organisation: "external" when one of its cross-organisation marks is set (an
    external contact's chat, an external group), "internal" when isCrossTenant is there and none is set, "" when the
    record does not say. For Persona's tone cards (tone.py): a reach not known reads as the formal one."""
    if not isinstance(info, dict):
        return ""
    marks = [info[k] for k in CHAT_CROSS_FIELDS if isinstance(info.get(k), bool)]
    if any(marks):
        return "external"
    return "internal" if isinstance(info.get("isCrossTenant"), bool) else ""


def mute_of(info) -> Optional[bool]:
    """Whether a chat's record (entities.Chat, as protobuf_to_dict gives it) says the account muted it (消息免打扰:
    its reminder is off): True muted, False surely not, None when it does not say. Two fields say it, the chat's own
    isRemind (27) and its userSetting's (29, isRemind 1); only a bool counts (a field the record leaves out is not
    false), and when both are there and disagree it is not known either. userSetting.isMuteAtAll (no reminder for
    @所有人) is another switch and is never read as this."""
    if not isinstance(info, dict):
        return None
    says = []
    setting = info.get("userSetting")
    for remind in ((setting.get("isRemind") if isinstance(setting, dict) else None), info.get("isRemind")):
        if type(remind) is bool:
            says.append(not remind)
    return says[0] if says and len(set(says)) == 1 else None


def reacted_by(d: dict, user_id: str, only: Optional[Set[str]] = None, ignore: Tuple[str, ...] = (),
               types: Optional[Dict[str, str]] = None) -> Dict[str, float]:
    """{message id: when (seconds, 0 when unknown)} of the messages user_id has a reaction on, from a
    reactions.PullReactionsResponse or a reactions.PushReactions read back (protobuf_to_dict): each message's
    reactions with the users on them, and a response's own selfReactionStatus (not the cancelled ones). Reactions
    of the types in ignore do not count. types, when given, gets each message's newest such reaction's type."""
    skip = {str(t).lower() for t in ignore if t}
    newest: Dict[str, float] = {}

    def keep(mid: str, when: float, kind: str) -> None:
        out[mid] = max(out.get(mid, 0.0), when)
        if types is not None and kind and (mid not in types or when >= newest.get(mid, -1.0)):
            types[mid], newest[mid] = kind, when
    out: Dict[str, float] = {}
    uid = str(user_id or "")
    if not uid or not isinstance(d, dict):
        return out
    for mr in d.get("messageReactions") or []:
        mid = str((mr or {}).get("messageId") or "") if isinstance(mr, dict) else ""
        if not mid or (only is not None and mid not in only):
            continue
        for r in mr.get("reactions") or []:
            if not isinstance(r, dict) or str(r.get("type") or "").lower() in skip:
                continue
            users = {str(x) for x in (r.get("userIds") or []) + (r.get("chatterIds") or [])}
            if uid in users:
                times = r.get("udpateTimes") or {}
                t = _int(times.get(uid)) if isinstance(times, dict) else 0
                keep(mid, _seconds(t) if t else _int(r.get("nanoUpdateTime")) / 1e9, str(r.get("type") or ""))
    for st in d.get("selfReactionStatus") or []:
        if (not isinstance(st, dict) or st.get("isCancelled") or str(st.get("userId") or uid) != uid
                or str(st.get("reactionType") or "").lower() in skip):
            continue
        mid = str(st.get("messageId") or "")
        if mid and (only is None or mid in only):
            keep(mid, _int(st.get("nanoUpdateTime")) / 1e9, str(st.get("reactionType") or ""))
    return out


def pushed_done(payload: bytes) -> Dict[str, float]:
    """The chats a feed.PushFeedCardsRequest moved to 完成 (done_cards)."""
    from google.protobuf.json_format import MessageToDict
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.feed.PushFeedCardsRequest()
    req.ParseFromString(payload)
    d = MessageToDict(req)
    return done_cards(d.get("cards"), d.get("type"))


def pushed_threads(payload: bytes) -> Dict[str, dict]:
    """What says where each message of a messages.PushMessagesRequest shows, which LarkAgentX's message dicts leave
    out: by message id, its thread kind (threadMessageType), and whether it also went to the main stream (sendToChat,
    or the syncToChat marks: syncToChatMessageType, the related message, the thread's root), and whether it carried
    the thread kind at all (thread_known; a proto2 field, unset reads as 0). Includes status and chat ids so even
    a deletion missing its sender can be routed. Ids and flags only, no content."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PushMessagesRequest()
    req.ParseFromString(payload)
    out: Dict[str, dict] = {}
    for key, m in req.messages.items():
        mid = _id(m.id) or _id(key)
        if mid:
            out[mid] = {"thread_type": int(m.threadMessageType), "thread_known": m.HasField("threadMessageType"),
                        "send_to_chat": bool(m.sendToChat),
                        "sync_type": int(m.syncToChatMessageType), "sync_related": _id(m.syncToChatRelatedMessageId),
                        "sync_root": _id(m.syncToChatThreadRootId),
                        "status": int(m.status) if m.HasField("status") else None,
                        "chat_id": _id(m.chatId) or _id(m.channelId),
                        "edited": push_edited(m), "at_users": at_users(getattr(m, "atUserIdList", None))}
            if int(getattr(m, "type", 0) or 0) == CARD and getattr(m, "content", b""):
                out[mid]["card"] = card_extras(m.content)  # (in memory only: what the card says, never logged)
            elif int(getattr(m, "type", 0) or 0) == GENERAL_CALENDAR and getattr(m, "content", b""):
                out[mid]["calendar"] = general_calendar_text(m.content)  # (LarkAgentX hands over nothing of it)
    return out


def at_users(ids) -> List[str]:
    """The ids a message entity says it @-mentions (atUserIdList: a card's @ too, which has no rich text)."""
    try:
        return [i for i in (_id(x) for x in list(ids or [])[:MENTIONS_MOST]) if i and i != "0"]
    except TypeError:
        return []


CHAT_TYPES = {"P2P": 1, "GROUP": 2, "TOPIC_GROUP": 3}  # entities.Message.ChatType by name (MessageToDict)


def topic_push_entities(payload: bytes) -> Tuple[Dict[str, dict], Dict[str, bool]]:
    """A messages.PushTopicMessages read with LarkAgentX's full protobuf classes: (its message entities by key, as
    MessageToDict gives them, which of them @ the account)."""
    from google.protobuf import json_format
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PushTopicMessages()
    req.ParseFromString(payload)
    entities = {str(k): json_format.MessageToDict(m) for k, m in req.messages.items()}
    return entities, {str(k): bool(v) for k, v in req.messagesAtMe.items()}


def thread_notice(payload: bytes) -> dict:
    """A thread.PushThreadUpdatedNotice: its thread's id and its newest message's (lastMessageId)."""
    from larkx.proto import lark_all_pb2

    n = lark_all_pb2.thread.PushThreadUpdatedNotice()
    n.ParseFromString(payload)
    return {"threadId": _id(n.threadId), "lastMessageId": _id(n.lastMessageId)}


TALLY_EVERY = 3600.0  # an hourly tally (Tally) goes to the log this often
TALLY_KINDS_MOST = 12  # …naming this many of its kinds at most, the most frequent first
# the fields of a messages.PushMessagesRequest counted for the live link's tally (push_counts): only "messages" is read
PUSH_FIELDS = ("messages", "channelInvisibleMessages", "feedCards", "feedCardsV2", "messagesAtMe", "threads", "notices",
               "participatedMessageIds")


class Tally:
    """Counts by kind, said in one log line an hour (when something was counted): diagnostics without a line per event.
    Kinds are fixed names and flag combinations, never ids or content."""

    def __init__(self, what: str, clock: Callable[[], float] = time.monotonic, every: float = TALLY_EVERY):
        self.what, self.clock, self.every = what, clock, every
        self.lock = threading.Lock()
        self.started: Optional[float] = None
        self.counts: Dict[str, int] = {}

    def add(self, kind: str, n: int = 1) -> None:
        if n <= 0:
            return
        with self.lock:
            if self.started is None:
                self.started = self.clock()
            self.counts[kind] = self.counts.get(kind, 0) + n
        self.tick()

    def tick(self) -> None:
        """The tally in the log once its hour is over (the live link's deliveries look about every minute)."""
        with self.lock:
            if self.started is None or self.clock() - self.started < self.every:
                return
            counts, self.counts, self.started = self.counts, {}, None
        if not counts:
            return
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        shown = "; ".join("%s=%d" % kv for kv in ranked[:TALLY_KINDS_MOST])
        more = len(ranked) - TALLY_KINDS_MOST
        log.info("%s in the last hour: %s%s", self.what, shown, " (and %d more kinds)" % more if more > 0 else "")


def push_counts(payload: bytes) -> Dict[str, int]:
    """How many entries each field of a messages.PushMessagesRequest holds (PUSH_FIELDS; those with any): counts only."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PushMessagesRequest()
    req.ParseFromString(payload)
    out: Dict[str, int] = {}
    for name in PUSH_FIELDS:
        try:
            n = len(getattr(req, name))
        except (AttributeError, TypeError):  # an older LarkAgentX's classes may lack a field
            continue
        if n:
            out[name] = n
    return out


def feed_card_count(payload: bytes) -> int:
    """How many feed cards a feed.PushFeedCardsRequest names (the chats whose feed entry changed)."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.feed.PushFeedCardsRequest()
    req.ParseFromString(payload)
    return len(req.cards)


def entity_edited(v: dict) -> Optional[bool]:
    """push_edited for an entity dict: True for an edit, False only when it says status NORMAL with no edit."""
    status = str(v.get("status") or "")
    if status in ("3", "MODIFIED") or _int(v.get("editVersion")) > 0 or (
            _int(v.get("editTimeMs")) > _int(v.get("createTimeMs")) > 0):
        return True
    return False if status in ("1", "NORMAL") else None


def push_edited(m) -> Optional[bool]:
    """Whether a pushed message entity is an edit: True (status MODIFIED, an edit version, an edit time after its
    creation), False only when it says status NORMAL with none of those, None when it does not say (no status, or
    another one: deleted…). Only a sure False may make a new request of an own @ of the account (@自己)."""
    if (m.HasField("status") and int(m.status) == STATUS_MODIFIED) or int(m.editVersion) > 0 or (
            m.HasField("editTimeMs") and int(m.editTimeMs) > int(m.createTimeMs)):
        return True
    return False if m.HasField("status") and int(m.status) == STATUS_NORMAL else None


_MARK_NAMES = {"THREAD_ROOT_MESSAGE": 1, "THREAD_REPLY_MESSAGE": 2, "SYNC_TO_CHAT_TARGET_MESSAGE": 1,
               "SYNC_TO_CHAT_SOURCE_MESSAGE": 2}  # entities.Message's enums by name


def entity_marks(entity: dict) -> dict:
    """pushed_threads' marks of one message entity as LarkClient.api answers it (a dict; enums as numbers or names),
    read from history (never remembered for a reply to copy: a history page must not push out a live request's)."""
    def num(v) -> int:
        return _MARK_NAMES.get(v, 0) if isinstance(v, str) and not v.isdigit() else _int(v)

    return {"thread_type": num(entity.get("threadMessageType")), "thread_known": "threadMessageType" in entity,
            "history": True, "send_to_chat": bool(entity.get("sendToChat")),
            "sync_type": num(entity.get("syncToChatMessageType")),
            "sync_related": _id(entity.get("syncToChatRelatedMessageId")),
            "sync_root": _id(entity.get("syncToChatThreadRootId")), "at_users": at_users(entity.get("atUserIdList")),
            **({"card": card_extras(entity.get("content"))} if str(entity.get("type") or "") in (str(CARD), "CARD") else {}),
            **({"calendar": general_calendar_text(entity.get("content"))}
               if str(entity.get("type") or "") in (str(GENERAL_CALENDAR), "GENERAL_CALENDAR") else {})}


def _thread_reply_synced(marks: dict) -> bool:
    """Whether the marks are a thread reply's also sent to the main stream (its side of syncToChat: the source, or
    the thread's root named), which only a reply in a thread has."""
    return marks.get("sync_type") == SYNC_SOURCE or bool(marks.get("sync_root"))


def synced_mark(marks: Optional[dict]) -> str:
    """How a message's marks (pushed_threads) say it also went to the main stream: "sync" (the syncToChat marks),
    "send" (sendToChat), "" (it did not, or nothing is known)."""
    if not marks:
        return ""
    if marks.get("sync_type") in (SYNC_TARGET, SYNC_SOURCE) or marks.get("sync_related"):
        return "sync"
    return "send" if marks.get("send_to_chat") else ""


def also_to_chat(pkt, parent_id: str, mark: str):
    """LarkAgentX's thread-reply packet (build_send_message_packet), made to go to the main stream as well: quoting
    parent_id (the request, in that thread) and marked the way the request was ("send": sendToChat, else syncToChat).
    Through lark_all_pb2's PutMessageRequest, which has both fields (the builder's proto_pb2 one has no syncToChat)."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PutMessageRequest()
    req.ParseFromString(pkt.payload)
    req.parentId = str(parent_id)
    if mark == "send":
        req.sendToChat = True
    else:
        req.syncToChat = True
    pkt.payload = req.SerializeToString()
    return pkt


def _upload_headers(auth) -> Dict[str, str]:
    """The headers the web client sends to the file host with an upload (a picture, a file's parts)."""
    region = auth.region
    return {"origin": region.web_origin, "referer": region.web_origin + "/", "x-source": "web",
            "x-appid": str(getattr(auth, "gateway_app_id", "") or ""), "locale": region.locale,
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/150.0.0.0 Safari/537.36"}


def as_image(pkt, token: str):
    """LarkAgentX's text packet (build_send_message_packet, its place already decided: a thread, a topic, a quote)
    made a picture: type IMAGE, its content only the uploaded picture's cryptoToken (what the web client sends)."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PutMessageRequest()
    req.ParseFromString(pkt.payload)
    req.type = IMAGE
    req.ClearField("content")
    req.content.cryptoToken = str(token)
    pkt.payload = req.SerializeToString()
    return pkt


def as_file(pkt, uploaded: dict):
    """LarkAgentX's text packet (its place already decided, as for as_image) made a file: type FILE, its content only
    the uploaded file's key, name, size and type (send_file). After nwverse/persona-extensions
    extensions/larkx/src/larkx_persona/real.py (send_media) at 4a1d71b580ab9674d455bf4bf9396832a97e6487."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PutMessageRequest()
    req.ParseFromString(pkt.payload)
    req.type = FILE
    req.ClearField("content")
    req.content.fileKey = str(uploaded["key"])
    req.content.fileName = str(uploaded["name"])
    req.content.fileSize = int(uploaded["size"])
    if uploaded.get("mime"):
        req.content.fileMime = str(uploaded["mime"])
    pkt.payload = req.SerializeToString()
    return pkt


def reaction_tally(d: dict, user_id: str, only: Optional[Set[str]] = None) -> Dict[str, List[dict]]:
    """{message id: [{"key", "count", "mine"}]} from a reactions.PullReactionsResponse read back (protobuf_to_dict):
    each reaction type on each message once, in Feishu's order, with how many put it (its count, or the people listed
    when that is more) and whether user_id is one of them (listed, or the response's own selfReactionStatus, not
    cancelled). Every message of only that Feishu answered about is there, an empty list when it has none."""
    out: Dict[str, List[dict]] = {}
    uid = str(user_id or "")
    if not isinstance(d, dict):
        return out
    mine = set()
    for st in d.get("selfReactionStatus") or []:
        if isinstance(st, dict) and not st.get("isCancelled") and uid and str(st.get("userId") or uid) == uid:
            mine.add((str(st.get("messageId") or ""), str(st.get("reactionType") or "")))
    for mr in d.get("messageReactions") or []:
        mid = str((mr or {}).get("messageId") or "") if isinstance(mr, dict) else ""
        if not mid or (only is not None and mid not in only):
            continue
        rows = out.setdefault(mid, [])
        for r in mr.get("reactions") or []:
            key = str(r.get("type") or "") if isinstance(r, dict) else ""
            if not key or len(key) > 100 or any(x["key"] == key for x in rows):
                continue
            users = {str(x) for x in (r.get("userIds") or []) + (r.get("chatterIds") or []) if x}
            count = max(_int(r.get("count")), len(users))
            if count > 0:
                rows.append({"key": key, "count": count, "mine": bool(uid) and (uid in users or (mid, key) in mine)})
    return out


def image_token(body: bytes) -> str:
    """The cryptoToken of the file host's answer to an uploaded picture (pan.PutImageResponse), "" when it has none."""
    from larkx.proto import lark_all_pb2

    resp = lark_all_pb2.pan.PutImageResponse()
    resp.ParseFromString(bytes(body or b""))
    return str(resp.cryptoToken or "").strip()


def as_new_topic(pkt):
    """LarkAgentX's packet of a new message (build_send_message_packet without a root; already a picture, a POST or
    with its @s, as it goes), marked as a new topic of a thread-first group (PutMessageRequest.isThreadGroupTopic,
    field 10): such a group takes a new message with @s or formatting only so (larkx #1755, nwverse/persona-extensions
    97d47f4). Never on a reply: one in a topic carries its root instead."""
    from larkx.proto import lark_all_pb2

    req = lark_all_pb2.messages.PutMessageRequest()
    req.ParseFromString(pkt.payload)
    req.isThreadGroupTopic = True
    pkt.payload = req.SerializeToString()
    return pkt


def wire_values(data: bytes) -> Optional[Dict[int, list]]:
    """The top-level fields of a protobuf message, {field number: [values]}: a varint as an int, a length-delimited
    field as its bytes (fixed-size fields are skipped); None when it does not read to its end (cut off, or not a
    message)."""
    out: Dict[int, list] = {}
    data = bytes(data or b"")
    i, n = 0, len(data)

    def varint() -> int:
        nonlocal i
        v, shift = 0, 0
        while i < n and shift < 64:
            c = data[i]
            i += 1
            v |= (c & 0x7F) << shift
            if not c & 0x80:
                if v >> 64:
                    raise ValueError("over 64 bits")
                return v
            shift += 7
        raise ValueError("cut off or too long")

    try:
        while i < n:
            key = varint()
            field, kind = key >> 3, key & 7
            if field < 1:
                return None
            if kind == 0:
                out.setdefault(field, []).append(varint())
            elif kind == 2:
                size = varint()  # (read before i moves on: "i += varint()" would add to the old i)
                if i + size > n:
                    return None
                out.setdefault(field, []).append(data[i:i + size])
                i += size
            elif kind == 1:
                i += 8
            elif kind == 5:
                i += 4
            else:
                return None
    except ValueError:
        return None
    return out if i == n else None


def _clean_words(value, most: int = ERROR_WORDS_MOST) -> str:
    """A service's error message as one short printable line (control characters out, spaces collapsed, at most most
    characters), for an error said to people; never a message's own words."""
    if not isinstance(value, str):
        return ""
    s = "".join(" " if ord(ch) < 32 or 127 <= ord(ch) < 160 or ch in "  " else ch for ch in value)
    return " ".join(s.split())[:most]


def lark_error(data: bytes) -> Tuple[int, str]:
    """(code, words) of Feishu's error answer: a LarkError (message 1, code 2, userErrMessage 4) or JSON
    {"code", "msg" | "message"}; the words cleaned (_clean_words). (0, "") when it says neither. Nothing else of the
    answer is read."""
    raw = bytes(data or b"")
    if raw.lstrip().startswith(b"{"):
        try:
            d = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return 0, ""
        if not isinstance(d, dict):
            return 0, ""
        code = d.get("code")
        code = code if isinstance(code, int) and not isinstance(code, bool) else 0
        words = d.get("msg") or d.get("message") or ""
        return code, _clean_words(words) if isinstance(words, str) else ""
    fields = wire_values(raw)
    if not fields:
        return 0, ""
    codes = [v for v in fields.get(2, ()) if isinstance(v, int)]
    code = codes[-1] if codes else 0
    if code >= 1 << 63:  # an int32 below zero goes as ten bytes
        code -= 1 << 64
    words = ""
    for f in (1, 4):  # message, else userErrMessage
        texts = [v for v in fields.get(f, ()) if isinstance(v, bytes)]
        if texts:
            try:
                words = _clean_words(texts[-1].decode("utf-8"))
            except UnicodeDecodeError:
                words = ""
        if words:
            break
    return code, words


def put_refusal(content: bytes) -> Optional[Tuple[int, int, str]]:
    """(packet status, code, words) when a send's answer is a gateway packet whose status is not 0: Feishu refused it
    (its payload a LarkError, lark_error), nothing went out. None otherwise: an answer to read for the new message's
    id (decode_put_message_response), which is read only after this."""
    fields = wire_values(content)
    if not fields:
        return None
    status = [v for v in fields.get(4, ()) if isinstance(v, int)]
    if not status or not status[-1]:
        return None
    payload = [v for v in fields.get(5, ()) if isinstance(v, bytes)]
    code, words = lark_error(payload[-1]) if payload else (0, "")
    return status[-1], code, words


def wire_varints(data: bytes) -> Optional[Dict[int, List[int]]]:
    """The top-level varint fields of a protobuf message, {field number: [values]}; None when it does not read to its
    end (cut off, or not a message)."""
    out: Dict[int, List[int]] = {}
    i, n = 0, len(data or b"")

    def varint() -> int:
        nonlocal i
        v, shift = 0, 0
        while i < n and shift < 64:
            c = data[i]
            i += 1
            v |= (c & 0x7F) << shift
            if not c & 0x80:
                if v >> 64:
                    raise ValueError("over 64 bits")
                return v
            shift += 7
        raise ValueError("cut off or too long")

    try:
        while i < n:
            key = varint()
            field, kind = key >> 3, key & 7
            if field < 1:
                return None
            if kind == 0:
                out.setdefault(field, []).append(varint())
            elif kind == 2:
                size = varint()  # (read before i moves on: "i += varint()" would add to the old i)
                i += size
            elif kind == 1:
                i += 8
            elif kind == 5:
                i += 4
            else:
                return None
    except ValueError:
        return None
    return out if i == n else None


def _element_id(taken: Set[str]) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    while True:
        eid = "".join(secrets.choice(alphabet) for _ in range(10))
        if eid not in taken:
            taken.add(eid)
            return eid


def with_mentions(pkt, text: str, mentions):
    """LarkAgentX's text packet (build_send_message_packet) with real @s: mentions [(user id, name, offset)], each
    "@name" at offset in text, become @ elements of those people, and the request lists who is @-ed (atUserIdList),
    so Feishu tells them. The rest of the text stays as it was written."""
    from larkx.proto import lark_all_pb2

    E = lark_all_pb2.entities.RichTextElement
    req = lark_all_pb2.messages.PutMessageRequest()
    req.ParseFromString(pkt.payload)
    names = {uid: name for uid, name, _ in mentions}
    rich = req.content.richText
    del rich.elementIds[:]
    del rich.atIds[:]
    rich.elements.dictionary.clear()
    taken: Set[str] = set()
    words: List[str] = []
    for kind, value in span_pieces(text, mentions):
        eid = _element_id(taken)
        el = rich.elements.dictionary[eid]
        if kind == "at":
            el.tag = E.AT
            el.property = E.AtProperty(userId=value, content="@" + (names.get(value) or value)).SerializeToString()
            rich.atIds.append(eid)
            words.append("@" + (names.get(value) or value))
        else:
            el.tag = E.TEXT
            el.property = E.TextProperty(content=value).SerializeToString()
            words.append(value)
        rich.elementIds.append(eid)
    rich.innerText = "".join(words)
    del req.atUserIdList[:]
    for uid in dict.fromkeys(uid for uid, _, _ in mentions):
        req.atUserIdList.append(int(uid))
    pkt.payload = req.SerializeToString()
    return pkt


# ---------------------------------------------------------------- formatted sends (POST)
#
# A text in the Markdown subset (openmate_core.markup) goes as a POST whose rich text is the tree Feishu's web client
# sends: a DOCS root over blocks (P, UL/OL over LI, QUOTE over P), in them TEXT runs (bold: the run's fontWeight style,
# also listed in the elements' styles and styleRefs), A links and AT @s; every container's property set, empty. Code
# (a fenced block, and a block with `code` in it and no @) goes as a MARKDOWN element holding that block's Markdown:
# the server flattens an inline CODE element to plain words and the clients show a CODE_BLOCK as an empty frame.
# The shapes follow two public reverse-engineered clients, both checked against the real service:
# github.com/cv-cat/LarkAgentX larkx/proto/compose.py (commit f18c68c) and github.com/SugarMGP/LarkX AGENTS.md
# ("富文本消息", commit ab20b16); the code here is written anew.

DOCS_TAG, P_TAG, TEXT_TAG, A_TAG, UL_TAG, OL_TAG, LI_TAG, QUOTE_TAG = 22, 3, 1, 6, 26, 27, 28, 29
ANCHOR_CUSTOM_EDIT = 3  # AnchorProperty.Scene CUSTOM_EDIT: a link with words of its own
BOLD_STYLE = ("fontWeight", "bold")


class _Tree:
    """A post's rich text, in plain Python (as_post makes it the protobuf): els {id: {"tag", "prop", "kids",
    "bold"}}, ids numbered from 1 in the order made (as the web client numbers them); root: the DOCS element.
    prop: None (a container), ("text", words), ("at", user id, name), ("a", address, words), ("md", markdown),
    ("ul",), ("ol", first number)."""

    def __init__(self):
        self.els: Dict[str, dict] = {}
        self.root = ""

    def add(self, tag: int, prop=None, kids=(), bold: bool = False) -> str:
        eid = str(len(self.els) + 1)
        self.els[eid] = {"tag": tag, "prop": prop, "kids": list(kids), "bold": bool(bold)}
        return eid

    def people(self) -> List[str]:
        """The user ids @-ed, each once, in order."""
        return list(dict.fromkeys(el["prop"][1] for el in self.els.values() if el["tag"] == AT_TAG))


def post_tree(text: str, spans) -> _Tree:
    """The rich text of a formatted text (markup) whose @s are spans [(user id, name, offset of its "@name")]
    (mention_spans' with markup.no_mentions skipped). ValueError when it has no words, or an @ is not in a run of
    words (inside code, a link, across markup): it cannot be made as written."""
    t = _Tree()
    left = sorted(spans or (), key=lambda s: s[2])
    # each @'s name is one piece wherever it is written, whatever it is made of ("Sam`ops", "**x**" are names, never
    # markup): the blocks are read with the names masked (as the card and the placing read them: without_names), and
    # every run of words is taken from the text itself
    bs = markup.blocks(markup.without_names(text, [name for _, name, _ in left]))
    used: Set[int] = set()

    def runs(line) -> List[str]:
        ids: List[str] = []
        for r in line:
            if r.kind == "link":
                ids.append(t.add(A_TAG, ("a", r.url, r.words), bold=r.bold))
                continue
            if r.kind == "code":  # (a block with an @: no Markdown of it) the code's words, as written
                ids.append(t.add(TEXT_TAG, ("text", "`%s`" % r.words), bold=r.bold))
                continue
            if r.kind == "url":  # a bare address, whole (an @ never inside it: it is left over, and refused)
                ids.append(t.add(TEXT_TAG, ("text", text[r.at:r.at + len(r.words)]), bold=r.bold))
                continue
            pos, end = r.at, r.at + len(r.words)
            for i, (uid, name, at) in enumerate(left):
                stop = at + len("@" + name)
                if i in used or not (pos <= at < end):
                    continue
                if stop > end:
                    raise ValueError("an @ runs across markup")
                if at > pos:
                    ids.append(t.add(TEXT_TAG, ("text", text[pos:at]), bold=r.bold))
                ids.append(t.add(AT_TAG, ("at", uid, name)))
                used.add(i)
                pos = stop
            if pos < end:
                ids.append(t.add(TEXT_TAG, ("text", text[pos:end]), bold=r.bold))
        return ids

    blocks: List[str] = []
    for b in bs:
        ats = any(b.start <= at < b.end for _, _, at in left)
        if b.kind == "code" or (not ats and b.has_code()):
            blocks.append(t.add(MARKDOWN_TAG, ("md", b.markdown(text))))  # (its words as written: names too)
            continue
        lines = b.runs(text)
        if b.kind in ("paragraph", "heading"):
            kids: List[str] = []
            for i, line in enumerate(lines):
                if i:
                    kids.append(t.add(TEXT_TAG, ("text", "\n")))
                kids += runs(line)
            blocks.append(t.add(P_TAG, None, kids))
        elif b.kind == "quote":
            blocks.append(t.add(QUOTE_TAG, None, [t.add(P_TAG, None, runs(line)) for line in lines]))
        else:
            items = [t.add(LI_TAG, None, runs(line)) for line in lines]
            prop = ("ol", b.number) if b.kind == "numbers" else ("ul",)
            blocks.append(t.add(OL_TAG if b.kind == "numbers" else UL_TAG, prop, items))
    if len(used) != len(left):
        raise ValueError("an @ is not in the words")
    if not blocks:
        raise ValueError("no words")
    t.root = t.add(DOCS_TAG, None, blocks)
    return t


def tree_words(t: _Tree) -> str:
    """The words of a post's rich text as rich_text reads them back (the same walk: each element before its children,
    a block after words starts a new line; a link reads "words address"): its echo's text, and its innerText."""
    out: List[str] = []
    gap = False
    seen: Set[str] = set()

    def visit(eid: str, depth: int = 0) -> None:
        nonlocal gap
        if eid in seen or eid not in t.els or depth > 20:
            return
        seen.add(eid)
        el = t.els[eid]
        if el["tag"] in BLOCK_TAGS:
            gap = bool(out)
        p = el["prop"]
        w = ""
        if p and p[0] in ("text", "md"):
            w = p[1]
        elif p and p[0] == "at":
            w = "@" + (p[2] or p[1])
        elif p and p[0] == "a":
            href, words = p[1].strip(), p[2].strip()
            href = href if URL_RE.match(href) else ""
            w = "%s %s" % (words, href) if href and words and words != href else (href or words)
        # (a container is no piece of words, nor a link or a Markdown block without any: only what rich_pieces keeps)
        if p is not None and (p[0] in ("text", "at") or w.strip()):
            if gap and w:
                out.append("\n")
                gap = False
            out.append(w)
        for k in el["kids"]:
            visit(k, depth + 1)

    visit(t.root)
    text = "".join(out)
    return text if text.strip() else ""


def as_post(pkt, t: _Tree):
    """LarkAgentX's text packet (build_send_message_packet, its place already decided: a thread, a topic, a quote)
    made a POST of the rich text t, its @s listed (atUserIdList) so Feishu tells them."""
    from larkx.proto import lark_all_pb2

    E = lark_all_pb2.entities.RichTextElement
    req = lark_all_pb2.messages.PutMessageRequest()
    req.ParseFromString(pkt.payload)
    req.type = POST
    req.content.ClearField("richText")
    rich = req.content.richText
    els = rich.elements
    if any(el["bold"] for el in t.els.values()):
        els.styles.add(name=BOLD_STYLE[0], value=BOLD_STYLE[1])
    for eid, el in t.els.items():
        e = els.dictionary[eid]
        e.tag = el["tag"]
        p = el["prop"]
        if p is None:
            prop = b""  # a container's property is set, empty (unset: the gateway refuses the packet)
        elif p[0] == "text":
            prop = E.TextProperty(content=p[1]).SerializeToString()
        elif p[0] == "at":
            prop = E.AtProperty(userId=str(p[1]), content="@" + (p[2] or p[1])).SerializeToString()
            rich.atIds.append(eid)
        elif p[0] == "a":
            prop = E.AnchorProperty(href=p[1], content=p[2], textContent=p[2], isCustom=True,
                                    scene=ANCHOR_CUSTOM_EDIT).SerializeToString()
            rich.anchorIds.append(eid)
        elif p[0] == "md":
            prop = E.MarkdownProperty(content=p[1]).SerializeToString()
            rich.markdownIds.append(eid)
        elif p[0] == "ol":
            prop = E.OLProperty(type=0, start=int(p[1])).SerializeToString()
        else:
            prop = E.ULProperty(type=0).SerializeToString()
        e.property = prop
        e.childIds.extend(el["kids"])
        if el["bold"]:
            e.style[BOLD_STYLE[0]] = BOLD_STYLE[1]
            els.styleRefs[BOLD_STYLE[0]].styleIds.append(0)
    rich.elementIds.append(t.root)
    rich.innerText = tree_words(t) or " "  # (set: the gateway refuses a rich text without it)
    rich.version = 1
    del req.atUserIdList[:]
    for uid in t.people():
        req.atUserIdList.append(int(uid))
    pkt.payload = req.SerializeToString()
    return pkt


def done_cards(cards, box=None, only: Optional[Set[str]] = None) -> Dict[str, float]:
    """{chat id: when it last changed (seconds, 0 when unknown)} of the chats' feed cards in 完成: by each card's
    feedType, else the push's own (box). Other cards (a thread's, a document's), cards on their way out and, with
    only, chats not asked about are left out."""
    out: Dict[str, float] = {}
    for c in cards or []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or "")
        if not cid or (only is not None and cid not in only) or c.get("type") not in FEED_CHAT:
            continue
        if c.get("feedType", box) not in FEED_DONE or c.get("status") in FEED_GONE:
            continue
        ms = _int(c.get("updateTimeMs"))
        out[cid] = ms / 1000.0 if ms > 0 else _seconds(c.get("updateTime"))
    return out


def _seconds(v) -> float:
    t = float(_int(v))
    return t / 1000.0 if t > 1e12 else t  # LarkAgentX gives seconds; a millisecond time is taken as well


def _id(v) -> str:
    s = str(v or "").strip()
    return "" if s in ("", "0") else s


def doc_mentions(d: dict, me_id: str) -> List[DocMention]:
    """The @-mentions of the user in a PushDocFeedRequest (as MessageToDict writes it): the document, who, what, and
    the comment's id (DocMessage.extra, a JSON string, names it)."""
    feed = d.get("docFeed") if isinstance(d.get("docFeed"), dict) else {}
    url, title = str(feed.get("url") or ""), str(feed.get("title") or "")
    out: List[DocMention] = []
    for key, m in sorted((d.get("docMessages") or {}).items()):
        if not isinstance(m, dict) or not m.get("isAtMe"):
            continue
        if str(m.get("type") or "") not in DOC_MENTION_TYPES:
            continue
        frm = _id(m.get("fromId"))
        if not frm or frm == me_id or not url:
            continue
        extra: dict = {}
        raw = m.get("extra")
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                v = json.loads(raw)
                extra = v if isinstance(v, dict) else {}
            except ValueError:
                extra = {}
        cid = _find_key(extra, ("comment_id", "commentId", "commentID", "comment_id_str"))
        text = str(m.get("content") or "").strip() or _plain(m.get("richText"))
        at = _int(m.get("createTime") or m.get("updateTime"))
        out.append(DocMention(id=_id(m.get("id")) or str(key), doc_url=url, doc_title=title, comment_id=cid, from_id=frm,
                              text=text, kind=str(m.get("type") or "").lower(), at=at / 1000.0 if at > 10 ** 12 else float(at)))
    return out


def _find_key(d, names, depth: int = 0) -> str:
    """The first value of one of names in a nested dict (a JSON's), as a string; "" when none."""
    if not isinstance(d, dict) or depth > 4:
        return ""
    for n in names:
        if d.get(n) not in (None, "", 0):
            return str(d[n])
    for v in d.values():
        if isinstance(v, dict):
            got = _find_key(v, names, depth + 1)
            if got:
                return got
    return ""


def _plain(rich) -> str:
    """The text of a RichText as MessageToDict writes it: its elements' text properties, in order."""
    out: List[str] = []

    def walk(v, depth=0):
        if depth > 8:
            return
        if isinstance(v, dict):
            for k, x in v.items():
                if k in ("text", "content") and isinstance(x, str):
                    out.append(x)
                else:
                    walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v:
                walk(x, depth + 1)

    walk(rich)
    return "".join(out).strip()


def chatter_kind(v) -> str:
    """A Chatter's type (ChatterType: USER 1, BOT 2, AI 3; a name or a number): "user", "bot" or "" (unknown)."""
    s = str(v if v is not None else "").strip().upper()
    if s in ("BOT", "AI", "2", "3"):
        return "bot"
    if s in ("USER", "1"):
        return "user"
    return ""


def sniff_image(data: bytes) -> str:
    """The image type data starts with ("" when it is not a picture this recognises)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    if data[4:8] == b"ftyp" and data[8:12] in (b"heic", b"heix", b"mif1", b"msf1"):
        return "image/heic"
    if data[4:8] == b"ftyp" and data[8:12] == b"avif":
        return "image/avif"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    return ""


_AVATAR_KEY = re.compile(r"[0-9A-Za-z_-]{1,200}")  # fullmatch: Feishu's picture keys (v3_…); nothing else is put in a URL


def avatar_address(file_host: str, key: str) -> str:
    """The https address of a Feishu picture by its key (a person's or a group's, "" for no key): the 240 px one the
    clients draw. It names that key's bytes for good (a new picture is a new key), and Feishu serves it without the
    session, so Persona fetches it itself (InboxThing.avatar, an address of the open internet)."""
    key = str(key or "").strip()
    host = str(file_host or "").rstrip("/")
    if not _AVATAR_KEY.fullmatch(key) or not host.startswith("https://"):
        return ""
    return "%s/static-resource/v1/%s~?image_size=240x240&cut_type=&quality=&format=image&sticker_format=.webp" % (host, key)


def image_key(v) -> str:
    """The key of an Image or ImageSet the service answered (a chat's avatar, a person's), "" when it names none."""
    if not isinstance(v, dict):
        return ""
    for k in (v.get("key"), v.get("imageKey"), (v.get("origin") or {}).get("key") if isinstance(v.get("origin"), dict) else ""):
        if k and str(k).strip():
            return str(k).strip()
    return ""


def media_ref(kind: str, chat_id: str, msg_id: str, key: str) -> str:
    """A ref that names the bytes for good: the message, its resource key, its chat (what the download needs)."""
    return ":".join([REF_PREFIX] + [quote(x, safe="") for x in (kind, chat_id, msg_id, key)])


def parse_ref(ref: str) -> Optional[Tuple[str, str, str, str]]:
    parts = (ref or "").split(":")
    if len(parts) != 5 or parts[0] != REF_PREFIX:
        return None
    kind, chat_id, msg_id, key = (unquote(p) for p in parts[1:])
    if kind not in MEDIA_KINDS.values() or not chat_id.isdigit() or not msg_id.isdigit() or not key:
        return None
    return kind, chat_id, msg_id, key


# ---------------------------------------------------------------- the backend


@dataclasses.dataclass
class _GroupScan:
    skip_details: Set[str]
    full_details: bool = False
    started: float = dataclasses.field(default_factory=lambda: time.monotonic())
    cursor: Optional[int] = 0
    failed_cursor: Optional[int] = None
    page_failures: int = 0
    joined: Dict[str, int] = dataclasses.field(default_factory=dict)
    whole: bool = False
    detail_offset: int = 0
    infos: Dict[str, dict] = dataclasses.field(default_factory=dict)
    confirmed: Set[str] = dataclasses.field(default_factory=set)  # definite targeted answers since this scan began
    delta: Dict[str, Optional[dict]] = dataclasses.field(default_factory=dict)  # latest push fields, or None for left


class LarkXBackend(Backend):
    """Thread-safe: the session, the sign-in flows and the caches are behind one lock; network calls run outside it."""

    render_version = RENDER_VERSION
    #: Persona's Messages page (messaging.py): told the messages whose reactions changed, anyone's (a push)
    on_reactions_changed: Optional[Callable[[List[str]], None]] = None
    rerender_types = RERENDER_TYPES
    rerender_empty = RERENDER_EMPTY
    done_marks = True  # a chat's 完成
    feed_positions = True  # recent_chats_page says each chat's newest position (lastMessagePosition): the tail sweep
    reports_recalls = True
    has_avatars = True  # chat_info's Chat carries the chat's picture (avatar_address)
    has_mute = True  # chat_mute: the chat record's reminder switch (消息免打扰, mute_of)
    thread_reply_quotes_root = True  # send() passes only the root to LarkAgentX's builder

    # timings (tests shorten them)
    poll_timeout = 0.2  # one QrLogin.wait round: a single poll (interval ≥ timeout), then back to the caller
    poll_interval = 0.25
    expiry_checks = 2  # a sign-in is gone only when the ticket is refused this many times in a row…
    expiry_wait = 2.0  # …this far apart (a refusal can be a hiccup, and "expired" makes the user scan again)
    up_grace = 3.0  # a connection that stayed open this long after the handshake is up, even before a frame came
    heartbeat = 30.0
    recall_timeout = 0.75  # the gateway call has its own longer timeout; a reply only waits this long

    def __init__(self, lx: types.SimpleNamespace, region: str):
        self.lx = lx
        self._recall_slots = threading.BoundedSemaphore(4)
        self.region_name = region
        self.region = lx.region.get_region(region)
        self._lock = threading.RLock()
        self._auth = None
        self._client = None
        self._session_no = 0  # moves on at every sign-in and logout: a restore begun before one never takes the place
        self._me: Optional[Account] = None
        self._creds: Optional[dict] = None
        self._qr: Dict[str, dict] = {}
        self._chats: Dict[str, Tuple[float, Chat]] = {}
        self._names: Dict[Tuple[str, str], Tuple[float, str]] = {}
        self._person_avatars: Dict[str, Tuple[float, str]] = {}  # person → (good till, their picture's key or "")
        self._members: Dict[str, Tuple[float, List[dict], int]] = {}  # chat → (good till, its people and bots): a session's
        self._cache_prune_at = float("-inf")
        self._peers: Dict[str, str] = {}  # dm chat id → the other person (the dms we opened)
        self._own: Optional[Tuple[str, str, float]] = None  # (account id, its chat with itself or "", ask again after)
        self._last_pos: Dict[str, int] = {}  # chat id → the newest position seen
        # groups whose messages show as topics though their record does not say so (an ordinary group switched to 话题
        # 模式), learnt from a send Feishu refused so (TOPIC_REFUSAL): a reply there goes into the topic the thread
        # way, a new message cannot be posted (newest last)
        self._topic_mode: Dict[str, float] = {}
        self._synced: Dict[str, str] = {}  # message id → how it also went to the main stream (synced_mark), the newest
        self._pushed: Dict[str, None] = {}  # ids of the messages pushes brought (PUSHED_KEEP, the newest last)
        self._fetches: List[float] = []  # when thread notices made a read (THREAD_FETCH_PER_MINUTE)
        self._cmds_noted: Set[int] = set()
        # what the live link brought, by command and push field (counts only): whether the top-level cards that never
        # come live (2026-12-14: 3% of them did) come on a field or a command not read here, or not at all
        self._live_tally = Tally("live link frames")
        self._card_holes: Dict[str, dict] = {}  # message id → a card read with no words: its header and host (newest last)
        self._card_pushes: List[float] = []  # when pushed cards were asked for (CARD_PUSH_ASKS_PER_MINUTE)
        self._card_asked: Dict[str, float] = {}  # pushed card → when it was asked for (CARD_PUSH_AGAIN)
        self._card_ask_off = 0.0  # time.monotonic() until which cards are not asked for (CARD_ASK_OFF)
        self._card_reread: Dict[str, Tuple[int, float]] = {}  # card → (readings again with no body, the last's time)
        self._card_kept: Dict[str, Tuple[str, Tuple[str, ...]]] = {}  # card → (its text, its @s) with a body, newest last
        self._card_due: Dict[str, tuple] = {}  # pushed card skipped in its wait → (its chat, when to read[, tries])
        self._card_reread_off = 0.0  # time.monotonic() until which no card is read again (HTTP errors)
        self._card_reread_refused = 0
        self._card_ask_refused = 0  # HTTP errors in a row asking for cards
        self._cards_noted: Dict[str, None] = {}  # cards whose lack of words is in the log already
        self.cli = None  # agenda.LarkCLI for a reply in a document's comment (create sets it)
        self._doc_feeds_heard = False
        self._done_heard = False
        # every group the account is in (group_candidates): newest joined first, for the account that read them
        self._groups: List[Chat] = []
        self._groups_view: Tuple[str, Tuple[Chat, ...]] = ("", ())
        self._groups_join: Dict[str, int] = {}
        self._groups_owner = ""
        self._groups_at = 0.0  # time.monotonic() of the last whole read (0: none yet)
        self._groups_details_at: Optional[float] = None
        self._groups_whole_ids: Set[str] = set()  # listed ids kept until a departure is confirmed, even without details
        self._groups_mu = threading.Lock()
        self._groups_epoch = 0
        self._groups_busy = False
        self._groups_retry_at = 0.0
        self._groups_backoff = GROUPS_SPACING
        self._groups_scan: Optional[_GroupScan] = None
        self._groups_pending: Dict[str, Optional[dict]] = {}  # queued, or push fields received during its lookup
        self._groups_missed: Dict[str, float] = {}
        self._groups_probe_at, self._groups_probe_backoff = 0.0, GROUPS_SPACING
        # the live link's deliveries (_deliver), this run: items that failed, messages the core did not take (acked
        # already: the next catch-up reads them), and the most items seen waiting at once
        self.deliver_failed = 0
        self.deliver_untaken = 0
        self.deliver_backlog_peak = 0
        # what the service was told we have and the core has not (undelivered): frames being decoded, the queues of the
        # connections whose deliveries go on, thread notices waiting for their message (when each came)
        self._decoding = 0
        self._frame_at = float("-inf")  # when the last one came (BURST)
        self._inboxes: List["queue.Queue"] = []
        self._noticed: Dict[object, float] = {}

    # ------------------------------------------------------------ the session

    def _new_auth(self):
        disk = _NoDisk(self)
        auth = self.lx.auth.LarkAuth(path=disk)
        auth.region = self.region
        disk.auth = auth
        return auth

    def _creds_of(self, auth, name: str) -> dict:
        return {
            "v": 1,
            "region": getattr(auth.region, "name", self.region_name),
            "cookies": dict(auth.cookies or {}),
            "device_id": auth.device_id or "",
            "app_key": auth.app_key or "",
            "user_id": str(auth.user_id or ""),
            "csrf_token": auth.csrf_token or "",
            "web_app_id": auth.web_app_id or "",
            "saved_at": float(auth.saved_at or 0),
            "user_name": name or "",
        }

    def _auth_saved(self, disk: _NoDisk) -> None:
        """LarkAuth saved its credentials: when they are the session's and changed, they go to the core."""
        with self._lock:
            if disk.auth is None or disk.auth is not self._auth or self._me is None:
                return  # a sign-in or restore in progress: it hands over the credentials itself
            new = self._creds_of(disk.auth, self._me.name)
            if new == self._creds:
                return
            self._creds = new
        self._rotated(new)

    def _rotated(self, creds: dict) -> None:
        cb = self.on_credentials
        if cb is not None:
            try:
                cb(dict(creds))
            except Exception:
                log.exception("handing over refreshed credentials failed")

    def _check_ticket(self, auth) -> None:
        """Raise SignInRefused (a CredentialsExpired) when the service no longer gives this session a ticket (refused
        expiry_checks times in a row: the core restores it again a few times later on, as a refusal can be passing),
        BackendError when it cannot be asked."""
        for attempt in range(max(1, self.expiry_checks)):
            try:
                auth.get_ticket()
                return
            except self.lx.auth.AuthExpired:
                if attempt + 1 < self.expiry_checks:
                    time.sleep(self.expiry_wait)
            except Exception as e:
                raise self._net(e, "检查登录")
        raise SignInRefused()

    def _new_client(self, auth):
        try:
            return self.lx.client.LarkClient(auth)
        except self.lx.auth.AuthExpired:
            self._check_ticket(auth)  # gone for good: CredentialsExpired
            raise BackendError("连接%s时出错了，稍后自动重试" % self.region.label, "unreachable")
        except Exception as e:
            raise self._net(e, "连接")

    @staticmethod
    def _close_client(client) -> None:
        loop = getattr(client, "loop", None)  # LarkClient makes an event loop it only runs for its own listener
        if loop is not None and not getattr(client, "_loop_started", False):
            try:
                loop.close()
            except Exception:
                pass

    def _set_session(self, auth, client, acct: Account, creds: dict, since: Optional[int] = None) -> None:
        """The session from now on. since: the session number a restore began at; a sign-in or logout since then
        wins, and so does another account's session already here (a sign-in the core is still taking in): this one
        is let go (BackendError)."""
        with self._lock:
            stale = since is not None and (since != self._session_no or (self._me is not None and self._me.id != acct.id))
            if not stale:
                old = self._client
                if self._me is not None and self._me.id != acct.id:
                    self._chats.clear()  # another account: what the one before was told is not this one's
                    self._names.clear()
                    self._person_avatars.clear()
                    self._peers.clear()
                    self._doc_writer = None
                    self._forget_cards()
                    self._reset_groups()
                self._auth, self._client, self._me, self._creds = auth, client, acct, creds
                self._session_no += 1
                self._members.clear()  # a sign-in reads every chat's members anew
        if stale:
            self._close_client(client)
            raise BackendError("恢复登录时已经退出或换了账号：这次恢复作废", "unknown")
        if old is not None and old is not client:
            self._close_client(old)

    def _session(self):
        with self._lock:
            return self._client, self._me

    def _still(self, me: Optional[Account]) -> bool:
        """Under _lock: the account a request was made for is still the one signed in (the same account scanned again
        is the same one; a sign-out or another account is not)."""
        return me is not None and self._me is not None and self._me.id == me.id

    def _signed_in(self):
        client, me = self._session()
        if client is None or me is None:
            raise BackendError("还没有登录%s" % self.region.label, "expired")
        return client, me

    # ------------------------------------------------------------ sign-in

    def _prune_qr(self, now: float) -> None:
        for state in [s for s, f in self._qr.items() if now - f["at"] > QR_LIFE]:
            del self._qr[state]
        while len(self._qr) >= QR_KEEP:
            del self._qr[min(self._qr, key=lambda s: self._qr[s]["at"])]

    def login_start(self) -> LoginQR:
        try:
            ql = self.lx.auth.QrLogin(self.region)
        except self.lx.auth.AuthExpired:
            raise BackendError("%s没有给出登录二维码，请稍后再试" % self.region.label, "unknown")
        except Exception as e:
            raise self._net(e, "生成登录二维码")
        content = str(getattr(ql, "qr_content", "") or "")
        if not content:
            raise BackendError("%s没有给出登录二维码，请稍后再试" % self.region.label, "unknown")
        state = "qr_" + secrets.token_urlsafe(18)
        now = time.monotonic()
        with self._lock:
            self._prune_qr(now)
            self._qr[state] = {"ql": ql, "at": now, "status": "waiting", "lock": threading.Lock()}
        return LoginQR(url=content, state=state)

    def login_poll(self, state: str) -> str:
        with self._lock:
            flow = self._qr.get(state)
        if flow is None:
            return "expired"
        if flow["status"] == "confirmed":
            return "confirmed"
        if time.monotonic() - flow["at"] > QR_LIFE:
            with self._lock:
                self._qr.pop(state, None)
            return "expired"
        seen: List = []
        with flow["lock"]:
            if flow["status"] == "confirmed":
                return "confirmed"
            try:
                ok, data = flow["ql"].wait(timeout=self.poll_timeout, interval=self.poll_interval,
                                           on_status=lambda status, step: seen.append(status))
            except Exception as e:
                raise self._net(e, "查询扫码结果")
            if ok:
                flow["status"] = "confirmed"
                return "confirmed"
        if data is not None:  # the flow ended without a sign-in: cancelled on the phone, an error, or expired
            with self._lock:
                self._qr.pop(state, None)
            return "expired"
        if seen and seen[-1] == 2:
            flow["status"] = "scanned"
        return "scanned" if flow["status"] == "scanned" else "waiting"

    def login_finish(self, state: str) -> LoginDone:
        with self._lock:
            flow = self._qr.pop(state, None)  # the flow's session holds the new cookies: forget it either way
        if flow is None or flow["status"] != "confirmed":
            raise BackendError("这次扫码登录已经失效，请重新扫码", "unknown")
        auth = self._new_auth()
        try:
            flow["ql"].finish(auth)
        except self.lx.auth.AuthExpired:
            raise BackendError("%s没有确认这次登录，请重新扫码" % self.region.label, "unknown")
        except Exception as e:
            raise self._net(e, "完成登录")
        if not auth.user_id or not auth.app_key:
            raise BackendError("登录成功了，但没拿到实时连接需要的账号信息，请稍后重新扫码", "unknown")
        client = self._new_client(auth)
        uid = str(auth.user_id)
        name = self._chatter_name(client, uid)
        acct = Account(uid, name)
        creds = self._creds_of(auth, name)
        self._set_session(auth, client, acct, creds)
        log.info("signed in (%s)", self.region_name)
        return LoginDone(credentials=dict(creds), account=acct)

    def restore(self, credentials: Dict) -> Account:
        return self.prepare_restore(credentials).take()

    def prepare_restore(self, credentials: Dict) -> RestoreReady:
        """The service asked (the ticket, a client, the name), nothing kept: take() makes it the session, unless a
        sign-in or logout came since this began (BackendError), and hands over what LarkAgentX filled in; drop()
        closes its client. The core checks whose it is in between (a refused sign-in's check: the same account)."""
        c = credentials if isinstance(credentials, dict) else {}
        if not c.get("cookies") or not isinstance(c.get("cookies"), dict) or not c.get("user_id"):
            raise CredentialsExpired("保存的%s登录信息不完整，需要重新扫码登录" % self.region.label)
        region = str(c.get("region") or "feishu")
        if region != self.region_name:
            raise CredentialsExpired("区域设置换成了%s，之前的登录属于%s，需要重新扫码登录"
                                     % (REGION_LABELS.get(self.region_name, self.region_name), REGION_LABELS.get(region, region)))
        with self._lock:
            since = self._session_no  # a sign-in or logout while this one asks the service wins over it
        auth = self._new_auth()
        auth.cookies = dict(c["cookies"])
        auth.saved_at = float(c.get("saved_at") or 0)
        auth.device_id = str(c.get("device_id") or "")
        auth.app_key = str(c.get("app_key") or "")
        auth.user_id = str(c["user_id"])
        auth.csrf_token = str(c.get("csrf_token") or "")
        auth.web_app_id = str(c.get("web_app_id") or "")
        self._check_ticket(auth)
        client = self._new_client(auth)
        uid = str(auth.user_id or c["user_id"])
        name = str(c.get("user_name") or "") or self._chatter_name(client, uid)
        acct = Account(uid, name)
        creds = self._creds_of(auth, name)
        renewed = creds != {k: c.get(k) for k in creds}  # LarkAgentX filled something in (the app key, the name)

        def take() -> Account:
            self._set_session(auth, client, acct, creds, since=since)
            if renewed:
                self._rotated(creds)  # seal the new copy, once it is the session's
            return acct

        return RestoreReady(acct, take, lambda: self._close_client(client))

    def logout(self) -> None:
        with self._lock:
            old = self._client
            self._auth = self._client = self._me = self._creds = None
            self._session_no += 1
            self._own = None
            self._qr.clear()
            self._names.clear()
            self._person_avatars.clear()
            self._chats.clear()
            self._peers.clear()
            self._members.clear()
            self._doc_writer = None
            self._forget_cards()
            self._reset_groups()
        if old is not None:
            self._close_client(old)

    def close(self) -> None:
        self.logout()

    def _reset_groups(self) -> None:
        # Called with the session lock held.
        with self._groups_mu:
            self._groups_epoch += 1
            self._groups, self._groups_join, self._groups_owner, self._groups_at = [], {}, "", 0.0
            self._groups_view = ("", ())
            self._groups_details_at = None
            self._groups_whole_ids.clear()
            self._groups_busy = False
            self._groups_retry_at, self._groups_backoff = 0.0, GROUPS_SPACING
            self._groups_scan = None
            self._groups_pending.clear()
            self._groups_missed.clear()
            self._groups_probe_at, self._groups_probe_backoff = 0.0, GROUPS_SPACING

    # ------------------------------------------------------------ the live link

    def listen(self, on_message, on_link, stop: threading.Event) -> None:
        self.listen_with_recall(on_message, on_link, stop, None)

    def listen_with_recall(self, on_message, on_link, stop: threading.Event, on_recalled) -> None:
        client, me = self._session()
        if client is None or me is None:
            raise CredentialsExpired("还没有登录%s，需要扫码登录" % self.region.label)
        try:
            url = client.build_ws_url()
        except self.lx.auth.AuthExpired:
            self._check_ticket(client.auth)
            raise BackendError("没拿到%s实时连接的票据，稍后自动重试" % self.region.label, "unreachable")
        except Exception as e:
            raise self._net(e, "准备实时连接")
        inbox: "queue.Queue" = queue.Queue()
        self._inboxes.append(inbox)
        worker = threading.Thread(target=self._deliver, args=(inbox, client, me, on_message, on_recalled),
                                  name="openmate-larkx-deliver", daemon=True)
        worker.start()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(self._connection(client, url, inbox, on_link, stop, worker))
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()
            inbox.put(None)
            worker.join(DELIVER_JOIN)

    async def _connection(self, client, url: str, inbox: "queue.Queue", on_link, stop: threading.Event,
                          worker: Optional[threading.Thread] = None) -> None:
        """The connection, until it ends or stop is set. Each frame is acked as it comes and its messages queued for
        worker (_deliver): should that thread end, nothing would be kept while the connection looks up, so its end
        ends the connection (BackendError): the core reconnects, and the catch-up after it reads what was missed."""
        wsx = self.lx.websockets
        exc = wsx.exceptions
        proxy_errors = tuple(c for c in (getattr(exc, "InvalidProxy", None), getattr(exc, "ProxyError", None)) if c)
        try:
            ws = await asyncio.wait_for(wsx.connect(url, open_timeout=OPEN_TIMEOUT, max_size=WS_MAX), OPEN_TIMEOUT + 10)
        except ImportError:
            raise BackendError(SOCKS_MISSING, "proxy")
        except proxy_errors:
            raise BackendError("连不上代理，%s的实时连接建不起来：请检查代理设置" % self.region.label, "proxy")
        except exc.InvalidStatus as e:
            status = _int(getattr(getattr(e, "response", None), "status_code", 0))
            if status in (401, 403):
                self._check_ticket(client.auth)
            raise BackendError("%s拒绝了实时连接（HTTP %d），稍后自动重试" % (self.region.label, status), "unreachable")
        except (OSError, EOFError, asyncio.TimeoutError, exc.WebSocketException):
            raise BackendError("连不上%s的实时消息服务" % self.region.label, "unreachable")
        if stop.is_set():
            await self._close_ws(ws)
            return
        up = [False]

        def mark_up() -> None:
            if not up[0] and not stop.is_set():
                up[0] = True
                on_link("up", "")

        loop = asyncio.get_running_loop()
        grace = loop.call_later(self.up_grace, mark_up)
        dead = [False]
        tasks = [asyncio.ensure_future(client.heartbeat_loop(ws, self.heartbeat)),
                 asyncio.ensure_future(self._watch_stop(ws, stop, worker, dead))]
        try:
            try:
                await client.send_heartbeat(ws)
            except Exception:
                pass  # a connection that is already gone ends the loop below
            try:
                async for raw in ws:
                    mark_up()
                    self._decoding += 1  # (acked in there, queued at its end)
                    self._frame_at = time.monotonic()
                    try:
                        await self._frame(client, ws, raw, inbox)
                    finally:
                        self._decoding -= 1
            except exc.ConnectionClosed:
                pass
        finally:
            grace.cancel()
            for t in tasks:
                t.cancel()
            await self._close_ws(ws)
            await asyncio.gather(*tasks, return_exceptions=True)
        if dead[0] and not stop.is_set():
            log.warning("the thread handing pushed messages over ended, %d item(s) left in its queue: reconnecting "
                        "(the catch-up reads them)", inbox.qsize())
            raise BackendError(DELIVER_DEAD, "unreachable")

    @staticmethod
    async def _close_ws(ws) -> None:
        try:
            await ws.close()
        except Exception:
            pass

    @staticmethod
    async def _watch_stop(ws, stop: threading.Event, worker: Optional[threading.Thread] = None,
                          dead: Optional[list] = None) -> None:
        """Close the connection once stop is set, or once the thread handing its messages over has ended."""
        while not stop.is_set():
            if worker is not None and not worker.is_alive():
                if dead is not None:
                    dead[0] = True
                break
            await asyncio.sleep(0.2)
        try:
            await ws.close()
        except Exception:
            pass

    def undelivered(self) -> int:
        since = self.gate.since  # a notice after the drain began is none of its (busy groups give them all the time)
        return self._decoding + sum(q.unfinished_tasks for q in list(self._inboxes)) \
            + sum(1 for at in list(self._noticed.values()) if at <= since) \
            + int(time.monotonic() - self._frame_at < self.BURST)

    async def _frame(self, client, ws, raw, inbox: "queue.Queue") -> None:
        d = self.lx.decoders
        try:
            _, packet = d.parse_ws_frame(raw)
        except Exception:
            return
        sid, cmd = packet.get("sid"), packet.get("cmd")
        tally = self._live_tally
        tally.add("cmd%s" % cmd)
        if sid is not None:
            try:
                await client.send_ack(ws, sid)
            except self.lx.websockets.exceptions.ConnectionClosed:
                raise
            except Exception:
                pass
        if cmd == PUSH_DOC_FEED_CMD and packet.get("payload"):
            inbox.put({"doc_feed": packet["payload"]})  # read off the loop
            return
        if cmd == PUSH_FEED_CARDS_CMD and packet.get("payload"):
            inbox.put({"feed_cards": packet["payload"]})
            return
        if cmd == PUSH_CHATS_CMD and packet.get("payload"):
            inbox.put({"chats": packet["payload"]})
            return
        if cmd == PUSH_REACTIONS_CMD and packet.get("payload"):
            inbox.put({"reactions": packet["payload"]})
            return
        if cmd == PUSH_TOPIC_CMD and packet.get("payload"):
            inbox.put({"topic": packet["payload"]})
            return
        if cmd == PUSH_THREAD_UPDATED_CMD and packet.get("payload"):
            inbox.put({"thread_notice": packet["payload"]})
            return
        if cmd != PUSH_CMD:
            if cmd in THREAD_CMDS and cmd not in self._cmds_noted:
                self._cmds_noted.add(cmd)
                log.info("a thread push (command %s) came; not read here (noted once a run)", cmd)
            return
        marks: Dict[str, dict] = {}
        if packet.get("payload"):
            try:
                marks = pushed_threads(packet["payload"])
            except Exception as e:  # the messages are read all the same: where each shows is then not known
                log.info("where pushed messages show could not be read (%s)", type(e).__name__)
            try:
                for name, n in push_counts(packet["payload"]).items():
                    tally.add("push." + name, n)
            except Exception:  # diagnostics only
                tally.add("push.unreadable")
        try:
            pushed = d.decode_push_messages(raw)
        except Exception:
            log.info("a push could not be decoded")
            pushed = []
        recalled = {mid for mid, mark in marks.items() if mark.get("status") == STATUS_DELETED}
        if recalled:
            decoded_chats = {_id(m.get("msg_id")): _id(m.get("chat_id")) for m in pushed}
            for mid in sorted(recalled):
                chat_id = marks[mid].get("chat_id") or decoded_chats.get(mid)
                log.info("a pushed message %s in %s says it was recalled (status DELETED)", mid, chat_id or "?")
                if chat_id:
                    inbox.put({"recalled": (chat_id, mid)})
        for m in pushed:
            mid = _id(m.get("msg_id"))
            if mid and mid not in recalled and m.get("from_id"):
                hit = marks.get(mid)
                if hit is not None:
                    m["_placement"] = hit
                inbox.put(m)
            elif mid and mid not in recalled:
                tally.add("push.no_sender")  # dropped: a message with no sender is never handed over

    def _deliver(self, inbox: "queue.Queue", client, me: Account, on_message, on_recalled) -> None:
        """Maps pushed messages and hands them to the core in order, off the connection's loop (the core may look
        names up), so acks and heartbeats never wait for it. Meanwhile keeps the list of every group fresh. Each item
        on its own: one that fails is counted and its kind said in the log (once a minute at most), and the next one
        goes on; the connection checks that this thread lives (_watch_stop)."""
        noted: Dict[str, float] = {}
        what = [""]  # the kind of item being handed over (a message, a doc mention, a group change…)
        try:
            while True:
                what[0] = ""
                try:
                    if not self._deliver_one(inbox, client, me, on_message, on_recalled, noted, what):
                        return
                except Exception as e:  # one item's failure never ends the deliveries after it
                    self.deliver_failed += 1
                    kind = what[0] or "turn"
                    self._deliver_note(noted, "item:%s:%s" % (kind, type(e).__name__), "a pushed %s could not be handed "
                                       "over (%s; %d items in this run)", kind, type(e).__name__, self.deliver_failed)
        finally:
            if inbox in self._inboxes:
                self._inboxes.remove(inbox)  # (what is left in it is nobody's any more: the catch-up reads it)

    @staticmethod
    def _deliver_note(noted: Dict[str, float], key: str, fmt: str, *args) -> None:
        now = time.monotonic()
        if now - noted.get(key, float("-inf")) >= DELIVER_NOTE_EVERY:
            noted[key] = now
            log.warning(fmt, *args)

    def _deliver_one(self, inbox: "queue.Queue", client, me: Account, on_message, on_recalled,
                     noted: Dict[str, float], what: Optional[list] = None) -> bool:
        """One turn of _deliver: the group list and the cards due, then one item handed over (its kind in what[0]).
        False when the connection ended (the None its end queues)."""
        self._live_tally.tick()
        _BLANK_TALLY.tick()
        try:
            self._refresh_groups(client, me)  # cheap unless due: due ones read in a thread of their own
        except Exception as e:  # the messages go on either way
            self._deliver_note(noted, "groups:" + type(e).__name__, "the group list could not be kept fresh (%s)",
                               type(e).__name__)
        try:
            self._cards_due(client, me, on_message)  # pushed cards whose wait is over, read as they are now
        except Exception as e:
            log.info("cards due could not be read (%s)", type(e).__name__)
        try:
            item = inbox.get(timeout=CARD_DUE_EVERY if self._card_due else GROUPS_SPACING)
        except queue.Empty:
            return True
        try:
            return self._hand_over(item, inbox, client, me, on_message, on_recalled, noted, what)
        finally:
            inbox.task_done()  # (undelivered)

    def _hand_over(self, item: Optional[dict], inbox: "queue.Queue", client, me: Account, on_message, on_recalled,
                   noted: Dict[str, float], what: Optional[list]) -> bool:
        if item is None:
            return False
        if what is not None:
            what[0] = next((k for k in ("recalled", "doc_feed", "feed_cards", "chats", "reactions", "topic",
                                        "thread_notice", "fetched") if k in item), "message")
        waiting = inbox.qsize()
        if waiting >= DELIVER_BACKLOG:
            self.deliver_backlog_peak = max(self.deliver_backlog_peak, waiting)
            self._deliver_note(noted, "backlog", "%d pushed item(s) wait to be handed over (most this run: %d)",
                               waiting, self.deliver_backlog_peak)
        if "recalled" in item:
            if on_recalled is not None:
                try:
                    on_recalled(*item["recalled"])
                except Exception as e:
                    log.warning("a pushed recall was not taken (%s)", type(e).__name__)
            return True
        if "doc_feed" in item:
            self._doc_feed(item["doc_feed"], me, client)
            return True
        if "feed_cards" in item:
            self._feed_cards(item["feed_cards"])
            return True
        if "chats" in item:
            self._pushed_chats(item["chats"], me)
            return True
        if "reactions" in item:
            self._pushed_reactions(item["reactions"], me)
            return True
        if "topic" in item:
            for x in self._topic_push(item["topic"], on_recalled):
                self._take_pushed(x, client, me, on_message)
            return True
        if "thread_notice" in item:
            self._thread_notice(item["thread_notice"], inbox)
            return True
        if "fetched" in item:  # a thread's newest message a notice named and no push brought, read by its id
            if _id(item["fetched"].get("msg_id")) not in self._pushed:
                log.info("thread message %s came by its notice only: taken as pushed", _id(item["fetched"].get("msg_id")))
                self._take_pushed(item["fetched"], client, me, on_message)
            return True
        self._take_pushed(item, client, me, on_message)
        return True

    def _take_pushed(self, item: dict, client, me: Account, on_message) -> None:
        """One pushed message (a LarkAgentX message dict) handed to the core, and its id remembered."""
        mid = _id(item.get("msg_id"))
        if mid:
            with self._lock:
                self._pushed.pop(mid, None)
                self._pushed[mid] = None
                while len(self._pushed) > PUSHED_KEEP:
                    del self._pushed[next(iter(self._pushed))]
        try:
            msg = self._message(item, me.id, client)
        except Exception as e:
            log.warning("a pushed message could not be read (%s)", type(e).__name__)
            return
        if msg is None:
            return
        if msg.type == "CARD":
            try:
                self._fill_cards(client, [msg], me.id, pushed=True)  # before the core sees it: its words, its @s
            except Exception as e:
                log.info("a pushed card could not be filled (%s)", type(e).__name__)
        try:
            on_message(msg)
        except Exception as e:  # acked already: not pushed again; the core reads its chat again as history (_owe)
            self.deliver_untaken += 1
            log.warning("a pushed message %s in %s was not taken (%s; %d in this run): read again as history from "
                        "its place", msg.id, msg.chat_id, type(e).__name__, self.deliver_untaken)
        self._seen_group(msg.chat_id, me)  # after the core: it reads a chat it does not know (chat_info)

    def _topic_push(self, payload: bytes, on_recalled) -> List[dict]:
        """A messages.PushTopicMessages: its messages as LarkAgentX's message dicts (an @ of the account as its
        messagesAtMe says); a recalled one goes to on_recalled. Ids and counts in the log, never content."""
        try:
            entities, at_me = topic_push_entities(payload)
        except Exception as e:
            log.info("a thread push could not be decoded (%s)", type(e).__name__)
            return []
        out = []
        for key, v in entities.items():
            mid = _id(v.get("id")) or _id(key)
            if str(v.get("status") or "") in ("2", "DELETED"):
                chat_id = _id(v.get("chatId")) or _id(v.get("channelId"))
                if chat_id and on_recalled is not None:
                    try:
                        on_recalled(chat_id, mid)
                    except Exception as e:
                        log.warning("a pushed recall was not taken (%s)", type(e).__name__)
                continue
            try:
                d = self._entity_dict(v, bool(at_me.get(mid) or at_me.get(key)), live=True)
            except Exception as e:
                log.info("a thread push's message %s could not be read (%s)", mid, type(e).__name__)
                continue
            if d is not None and d.get("from_id"):
                out.append(d)
        if out:
            log.info("a thread push brought %d message(s): %s", len(out), ", ".join(_id(d["msg_id"]) for d in out[:5]))
        return out

    def _entity_dict(self, v: dict, at_me: bool = False, live: bool = False, chat_id: str = "") -> Optional[dict]:
        """A message entity (a dict as LarkClient.api answers it, or as MessageToDict reads one: enums by number or
        name, bytes or their base64) as LarkAgentX's message dict (pull_history's shape), with its marks."""
        dec = self.lx.decoders
        mid = _id(v.get("id"))
        if not mid:
            return None
        mt = dec.enum_to_int(v.get("type", 0))
        ct = CHAT_TYPES.get(str(v.get("chatType") or ""), _int(v.get("chatType")))
        summary, data = dec.decode_message_content(mt, _as_bytes(v.get("content")) or b"")
        root, thread = _id(v.get("rootId")), _id(v.get("threadId"))
        scope, anchor = dec.resolve_scope(mid, mt, ct, root, thread)
        marks = entity_marks(v)
        marks["edited"] = entity_edited(v)
        if live:
            marks.pop("history", None)
        return {"msg_id": mid, "msg_type": mt, "msg_type_name": dec.MSG_TYPE_NAMES.get(mt, str(mt)),
                "from_id": _id(v.get("fromId")), "chat_id": _id(v.get("chatId")) or _id(v.get("channelId")) or chat_id,
                "chat_type": ct, "scope": scope, "anchor": anchor, "at_me": bool(at_me), "root_id": root,
                "parent_id": _id(v.get("parentId")), "cid": str(v.get("cid") or ""), "position": _int(v.get("position")),
                "create_time": _int(v.get("createTime")), "content": summary, "content_data": data, "_placement": marks}

    def _thread_notice(self, payload: bytes, inbox: "queue.Queue") -> None:
        """A thread's newest message changed: when no push brings that message within THREAD_FETCH_WAIT, it is read
        by its id and handed over as pushed (a thread reply that came no other way). At most
        THREAD_FETCH_PER_MINUTE a minute; ids in the log only."""
        try:
            notice = thread_notice(payload)
        except Exception as e:
            log.info("a thread notice could not be decoded (%s)", type(e).__name__)
            return
        mid = _id(notice.get("lastMessageId"))
        if not mid or mid in self._pushed:
            return

        waiting = object()

        def later() -> None:
            try:
                fetch()
            finally:
                self._noticed.pop(waiting, None)

        def fetch() -> None:
            if mid in self._pushed:
                return
            now = time.monotonic()
            with self._lock:
                self._fetches = [t for t in self._fetches if now - t < 60.0]
                if len(self._fetches) >= THREAD_FETCH_PER_MINUTE:
                    log.info("thread message %s: not read (the minute's reads are spent)", mid)
                    return
                self._fetches.append(now)
            try:
                client, _ = self._signed_in()
                answer = client.api("messages.PullMessagesByIdsRequest", {"messageIds": [mid]}) or {}
            except Exception as e:
                log.info("thread message %s could not be read (%s)", mid, type(e).__name__)
                return
            for key, v in (answer.get("messages") or {}).items():
                if isinstance(v, dict) and (_id(v.get("id")) or _id(key)) == mid:
                    try:
                        d = self._entity_dict(dict(v, id=mid), live=True)
                    except Exception as e:
                        log.info("thread message %s could not be read (%s)", mid, type(e).__name__)
                        return
                    if d is not None and d.get("from_id") and str(v.get("status") or "") not in ("2", "DELETED"):
                        inbox.put({"fetched": d})
                    return

        t = threading.Timer(THREAD_FETCH_WAIT, later)
        t.daemon = True
        self._noticed[waiting] = time.monotonic()
        try:
            t.start()
        except BaseException:
            self._noticed.pop(waiting, None)
            raise

    # ------------------------------------------------------------ every group (自动代答's list)

    def group_candidates(self, limit: int) -> List[Chat]:
        # The background reader publishes the list and owner together. Rendering never takes either adapter lock.
        me = self._me
        owner, groups = self._groups_view
        return list(groups[:max(0, limit)]) if me is not None and me.id == owner and me is self._me else []

    def _refresh_groups(self, client, me: Account) -> None:
        """Schedule one membership scan or a batch of targeted push lookups, off the delivery thread."""
        now = time.monotonic()
        with self._lock, self._groups_mu:
            if self._client is not client or not self._still(me) or self._groups_busy:
                return
            epoch = self._groups_epoch
            due = self._groups_scan is not None or not self._groups_at or now - self._groups_at >= GROUPS_EVERY
            if due and now >= self._groups_retry_at:
                target, args = self._groups_work, (client, me, epoch)
            elif self._groups_pending and now >= self._groups_probe_at:
                self._prune_group_misses_locked(now)
                ids = [cid for cid in self._groups_pending if cid not in self._groups_join][:GROUPS_INFO_MOST]
                if not ids:
                    self._groups_pending.clear()  # the membership scan already answered these
                    return
                for cid in ids:
                    self._groups_pending[cid] = {}
                target, args = self._groups_probe, (client, me, epoch, ids)
            else:
                return
            self._groups_busy = True
        threading.Thread(target=target, args=args, name="openmate-larkx-groups", daemon=True).start()

    def _groups_work(self, client, me: Account, epoch: Optional[int] = None) -> None:
        with self._groups_mu:
            if epoch is None:
                epoch = self._groups_epoch
            if epoch != self._groups_epoch:
                return
            scan = self._groups_scan
            now = time.monotonic()
            if scan is None or now - scan.started > GROUPS_SCAN_MAX_AGE:
                self._prune_group_misses_locked(now)
                last_details = self._groups_details_at
                full_details = last_details is None or now - last_details >= GROUPS_DETAILS_EVERY
                skip = set() if full_details else self._groups_join.keys() | self._groups_missed.keys()
                fresh = _GroupScan(skip, full_details=full_details, started=now)
                if scan is not None:
                    # Keep failure counts, even when a long backoff outlives the pages themselves.
                    fresh.failed_cursor, fresh.page_failures = scan.failed_cursor, scan.page_failures
                self._groups_scan = scan = fresh
        try:
            groups, joined, whole, listed, ended = self._read_groups(client, scan)
            verified = True
            if whole:
                with self._groups_mu:
                    if epoch != self._groups_epoch:
                        return
                    seen = self._groups_whole_ids | self._groups_join.keys()
                    missing = sorted(seen - listed - scan.confirmed)
                    prior_join = {cid: self._groups_join.get(cid, 0) for cid in missing}
                try:
                    for i in range(0, len(missing), GROUPS_INFO_MOST):
                        part = missing[i:i + GROUPS_INFO_MOST]
                        infos = self._pull_group_infos(client, part)
                        for cid in part:
                            info = infos.get(cid)
                            if info is None or group_over(info):
                                ended.add(cid)
                            elif group_alive(info):
                                joined[cid] = (_int(info.get("joinTimeMs")) // 1000 or prior_join[cid]
                                               or _int(info.get("createTime")))
                                groups.append(self._chat_of(cid, info))
                except BackendError as e:
                    log.info("missing groups could not be checked: %s", e.kind)
                    verified = False
            with self._groups_mu:
                if epoch != self._groups_epoch:
                    return
                # A targeted lookup during a scan's retry delay is newer than its earlier pages.
                groups = [g for g in groups if g.id not in scan.confirmed]
                # Keep the previous membership if any departure confirmation failed or the list was partial.
                ended = ended - scan.confirmed if whole and verified else set()
                now = time.monotonic()
                seen = self._groups_whole_ids | self._groups_join.keys()
                left = ended & seen
                if whole:
                    self._groups_whole_ids = (seen | listed) - ended
                    self._groups_at = now
                    if scan.full_details and verified:
                        self._groups_details_at = now
                    self._groups_retry_at, self._groups_backoff = 0.0, GROUPS_SPACING
                else:
                    groups = [g for g in groups if g.id not in self._groups_join]
                    self._groups_whole_ids.update(g.id for g in groups)
                    self._retry_groups_locked()
                ids = {g.id for g in groups}
                self._groups_missed.update(dict.fromkeys(ended, now))
                for cid in ids:
                    self._groups_missed.pop(cid, None)
                for cid in ids | ended:
                    self._groups_pending.pop(cid, None)
                kept = [g for g in self._groups if g.id not in ids and g.id not in left]
                joined.update({g.id: self._groups_join[g.id] for g in kept})
                self._groups = groups + kept
                self._groups_join = {g.id: joined[g.id] for g in self._groups}
                self._groups_owner = me.id
                # Apply the newer pushes before publishing the reconciled list.
                self._apply_chats_locked({cid: info for cid, info in scan.delta.items() if info is not None},
                                         [cid for cid, info in scan.delta.items() if info is None], me)
                self._groups_scan = None
                self._publish_groups_locked(reorder=True)
                count = len(self._groups)
            self._report_gone(left, me)
            log.info("Feishu groups: %d%s", count, "" if whole else " (not all of them: read again soon)")
        except BackendError as e:
            log.info("the groups could not be read: %s", e.kind)
            with self._groups_mu:
                if epoch == self._groups_epoch:
                    self._retry_groups_locked()
        except Exception as e:
            log.warning("the groups could not be read (%s)", type(e).__name__)
            with self._groups_mu:
                if epoch == self._groups_epoch:
                    self._retry_groups_locked()
        finally:
            with self._groups_mu:
                if epoch == self._groups_epoch:
                    self._groups_busy = False

    def _retry_groups_locked(self) -> None:
        self._groups_retry_at = time.monotonic() + self._groups_backoff
        self._groups_backoff = min(2 * self._groups_backoff, GROUPS_BACKOFF_MAX)

    def _prune_group_misses_locked(self, now: float) -> None:
        self._groups_missed = {cid: at for cid, at in self._groups_missed.items() if now - at < GROUPS_MISS_TTL}

    def _publish_groups_locked(self, *, reorder: bool = False) -> None:
        if reorder:
            self._groups.sort(key=lambda g: -self._groups_join[g.id])
        self._groups_view = (self._groups_owner, tuple(self._groups))

    @staticmethod
    def _answer(resp, what: str) -> dict:
        """A request's answer, or BackendError for a packet without one (the service said a status, not a reply)."""
        if not isinstance(resp, dict):
            raise BackendError("飞书的回答看不懂（%s时）" % what, "unknown")
        status = resp.get("status")
        if status is not None and _int(status) not in (0, 200):
            raise BackendError("飞书暂时没有回答（%s时）" % what, "unreachable")
        return resp

    def _pull_group_infos(self, client, ids: List[str]) -> Dict[str, dict]:
        try:
            resp = self._answer(client.api("chats.PullChatsByIdsRequest", {"chatIds": ids}), "读取群信息")
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, "读取群信息")
        # The decoded empty business reply is {}, since protobuf omits the empty chats map.
        if resp and "chats" not in resp:
            raise BackendError("飞书没有给出群信息", "unreachable")
        chats = resp.get("chats", {})
        if not isinstance(chats, dict) or any(cid in chats and not isinstance(chats[cid], dict) for cid in ids):
            raise BackendError("飞书的群信息格式不对", "unreachable")
        return {cid: chats[cid] for cid in ids if cid in chats}

    def _read_groups(self, client, scan: _GroupScan) -> Tuple[List[Chat], Dict[str, int], bool, Set[str], Set[str]]:
        """Keep each completed page and detail batch so the next attempt can start at the failed request."""
        for _ in range(GROUPS_PAGES):
            cursor = scan.cursor
            if cursor is None:
                break
            page_ids: Dict[str, int] = {}
            try:
                resp = self._answer(client.api("chats.PullGroupChatsRequest",
                                               {"type": GROUPS_JOINED, "count": GROUPS_PAGE, "updateTime": cursor}),
                                    "读取群列表")
                if _packet_only(resp, ("chatIds", "hasMore", "nextUpdateTime", "chatJoinTimes")):
                    raise BackendError("飞书没有给出群列表", "unreachable")
                times = resp.get("chatJoinTimes")
                page = resp.get("chatIds", [])
                if not isinstance(page, list):
                    raise BackendError("飞书的群列表格式不对", "unreachable")
                for cid in (str(x) for x in page if str(x)):
                    page_ids[cid] = _int(times.get(cid)) if isinstance(times, dict) else 0
                nxt = _int(resp.get("nextUpdateTime"))
                more = bool(resp.get("hasMore"))
                if (more and (not nxt or nxt == cursor)) or (cursor and not more and not page and "hasMore" not in resp):
                    raise BackendError("飞书没有给出群列表的下一页", "unreachable")
                whole = "hasMore" in resp or bool(page)
            except Exception as e:
                if scan.failed_cursor != cursor:
                    scan.failed_cursor, scan.page_failures = cursor, 0
                scan.page_failures += 1
                error = self._net(e, "读取群列表")
                if scan.page_failures < GROUPS_PAGE_TRIES:
                    raise error
                log.info("the group list stopped at a page after %d failures: %s", scan.page_failures, error.kind)
                more = whole = False
            else:
                if scan.failed_cursor == cursor:
                    scan.failed_cursor, scan.page_failures = None, 0
            for cid, joined_at in page_ids.items():
                scan.joined.setdefault(cid, joined_at)
            if not more:
                scan.whole = whole
                break
            scan.cursor = nxt

        scan.cursor = None
        ids = [cid for cid in scan.joined if cid not in scan.skip_details]
        for i in range(scan.detail_offset, len(ids), GROUPS_INFO_MOST):
            part = [cid for cid in ids[i:i + GROUPS_INFO_MOST] if cid not in scan.confirmed]
            if part:
                try:
                    scan.infos.update(self._pull_group_infos(client, part))
                except BackendError as e:
                    if scan.whole:
                        raise
                    log.info("partial group details stopped at a batch: %s", e.kind)
                    break
            scan.detail_offset = i + GROUPS_INFO_MOST
        out = []
        joined = {}
        ended: Set[str] = set()
        for cid, info in scan.infos.items():
            if group_over(info):
                ended.add(cid)  # its details say the account is not (or no longer) a member
                continue
            if not group_alive(info):
                continue  # not a group's details (its type left out): kept as it was shown
            joined[cid] = _int(info.get("joinTimeMs")) // 1000 or scan.joined[cid] or _int(info.get("createTime"))
            out.append(self._chat_of(cid, info))
        return out, joined, scan.whole, set(scan.joined), ended

    def _groups_probe(self, client, me: Account, epoch: int, ids: List[str]) -> None:
        answered = False
        try:
            infos = self._pull_group_infos(client, ids)
            chats = {cid: self._chat_of(cid, info) for cid, info in infos.items() if group_alive(info)}
            answered = True
            with self._groups_mu:
                if epoch != self._groups_epoch:
                    return
                now = time.monotonic()
                updates = {}
                added = False
                for cid in ids:
                    update = self._groups_pending.get(cid)
                    if update is None:
                        continue  # left while the request was out, possibly queued again since
                    if cid in self._groups_join:
                        del self._groups_pending[cid]
                        continue
                    del self._groups_pending[cid]
                    if cid in chats:
                        info = infos[cid]
                        self._groups_join[cid] = _int(info.get("joinTimeMs")) // 1000 or _int(info.get("createTime"))
                        self._groups.append(chats[cid])
                        self._groups_owner = me.id
                        self._groups_missed.pop(cid, None)
                        if update:
                            updates[cid] = update
                        added = True
                    else:
                        self._groups_missed[cid] = now  # includes details without a group type
                    if self._groups_scan is not None:
                        self._groups_scan.confirmed.add(cid)
                        self._groups_scan.delta.pop(cid, None)  # this answer supersedes pushes from before the lookup
                if updates:
                    self._apply_chats_locked(updates, [], me)
                if added:
                    self._publish_groups_locked(reorder=True)
        except BackendError as e:
            log.info("pushed groups could not be read: %s", e.kind)
        except Exception as e:
            log.warning("pushed groups could not be read (%s)", type(e).__name__)
        finally:
            with self._groups_mu:
                if epoch == self._groups_epoch:
                    if answered:
                        self._groups_probe_at, self._groups_probe_backoff = 0.0, GROUPS_SPACING
                    else:
                        for cid in ids:
                            if self._groups_pending.get(cid) is not None:
                                self._groups_pending[cid] = None
                                if self._groups_scan is not None:
                                    self._groups_scan.infos.pop(cid, None)  # don't publish an older answer for it
                        self._groups_probe_at = time.monotonic() + self._groups_probe_backoff
                        self._groups_probe_backoff = min(2 * self._groups_probe_backoff, GROUPS_BACKOFF_MAX)
                    self._groups_busy = False

    def _pushed_chats(self, payload: bytes, me: Account) -> None:
        """Chats that changed (chats.PushChatsRequest): a listed group renamed gets its new name, one left, deleted
        or dissolved goes; a group the list lacks is checked individually for membership."""
        try:
            from larkx.proto import lark_all_pb2
            from protobuf_to_dict import protobuf_to_dict

            req = lark_all_pb2.chats.PushChatsRequest()
            req.ParseFromString(payload)
            d = protobuf_to_dict(req)
        except Exception as e:
            log.info("a chat change could not be decoded (%s)", type(e).__name__)
            return
        self._live_tally.add("chats.chats", len(d.get("chats") or {}))
        self._live_tally.add("chats.invalid", len(d.get("inValidChatIds") or []))
        self._apply_chats(d.get("chats") or {}, [str(x) for x in d.get("inValidChatIds") or []], me)

    def _apply_chats(self, chats: dict, gone: List[str], me: Account) -> None:
        infos = {}
        for key, info in (chats.items() if isinstance(chats, dict) else []):
            if isinstance(info, dict):
                infos[str(info.get("id") or key)] = info
        with self._lock, self._groups_mu:
            if not self._still(me):
                return
            dropped = set(gone) | {cid for cid, info in infos.items() if group_over(info)}
            scan = self._groups_scan
            if scan is not None:
                for cid in dropped:
                    scan.delta[cid] = None
                for cid, info in infos.items():
                    previous = scan.delta.get(cid, {})
                    if previous is not None:
                        scan.delta[cid] = {**previous, **info}
            for cid in dropped:
                self._groups_pending.pop(cid, None)
            now = time.monotonic()
            for cid, info in infos.items():
                if cid not in dropped and info.get("type") in CHAT_GROUP_TYPES:
                    self._queue_group_locked(cid, now)
                update = self._groups_pending.get(cid)
                if update is not None:
                    update.update(info)
            left = self._apply_chats_locked(infos, gone, me)
            self._publish_groups_locked()
        self._report_gone(left, me)

    def _report_gone(self, chat_ids, me: Account) -> None:
        """Tell the core the account (me) left these chats (or they were dissolved): out of its lists, unmarked for
        自动代答, until a newer message brings one back; the core keeps it only while me is the one signed in. Outside
        any lock of the adapter's."""
        cb = self.on_chat_gone
        if cb is None:
            return
        for cid in sorted(set(chat_ids)):
            try:
                cb(cid, account=me.id)
            except Exception as e:
                log.warning("a chat gone was not taken (%s)", type(e).__name__)

    def _apply_chats_locked(self, infos: Dict[str, dict], gone: List[str], me: Account) -> Set[str]:
        """Put a push's chat changes on the list (the caller holds _groups_mu). The chats the account left or that
        were dissolved, deleted, frozen or left only looked into: told to the core by the caller."""
        if self._groups_owner != me.id:
            return set()
        known = {g.id: g for g in self._groups}
        drop = {str(g) for g in gone}
        update: Dict[str, Chat] = {}
        for cid, info in infos.items():
            if cid in drop:
                continue
            old = known.get(cid)
            if old is not None:
                if group_over(info):
                    drop.add(cid)
                    continue
                name = str(info.get("name") or "") or old.name  # a push carries only what changed
                if not info.get("name"):
                    names = info.get("i18nNames") or {}
                    if isinstance(names, dict) and names:
                        name = str(names.get(self.region.locale.lower()) or next(iter(names.values())) or "") or old.name
                members = _int(info.get("memberCount")) or _int(info.get("userCount")) or old.members
                update[cid] = Chat(id=cid, kind="group", name=name, members=members, topic=old.topic,
                                   open_id=old.open_id, reach=chat_reach(info) or old.reach)
        self._groups = [update.get(g.id, g) for g in self._groups if g.id not in drop]
        self._groups_whole_ids -= drop  # told now: a whole read without it does not tell it again
        for cid in drop:
            self._groups_join.pop(cid, None)  # joined again later: a new time, on top
        return drop

    def _seen_group(self, chat_id: str, me: Account) -> None:
        """Check just the group this message came from if it is missing from the membership list."""
        with self._lock, self._groups_mu:
            hit = self._chats.get(chat_id)
            if self._still(me) and hit is not None and hit[1].kind == "group":
                self._queue_group_locked(chat_id, time.monotonic())

    def _queue_group_locked(self, cid: str, now: float) -> None:
        if cid not in self._groups_join and self._groups_missed.get(cid, float("-inf")) <= now - GROUPS_MISS_TTL:
            self._groups_pending.setdefault(cid, None)

    # ------------------------------------------------------------ the account's reactions (an answer without words)

    def my_reactions(self, message_ids: List[str], ignore: Tuple[str, ...] = ()) -> Dict[str, float]:
        client, me = self._signed_in()
        ids = list(dict.fromkeys(_id(m) for m in message_ids if _id(m)))
        out = Reacted()
        failed: Optional[BackendError] = None
        answered = False
        for i in range(0, len(ids), REACTIONS_ASK_MOST):
            part = ids[i:i + REACTIONS_ASK_MOST]
            try:
                resp = self._answer(client.api("reactions.PullReactionsRequest", {"messageIds": part}) or {},
                                    "读取表情回应")
            except BackendError as e:
                failed = failed or e
                out.unasked.update(part)  # not known: the core leaves their marks as they are
                continue
            except Exception as e:
                failed = failed or self._net(e, "读取表情回应")
                out.unasked.update(part)
                continue
            if _packet_only(resp, ("messageReactions", "selfReactionStatus", "reactions")):
                failed = failed or BackendError("飞书没有给出表情回应", "unreachable")
                out.unasked.update(part)  # a status alone: these stay unknown
                continue
            answered = True
            out.update(reacted_by(resp, me.id, set(part), ignore, out.types))
        if failed is not None and not answered:
            raise failed
        return out

    def reaction_counts(self, message_ids: List[str]) -> Dict[str, List[dict]]:
        """The reactions on these messages, for Persona's Messages page (reaction_tally): {message id: [{"key",
        "count", "mine"}]} of those Feishu answered about, the others left out (not known). Read-only. BackendError
        when none could be asked."""
        client, me = self._signed_in()
        ids = list(dict.fromkeys(_id(m) for m in message_ids if _id(m)))
        out: Dict[str, List[dict]] = {}
        failed: Optional[BackendError] = None
        answered = False
        for i in range(0, len(ids), REACTIONS_ASK_MOST):
            part = ids[i:i + REACTIONS_ASK_MOST]
            try:
                resp = self._answer(client.api("reactions.PullReactionsRequest", {"messageIds": part}) or {},
                                    "读取表情回应")
            except BackendError as e:
                failed = failed or e
                continue
            except Exception as e:
                failed = failed or self._net(e, "读取表情回应")
                continue
            if _packet_only(resp, ("messageReactions", "selfReactionStatus")):
                failed = failed or BackendError("飞书没有给出表情回应", "unreachable")
                continue
            answered = True
            got = reaction_tally(resp, me.id, set(part))
            out.update({mid: got.get(mid, []) for mid in part})
        if failed is not None and not answered:
            raise failed
        return out

    def pinned_chats(self) -> List[str]:
        """The chats the account pinned to the top of its feed (置顶), in Feishu's order: the chat shortcuts of a
        feed.PullShortcutsRequest (other kinds, a document or a mailbox, left out). Read-only. BackendError when it
        could not be read."""
        client, _ = self._signed_in()
        try:
            resp = self._answer(client.api("feed.PullShortcutsRequest", {"position": 0, "count": SHORTCUTS_MOST}) or {},
                                "读取置顶会话")
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, "读取置顶会话")
        if _packet_only(resp, ("shortcuts", "hasMore", "currentVersion")):
            raise BackendError("飞书没有给出置顶会话", "unreachable")
        out: List[str] = []
        for s in resp.get("shortcuts") or []:
            if not isinstance(s, dict) or _int(s.get("type")) != SHORTCUT_CHAT:
                continue
            cid = _id(s.get("id"))
            if cid.isdigit() and cid not in out:
                out.append(cid)
        return out

    def my_reads(self, message_ids: List[str]) -> Dict[str, bool]:
        """Backend.my_reads (inbox_read_reply): whether the account has read each message, by where its own read
        position is now: a line in the main stream (a direct chat's too) by its chat's readPosition (entities.Chat), a
        reply in a thread by its thread's readPosition against its threadPosition (entities.Thread, entities.Message).
        Through the three reads this backend already makes (messages.PullMessagesByIdsRequest,
        chats.PullChatsByIdsRequest, thread.PullThreadsByIDsRequest). A message whose place or read position the
        answers leave out is not known (left out): never read on a guess."""
        client, _ = self._signed_in()
        ids = list(dict.fromkeys(_id(m) for m in message_ids if _id(m)))[:READS_ASK_MOST]
        if not ids:
            return {}
        what = "读取已读状态"
        try:
            ans = self._answer(client.api("messages.PullMessagesByIdsRequest", {"messageIds": ids}) or {}, what)
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, what)
        places: Dict[str, Tuple[str, str, int]] = {}  # message id → ("chat" | "thread", its chat or thread, position)
        for key, v in (ans.get("messages") or {}).items():
            mid = (_id(v.get("id")) or _id(key)) if isinstance(v, dict) else ""
            if mid not in ids:
                continue
            thread, chat = _id(v.get("threadId")), _id(v.get("chatId")) or _id(v.get("channelId"))
            reply = _int(v.get("threadMessageType")) == THREAD_REPLY or str(v.get("threadMessageType")) == \
                "THREAD_REPLY_MESSAGE"
            if reply and thread and "threadPosition" in v:
                places[mid] = ("thread", thread, _int(v.get("threadPosition"), -1))
            elif not reply and chat and _int(v.get("position"), -1) > 0:
                places[mid] = ("chat", chat, _int(v.get("position")))
        read_at: Dict[Tuple[str, str], int] = {}
        chats = sorted({where for kind, where, _ in places.values() if kind == "chat"})
        threads = sorted({where for kind, where, _ in places.values() if kind == "thread"})
        try:
            if chats:
                got = self._answer(client.api("chats.PullChatsByIdsRequest", {"chatIds": chats}) or {}, what)
                for cid, c in (got.get("chats") or {}).items():
                    if isinstance(c, dict) and "readPosition" in c:
                        read_at[("chat", _id(c.get("id")) or _id(cid))] = _int(c.get("readPosition"), -1)
            if threads:
                got = self._answer(client.api("thread.PullThreadsByIDsRequest", {"threadIds": threads}) or {}, what)
                for tid, t in (got.get("threads") or {}).items():
                    if isinstance(t, dict) and "readPosition" in t:
                        read_at[("thread", _id(t.get("id")) or _id(tid))] = _int(t.get("readPosition"), -1)
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, what)
        out: Dict[str, bool] = {}
        for mid, (kind, where, position) in places.items():
            upto = read_at.get((kind, where))
            if upto is not None and upto >= 0 and position >= 0:
                out[mid] = position <= upto
        return out

    def mark_read(self, chat_id: str, message_id: str, position: int) -> bool:
        """Backend.mark_read: the chat read up to this message, as the account (messages.PutReadMessagesRequest,
        with the fields LarkAgentX's own LarkClient.mark_read sends: chatId, maxPosition, messageIds), then read back
        (my_reads: the chat's readPosition now): True only when Feishu says it is read. BackendError when the request
        was refused or not answered; False when it was answered and the read-back does not say read."""
        client, _ = self._signed_in()
        chat, mid = _id(chat_id), _id(message_id)
        if not chat or not mid or _int(position) <= 0:
            raise BackendError("没有要标成已读的消息", "not_found")
        what = "标记已读"
        try:
            self._answer(client.api("messages.PutReadMessagesRequest",
                                    {"chatId": chat, "maxPosition": _int(position), "messageIds": [mid]}), what)
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, what)
        return self.my_reads([mid]).get(mid) is True

    def _pushed_reactions(self, payload: bytes, me: Account) -> None:
        """A message's reactions changed (reactions.PushReactions): the ones with the account's go to the core."""
        try:
            from larkx.proto import lark_all_pb2
            from protobuf_to_dict import protobuf_to_dict

            req = lark_all_pb2.reactions.PushReactions()
            req.ParseFromString(payload)
            d = protobuf_to_dict(req)
        except Exception as e:
            log.info("a reaction change could not be decoded (%s)", type(e).__name__)
            return
        seen = self.on_reactions_changed
        if seen is not None:
            changed = sorted({str(mr.get("messageId")) for mr in d.get("messageReactions") or []
                              if isinstance(mr, dict) and mr.get("messageId")})
            if changed:
                try:
                    seen(changed)
                except Exception as e:
                    log.warning("a reaction change was not shown (%s)", type(e).__name__)
        ids = set(reacted_by(d, me.id))
        extra = d.get("reactionExtraInfos") or {}
        if isinstance(extra, dict) and any(isinstance(x, dict) and str(x.get("reactionChatterId") or "") == me.id
                                           and not x.get("isCancelled") for x in extra.values()):
            ids.update(str(mr.get("messageId")) for mr in d.get("messageReactions") or []  # the account did it: ask
                       if isinstance(mr, dict) and mr.get("messageId"))
        ids = sorted(ids)
        cb = self.on_reacted
        if ids and cb is not None:
            try:
                cb(ids)
            except Exception as e:
                log.warning("a reaction was not taken (%s)", type(e).__name__)
        # the account's own reactions changed (one put or taken back): the archive's reaction lines (archive_reactions)
        changed = set(ids)
        if isinstance(extra, dict) and any(isinstance(x, dict) and str(x.get("reactionChatterId") or "") == me.id
                                           for x in extra.values()):
            changed.update(str(mr.get("messageId")) for mr in d.get("messageReactions") or []
                           if isinstance(mr, dict) and mr.get("messageId"))
        hint = self.on_own_reactions
        if changed and hint is not None:
            try:
                hint(sorted(changed))
            except Exception as e:
                log.warning("a reaction change was not taken (%s)", type(e).__name__)

    # ------------------------------------------------------------ 完成 (a chat's done mark)

    def _feed_cards(self, payload: bytes) -> None:
        """Feed cards that changed: the chats the user moved to 完成 go to the core (on_chats_done)."""
        try:
            self._live_tally.add("feed_cards.cards", feed_card_count(payload))
        except Exception:  # diagnostics only
            self._live_tally.add("feed_cards.unreadable")
        try:
            done = pushed_done(payload)
        except Exception as e:
            log.info("a feed card change could not be decoded (%s)", type(e).__name__)
            return
        if not done:
            return
        if not self._done_heard:
            self._done_heard = True
            log.info("chats marked 完成 are heard on the live link")
        cb = self.on_chats_done
        if cb is not None:
            try:
                cb(done)
            except Exception as e:
                log.warning("a 完成 mark was not taken (%s)", type(e).__name__)

    def chat_done_states(self, chat_ids: List[str]) -> Dict[str, Optional[float]]:
        client, _ = self._signed_in()
        ids = list(dict.fromkeys(str(c) for c in chat_ids if c))
        out: Dict[str, Optional[float]] = {}
        failed: Optional[BackendError] = None
        for i in range(0, len(ids), DONE_ASK_MOST):
            part = ids[i:i + DONE_ASK_MOST]
            try:
                resp = client.api("feed.PullFeedCardsByIdsRequest",
                                  {"feedCardIdentities": [{"id": c, "type": FEED_CHAT[0]} for c in part]}) or {}
            except Exception as e:  # this batch only: the others' answers still count
                failed = failed or self._net(e, "读取会话的完成状态")
                continue
            cards = resp.get("cards") or {}
            if isinstance(cards, dict):  # a card keyed by its id may leave the id out of itself
                cards = [dict(c, id=c.get("id") or k) for k, c in cards.items() if isinstance(c, dict)]
            asked = set(part)
            out.update(done_cards(cards, None, asked))
            for c in cards:  # explicitly in the inbox: not done. No card, or no feedType: not answered (left out)
                cid = str(c.get("id") or "") if isinstance(c, dict) else ""
                if (cid in asked and cid not in out and c.get("type") in FEED_CHAT and c.get("feedType") in FEED_INBOX
                        and c.get("status") not in FEED_GONE):
                    out[cid] = None
        if failed is not None and not out:
            raise failed
        return out

    # ------------------------------------------------------------ read states and Feishu's own search (larkx 0.5.0
    # and 0.6.0: nwverse/persona-extensions PR #2126 and #2129; the request shapes are usearch.py's)

    read_states = True  # chat_read_states answers, and recent_chats_page says each chat's readPosition

    def chat_read_states(self, chat_ids: List[str]) -> Dict[str, dict]:
        """Backend.chat_read_states: each chat's readPosition and lastMessagePosition (chats.PullChatsByIdsRequest,
        GROUPS_INFO_MOST a request; one the answer names in unauthorizedChatIds, or a group whose membership is over,
        is unreadable), and whether it is in 完成 (chat_done_states, the feed's own cards). A chat the answers leave out
        is left out; a batch that failed leaves its chats out (BackendError only when none was answered)."""
        client, _ = self._signed_in()
        ids = list(dict.fromkeys(_id(c) for c in chat_ids if _id(c)))
        out: Dict[str, dict] = {}
        failed: Optional[BackendError] = None
        what = "读取会话的已读位置"
        for i in range(0, len(ids), GROUPS_INFO_MOST):
            part = ids[i:i + GROUPS_INFO_MOST]
            try:
                resp = self._answer(client.api("chats.PullChatsByIdsRequest", {"chatIds": part}) or {}, what)
            except CredentialsExpired:
                raise
            except Exception as e:
                failed = failed or self._net(e, what)
                continue
            chats = resp.get("chats") if isinstance(resp.get("chats"), dict) else {}
            gone = {_id(c) for c in resp.get("unauthorizedChatIds") or []}
            for key, info in chats.items():
                cid = (_id(info.get("id")) if isinstance(info, dict) else "") or _id(key)
                if cid not in part or not isinstance(info, dict):
                    continue
                if group_over(info):
                    out[cid] = {"unreadable": True}
                    continue
                st: Dict[str, Any] = {"unreadable": False}
                if "readPosition" in info:
                    st["read_position"] = max(0, _int(info.get("readPosition")))
                if "lastMessagePosition" in info:
                    st["last_position"] = max(0, _int(info.get("lastMessagePosition")))
                out[cid] = st
            for cid in part:
                if cid in gone:
                    out[cid] = {"unreadable": True}
        try:
            done = self.chat_done_states([c for c in ids if c in out and not out[c].get("unreadable")])
        except CredentialsExpired:
            raise
        except BackendError:
            done = {}  # the read positions still count; whether in 完成 is not known now
        for cid, when in done.items():
            if cid in out:
                out[cid]["done"] = when is not None
                if when is not None:
                    out[cid]["done_at"] = float(when or 0)
        if failed is not None and not out:
            raise failed
        return out

    def _usearch(self, req: dict, what: str) -> dict:
        client, _ = self._signed_in()
        try:
            resp = client.api("usearch.UniversalSearchRequest", req)
        except CredentialsExpired:
            raise
        except Exception as e:
            R = self.lx.requests.exceptions
            if isinstance(e, R.HTTPError) and _int(getattr(getattr(e, "response", None), "status_code", 0)) == 429:
                raise BackendError("%s搜索接口限流中，请稍后再试" % self.region.label, "rate_limited")
            raise self._net(e, what)
        return self._answer(resp if isinstance(resp, dict) else {}, what)

    def search_messages(self, query: str = "", *, chat: str = "", sender: str = "", at_user: str = "",
                        since: float = 0, until: float = 0, cursor: str = "", limit: int = 20,
                        all_history: bool = False) -> Optional[dict]:
        """Backend.search_messages: Feishu's own message search (SEARCH_MESSAGES)."""
        from .usearch import build_message_search_request, parse_message_search_response

        req = build_message_search_request(query, limit=limit, chat=_id(chat), sender=_id(sender), at_user=_id(at_user),
                                           since=since, until=until, cursor=cursor, all_history=all_history)
        return parse_message_search_response(self._usearch(req, "搜索消息"), req["header"], chat=_id(chat))

    def search_docs(self, query: str = "", *, cursor: str = "", limit: int = 20) -> Optional[dict]:
        """Backend.search_docs: Feishu's own search over cloud documents and wiki pages (SEARCH_DOC)."""
        from .usearch import build_doc_search_request, parse_doc_search_response

        req = build_doc_search_request(query, limit=limit, cursor=cursor)
        return parse_doc_search_response(self._usearch(req, "搜索云文档"), req["header"])

    def message_read_state(self, chat_id: str, message_id: str) -> Optional[dict]:
        """Backend.message_read_state: who has read one message (messages.PullMessageReadStateRequest)."""
        from .usearch import parse_read_state_response

        client, _ = self._signed_in()
        chat, mid = _id(chat_id), _id(message_id)
        if not chat or not mid:
            raise BackendError("没有要查的消息", "not_found")
        what = "读取消息的已读情况"
        try:
            resp = self._answer(client.api("messages.PullMessageReadStateRequest",
                                           {"pairs": [{"chatId": chat, "messageId": mid}], "needUsers": True}) or {}, what)
        except CredentialsExpired:
            raise
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, what)
        return parse_read_state_response(resp, mid)

    # ------------------------------------------------------------ documents

    def _doc_feed(self, payload: bytes, me: Account, client) -> None:
        """A document's notices: an @-mention of the user in a comment goes to the core (on_doc_mention)."""
        try:
            from google.protobuf.json_format import MessageToDict
            from larkx.proto import lark_all_pb2

            req = lark_all_pb2.docs.PushDocFeedRequest()
            req.ParseFromString(payload)
            d = MessageToDict(req)
        except Exception as e:
            log.info("a document notice could not be decoded (%s)", type(e).__name__)
            return
        mentions = doc_mentions(d, me.id)
        if not self._doc_feeds_heard:
            self._doc_feeds_heard = True
            log.info("document notices are heard on the live link")
        if any(not m.comment_id for m in mentions):
            note_shape("document notice (no comment id)", d)
        for m in mentions:
            if not m.from_name and m.from_id:
                m.from_name = self._chatter_name(client, m.from_id)
            cb = self.on_doc_mention
            if cb is not None:
                try:
                    cb(m, account=me.id)  # heard for me: taken only while me is the one signed in
                except Exception as e:
                    log.warning("a document mention was not taken (%s)", type(e).__name__)

    def doc_text(self, doc_url: str, most: int) -> str:
        return self.cli.fetch_doc(doc_url, most) if self.cli is not None else ""

    def doc_writer_name(self, fresh: bool = False) -> str:
        if self.cli is None:
            return ""
        now = time.monotonic()
        with self._lock:
            hit = getattr(self, "_doc_writer", None)
            me = self._me
        if hit is not None and hit[0] > now and not fresh:
            return hit[1]
        name = self.cli.user_name()
        with self._lock:
            if self._still(me):  # asked while the account is the one signed in: kept for it
                self._doc_writer = (now + (600.0 if name else 60.0), name)
        return name

    def reply_doc_comment(self, doc_url: str, comment_id: str, text: str) -> str:
        if self.cli is None:
            raise BackendError("没有 lark-cli，回复不了文档评论", "unsupported")
        from .agenda import CalendarError

        try:
            return self.cli.add_reply(doc_url, comment_id, text)
        except CalendarError as e:
            raise BackendError(e.message, e.kind)

    # ------------------------------------------------------------ messages

    def _message(self, d: dict, me_id: str, client, *, thread_history: bool = False) -> Optional[Message]:
        """One LarkAgentX message dict (decode_push_messages, pull_history) as the core's Message."""
        dec = self.lx.decoders
        msg_id, chat_id = _id(d.get("msg_id")), _id(d.get("chat_id"))
        if not msg_id or not chat_id:
            return None
        mt = dec.enum_to_int(d.get("msg_type"))
        name = dec.MSG_TYPE_NAMES.get(mt) or str(d.get("msg_type_name") or "") or "UNKNOWN"
        data = d.get("content_data")
        data = data if isinstance(data, dict) else None
        root, parent, anchor = _id(d.get("root_id")), _id(d.get("parent_id")), _id(d.get("anchor"))
        # LarkAgentX's anchor is the message's threadId (else its rootId). A reply in a thread has the thread's root
        # as its threadId; a reply that quotes in the main stream has its own id there (every message in an
        # ordinary group may open a thread), so its root is only the quoted chain's.
        in_thread = bool(root) and anchor == root
        # A quote in the main stream may have no threadId yet (no one replied in its thread), so the anchor falls back
        # to its root; the marks tell (threadMessageType): only a thread reply (2) is in a thread. Feishu leaves the
        # field unset on a quote in the main stream (seen: a quote's push, and the quotes this backend sends), and
        # sets it on every reply in a thread; unset with the marks of a thread reply sent to the chat as well keeps
        # the old reading. Only in a group known as an ordinary one: else (thread-first, not known) the old reading.
        marks = d.get("_placement") if isinstance(d.get("_placement"), dict) else None
        if (in_thread and marks is not None and marks.get("thread_type") != THREAD_REPLY
                and (marks.get("thread_known") or not _thread_reply_synced(marks))
                and (marks.get("plain_group") or self._plain_group(client, chat_id, d.get("chat_type"), me_id))):
            in_thread = False
        # A direct chat has topics too, but LarkAgentX gives its messages no anchor ("chat" scope): a reply inside one
        # carries a negative position (a quote in the main stream a positive one) or the marks of a thread reply. It
        # is that topic's, so an /agent written there is answered under the topic's root, never in a topic opened on
        # the request itself, which Feishu refuses (larkx #1719, nwverse/persona-extensions b1bd2c5)
        if (not in_thread and _int(d.get("chat_type")) == CHAT_P2P and root and root != msg_id
                and (_int(d.get("position")) < 0 or (marks or {}).get("thread_type") == THREAD_REPLY)):
            in_thread = True
        topic_root = not root and d.get("scope") == "topic" and anchor == msg_id  # a thread-first group's root
        thread_id = (anchor or root) if in_thread else (msg_id if topic_root else "")
        sender = _id(d.get("from_id"))
        placement = self._placement(d, chat_id, msg_id, in_thread, topic_root, bool(me_id) and sender == me_id, client)
        marks = marks or {}
        # a copy in the main stream: of the reply it names, else of one it does not (still a copy, never a command)
        same_as = (marks.get("sync_related") or msg_id) if marks.get("sync_type") == SYNC_TARGET else ""
        if sender and sender != me_id and _int(d.get("chat_type")) == CHAT_P2P:
            self._learn_peer(chat_id, sender, me_id)
        mentions = self._mentions(data)
        if mt == CARD and data is not None:  # a card's @s are in its content (an id the web client knows: digits)
            mentions |= {u for u in card_mentions(data) if u == "all" or u.isdigit()}
        mentions |= set(marks.get("at_users") or ())  # the entity's own list (a card's, a history read's)
        # where the leading @ elements end (TEXT, and a POST without a title): the core cuts there, not at spaces
        cut = None
        lead, has_code = "", False
        if data is not None and mt in (TEXT, POST):
            title = str(data.get("title") or "") if mt == POST else ""
            body = rich_after_mentions(data.get("richText") or {}, self.lx.P, cut=not title)
            # its first words (a POST's after its title) in a quote block or a code block: what was quoted, a command's
            # example, never a command of the sender's
            lead = rich_lead(data.get("richText") or {}, self.lx.P)
            has_code = rich_has_code(data.get("richText") or {})  # an empty one too: "！停" with it is no stop
            if title:  # a title first: nothing is cut, the title's words stay as typed
                cut = (title + "\n" + (body or "")).strip()
            else:
                cut = body
        markdown, title = "", ""
        has_body = True  # (a card's reading may lack its body: then what it says is not this reading's own)
        if mt == CARD and data is not None:
            extras = marks.get("card") if isinstance(marks.get("card"), dict) else d.get("_card")
            if isinstance(extras, dict) and extras:
                data = dict(data, _extras=extras)
            text, has_body, card_ats = card_read(data, self._rich_reader, self._known_names(chat_id, me_id))
            mentions |= {u for u in card_ats if u == "all" or u.isdigit()}
            if has_body:
                self._card_keep(msg_id, text, mentions)
            else:
                # a reading without its body (an edit pushed in its wait, a reading the service gave less) never shows
                # less than one before did: the text of the last reading with its body, until a newer one comes. For
                # the eye only: its @s are not this reading's (the store keeps the earlier reading's at_me), and the
                # reading is unreadable (自动代答 weighs only what a reading itself says)
                with self._lock:
                    kept = self._card_kept.get(msg_id)
                if kept is not None:
                    text = kept[0]
            if not has_body:  # its content is kept apart: asked for by its message id (_fill_cards)
                header = data.get("cardHeader") or {}
                with self._lock:
                    tries = (self._card_holes.pop(msg_id, None) or {}).get("tries", 0)
                    self._card_holes[msg_id] = {"tries": tries,
                        "host": str((extras or {}).get("host") or ""),
                        "head": [str(header.get("title") or header.get("mainTitle") or ""), str(header.get("subtitle") or "")],
                        "fields": sorted(k for k, v in data.items() if v and k != "_extras"),
                        "extras": sorted(k for k, v in (extras or {}).items() if v and k != "fields"),
                        "full": list((extras or {}).get("fields") or [])[:40]}
                    while len(self._card_holes) > CARD_HOLES_KEEP:
                        del self._card_holes[next(iter(self._card_holes))]
        else:
            text = self._read_text(mt, name, data, str(d.get("content") or ""))
            if mt == GENERAL_CALENDAR and marks.get("calendar"):
                text = marks["calendar"]  # read from its own bytes (pushed_threads, entity_marks)
        if data is not None and mt in (TEXT, POST):
            title = str(data.get("title") or "") if mt == POST else ""  # as the text has it (its line, spaces and all)
            markdown = rich_markdown(data.get("richText") or {}, self.lx.P, title)
            if markdown and not text.strip():  # only code, or a rule: the words of its code, never nothing
                body = rich_after_mentions(data.get("richText") or {}, self.lx.P, cut=False) or "[富文本]"
                text = ("%s\n%s" % (title, body) if title.strip() else body).strip()
        media = self._media_of(mt, data, chat_id, msg_id)
        if data is not None and mt == POST:  # its inline pictures: seen, fetched and handed over like a picture's
            media += [Media("image", ref=media_ref("image", chat_id, msg_id, key))
                      for key in post_images(data.get("richText") or {})]
        at_all = "all" in mentions
        # the service's own at-me mark counts for someone else's message only: an own message @-mentions the account
        # only by a real @ of it in the text (@自己 asks the Agent, so a reply or quote of an own message never does)
        at_me = bool(me_id) and (me_id in mentions or (bool(d.get("at_me")) and not at_all and sender != me_id))
        position = _int(d.get("position"))
        # A reply fetched later with no position is placed by time against the local history.
        if position > 0 or not thread_history:
            position = self._position(chat_id, position, client)
        return Message(
            id=msg_id, chat_id=chat_id, position=position,
            sender_id=sender, mine=bool(me_id) and sender == me_id, type=CORE_TYPES.get(name, name),
            text=text, at=_seconds(d.get("create_time")),
            root_id=root if in_thread else "", thread_id=thread_id, parent_id=parent, at_me=at_me, at_all=at_all,
            media=media, placement=placement, same_as=same_as, markdown=markdown, title=title,
            text_after_mentions=cut, starts_quoted=lead == "quote", starts_code=lead == "code", has_code=has_code,
            mention_ids=sorted(mentions - {"all"}),
            edited=marks["edited"] if "edited" in marks else None,  # None: not known
            # not decoded, or a card without its body (what it shows is an earlier reading's): never answered by 自动代答
            unreadable=data is None or (mt == CARD and not has_body))

    def _placement(self, d: dict, chat_id: str, msg_id: str, in_thread: bool, topic_root: bool, mine: bool,
                   client) -> str:
        """Where a message shows (Message.placement): a group's reply in a thread is "thread", or "thread_chat" when
        its marks (pushed_threads: live pushes only) say it also went to the main stream; anything else in a group
        is "chat"; a direct chat and a thread-first group's root, "" (replies there keep their own way), and so is a
        message its marks call a thread reply though it was not read as one. How it also went is remembered for a
        reply to copy (send). The account's own say what they carried in the log (ids and the marks, never
        content)."""
        if _int(d.get("chat_type")) == CHAT_P2P or topic_root or self._known_dm(chat_id):
            return ""
        marks = d.get("_placement") if isinstance(d.get("_placement"), dict) else None
        mark = synced_mark(marks)
        if in_thread:
            placement = "thread_chat" if mark else "thread"
        elif (marks or {}).get("thread_type") == THREAD_REPLY or self._topic_group(client, chat_id, mine):
            placement = ""  # not as it was read: replies keep the old way
        else:
            placement = "chat"
        if mark and not marks.get("history"):
            with self._lock:
                self._synced[msg_id] = mark
                while len(self._synced) > SYNCED_KEEP:
                    del self._synced[next(iter(self._synced))]
        quote = bool(_id(d.get("root_id")))
        if (mine and marks is not None and not marks.get("history")
                and (in_thread or mark or marks.get("thread_type") or quote)):
            log.info("own message %s: threadMessageType=%s sendToChat=%s syncToChatMessageType=%d related=%s "
                     "syncRoot=%s; read as %s", msg_id,
                     marks.get("thread_type", 0) if marks.get("thread_known", True) else "unset",
                     marks.get("send_to_chat", False),
                     marks.get("sync_type", 0), marks.get("sync_related") or "-", marks.get("sync_root") or "-",
                     placement or "unknown")
        return placement

    def _known_dm(self, chat_id: str) -> bool:
        with self._lock:
            hit = self._chats.get(chat_id)
            return chat_id in self._peers or (hit is not None and hit[1].kind == "dm")

    def _topic_group(self, client, chat_id: str, ask: bool) -> bool:
        """Whether the chat is a thread-first group: from the chats read (no request), or, with ask, LarkAgentX's
        own check (it keeps the answer); False when it cannot tell."""
        with self._lock:
            hit = self._chats.get(chat_id)
        if hit is not None:
            return bool(hit[1].topic)
        if not ask or client is None:
            return False
        try:
            return bool(client.is_thread_chat(chat_id))
        except Exception:
            return False

    def topic_mode(self, chat_id: str) -> bool:
        """Whether the group shows its messages as topics though its record does not say so (_topic_mode), as
        learnt within TOPIC_MODE_TTL."""
        with self._lock:
            at = self._topic_mode.get(str(chat_id))
            if at is not None and time.time() - at > TOPIC_MODE_TTL:
                del self._topic_mode[str(chat_id)]
                at = None
            return at is not None

    def _learn_topic_mode(self, chat_id: str, why: str) -> None:
        with self._lock:
            known = chat_id in self._topic_mode
            self._topic_mode.pop(chat_id, None)
            self._topic_mode[chat_id] = time.time()
            while len(self._topic_mode) > TOPIC_MODE_KEEP:
                del self._topic_mode[next(iter(self._topic_mode))]
        if not known:
            log.info("group %s shows its messages as topics (%s)", chat_id, why)

    def _plain_group(self, client, chat_id: str, chat_type, me_id: str) -> bool:
        """Whether the chat is known as an ordinary group (not thread-first), for the account me_id while it is the
        one signed in: the chats read (while still fresh), else its own record read now (and kept), which must say a
        group (entities.Chat.Type GROUP) in no thread mode. Not known (a failure, no type, the push's chat type says
        thread-first, another account or none signed in): False."""
        if chat_type in (3, "TOPIC_GROUP") or client is None or not me_id:
            return False
        with self._lock:
            me = self._me
            if me is None or me.id != me_id:
                return False
            hit = self._chats.get(chat_id)
        if hit is not None and hit[0] > time.monotonic():
            return hit[1].kind == "group" and not hit[1].topic
        try:
            info, chat = self._chat_read(client, chat_id, me)
        except Exception:
            return False
        with self._lock:
            if not self._still(me):  # signed out or another account while it was read (the same one again is it)
                return False
        return "type" in info and chat.kind == "group" and not chat.topic

    def _learn_peer(self, chat_id: str, user_id: str, me_id: str) -> None:
        """The other person of a direct chat, from their message in it (the chat's own record may have no name), for
        the account that read it while it is the one signed in."""
        with self._lock:
            if self._me is None or self._me.id != me_id or self._peers.get(chat_id) == user_id:
                return
            self._peers[chat_id] = user_id
            hit = self._chats.get(chat_id)
            if hit is not None and not hit[1].name:
                del self._chats[chat_id]  # read again, named after them

    def _position(self, chat_id: str, value, client) -> int:
        """A message's position; one without (a reply in a thread may have none in the main stream) takes the
        newest position seen in its chat, so it sorts with the messages of its time."""
        p = _int(value)
        with self._lock:
            known = self._last_pos.get(chat_id)
            if p > 0:
                if known is None or p > known:
                    self._last_pos[chat_id] = p
                return p
        if known is None:
            info = None
            try:
                info = client.get_chat_info(chat_id)
            except Exception:
                pass
            known = _int((info or {}).get("lastMessagePosition"))
            with self._lock:
                known = max(known, self._last_pos.get(chat_id, 0))
                self._last_pos[chat_id] = known
        return max(known, FIRST_POSITION)

    def _rich_reader(self, rich: dict) -> str:
        return str(self.lx.decoders.extract_rich_text(rich) or "")

    def _fill_cards(self, client, msgs: List[Message], me_id: str, pushed: bool = False, force: bool = False) -> None:
        """_fill_some_cards, then: a card still without its body is marked keep_text (the core keeps a text it has).
        force: read again whatever waited before (a pushed card due after its wait, _cards_due)."""
        with self._lock:
            bodiless = [m for m in msgs if m is not None and m.type == "CARD" and m.id in self._card_holes]
        before = {m.id: m.text for m in bodiless}
        try:
            self._fill_some_cards(client, msgs, me_id, pushed, force)
        finally:
            for m in bodiless:
                if m.text == before[m.id]:  # not filled: what it shows is less than a reading with its body
                    m.keep_text = True

    def _fill_some_cards(self, client, msgs: List[Message], me_id: str, pushed: bool = False, force: bool = False) -> None:
        """Cards read with no words besides their header (their content is kept apart: a long one, a newer one, as
        _message noted): asked for by their message ids at once (entities.BatchPullUniversalCardsByBizRequest: the
        message's universal card entity), and their text, @s and at_me taken from it. One that still says nothing is
        noted in the log: the fields it had and what the answer said, never its content. One that could not be asked
        for (no connection, a failure) stays to be asked for at the next read, CARD_ASK_TRIES times in all. pushed: as a
        push comes, at most CARD_PUSH_ASKS_PER_MINUTE a minute and the same card once every CARD_PUSH_AGAIN (a card
        edited as it goes is pushed again and again); one left out stays for the next read."""
        now = time.monotonic()
        with self._lock:
            want = []
            for m in msgs:
                if m is None or m.type != "CARD" or m.id not in self._card_holes:
                    continue
                if pushed:
                    self._card_pushes = [t for t in self._card_pushes if now - t < 60.0]
                    asked = self._card_asked
                    for k in [k for k, t in asked.items() if now - t > CARD_PUSH_AGAIN]:
                        del asked[k]
                    if len(self._card_pushes) >= CARD_PUSH_ASKS_PER_MINUTE or m.id in asked:
                        if m.id in asked and (m.id in self._card_due or len(self._card_due) < CARD_DUE_MOST):
                            self._card_due[m.id] = (m.chat_id, asked[m.id] + CARD_PUSH_AGAIN)  # read then, as it is
                        continue
                    self._card_pushes.append(now)
                    asked[m.id] = now
                want.append((m, self._card_holes.pop(m.id)))
        if not want:
            return
        if client is not None:
            want = self._reread_cards(client, want, me_id, pushed, force)
            if not want:
                return
        with self._lock:
            off = now < self._card_ask_off
        if client is None or off:
            for m, h in want:
                self._card_noted(m.id, h, "not asked (%s)" % ("no connection" if client is None else "asking is off"))
            self._card_holes_back(want, count=False)  # not asked: no try spent
            return
        for i in range(0, len(want), CARDS_ASK_MOST):
            part = want[i:i + CARDS_ASK_MOST]
            ask = {"bizId": [dict({"bizId": m.id}, **({"hostCardId": h["host"]} if h["host"] else {})) for m, h in part],
                   "bizType": BIZ_MESSAGE}
            try:
                ans = self._ask_cards(client, ask, part)
                with self._lock:
                    self._card_ask_refused = 0
            except Exception as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                log.info("cards %s could not be asked for (%s%s)", ",".join(m.id for m, _ in part[:5]), type(e).__name__,
                         " %s" % status if status else "")
                for m, h in part:
                    self._card_noted(m.id, h, "the ask failed")
                if status:
                    with self._lock:
                        self._card_ask_refused += 1
                        stop = self._card_ask_refused >= 3
                        if stop:
                            self._card_ask_off = time.monotonic() + CARD_ASK_OFF
                            self._card_ask_refused = 0
                    if stop:
                        log.info("asking for cards by their message id is off for %d hours (HTTP %s three times)",
                                 CARD_ASK_OFF // 3600, status)
                self._card_holes_back(part)
                continue
            results: Dict[str, dict] = {}
            every: List[dict] = []
            for group in ("bizResults", "staticCardsResult"):
                for k, r in ((ans.get(group) if isinstance(ans, dict) else None) or {}).items():
                    if isinstance(r, dict):
                        every.append(r)
                        card = r.get("card") if isinstance(r.get("card"), dict) else {}
                        for key in (_id(k), _id(card.get("bizId")), _id(card.get("hostCardId")), _id(card.get("cardId"))):
                            if key:
                                results.setdefault(key, r)
            for m, h in part:
                # by the message's id, else by its host card's; one asked and one answered: that one
                r = results.get(m.id) or (results.get(h["host"]) if h["host"] else None) or (
                    every[0] if len(part) == 1 and len(every) == 1 else {})
                parts = universal_parts(r.get("card") or {})
                names = self._known_names(m.chat_id, me_id)
                lines, ats = card_json_lines(parts.get("card") or "", parts.get("at_users"), names)
                words = []
                for x in lines:
                    words += CARD_TOO_NEW.sub("", card_words(x, names)).split("\n")
                titles = {x.strip() for x in h["head"] if x.strip()} | {CARD_RULE}  # (a divider is no body)
                if not any(w.strip() and w.strip() not in titles for w in words):
                    self._card_noted(m.id, h, ("error %s" % r.get("errCode")) if r.get("errCode") else (
                        "a card without content" if r else "no answer for it (%s)" % (",".join(
                            sorted(k for k, v in (ans or {}).items() if v)) or "empty")))
                    continue
                m.text = clip_lines(h["head"] + words, CARD_TEXT_MOST)
                m.unreadable = False  # its body, read just now: this reading's own
                got = set(sorted(u for u in ats if u.isdigit())[:MENTIONS_MOST]) | ({"all"} & set(ats))
                self._card_keep(m.id, m.text, got)
                if "all" in got:
                    m.at_all = True
                m.mention_ids = sorted(set(m.mention_ids or []) | (got - {"all"}))
                if me_id and me_id in got and not m.mine:
                    m.at_me = True

    def _reread_cards(self, client, want: list, me_id: str, pushed: bool = False, force: bool = False) -> list:
        """Cards with no body read again by their message ids as a newer client (newer_api, CARDS_REREAD: one request
        for them all): Feishu leaves a newer card's content out for the version LarkAgentX names and sends the
        "upgrade" stand-in instead (seen 2026-12-03: such a card's entity had only its card id, version and that rich
        text). A card read so with a body takes its text, @s and at_me; the others are left to ask for. Bounded: a card
        read again with no body waits CARD_REREAD_AGAIN (an edit as it is pushed need not: pushed, edited; a reading
        of an edited message from history or a thread waits all the same) and is read again at most
        CARD_REREAD_TRIES times in CARD_ASK_OFF; HTTP errors 3 times in a row stop it all for CARD_ASK_OFF."""
        now = time.monotonic()
        left, go = [], []
        with self._lock:
            if now < self._card_reread_off:
                return list(want)
            for k in [k for k, (_, at) in self._card_reread.items() if now - at > CARD_ASK_OFF]:
                del self._card_reread[k]
            for m, h in want:
                tries, at = self._card_reread.get(m.id, (0, 0.0))
                if tries and not force and not (pushed and m.edited) and (
                        tries >= CARD_REREAD_TRIES or now - at < CARD_REREAD_AGAIN):
                    left.append((m, h))
                else:
                    go.append((m, h))
        for i in range(0, len(go), CARDS_ASK_MOST):
            part = go[i:i + CARDS_ASK_MOST]
            try:
                ans = newer_api(client, CARDS_REREAD, {"messageIds": [m.id for m, _ in part]}) or {}
                with self._lock:
                    self._card_reread_refused = 0
            except Exception as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                log.info("cards %s could not be read again as a newer client (%s%s)",
                         ",".join(m.id for m, _ in part[:5]), type(e).__name__, " %s" % status if status else "")
                self._card_reread_noted(part, now)
                if status:
                    with self._lock:
                        self._card_reread_refused += 1
                        stop = self._card_reread_refused >= 3
                        if stop:
                            self._card_reread_off = now + CARD_ASK_OFF
                            self._card_reread_refused = 0
                    if stop:
                        log.info("reading cards again as a newer client is off for %d hours (HTTP %s three times)",
                                 CARD_ASK_OFF // 3600, status)
                left += part
                continue
            entities: Dict[str, dict] = {}
            for k, v in ((ans.get("messages") if isinstance(ans, dict) else None) or {}).items():
                if isinstance(v, dict):
                    entities[_id(v.get("id")) or _id(k)] = v
            read = []
            for m, h in part:
                v = entities.get(m.id)
                fresh = None
                if v is not None and str(v.get("status") or "") not in ("2", "DELETED"):
                    try:
                        d = self._entity_dict(dict(v, id=m.id), chat_id=m.chat_id)
                        fresh = self._message(d, me_id, client) if d is not None else None
                    except Exception as e:
                        log.info("card %s read again could not be read (%s)", m.id, type(e).__name__)
                with self._lock:
                    still = self._card_holes.pop(m.id, None)  # what this reading noted, if it had no body either
                if fresh is None or still is not None or fresh.type != "CARD":
                    self._card_reread_noted([(m, h)], now)
                    left.append((m, dict(h, full=(still or {}).get("full") or h.get("full"))))
                    continue
                with self._lock:
                    self._card_reread.pop(m.id, None)
                m.text = fresh.text
                m.unreadable = fresh.unreadable  # read again with its body: this reading's own
                m.mention_ids = sorted(set(m.mention_ids or []) | set(fresh.mention_ids or []))
                m.at_all = m.at_all or fresh.at_all
                m.at_me = (m.at_me or fresh.at_me) and not m.mine
                read.append(m.id)
            if read:
                log.info("cards %s read again as a newer client: %d of %d with their content", ",".join(read[:5]),
                         len(read), len(part))
        return left

    def _forget_cards(self) -> None:
        """Under self._lock: what this session knew of cards (signed out, or another account): none of the next's."""
        self._card_holes.clear()
        self._card_pushes.clear()
        self._card_asked.clear()
        self._card_reread.clear()
        self._card_kept.clear()
        self._card_due.clear()
        self._cards_noted.clear()
        self._card_ask_off = self._card_reread_off = 0.0
        self._card_ask_refused = self._card_reread_refused = 0

    def _card_keep(self, mid: str, text: str, mentions) -> None:
        """A card's reading with its body: what a later one without it shows (CARD_KEEP of them, the newest last)."""
        with self._lock:
            self._card_kept.pop(mid, None)
            self._card_kept[mid] = (text, tuple(sorted(mentions)))
            while len(self._card_kept) > CARD_KEEP:
                del self._card_kept[next(iter(self._card_kept))]

    def _cards_due(self, client, me: Account, on_message) -> None:
        """Pushed cards skipped in their wait (an edit as it goes: CARD_PUSH_AGAIN) are read once more when it is
        over, as the card is then, and handed to the core again: the last edit's content, not the one before. Off
        the connection's loop, from _deliver, at most CARD_DUE_MOST at a time."""
        now = time.monotonic()
        with self._lock:
            due = [(mid, v) for mid, v in self._card_due.items() if v[1] <= now][:CARD_DUE_MOST]
            for mid, _ in due:
                del self._card_due[mid]
        if not due or client is None:
            return
        try:
            ans = client.api("messages.PullMessagesByIdsRequest", {"messageIds": [mid for mid, _ in due]}) or {}
        except Exception as e:
            log.info("cards %s could not be read once more (%s)", ",".join(mid for mid, _ in due[:5]), type(e).__name__)
            with self._lock:  # a few times more, a while apart (CARD_DUE_TRIES)
                if not self._still(me):
                    return  # signed out or another account meanwhile: nothing of the one before is kept
                for mid, v in due:
                    tries = (v[2] if len(v) > 2 else 0) + 1
                    if tries < CARD_DUE_TRIES and mid not in self._card_due and len(self._card_due) < CARD_DUE_MOST:
                        self._card_due[mid] = (v[0], now + CARD_DUE_AGAIN, tries)
            return
        with self._lock:
            still = self._still(me)
        if not still:
            return  # signed out or another account meanwhile: its cards are none of the next one's
        chats = {mid: v[0] for mid, v in due}
        for k, v in ((ans.get("messages") if isinstance(ans, dict) else None) or {}).items():
            mid = _id(v.get("id")) if isinstance(v, dict) else ""
            mid = mid or _id(k)
            if mid not in chats or str(v.get("status") or "") in ("2", "DELETED"):
                continue
            try:
                d = self._entity_dict(dict(v, id=mid), chat_id=chats[mid])
                msg = self._message(d, me.id, client) if d is not None and d.get("from_id") else None
                if msg is None or msg.type != "CARD":
                    continue
                self._fill_cards(client, [msg], me.id, force=True)  # read again as it is now, whatever waited before
                on_message(msg)
            except Exception as e:
                log.info("card %s read once more could not be taken (%s)", mid, type(e).__name__)

    def _card_reread_noted(self, part, now: float) -> None:
        """Cards read again with no body (or not read): one more try each, at now (bounded like _card_holes)."""
        with self._lock:
            for m, _ in part:
                tries, _at = self._card_reread.pop(m.id, (0, 0.0))
                self._card_reread[m.id] = (tries + 1, now)
            while len(self._card_reread) > CARD_HOLES_KEEP:
                del self._card_reread[next(iter(self._card_reread))]

    def _ask_cards(self, client, ask: dict, part) -> dict:
        """CARDS_ASK; one the gateway refuses (an HTTP error, seen 2026-12-03 for every one) once more as a newer
        client, that ask only (newer_api, the user's choice 2026-12-03)."""
        try:
            return client.api(CARDS_ASK, ask) or {}
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if not status:
                raise
            log.info("cards %s: HTTP %s; asked once more as a newer client", ",".join(m.id for m, _ in part[:5]), status)
        return newer_api(client, CARDS_ASK, ask) or {}

    def _card_noted(self, mid: str, h: dict, asked: str) -> None:
        """A card with no words besides its header, in the log once a card: the fields LarkAgentX's classes and the
        full ones read (names and sizes, never what they say) and what asking for it gave."""
        with self._lock:
            if mid in self._cards_noted:
                return
            self._cards_noted[mid] = None
            while len(self._cards_noted) > CARD_HOLES_KEEP:
                del self._cards_noted[next(iter(self._cards_noted))]
        log.info("card %s still has no words (fields %s; read with %s; full card %s; asked: %s)", mid,
                 ",".join(h.get("fields") or []) or "-", ",".join(h.get("extras") or []) or "-",
                 ",".join(h.get("full") or []) or "-", asked)

    def _card_holes_back(self, part, count: bool = True) -> None:
        """Cards that could not be asked for: kept to be asked for at the next read, CARD_ASK_TRIES times in all (count:
        an ask went out and failed; one not asked at all spends no try)."""
        with self._lock:
            for m, h in part:
                tries = int(h.get("tries") or 0) + (1 if count else 0)
                if tries < CARD_ASK_TRIES and m.id not in self._card_holes:
                    self._card_holes[m.id] = dict(h, tries=tries)
            while len(self._card_holes) > CARD_HOLES_KEEP:
                del self._card_holes[next(iter(self._card_holes))]

    def _card_text(self, data: dict, names=None) -> str:
        """A card: its header, description, rich text and the text of its JSON body (not its buttons or styles). A
        newer card (JSON 2.0) hands older clients a stand-in (CARD_TOO_NEW, in its rich text or description): its
        content is in a bytes field (universalCardEntity / openCardContent), read whenever the rest has nothing but
        the header; the stand-in itself is never its text. Links read as their words, an @ as @name (card_words)."""
        return card_text(data, self._rich_reader, names)

    def _known_names(self, chat_id: str, me_id: str):
        """The names this session already knows (the account's own, the ones user_name kept), by id: what an @ in a
        card shows. Never asks the service."""
        backend = self

        class Names:
            def get(self, uid: str, default: str = "") -> str:
                me = backend._me
                if me is not None and uid == me.id == me_id and me.name:
                    return me.name
                with backend._lock:
                    now = time.monotonic()
                    for scope in (chat_id, ""):
                        hit = backend._names.get((uid, scope))
                        if hit is not None and hit[0] > now and hit[1]:
                            return hit[1]
                return default

        return Names()

    def _named(self, text: str) -> str:
        """LarkAgentX's lines of a merged forward start with the sender's id: their names instead, where known."""
        cache: Dict[str, str] = {}

        def name(m) -> str:
            uid = m.group(2)
            if uid not in cache:
                try:
                    cache[uid] = self.user_name(uid) or uid
                except Exception:
                    cache[uid] = uid
            return "%s%s:" % (m.group(1), cache[uid])

        return _LEADING_ID.sub(name, text or "")

    def _rich_text(self, data: dict) -> str:
        rich = data.get("richText") or {}
        text = rich_text(rich, self.lx.P)
        if text:
            return text
        inner = str(rich.get("innerText") or "")
        return inner if inner.strip() else str(data.get("text") or "")

    def _read_text(self, mt: int, name: str, data: Optional[dict], summary: str, names=None) -> str:
        text = self._text(mt, name, data, summary, names)
        if mt in (CARD, SHARE_CALENDAR_EVENT) and data is not None and (not text or text == summary):
            note_shape(name, data)
        elif mt in (TEXT, POST) and data is not None and not text.strip():
            note_shape(name, data, rich_shape(data.get("richText") or {}))
        return text

    def _text(self, mt: int, name: str, data: Optional[dict], summary: str, names=None) -> str:
        if data is None:
            # not decoded: LarkAgentX's line is a placeholder or a decoding error; say what it is, nothing more. A text
            # or a rich text reads as empty (a body not read: re-read later, a placeholder in the Inbox, never answered)
            if mt == GENERAL_CALENDAR:
                return GENERAL_CALENDAR_TEXT  # LarkAgentX hands over nothing of these (_message: their own bytes)
            return "" if mt in MEDIA_KINDS or mt in (SYSTEM, TEXT, POST) else "[不支持的消息：%s]" % name
        if mt == TEXT:
            return self._rich_text(data)
        if mt == POST:
            title, body = str(data.get("title") or ""), self._rich_text(data)
            return "%s\n%s" % (title, body) if title and body else (title or body)
        if mt in MEDIA_KINDS:
            return ""  # the media and the core's placeholder say it
        if mt == CARD:
            return self._card_text(data, names)
        if mt == CALENDAR:
            return calendar_text(data.get("calendar")) or summary
        if mt == SHARE_CALENDAR_EVENT:
            return share_calendar_text(data) or summary
        if mt == MERGE_FORWARD:
            return self._named(summary)
        if mt == SYSTEM:
            texts = []
            for cv in (data.get("sysContentValues") or {}).values():
                for item in (cv or {}).get("items") or []:
                    if isinstance(item, dict) and item.get("text"):
                        texts.append(str(item["text"]))
            return " ".join(texts)
        return summary  # LarkAgentX's description: a forward, a location, a shared chat or card, a meeting…

    def _mentions(self, data: Optional[dict]) -> Set[str]:
        """The user ids a rich text @-mentions ("all" for @all)."""
        out: Set[str] = set()
        rich = (data or {}).get("richText") or {}
        elements = ((rich.get("elements") or {}).get("dictionary")) or {}
        for el in elements.values():
            if not isinstance(el, dict) or self.lx.decoders.enum_to_int(el.get("tag")) != AT_TAG or not el.get("property"):
                continue
            try:
                at = self.lx.P.AtProperty()
                at.ParseFromString(el["property"])
            except Exception:
                continue
            if at.userId:
                out.add(str(at.userId))
        return out

    def _media_of(self, mt: int, data: Optional[dict], chat_id: str, msg_id: str) -> List[Media]:
        kind = MEDIA_KINDS.get(mt)
        if kind is None or data is None:
            return []
        try:
            key = str(self.lx.media.extract_resource_key(mt, data) or "")
        except Exception:
            key = ""
        m = Media(kind, ref=media_ref(kind, chat_id, msg_id, key) if key else "")
        if mt == 5:
            v2 = data.get("imageV2") or {}
            for variant in v2.get("variants") or []:
                if isinstance(variant, dict) and _int(variant.get("type")) == 1:
                    size = variant.get("size") or {}
                    m.width, m.height = _int(size.get("width")), _int(size.get("height"))
                    break
            if not m.width:
                origin = (data.get("image") or {}).get("origin") or {}
                m.width, m.height = _int(origin.get("width")), _int(origin.get("height"))
        elif mt in (3, 15):
            m.name, m.size, m.mime = str(data.get("name") or ""), _int(data.get("size")), str(data.get("mime") or "")
        elif mt == 7:
            m.size = _int(data.get("size"))
        elif mt == 10:
            m.width, m.height = _int(data.get("width")), _int(data.get("height"))
        return [m]

    # ------------------------------------------------------------ reads

    def quoted_message(self, chat_id: str, message_id: str) -> Optional[Message]:
        client, me = self._signed_in()
        try:
            answer = self._answer(client.api("messages.PullMessagesByIdsRequest", {"messageIds": [message_id]}) or {},
                                  "读取引用的消息")
            raw = (answer.get("messages") or {}).get(message_id)
            if (not isinstance(raw, dict) or (_id(raw.get("chatId")) or _id(raw.get("channelId"))) != chat_id
                    or str(raw.get("status") or "") in ("2", "DELETED")):
                return None
            decoded = self._entity_dict(raw, chat_id=chat_id)
            message = self._message(decoded, me.id, client) if decoded is not None else None
            if message is not None:
                self._fill_cards(client, [message], me.id)
            return message
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, "读取引用的消息")

    def message_gone(self, chat_id: str, message_id: str) -> Optional[bool]:
        """The gateway looks up a message by its id alone, even when the entity has lost its chat fields."""
        client, _ = self._session()
        if client is None or not message_id or not self._recall_slots.acquire(blocking=False):
            return None
        result = queue.Queue(maxsize=1)

        def read() -> None:
            gone = None
            try:
                answer = client.api("messages.PullMessagesByIdsRequest", {"messageIds": [message_id]})
                message = answer["messages"][message_id]  # a missing message does not establish a recall
                status = message.get("status")
                if status in (STATUS_DELETED, "DELETED", str(STATUS_DELETED)):
                    gone = True
                elif status in (STATUS_NORMAL, STATUS_MODIFIED, "NORMAL", "MODIFIED", "1", "3"):
                    gone = False
            except Exception:
                pass
            finally:
                self._recall_slots.release()
                result.put(gone)

        # api() does not accept a timeout. Bound both the wait and the number of requests that can outlive it.
        try:
            threading.Thread(target=read, name="openmate-larkx-recall", daemon=True).start()
        except RuntimeError:
            self._recall_slots.release()
            return None
        try:
            return result.get(timeout=self.recall_timeout)
        except queue.Empty:
            return None

    def history(self, chat_id: str, before_position: Optional[int] = None, limit: int = 50) -> List[Message]:
        client, me = self._signed_in()
        if limit <= 0:
            return []
        if before_position is None:
            info = self._chat_raw(client, chat_id, me)
            hi = _int(info.get("lastMessagePosition")) + 1
        else:
            hi = _int(before_position)
        out: Dict[str, Message] = {}
        for _ in range(HISTORY_ROUNDS):
            missing = limit - len(out)
            if missing <= 0 or hi <= FIRST_POSITION:
                break
            lo = max(FIRST_POSITION, hi - missing)
            try:
                got = client.pull_history(chat_id, list(range(lo, hi)))
                if not got:
                    # LarkAgentX reads an answer that is only a status as no messages: ask once more and look at the
                    # answer itself (an empty page is rare: every message there recalled)
                    raw = self._answer(client.api("messages.PullMessagesByPositionsRequest",
                                                  {"chatId": str(chat_id), "positions": list(range(lo, hi))}),
                                       "读取历史消息")
                    if raw.get("messages"):  # it has them now: the first answer was a failure
                        raise BackendError("飞书这次没给出历史消息（读取历史消息时）", "unreachable")
            except BackendError:
                raise
            except Exception as e:
                raise self._net(e, "读取历史消息")
            got = got or []
            self._history_marks(client, chat_id, got, me.id)
            for d in got:
                m = self._message(d, me.id, client)
                if m is not None and (before_position is None or m.position < before_position):
                    out[m.id] = m
            hi = lo
        msgs = sorted(out.values(), key=lambda m: (m.position, m.at))[-limit:]
        self._fill_blank(client, chat_id, msgs)
        self._fill_calendars(client, chat_id, msgs)
        self._fill_cards(client, msgs, me.id)
        return msgs

    def thread_history(self, chat_id: str, root_id: str, limit: int = THREAD_READ_MOST) -> List[Message]:
        """The newest messages of the thread whose root is root_id, read back from the service (a reply in a thread
        that no push brought): the root's entity names its thread (threadId, else the root's own id), then
        thread.PullThreadsByIDsRequest its newest messages and where the last one is, and
        thread.PullThreadMessagesByPositionsRequest the ones before. Only that thread's, of that chat; oldest first."""
        client, me = self._signed_in()
        limit = max(1, min(int(limit), THREAD_READ_MOST))
        out = self._thread_read(client, me, chat_id, root_id, limit)
        self._fill_cards(client, out, me.id)
        out.sort(key=lambda m: (m.at, m.id))
        if out:
            log.info("thread %s read back: %d message(s)", root_id, len(out))
        return out[-limit:]

    def topic_cards(self, chat_id: str, root_id: str, before: float, exclude_id: str = "",
                    limit: int = 8) -> List[Message]:
        """The cards of the thread whose root is root_id (the root too, when it is one), sent no later than before,
        exclude_id left out, read as thread_history reads (only that thread's, of that chat) with their bodies asked for
        (_fill_cards): the root first, then the newest, at most limit; oldest first. For one request's context: the core
        never stores them, and no card's action is ever called (after nwverse/persona-extensions
        extensions/larkx/src/larkx_persona/topic_cards.py, PR #2037, merged as
        41a69e18c4a7c4bda3d1c9d0c0168e0460631c8e)."""
        client, me = self._signed_in()
        got = [m for m in self._thread_read(client, me, chat_id, root_id, THREAD_READ_MOST, with_root=True)
               if m.type == "CARD" and m.id != exclude_id and 0 < m.at <= before]
        got.sort(key=lambda m: (m.id != str(root_id), -m.at))
        got = got[:max(0, int(limit))]
        self._fill_cards(client, got, me.id)
        got.sort(key=lambda m: (m.at, m.id))
        return got

    def _thread_read(self, client, me: Account, chat_id: str, root_id: str, limit: int,
                     with_root: bool = False) -> List[Message]:
        """thread_history's read, its cards not asked for yet: the thread's messages of that chat (with_root: its
        root among them), in no order."""
        what = "读取话题"
        try:
            ans = self._answer(client.api("messages.PullMessagesByIdsRequest", {"messageIds": [str(root_id)]}) or {},
                               what)
            root = None
            for key, v in (ans.get("messages") or {}).items():
                if isinstance(v, dict) and (_id(v.get("id")) or _id(key)) == str(root_id):
                    root = v
            if root is None or (_id(root.get("chatId")) or _id(root.get("channelId")) or chat_id) != str(chat_id):
                return []
            tid = _id(root.get("threadId")) or str(root_id)
            th = self._answer(client.api("thread.PullThreadsByIDsRequest",
                                         {"threadIds": [tid], "lastMessageCount": limit}) or {}, what)
            entities: Dict[str, dict] = {}

            def keep(v) -> None:
                if isinstance(v, dict) and _id(v.get("id")):
                    entities[_id(v.get("id"))] = v

            if with_root:
                keep(dict(root, id=str(root_id)))

            for v in (th.get("threadMessages") or {}).values():
                for e in (v or {}).get("lastMessages") or []:
                    keep(e)
            for v in (th.get("lastReplyMessages") or {}).values():
                keep(v)
            thread = next((v for v in (th.get("threads") or {}).values() if isinstance(v, dict)), {})
            last = _int(thread.get("lastMessagePosition"), -1)
            if last >= 0:
                positions = list(range(max(0, last - limit + 1), last + 1))
                tm = self._answer(client.api("thread.PullThreadMessagesByPositionsRequest",
                                             {"threadId": tid, "positions": positions}) or {}, what)
                for v in (tm.get("messages") or {}).values():
                    keep(v)
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, what)
        out: List[Message] = []
        for mid, v in entities.items():
            if (mid == str(root_id) and not with_root) or str(v.get("status") or "") in ("2", "DELETED"):
                continue
            if mid != str(root_id) and _id(v.get("rootId")) != str(root_id) and _id(v.get("threadId")) not in (
                    tid, str(root_id)):
                continue  # not of this thread
            try:
                d = self._entity_dict(v, chat_id=str(chat_id))
                m = self._message(d, me.id, client, thread_history=True) if d is not None and d.get("from_id") else None
            except Exception as e:
                log.info("a thread's message %s could not be read (%s)", mid, type(e).__name__)
                continue
            if m is not None and m.chat_id == str(chat_id):
                out.append(m)
        return out

    def _history_marks(self, client, chat_id: str, got: list, me_id: str) -> None:
        """History carries no thread marks (pushed_threads), and a quote in the main stream no one replied to in its
        thread reads as a reply in that thread (its anchor is its root): for those a page has, the entities are asked
        once and their marks kept (_message reads them as a push's, an unset threadMessageType too). One whose entity
        is not in the answer, a group not known as an ordinary one (asked once a page), or a failed read: the old
        reading."""
        maybe = {}
        for d in got:
            if (isinstance(d, dict) and "_placement" not in d and _id(d.get("root_id"))
                    and _id(d.get("anchor")) == _id(d.get("root_id")) and _int(d.get("position")) > 0):
                maybe[_id(d.get("msg_id"))] = d
        if not maybe or not self._plain_group(client, chat_id, next(iter(maybe.values())).get("chat_type"), me_id):
            return
        try:
            raw = self._answer(client.api("messages.PullMessagesByPositionsRequest", {
                "chatId": str(chat_id), "positions": sorted({_int(d.get("position")) for d in maybe.values()})}),
                "读取历史消息")
        except Exception as e:
            log.info("the thread marks of a history page could not be read (%s)", type(e).__name__)
            return
        for v in (raw.get("messages") or {}).values():
            d = maybe.get(_id(v.get("id"))) if isinstance(v, dict) else None
            if d is not None:  # its own entity: a field it does not carry is unset
                d["_placement"] = dict(entity_marks(v), plain_group=True)

    def _fill_blank(self, client, chat_id: str, msgs: List[Message]) -> None:
        """A text or post read as nothing: the message's own entity is asked for once more and its preview hang points
        (urlPreviewHangPointMap: a link shown as a card) give the text; its flags are noted (never its content)."""
        blank = [m for m in msgs if m.type in ("TEXT", "POST") and not (m.text or "").strip()]
        if not blank:
            return
        try:
            raw = self._answer(client.api("messages.PullMessagesByPositionsRequest",
                                          {"chatId": str(chat_id), "positions": sorted({m.position for m in blank})}),
                               "读取历史消息")
        except Exception as e:  # the text stays empty; the next re-read tries again
            log.info("the entity of a message read as nothing could not be read (%s)", type(e).__name__)
            return
        entities = {}
        for v in (raw.get("messages") or {}).values():
            if isinstance(v, dict) and v.get("id"):
                entities[str(v["id"])] = v
        for m in blank:
            ent = entities.get(m.id)
            if ent is None:
                continue
            dlp = dlp_state(ent)  # first: a text Feishu holds is never shown through its preview links either
            if dlp in DLP_BLOCK:
                m.text = DLP_BLOCKED_TEXT  # Feishu's data-loss policy keeps it from this client: said, never worked around
                m.blocked = True  # shown in the chat, never handed to the knowledge base
                note_flags(m.type, entity_flags(ent))
                continue
            if dlp in DLP_IN_PROGRESS:
                m.text = ""  # held for review: left empty (never its preview link), read again by the core's catch-ups
                note_flags(m.type, entity_flags(ent))
                continue
            links = hang_links(ent)
            if links:
                m.text = " ".join(links)
            else:
                note_flags(m.type, entity_flags(ent))

    def _fill_calendars(self, client, chat_id: str, msgs: List[Message]) -> None:
        """Calendar invitations a history page read as the placeholder (LarkAgentX's history hands over nothing of
        them): their entities asked for once, by position, and their summary read from their bytes (entity_marks).
        One not read keeps the placeholder; the next re-read tries again."""
        wanted = [m for m in msgs if m.type == "GENERAL_CALENDAR" and m.text == GENERAL_CALENDAR_TEXT and m.position > 0]
        if not wanted:
            return
        try:
            raw = self._answer(client.api("messages.PullMessagesByPositionsRequest",
                                          {"chatId": str(chat_id), "positions": sorted({m.position for m in wanted})}),
                               "读取历史消息")
        except Exception as e:
            log.info("the entities of calendar invitations could not be read (%s)", type(e).__name__)
            return
        entities = {_id(v.get("id")): v for v in (raw.get("messages") or {}).values() if isinstance(v, dict)}
        for m in wanted:
            v = entities.get(m.id)
            text = entity_marks(v).get("calendar") if v is not None else ""
            if text:
                m.text = text

    def _chat_raw(self, client, chat_id: str, me: Optional[Account] = None) -> dict:
        return self._chat_read(client, chat_id, me)[0]

    def _chat_read(self, client, chat_id: str, me: Optional[Account] = None) -> Tuple[dict, Chat]:
        """The service's answer about a chat and the chat it makes, kept for the session that asked (while it is the
        one)."""
        try:
            info = client.get_chat_info(chat_id)
        except Exception as e:
            raise self._net(e, "读取会话信息")
        if not info:
            raise BackendError("没有这个%s会话" % self.region.label, "not_found")
        if isinstance(info, dict) and set(info) <= {"status", "message", "code"}:
            # only a status: the service did not answer (a chat's own status comes with the chat)
            raise BackendError("飞书暂时没有回答（读取会话信息时）", "unreachable")
        chat = self._chat_of(chat_id, info)
        if chat.kind == "dm" and chat.avatar is None and chat.peer_id:
            # a chat's own read: the other person's picture may be asked for (a list's row takes a known one only)
            key = self._person_avatar(chat.peer_id)
            chat.avatar = None if key is None else avatar_address(self.region.file_host, key)
        with self._lock:
            # still the account it was asked for; a reads_only read is not kept (what it could not ask is missing)
            if not getattr(_READS_ONLY, "on", False) and (self._still(me) or (me is None and self._client is client)):
                self._chats[chat_id] = (time.monotonic() + CHAT_TTL, chat)
                last = _int(info.get("lastMessagePosition"))
                if last > self._last_pos.get(chat_id, 0):
                    self._last_pos[chat_id] = last
        return info, chat

    def _chat_of(self, chat_id: str, info: dict) -> Chat:
        """Its picture: the record's own; a direct chat without one, the other person's when it is known already
        (_chat_read asks for it), else not known (avatar None)."""
        dec = self.lx.decoders
        kind = "dm" if dec.enum_to_int(info.get("type")) == CHAT_P2P else "group"
        name = str(info.get("name") or "")
        if not name:
            names = info.get("i18nNames") or {}
            if isinstance(names, dict) and names:
                name = str(names.get(self.region.locale.lower()) or names.get(self.region.locale) or next(iter(names.values())) or "")
        try:
            topic = bool(dec.is_thread_chat(info))
        except Exception:
            topic = False
        with self._lock:
            peer = self._peers.get(chat_id, "")
        if kind == "dm" and not name and not peer:
            # nobody else has written in it: it may be the account's chat with itself, which has no name of its own
            _, me = self._session()
            if me is not None and me.id and chat_id == self._own_chat():
                peer = me.id
        if kind == "dm" and not name and peer:
            name = self.user_name(peer)
        members = _int(info.get("memberCount")) or _int(info.get("userCount"))
        # the picture: the group's own; a direct chat's is the other person's (the chat's, or else theirs). A record
        # that does not carry the field, or a direct chat whose other person is not known, says nothing (None)
        key: Optional[str] = image_key(info.get("avatar")) if isinstance(info.get("avatar"), dict) else None
        if not key and kind == "dm":
            key = self._person_avatar(peer, ask=False) if peer else None
        avatar = None if key is None else avatar_address(self.region.file_host, key)
        # its open-platform id (openChatId, "oc_…"), when the record says it: how Persona's outbound sends name a chat
        open_id = str(info.get("openChatId") or "").strip()
        return Chat(id=chat_id, kind=kind, name=name, peer_id=peer if kind == "dm" else "", topic=topic and kind == "group",
                    members=members if kind == "group" else 0, avatar=avatar,
                    open_id=open_id if OPEN_CHAT_ID.fullmatch(open_id) else "", reach=chat_reach(info))

    def _prune_expired_caches_locked(self, now: float) -> None:
        # Member, avatar and name lookups treat expired entries as misses. Some chat reads, like _topic_group,
        # still use expired chat records.
        if now < self._cache_prune_at:
            return
        self._cache_prune_at = now + CACHE_PRUNE_INTERVAL
        for cache in (self._members, self._person_avatars, self._names):
            for key in [key for key, entry in cache.items() if entry[0] <= now]:
                del cache[key]

    def _person_avatar(self, user_id: str, ask: bool = True, of: Optional[Account] = None) -> Optional[str]:
        """The key of a person's picture ("" when they have none), None when the service could not be asked (or,
        without ask, when it is not known already; or, with of, when that account is not the one signed in: the
        client asked is the one of that account)."""
        user_id = _id(user_id)
        client, me = self._session()
        if client is None or not user_id:
            return None
        if of is not None and (me is None or me.id != of.id):
            return None
        with self._lock:
            now = time.monotonic()  # under the lock, as the sweep's clock: what it removed is expired for us too
            hit = self._person_avatars.get(user_id)
        if hit is not None and hit[0] > now:
            return hit[1]
        if not ask:
            return None
        try:
            resp = client.api("chatters.PullChattersByIdsRequest", {"chatterIds": [user_id]}) or {}
        except Exception:
            return None
        chatters = resp.get("chatters") if isinstance(resp, dict) else None
        if not isinstance(chatters, dict):
            return None
        c = chatters.get(user_id)
        if c is None and len(chatters) == 1:  # keyed otherwise: the one answered, unless it says it is someone else
            only = next(iter(chatters.values()))
            if isinstance(only, dict) and _id(only.get("id") or user_id) == user_id:
                c = only
        if not isinstance(c, dict):
            return None
        key = image_key(c.get("avatar")) or image_key(c.get("avatarImage"))
        with self._lock:
            if self._still(me):
                self._person_avatars[user_id] = (now + NAME_TTL, key)
                self._prune_expired_caches_locked(time.monotonic())
        return key

    def _own_chat(self) -> str:
        """The account's chat with itself, "" when unknown: Feishu's answer to opening a direct chat with oneself (it
        opens nothing new, and sends nothing). Asked once per account, and only for a direct chat with no name and
        nobody else known in it; a failure is asked again an hour later. Never asked in reads_only (unknown then)."""
        client, me = self._session()
        if client is None or me is None or not me.id:
            return ""
        with self._lock:
            hit = self._own
        if hit is not None and hit[0] == me.id and (hit[1] or hit[2] > time.monotonic()):
            return hit[1]
        if getattr(_READS_ONLY, "on", False):
            return ""  # opening a chat is a request that changes things: a read that must change nothing never asks
        try:
            chat_id = _id(client.create_chat(me.id))
        except Exception as e:
            log.info("the chat with yourself is not known: %s", type(e).__name__)
            chat_id = ""
        with self._lock:
            self._own = (me.id, chat_id, time.monotonic() + 3600.0)
        return chat_id

    @staticmethod
    @contextlib.contextmanager
    def reads_only():
        """In this thread, until it ends: reads that never ask the service anything that changes something (an outbound
        send's prepare, outbound.py); what only such a request could tell stays unknown."""
        before = getattr(_READS_ONLY, "on", False)
        _READS_ONLY.on = True
        try:
            yield
        finally:
            _READS_ONLY.on = before

    def recent_chats(self, limit: int) -> List[Chat]:
        client, me = self._signed_in()
        if limit <= 0:
            return []
        chats: List[Chat] = []
        failed: Optional[Exception] = None
        answered = False
        for how in (self._recent_from_chats, self._recent_from_feed):
            try:
                chats = how(client, limit)
            except Exception as e:
                failed = failed or e
                continue
            answered = True
            if chats:
                break
        if not answered and failed is not None:  # none could say: an error, not "no chats"
            if isinstance(failed, BackendError):
                raise failed
            raise self._net(failed, "读取最近的会话")
        now = time.monotonic()
        with self._lock:
            if self._still(me) and not getattr(_READS_ONLY, "on", False):  # (reads_only: not kept, as _chat_read)
                for c in chats:
                    self._chats[c.id] = (now + CHAT_TTL, c)
        return chats[:limit]

    def _recent_from_chats(self, client, limit: int) -> List[Chat]:
        resp = self._answer(client.api("chats.PullRecentChatsRequest", {"count": int(limit)}) or {}, "读取最近的会话")
        if _packet_only(resp, ("chats", "orderedChatIds")):
            raise BackendError("飞书没有给出最近的会话", "unreachable")  # a status alone, even 200
        raw = resp.get("chats") or {}
        order = [str(x) for x in resp.get("orderedChatIds") or [] if str(x) in raw]
        if not order:
            order = sorted(raw, key=lambda k: -_int((raw[k] or {}).get("updateTime")))
        return [self._chat_of(cid, raw[cid]) for cid in order if raw.get(cid)]

    def _recent_from_feed(self, client, limit: int) -> List[Chat]:
        resp = self._answer(client.api("feed.PullFeedCardsRequest",
                                       {"type": 1, "pullType": 1, "count": int(limit), "pullFeedType": 1}) or {},
                            "读取最近的会话")
        if _packet_only(resp, ("chats", "cards")):
            raise BackendError("飞书没有给出最近的会话", "unreachable")
        raw = resp.get("chats") or {}
        out, seen = [], set()
        for card in resp.get("cards") or []:
            cid = str((card or {}).get("id") or "")
            if cid in raw and cid not in seen:
                seen.add(cid)
                out.append(self._chat_of(cid, raw[cid]))
        return out

    def recent_chats_page(self, limit: int, cursor: Optional[str] = None) -> RecentChatsPage:
        what = "读取最近的会话"
        try:
            client, me = self._signed_in()
            params = {"type": FEED_INBOX[0], "pullType": 1 if cursor is None else 2, "count": limit,
                      "pullFeedType": 1, "withMessageEntity": True, "useMsCursor": True}
            if cursor is not None:
                params["cursor"] = int(cursor)
            resp = self._answer(client.api("feed.PullFeedCardsRequest", params), what)
            if _packet_only(resp, ("chats", "cards", "nextCursor")):
                raise BackendError("飞书没有给出最近的会话", "unreachable")
            cards = resp.get("cards") or []
            raw = {str(cid): chat for cid, chat in (resp.get("chats") or {}).items()}
            mentioned = {_id(m.get("chatId") or m.get("channelId")) for m in (resp.get("messages") or {}).values()
                         if _id(m.get("fromId")) != me.id and me.id in map(_id, m.get("atUserIdList") or [])}
            out, seen, counts = [], set(), {}
            for card in cards:
                kind = card.get("type")
                # Enum values only: unexpected response values must never end up in the log.
                code = FEED_TYPE_CODES.get(kind, kind)
                label = str(code) if type(code) is int and 0 <= code <= 32 else "other"
                counts[label] = counts.get(label, 0) + 1
                cid = _id(card.get("id"))
                if (not cid or cid in seen or (kind not in FEED_CHAT and cid not in raw)
                        or card.get("status") in FEED_GONE):
                    continue
                try:
                    info = raw.get(cid)
                    chat = self._chat_of(cid, info) if info else self._chat_read(client, cid, me)[1]
                except CredentialsExpired:
                    raise
                except Exception:
                    continue  # the card did not yield a chat, but the rest of the page is usable
                seen.add(cid)
                at = _int(card.get("updateTimeMs")) / 1000.0 or _seconds(card.get("updateTime"))
                priority = (card.get("feedCardField") or {}).get("priorityInfo") or {}
                marks = priority.get("priorityMsgType2SinglePriorityMsg") or {}
                at_me = cid in mentioned or any(k in marks for k in FEED_UNREAD_AT)
                last = _int((info or {}).get("lastMessagePosition"))  # (a chat read on its own here says none)
                read = _int((info or {}).get("readPosition"), -1) if "readPosition" in (info or {}) else -1
                out.append(dataclasses.replace(chat, last_active_at=at if at > 0 else None, at_me=at_me,
                                               last_position=last if last > 0 else None,
                                               read_position=read if read >= 0 else None))
            now = time.monotonic()
            with self._lock:
                if self._still(me) and not getattr(_READS_ONLY, "on", False):
                    for chat in out:
                        self._chats[chat.id] = (now + CHAT_TTL, chat)
            nxt = _int(resp.get("nextCursor"))
            return RecentChatsPage(out, str(nxt) if nxt > 0 else None, counts)
        except BackendError:
            raise
        except Exception as e:
            raise self._net(e, what) from None

    def search(self, query: str, limit: int = 20) -> List[Person]:
        client, _ = self._signed_in()
        q = (query or "").strip()
        if not q:
            return []
        try:
            hits = client.search(q) or []
        except Exception as e:
            raise self._net(e, "搜索")
        out: List[Person] = []
        for h in hits:
            kind = "user" if h.get("type") == "user" else "group" if h.get("type") == "group" else ""
            hid = _id(h.get("id"))
            name = _TAGS.sub("", str(h.get("title") or "")).strip()
            if kind and hid:
                out.append(Person(kind, hid, name or hid))
        return out[: max(0, limit)]

    def chat_info(self, chat_id: str) -> Chat:
        with self._lock:
            hit = self._chats.get(chat_id)
        if hit is not None and hit[0] > time.monotonic():
            chat = hit[1]
            if chat.kind == "dm" and chat.avatar is None and chat.peer_id:  # kept from a list's row: asked for now
                key = self._person_avatar(chat.peer_id)
                if key is not None:
                    chat.avatar = avatar_address(self.region.file_host, key)
            return chat
        client, me = self._signed_in()
        return self._chat_read(client, chat_id, me)[1]

    #: chat_members(fresh=True) reads the list again whatever is kept (outbound sends bind an @ by it)
    members_fresh = True

    def chat_members(self, chat_id: str, fresh: bool = False) -> List[dict]:
        """The people and bots in a chat as Feishu lists them (chats.PullChatChattersRequest, a page of MEMBERS_PAGE at
        a time, at most MEMBERS_PAGES pages): [{"id", "name": the name shown in that chat (the group nickname, else the
        person's own), "real_name": their own name, "kind": "user" | "bot" (Chatter.type BOT or AI, or a botConfig)}],
        bots first, then by name. Kept MEMBERS_TTL for the session (a sign-in or logout forgets them); BackendError
        when it could not be read. fresh: read again even when a list is kept (and keep the new one)."""
        chat_id = _id(chat_id)
        if not chat_id.isdigit():
            raise BackendError("会话 id 不对", "not_found")
        client, me = self._signed_in()
        with self._lock:
            no = self._session_no
            hit = self._members.get(chat_id)
            if not self._still(me):  # another account's session since this one was taken
                raise BackendError("刚换了%s账号，请重新读群成员" % self.region.label, "unknown")
        if not fresh and hit is not None and hit[0] > time.monotonic() and hit[2] == no:
            return [dict(m) for m in hit[1]]
        out: Dict[str, dict] = {}
        cursor = 0
        partial = False
        for _ in range(MEMBERS_PAGES):
            params = {"chatId": chat_id, "needChatters": True, "limit": MEMBERS_PAGE}
            if cursor:
                params["cursor"] = cursor
            try:
                resp = client.api("chats.PullChatChattersRequest", params)
            except Exception as e:
                raise self._net(e, "读取群成员")
            resp = self._answer(resp, "读取群成员")
            if _packet_only(resp, ("chatters", "nextCursor", "groupNicknames")):
                # a page that is only a status: what it would have said is not known, so neither is the chat's list
                raise BackendError("飞书暂时没有给出全部群成员，请稍后再试", "unreachable")
            chatters = resp.get("chatters") or {}
            raw_nicks = resp.get("groupNicknames") if isinstance(resp.get("groupNicknames"), dict) else {}
            nicks = {_id(k): str(v or "") for k, v in raw_nicks.items() if isinstance(v, str)}  # (keys: numbers)
            if not isinstance(chatters, dict):
                break
            added = 0
            for key, c in chatters.items():
                if not isinstance(c, dict):
                    continue
                uid = _id(c.get("id") or key)
                if not uid.isdigit() or uid in out:
                    continue
                own = next((v.strip() for v in (c.get("name"), c.get("displayName"), c.get("enUsName"))
                            if isinstance(v, str) and v.strip()), "")  # (displayName may be an object: never its text)
                nick = (nicks.get(uid) or "").strip()
                shown = nick or own
                if not shown or "\n" in shown or "\r" in shown:
                    continue
                kind = "bot" if _int(c.get("type")) in (2, 3) or str(c.get("type")) in ("BOT", "AI") or c.get("botConfig") else "user"
                out[uid] = {"id": uid, "name": shown, "real_name": own, "kind": kind}
                added += 1
            nxt = _int(resp.get("nextCursor"))
            if not nxt:  # the last page
                break
            if nxt == cursor:  # a cursor that does not move on: stopped here, so not the whole chat
                partial = True
                break
            cursor = nxt  # (a page with nobody new is no end: the next one may have more)
        else:
            partial = True
        if partial and not out:  # stopped before anyone: no list at all (the one kept stays)
            raise BackendError("飞书暂时没有给出群成员，请稍后再试", "unreachable")
        members = sorted(out.values(), key=lambda m: (m["kind"] != "bot", m["name"]))
        if partial and members:
            members[0] = dict(members[0], partial=True)  # (the list says it is not the whole chat)
        with self._lock:
            if self._session_no != no or not self._still(me):  # another sign-in meanwhile: not that account's list
                raise BackendError("刚换了%s账号，请重新读群成员" % self.region.label, "unknown")
            now = time.monotonic()
            self._members[chat_id] = (now + MEMBERS_TTL, members, no)
            self._prune_expired_caches_locked(now)
        return [dict(m) for m in members]

    def chat_mute(self, chat_id: str) -> Optional[bool]:
        """Backend.chat_mute: the chat's record read now (mute_of)."""
        client, me = self._signed_in()
        return mute_of(self._chat_read(client, chat_id, me)[0])

    def chat_picture(self, chat_id: str, peer_id: str = "") -> Chat:
        """The chat as the service says it now (not a row kept from a list, which may not say its picture): what the
        core asks when it wants a chat's picture. peer_id is the other person of a direct chat as the core's store
        knows them: after a restart this backend knows them only once they write again, and a direct chat's record
        has no picture of its own, so without it most direct chats would have none."""
        client, me = self._signed_in()
        chat = self._chat_read(client, chat_id, me)[1]
        peer_id = _id(peer_id)
        if (chat.kind == "dm" and chat.avatar is None and not chat.peer_id and peer_id
                and not (me is not None and me.id == peer_id)):  # (told by a store of another account: not its own)
            key = self._person_avatar(peer_id, of=me)  # (another account signed in meanwhile: not asked in its name)
            if key is not None:  # on a copy: the chat kept for the session stays as the service said it
                chat = dataclasses.replace(chat, avatar=avatar_address(self.region.file_host, key))
        return chat

    def user_name(self, user_id: str, chat_id: Optional[str] = None) -> str:
        user_id = _id(user_id)
        if not user_id:
            return ""
        client, me = self._session()
        if me is not None and user_id == me.id and me.name:
            return me.name
        key = (user_id, chat_id or "")
        with self._lock:
            now = time.monotonic()
            hit = self._names.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        if client is None:
            return ""
        name = ""
        if chat_id and chat_id.isdigit() and user_id.isdigit():
            try:
                name = str(client.get_user_name(user_id, chat_id) or "")
            except Exception:
                name = ""
        if not name:
            name = self._chatter_name(client, user_id)
        with self._lock:
            if self._still(me):
                self._names[key] = (now + (NAME_TTL if name else NAME_MISS_TTL), name)
                self._prune_expired_caches_locked(time.monotonic())
        return name

    def react(self, chat_id: str, message_id: str, reaction: str, account: str = "") -> None:
        """Backend.react. account: only as that account (SendRejected, nothing put, when another is signed in)."""
        client, me = self._signed_in()
        if account and me.id != account:
            raise SendRejected("刚换了%s账号，没有回应" % self.region.label)
        mid = _id(message_id)
        if not mid or not reaction:
            raise BackendError("没有要回应的消息", "not_found")
        try:
            client.api("reactions.PutReactionRequest", {"messageId": mid, "reactionType": reaction})
        except Exception as e:  # the service's words stay out of the user's sight; the kind is enough
            raise BackendError("飞书没有接受这个表情回应（%s）" % e.__class__.__name__, "unavailable")

    def unreact(self, chat_id: str, message_id: str, reaction: str, account: str = "") -> None:
        """Backend.unreact. account: as react's."""
        client, me = self._signed_in()
        if account and me.id != account:
            raise SendRejected("刚换了%s账号，没有撤回表情" % self.region.label)
        mid = _id(message_id)
        if not mid or not reaction:
            raise BackendError("没有要撤回的表情回应", "not_found")
        try:
            client.api("reactions.DeleteReactionRequest", {"messageId": mid, "reactionType": reaction})
        except Exception as e:
            raise BackendError("飞书没有撤回这个表情回应（%s）" % e.__class__.__name__, "unavailable")

    def edit(self, chat_id: str, message_id: str, text: str) -> None:
        """Replace a text message of the account's (one send() made: plain text in one text element)."""
        if not (text or "").strip():
            raise BackendError("消息内容是空的", "rejected")
        mid = _id(message_id)
        if not mid.isdigit():
            raise BackendError("要编辑的%s消息 id 不对" % self.region.label, "not_found")
        client, _ = self._signed_in()
        b = self.lx.builders
        try:
            element = b.generate_request_cid()
            prop = b.P.TextProperty()
            prop.content = str(text)
            data = {"msgId": mid, "cid": b.generate_request_cid(), "type": TEXT,
                    "content": {"richText": {"elementIds": [element], "innerText": str(text),
                                             "elements": {"dictionary": {element: {
                                                 "tag": 1, "property": base64.b64encode(prop.SerializeToString()).decode()}}}}}}
        except Exception as e:
            raise BackendError("没能组成这次编辑（%s）" % type(e).__name__, "rejected")
        try:
            resp = client.api("messages.EditMessageRequest", data)
        except Exception as e:
            raise BackendError("%s没有接受这次编辑（%s）" % (self.region.label, e.__class__.__name__), "unavailable")
        status = resp.get("status") if isinstance(resp, dict) else None
        if status is not None and _int(status) not in (0, 200):  # only a status came back: it was refused
            raise BackendError("%s没有接受这次编辑（状态 %d）" % (self.region.label, _int(status)), "unavailable")

    can_recall = True

    def recall(self, chat_id: str, message_id: str) -> None:
        """Take back (撤回) a message of the account's, for everyone in the chat: LarkAgentX's public api with the
        client's own delete-message request (its one field: the message's id)."""
        mid = _id(message_id)
        if not mid.isdigit():
            raise BackendError("要撤回的%s消息 id 不对" % self.region.label, "not_found")
        client, _ = self._signed_in()
        try:
            resp = client.api("messages.DeleteMessageRequest", {"id": mid})
        except Exception as e:
            raise BackendError("%s没有撤回这条消息（%s）" % (self.region.label, e.__class__.__name__), "unavailable")
        status = resp.get("status") if isinstance(resp, dict) else None
        if status is not None and _int(status) not in (0, 200):  # only a status came back: it was refused
            raise BackendError("%s没有撤回这条消息（状态 %d）" % (self.region.label, _int(status)), "unavailable")

    def people_kinds(self, user_ids: List[str]) -> Dict[str, str]:
        ids = [i for i in (_id(u) for u in user_ids) if i]
        if not ids:
            return {}
        client, _ = self._signed_in()
        resp = client.api("chatters.PullChattersByIdsRequest", {"chatterIds": ids}) or {}
        out: Dict[str, str] = {}
        for key, c in (resp.get("chatters") or {}).items():
            if not isinstance(c, dict):
                continue
            cid = _id(c.get("id")) or _id(key)
            kind = chatter_kind(c.get("type"))
            if cid in ids and kind:
                out[cid] = kind
        return out

    def _chatter_name(self, client, user_id: str) -> str:
        try:
            resp = client.api("chatters.PullChattersByIdsRequest", {"chatterIds": [str(user_id)]}) or {}
        except Exception:
            return ""
        chatters = resp.get("chatters") or {}
        c = chatters.get(str(user_id))
        if c is None and len(chatters) == 1:  # keyed otherwise: the one answered, unless it says it is someone else
            only = next(iter(chatters.values())) or {}
            if isinstance(only, dict) and str(only.get("id") or user_id) == str(user_id):
                c = only
        c = c if isinstance(c, dict) else {}
        return str(c.get("name") or c.get("alias") or c.get("enUsName") or "")

    def media(self, ref: str, max_bytes: int) -> Tuple[str, bytes]:
        parsed = parse_ref(ref)
        if parsed is None:
            raise BackendError("没有这个附件", "not_found")
        kind, chat_id, msg_id, key = parsed
        client, _ = self._signed_in()
        R = self.lx.requests.exceptions
        try:
            url = self.lx.media.message_resource_url(msg_id, key, chat_id, host=client.auth.region.file_host)
            data, ctype = self.lx.media.download(client.auth, url, max_bytes=max_bytes)
        except R.HTTPError as e:
            status = _int(getattr(getattr(e, "response", None), "status_code", 0))
            if status in (404, 410):
                raise BackendError("附件不在了（可能已被撤回或过期）", "not_found")
            if status == 401:  # the session, not this file: signing in again brings it back
                raise BackendError("%s登录已失效，下载不了附件" % self.region.label, "expired")
            if status == 403:
                raise BackendError("没有权限下载这个附件", "rejected")
            if status in (408, 429) or status >= 500 or status == 0:
                raise BackendError("下载附件时%s出错了（HTTP %d）" % (self.region.label, status), "unreachable")
            # any other answer would be the same next time: not a moment's trouble, and not this file's alone
            raise BackendError("下载附件时%s回答 HTTP %d" % (self.region.label, status), "unknown")
        except R.RequestException as e:
            raise self._net(e, "下载附件")
        except ValueError:  # larkx.media.download: more than max_bytes
            raise BackendError("附件超过 %d MB" % max(1, max_bytes >> 20), "too_large")
        except Exception as e:
            raise self._net(e, "下载附件")
        data = bytes(data or b"")
        if len(data) > max_bytes:
            raise BackendError("附件超过 %d MB" % max(1, max_bytes >> 20), "too_large")
        mime = str(ctype or "").split(";", 1)[0].strip().lower()
        picture = sniff_image(data)
        if kind in ("image", "sticker"):
            if not picture:
                if _answer_not_file(mime, data):  # a page or an error instead of the picture: the session, not the file
                    raise BackendError("下载图片时%s回答的不是图片" % self.region.label, "unknown")
                raise BackendError("这张图片下载下来不是能识别的格式（可能是加密的图片），暂时不能预览", "unsupported")
            mime = picture
        elif not mime or mime in ("application/octet-stream", "binary/octet-stream"):
            mime = picture or "application/octet-stream"
        return mime, data

    # ------------------------------------------------------------ writes

    def _is_dm(self, client, chat_id: str) -> bool:
        with self._lock:
            hit = self._chats.get(chat_id)
            if chat_id in self._peers:
                return True
        if hit is not None:
            return hit[1].kind == "dm"
        try:
            return self.chat_info(chat_id).kind == "dm"
        except BackendError:
            return False  # not known: an ordinary group's way (a thread) is what the core asked for

    #: send takes mentions: real @s, Feishu tells those people
    can_mention = True
    can_format = True  # send's rich=True: the Markdown subset as a POST (post_tree, as_post)
    #: chats may be thread-first (a topic group, a group in topic mode): Chat.topic says which
    topic_groups = True

    #: send_image: a picture, uploaded to the file host and sent where a text would go (reply_to, root)
    can_send_images = True
    image_threads = True

    def send_image(self, chat_id: str, path: str, reply_to: Optional[str] = None, root: Optional[str] = None,
                   to_chat: bool = False, account: str = "") -> str:
        """Backend.send_image: the picture at path (a PNG or JPEG the core checked) uploaded as the web client does
        (the file host's /api/image, with the session's cookies), then sent as an IMAGE message in the place send()
        gives a text with the same reply_to and root. SendRejected while nothing was sent: an upload that failed sends
        nothing. account: only as that account (Persona's Messages page), checked where the session is taken."""
        client, me = self._session()  # the session asked for it: it uploads and posts, or nothing goes
        if client is None:
            raise SendRejected("还没有登录%s" % self.region.label)
        if account and (me is None or me.id != account):
            raise SendRejected("刚换了%s账号，这张图片没有发出" % self.region.label)
        try:
            with open(path, "rb") as f:
                data = f.read(IMAGE_MOST + 1)
        except OSError as e:
            raise SendRejected("读不到要发的图片（%s）" % (e.strerror or type(e).__name__))
        if not data or len(data) > IMAGE_MOST:
            raise SendRejected("图片是空的或超过 %d MB" % (IMAGE_MOST >> 20))
        mime = sniff_image(data)
        if mime not in ("image/png", "image/jpeg"):
            raise SendRejected("只能发 PNG 或 JPEG 图片")
        token = self._upload_image(client, data, mime)
        # posted by the session that uploaded it, or not at all (another account's sign-in meanwhile)
        return self.send(chat_id, "[图片]", reply_to, root, to_chat=to_chat, _image=token, _client=client)

    def _upload_image(self, client, data: bytes, mime: str) -> str:
        """The cryptoToken of the picture uploaded to the file host (the web client's way: one multipart field
        "image", the session's cookies); SendRejected when it was not taken (nothing is sent without it)."""
        auth = client.auth
        region = auth.region
        R = self.lx.requests
        try:
            r = R.post(region.file_host + "/api/image", files={"image": ("image", data, mime)},
                       headers=_upload_headers(auth), cookies=auth.cookies, timeout=60)
        except R.exceptions.RequestException as e:
            raise SendRejected("上传图片时连不上%s（%s）" % (self.region.label, type(e).__name__))
        status = _int(getattr(r, "status_code", 0))
        if status == 401:
            raise SendRejected("%s登录已失效，图片没有发出" % self.region.label)
        if status != 200:
            raise SendRejected("%s没有收下这张图片（HTTP %d）" % (self.region.label, status))
        try:
            token = image_token(r.content)
        except Exception:
            token = ""
        if not token:
            raise SendRejected("%s收下了图片，但回答里没有图片的凭据，图片没有发出" % self.region.label)
        return token

    #: send_file: a file of any kind, uploaded to the file host and sent as a FILE message (Persona's Messages page)
    can_send_files = True

    def send_file(self, chat_id: str, data: bytes, name: str, mime: str = "", account: str = "") -> str:
        """Backend.send_file: the file (its bytes and its name) uploaded as the web client does (the file host's
        /upload/create, then each part, then /upload/complete, with the session's cookies; the upload's id is the
        file's key), then sent as a FILE message of its own into the chat, the place send() gives a new text. Only by
        the session that uploaded it. SendRejected while nothing was sent: an upload that failed sends nothing. After
        nwverse/persona-extensions extensions/larkx/src/larkx_persona/real.py (upload, _upload_file, send_media) at
        4a1d71b580ab9674d455bf4bf9396832a97e6487. account: only as that account, as send_image's."""
        client, me = self._session()
        if client is None:
            raise SendRejected("还没有登录%s" % self.region.label)
        if account and (me is None or me.id != account):
            raise SendRejected("刚换了%s账号，这个文件没有发出" % self.region.label)
        data = bytes(data or b"")
        if not data or len(data) > FILE_MOST:
            raise SendRejected("文件是空的或超过 %d MB" % (FILE_MOST >> 20))
        name = str(name or "").strip()
        if (not name or name in (".", "..") or len(name.encode("utf-8")) > 255
                or re.search(r"[/\\\x00-\x1f\x7f]", name)):
            raise SendRejected("文件名不对（不能为空、不能有斜杠或控制字符，最长 255 字节）")
        mime = str(mime or "").strip()[:100]
        uploaded = self._upload_file(client, data, name, mime)
        return self.send(chat_id, "[文件]", _file=uploaded, _client=client)

    def _upload_file(self, client, data: bytes, name: str, mime: str) -> dict:
        """{"key", "name", "size", "mime"} of the file uploaded to the file host in parts, each checked by its CRC-32
        (pan.CreateFileUploadRequest, pan.UploadFilePartResponse, pan.CompleteFileUploadRequest); SendRejected when
        any step was not taken (nothing is sent without it)."""
        from larkx.proto import lark_all_pb2

        created = self._file_post(client, "/upload/create", "创建上传", lark_all_pb2.pan.CreateFileUploadResponse,
                                  lark_all_pb2.pan.CreateFileUploadRequest(
                                      fileType=UPLOAD_FILE_TYPE, fileName=name, fileSize=len(data)).SerializeToString(),
                                  "application/x-protobuf")
        upload_id = str(created.uploadId or "")
        if not _UPLOAD_KEY.fullmatch(upload_id):
            raise SendRejected("%s没有给出这次上传的编号，文件没有发出" % self.region.label)
        complete = lark_all_pb2.pan.CompleteFileUploadRequest(uploadId=upload_id, fileType=UPLOAD_FILE_TYPE,
                                                              fileName=name, mime=mime)
        for part_id, start in enumerate(range(0, len(data), UPLOAD_PART), 1):
            chunk = data[start:start + UPLOAD_PART]
            what = "上传第 %d 块" % part_id
            part = self._file_post(client, "/upload/part", what, lark_all_pb2.pan.UploadFilePartResponse, chunk,
                                   "application/octet-stream", params={"upload_id": upload_id, "part_id": part_id})
            crc = zlib.crc32(chunk)
            if part.partId != part_id or part.crc32 != crc:
                raise SendRejected("%s时校验和对不上，文件没有发出" % what)
            complete.partToCrc32[part_id] = crc
        done = self._file_post(client, "/upload/complete", "完成上传", lark_all_pb2.pan.CompleteFileUploadResponse,
                               complete.SerializeToString(), "application/x-protobuf")
        if done.code != 0:
            raise SendRejected("%s没有完成这次上传（code %d），文件没有发出" % (self.region.label, _int(done.code)))
        return {"key": upload_id, "name": name, "size": len(data), "mime": mime}

    def _file_post(self, client, path: str, what: str, answer, data: bytes, content_type: str, params=None):
        """One step of a file's upload to the file host, its answer read as answer (a protobuf message class);
        SendRejected when the step was not taken or its answer cannot be read."""
        auth = client.auth
        R = self.lx.requests
        headers = dict(_upload_headers(auth), **{"content-type": content_type})
        try:
            r = R.post(auth.region.file_host + path, data=data, params=params, headers=headers, cookies=auth.cookies,
                       timeout=UPLOAD_WAIT, allow_redirects=False)
        except R.exceptions.RequestException as e:
            raise SendRejected("%s时连不上%s（%s），文件没有发出" % (what, self.region.label, type(e).__name__))
        status = _int(getattr(r, "status_code", 0))
        if status == 401:
            raise SendRejected("%s登录已失效，文件没有发出" % self.region.label)
        if status != 200:
            raise SendRejected("%s时%s回答 HTTP %d，文件没有发出" % (what, self.region.label, status))
        try:
            return answer.FromString(bytes(r.content or b""))
        except Exception:
            raise SendRejected("%s时%s的回答看不懂，文件没有发出" % (what, self.region.label))

    def formatted_words(self, text: str, mentions: list) -> str:
        """Backend.formatted_words: the post's words as they read back (tree_words)."""
        try:
            text, spans = self._mention_list(text, mentions, True)
            return tree_words(post_tree(text, spans))
        except (SendRejected, ValueError):
            return ""

    def send(self, chat_id: str, text: str, reply_to: Optional[str] = None, root: Optional[str] = None,
             to_chat: bool = False, mentions: Optional[List[Tuple[str, str]]] = None, rich: bool = False,
             _image: str = "", _client=None, account: str = "", in_thread: bool = False,
             _file: Optional[dict] = None) -> str:
        """Backend.send. mentions [(user id, name, offset)]: real @s (with_mentions). rich: the text in the Markdown
        subset, sent as a POST (post_tree, as_post; its @s made there), placed as a text would be. A group in topic mode
        (topic_mode) takes a reply only into its topic, the thread way, and a new message (a topic of its own) only
        from a newer client: a new message it refused so goes once more that way (newer_post), and only that one.
        _image: an uploaded picture's cryptoToken (send_image): the message is that picture, in the same place, sent
        only by _client, the session that uploaded it. _file: an uploaded file (send_file), the same way. account: only
        as this account, checked where the session that sends is taken (another one signed in by then: SendRejected,
        nothing sent). in_thread: into root's thread or not at all (a direct chat, which has none here: SendRejected)."""
        if not (text or "").strip():
            raise SendRejected("消息内容是空的")
        chat_id = str(chat_id or "").strip()
        if not chat_id.isdigit():
            raise SendRejected("%s会话 id 不对" % self.region.label)
        reply_to, root = _id(reply_to), _id(root)
        for v in (reply_to, root):
            if v and not v.isdigit():
                raise SendRejected("要回复的%s消息 id 不对" % self.region.label)
        if in_thread and not root:
            raise SendRejected("没有说回到哪个话题，没有发出")
        text, people = self._mention_list(text, mentions, rich and not (_image or _file))
        client, me = self._session()
        if client is None:
            raise SendRejected("还没有登录%s" % self.region.label)
        if account and (me is None or me.id != account):  # the account the user agreed to, and its own session
            raise SendRejected("刚换了%s账号，这条没有发出" % self.region.label)
        fresh_topic: Optional[bool] = None  # in_thread: whether the group shows topics, from a record read just now
        if in_thread:  # into a thread: only where a record read now says the chat is a group (a direct chat has none)
            with self._lock:
                dm = chat_id in self._peers
            if not dm:
                try:
                    info = client.get_chat_info(chat_id)  # read now, checked before anything of it is kept
                except Exception:
                    info = None
                if not isinstance(info, dict) or not info or set(info) <= {"status", "message", "code"}:
                    raise _for_now(SendRejected("一时读不到这个%s会话是不是群，没有发出" % self.region.label))
                kind = info.get("type")
                try:
                    kind = self.lx.decoders.enum_to_int(kind) if isinstance(kind, str) and kind.isdigit() else kind
                except Exception:
                    pass
                if kind in (CHAT_P2P, "P2P"):
                    dm = True
                elif kind in CHAT_GROUP_TYPES:  # only a record that says it is a group (UNKNOWN is not one)
                    try:
                        fresh_topic = bool(self.lx.decoders.is_thread_chat(info))
                    except Exception:
                        raise _for_now(SendRejected("一时读不到这个%s群是不是话题群，没有发出" % self.region.label))
                else:
                    raise _for_now(SendRejected("%s没有说这个会话是不是群，没有发出" % self.region.label))
            if dm:
                raise SendRejected("%s私聊里没有话题，没有发出" % self.region.label)
        tree = None
        if rich and not (_image or _file):  # (after the session is taken, as a text's packet is: no wider gap before it)
            try:
                tree = post_tree(text, people)
            except ValueError:
                raise SendRejected("这条消息的格式没法照写的样子发出（@ 的人要写在普通文字里，不能在代码或链接里）")
        upload = "这个文件" if _file else "这张图片"  # what an uploaded message is, in words
        if _client is not None and client is not _client:
            raise SendRejected("刚换了%s账号，%s没有发出" % (self.region.label, upload))
        b = self.lx.builders
        new_topic = False  # a new message to a thread-first group: a topic of its own, marked so (as_new_topic)

        def build(root_id: str = "", thread_chat: bool = False):
            rid = self.lx.ids.generate_long_request_id()
            if root_id:
                pkt = b.build_send_message_packet(text, chat_id, rid, root_id=root_id, thread_chat=thread_chat)
            else:
                pkt = b.build_send_message_packet(text, chat_id, rid)
            if _image:
                pkt = as_image(pkt, _image)
            elif _file:
                pkt = as_file(pkt, _file)
            elif tree is not None:
                pkt = as_post(pkt, tree)
            elif people:
                pkt = with_mentions(pkt, text, people)
            if new_topic and not root_id:  # every kind of new message there: text, @s, a POST, a picture
                pkt = as_new_topic(pkt)
            return pkt

        new_in_group = False  # a new message to a group (one in topic mode takes it from a newer client only)
        asked = False  # whether the group was asked about (a read) after the session was taken: checked again
        into_topic = ""  # a quote in a group: the message whose topic it goes into when the group shows topics
        try:
            if root and (fresh_topic is not None or not self._is_dm(client, chat_id)):  # (in_thread: read just now)
                # into the thread on root (LarkAgentX opens it when there is none yet); a thread-first group takes
                # the reply into the topic without the reply-in-thread mark
                topic = fresh_topic if fresh_topic is not None else bool(client.is_thread_chat(chat_id))
                pkt = build(root, topic)
                if to_chat and not topic:
                    # …and into the main stream too, quoting the request, marked the way the request itself was
                    with self._lock:
                        mark = self._synced.get(reply_to or "", "")
                    pkt = also_to_chat(pkt, reply_to or root, mark or "sync")
            elif in_thread:  # (root given: a direct chat) never a plain quote in place of the thread asked for
                raise SendRejected("%s私聊里没有话题，没有发出" % self.region.label)
            elif root and reply_to and root != reply_to:
                # (root given: a direct chat) a reply to a message inside one of its topics: into that topic under
                # its root, the way Feishu took a topic opened on a request there; never a quote whose root is the
                # request itself, a topic inside a topic that Feishu refuses (larkx #1719)
                pkt = build(root, False)
            elif root or reply_to:
                group = not self._known_dm(chat_id)  # (known, no request: a quote never waited for a chat's read)
                if group and self.topic_mode(chat_id):
                    pkt = build(reply_to or root, False)  # a group in topic mode: into the topic, the thread way
                else:
                    # a reply that quotes and stays in the main stream (a direct chat has no threads here):
                    # thread_chat=True is the builder's way to leave the reply-in-thread mark out
                    pkt = build(reply_to or root, True)
                    into_topic = (reply_to or root) if group else ""
            else:
                new_in_group = not self._known_dm(chat_id)  # (known, no request; only a group refuses so anyway)
                if new_in_group:
                    # a thread-first group takes it as a topic of its own (larkx #1755): from the chats read, else
                    # LarkAgentX's own check (a read, once per chat: it keeps the answer); not known, as before
                    with self._lock:
                        asked = chat_id not in self._chats
                    new_topic = self._topic_group(client, chat_id, True)
                pkt = build()
        except Exception as e:
            raise SendRejected("没能组成这条%s消息（%s）" % (self.region.label, type(e).__name__))
        if _client is not None or asked:
            with self._lock:
                same = self._client is client  # right before it goes: the session that took it is still the one
            if not same:
                raise SendRejected("刚换了%s账号，%s没有发出" % (self.region.label,
                                                          upload if _client is not None else "这条"))
        try:
            content = client._gateway_post(pkt)
        except Exception as e:
            err = self._send_error(e)
            if not (isinstance(err, SendRejected) and (new_in_group or into_topic) and self._topic_refusal(e)):
                raise err
            if self._is_dm(client, chat_id):  # (asked only now: a group refuses so, a direct chat never should)
                raise err
            with self._lock:
                same = self._client is client  # signed out or another account meanwhile: nothing learnt or sent
            if not same:
                raise err
            # refused (surely not sent) as a group in topic mode refuses a message outside a topic: known from now on
            self._learn_topic_mode(chat_id, "it refused a message outside a topic")
            if new_in_group:
                return self._new_topic_again(client, chat_id, build)  # (only this retry goes as a newer client)
            try:
                pkt = build(into_topic, False)  # the quote, once more: into that message's topic, the thread way
            except Exception:
                raise err
            with self._lock:
                same = self._client is client  # (again, right before it goes: the packet took a moment)
            if not same:
                raise err
            log.info("group %s: the quote goes into the topic instead", chat_id)
            try:
                content = client._gateway_post(pkt)
            except Exception as e2:
                raise self._send_error(e2)
        return self._sent_id(b, content, chat_id, root or reply_to)

    def _new_topic_again(self, client, chat_id: str, build) -> str:
        """A new message a group in topic mode refused (surely not sent), once more as a newer client (a new request
        id): it opens a topic of its own. Its new message's id; SendRejected when that is refused too."""
        try:
            pkt = build()
        except Exception as e:
            raise SendRejected("没能组成这条%s消息（%s）" % (self.region.label, type(e).__name__))
        with self._lock:
            same = self._client is client  # right before it goes: signed out or another account meanwhile, not sent
        if not same:
            raise SendRejected("刚换了%s账号，这条没有发出" % self.region.label)
        log.info("group %s: the new message goes once more as a newer client, a topic of its own", chat_id)
        try:
            content = newer_post(client, pkt)
        except Exception as e:
            err = self._send_error(e)
            if isinstance(err, SendRejected) and self._topic_refusal(e):
                raise SendRejected(TOPIC_TOO_OLD, 400)
            raise err
        return self._sent_id(self.lx.builders, content, chat_id, "")

    def _sent_id(self, builders, content, chat_id: str, under: str) -> str:
        """The new message's id from a send's answer. Feishu's refusal (larkx #1755), read before anything else of
        it: a gateway packet whose status is not 0 (put_refusal), or a negative id: SendRejected, nothing went out,
        said with Feishu's code and cleaned words (_refused). An answer without an id (unreadable, or no id in it) is an
        unknown outcome. Both said in the log as well (larkx #1719: a send that came back without an id was silent
        there), with where it was to go and the status and code, never its words or Feishu's."""
        where = " (under %s)" % under if under else ""
        refusal = put_refusal(content)
        if refusal is not None:
            status, code, words = refusal
            log.warning("a send to chat %s%s was refused (packet status %d, code %d): nothing went out", chat_id,
                        where, status, code)
            raise SendRejected(self._refused("状态 %d" % status, code, words))
        try:
            msg_id = _id(builders.decode_put_message_response(content))
        except Exception:
            log.warning("a send to chat %s%s came back unreadable: not known whether it went out", chat_id, where)
            raise BackendError("%s收下了这条消息，但回答看不懂，不确定是否发出" % self.region.label, "unknown")
        if not msg_id:
            log.warning("a send to chat %s%s came back without a message id: not known whether it went out", chat_id,
                        where)
            raise BackendError("%s的回答里没有消息 id，不确定是否发出" % self.region.label, "unknown")
        if msg_id.startswith("-"):  # a refused message comes back with an id such as -1, and is not in the chat
            log.warning("a send to chat %s%s came back with a negative message id: refused, nothing went out", chat_id,
                        where)
            raise SendRejected(self._refused("消息 id 是负数", 0, ""))
        return msg_id

    def _refused(self, what: str, code: int, words: str) -> str:
        """A refused send in words: what Feishu said (an HTTP status, a packet status), its error code and its own
        cleaned message when it gave them; never the message's words or anything of the session."""
        said = what + ("，错误码 %d" % code if code else "") + ("：%s" % words if words else "")
        return "%s拒绝了这条消息（%s）" % (self.region.label, said)

    def _mention_list(self, text: str, mentions, rich: bool = False) -> Tuple[str, List[Tuple[str, str, int]]]:
        """send's text and mentions checked: [(user id, name, offset)] where the text writes "@name" at offset (the
        core's, mention_spans), or [(user id, name)] placed here the same way (rich: a formatted text's way, none in
        code or a link, those not written on a line of their own in front); each user id canonical, at most
        MENTIONS_MOST people (SendRejected else)."""
        spans: List[Tuple[str, str, int]] = []
        pairs: List[Tuple[str, str]] = []
        for m in mentions or ():
            if not isinstance(m, (tuple, list)) or len(m) not in (2, 3):
                raise SendRejected("要 @ 的人不对")
            uid, name = _id(m[0]), str(m[1] or "").strip()
            if not uid.isdigit() or str(int(uid)) != uid:
                raise SendRejected("要 @ 的%s用户 id 不对" % self.region.label)
            if len(m) == 3:
                at = m[2]
                if not isinstance(at, int) or at < 0 or not name or not text.startswith("@" + name, at):
                    raise SendRejected("要 @ 的人在正文里的位置不对")
                spans.append((uid, name, at))
            elif uid not in {u for u, _ in pairs}:
                pairs.append((uid, name))
        if pairs:
            if spans:
                raise SendRejected("要 @ 的人不对")
            if rich:
                names = [n for _, n in pairs]
                text, spans = mention_spans(text, pairs, markup.no_mentions(markup.without_names(text, names)),
                                            markup.FRONT_END)
            else:
                text, spans = mention_spans(text, pairs)
        if len({uid for uid, _, _ in spans}) > MENTIONS_MOST:
            raise SendRejected("一条消息最多 @ %d 个人" % MENTIONS_MOST)
        return text, spans

    def _topic_refusal(self, e: Exception) -> bool:
        """Whether a refused post is Feishu's refusal of a message outside a topic in a group in topic mode (HTTP 400
        whose answer carries TOPIC_REFUSAL as its code)."""
        if self._http_status(e) != 400:
            return False
        body = getattr(getattr(e, "response", None), "content", b"") or b""
        codes = wire_varints(body)
        return codes is not None and codes.get(2, [None])[-1] == TOPIC_REFUSAL

    def _http_status(self, e: Exception) -> int:
        """The HTTP status of a refused post (0 when it is no HTTP answer)."""
        if not isinstance(e, self.lx.requests.exceptions.HTTPError):
            return 0
        return _int(getattr(getattr(e, "response", None), "status_code", 0))

    def _send_error(self, e: Exception) -> BackendError:
        """What a failed send post means: SendRejected only when nothing can have reached the service."""
        R = self.lx.requests.exceptions
        label = self.region.label
        if isinstance(e, R.ConnectTimeout):
            return _for_now(SendRejected("连不上%s（连接超时），消息没有发出" % label))
        if isinstance(e, R.ProxyError):
            return _for_now(SendRejected("连不上代理，消息没有发出"))
        if isinstance(e, (R.InvalidSchema, R.InvalidURL, R.MissingSchema)):
            return SendRejected("代理或地址设置不能用，消息没有发出")
        if isinstance(e, R.ConnectionError) and _never_connected(e):
            return _for_now(SendRejected("连不上%s，消息没有发出" % label))
        if isinstance(e, R.HTTPError):
            status = _int(getattr(getattr(e, "response", None), "status_code", 0))
            if 400 <= status < 500:  # refused: with Feishu's code and cleaned words when its answer says them
                body = getattr(getattr(e, "response", None), "content", b"")
                code, words = lark_error(body) if isinstance(body, (bytes, bytearray)) else (0, "")
                return SendRejected(self._refused("HTTP %d" % status, code, words), status)
            return BackendError("%s出错了（HTTP %d），不确定消息是否发出" % (label, status), "unknown")
        return BackendError("发送时和%s的连接出错，不确定消息是否发出" % label, "unreachable")

    def create_chat(self, user_id: str) -> str:
        user_id = _id(user_id)
        if not user_id.isdigit():
            raise BackendError("%s用户 id 不对" % self.region.label, "not_found")
        client, me = self._signed_in()
        try:
            chat_id = _id(client.create_chat(user_id))
        except Exception as e:
            raise self._net(e, "打开私聊")
        if not chat_id:
            raise BackendError("%s没有给出和这个人的私聊" % self.region.label, "not_found")
        with self._lock:
            if self._still(me):  # the account that opened it is still the one: kept for it
                self._peers[chat_id] = user_id
                hit = self._chats.get(chat_id)
                if hit is not None:
                    hit[1].peer_id = user_id
        return chat_id

    # ------------------------------------------------------------ errors

    def _net(self, e: Exception, what: str) -> BackendError:
        """A library's exception as a sentence for people (never its own text)."""
        if isinstance(e, BackendError):
            return e
        R = self.lx.requests.exceptions
        label = self.region.label
        if isinstance(e, R.ProxyError):
            return BackendError("连不上代理（%s时）：请检查代理设置" % what, "proxy")
        if isinstance(e, R.InvalidSchema):
            return BackendError("代理不能用（%s时）：代理要写 http:// 或 https://；系统代理是 SOCKS 时，LarkAgentX 的 Python 里要装 PySocks" % what, "proxy")
        if isinstance(e, (R.ConnectionError, R.Timeout, getattr(R, "ChunkedEncodingError", R.Timeout))):
            return BackendError("连不上%s（%s时）" % (label, what), "unreachable")
        if isinstance(e, R.HTTPError):
            status = _int(getattr(getattr(e, "response", None), "status_code", 0))
            return BackendError("%s回答 HTTP %d（%s时）" % (label, status, what), "not_found" if status == 404 else "unreachable")
        if isinstance(e, ValueError):
            return BackendError("%s的回答看不懂（%s时）" % (label, what), "unknown")
        log.info("%s failed: %s", what, type(e).__name__)
        return BackendError("%s时出错了（%s）" % (what, type(e).__name__), "unknown")


def _answer_not_file(mime: str, data: bytes) -> bool:
    """A download that came back as an answer (a page, an error: HTML, XML, JSON, text) rather than the file asked
    for. An SVG is a picture (one this adapter does not hand over), not an answer. When in doubt it is an answer: that
    stops a history import for a person to look, where taking it for a bad picture would skip the file for good."""
    if mime.startswith("text/") or mime in ("application/json", "application/xhtml+xml", "application/xml") \
            or mime.endswith(("+json", "+xml")) and mime != "image/svg+xml":
        return True
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n\x0b\x0c").lower()
    if head.startswith(b"<?xml"):
        head = head[head.find(b"?>") + 2:].lstrip() if b"?>" in head else b""
    if head.startswith(b"<svg"):
        return False
    return head.startswith((b"<", b"{"))


def _never_connected(e: Exception) -> bool:
    """A requests ConnectionError from before anything was sent: the connection itself was never made."""
    reason = getattr(e.args[0], "reason", None) if e.args else None
    names = {type(x).__name__ for x in (reason, getattr(reason, "__cause__", None)) if x is not None}
    return bool(names & {"NewConnectionError", "NameResolutionError", "ConnectTimeoutError"})


# ---------------------------------------------------------------- reading rich messages


def clip_lines(lines: List[str], most: int) -> str:
    """Non-empty lines, each once (a card says its title in its header and its body), at most `most` characters."""
    out: List[str] = []
    seen = set()
    for line in lines:
        t = _TAGS.sub("", str(line or "")).strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t)
    text = "\n".join(out)
    return text if len(text) <= most else text[: most - 1] + "…"


def card_url(value) -> str:
    """The http(s) address a card's link or button opens, without its parameters and fragment (they may carry tokens,
    as a bare address loses them in card_words); "" for anything else: no host, a user name or password in it, another
    scheme (javascript:…), a card's own callback endpoint. value: the address, or a dict that has it as "url". (These
    checks, and inner_card_lines reading fields, actions and leaving out what is not visible, follow
    nwverse/persona-extensions, extensions/larkx/src/larkx_persona/cards.py: _link, _visible; PR #2016, merged as
    04a89897c632e1e40ee9c39acdd0ff96f294d9d2.)"""
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if not value or any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c in '<>\\"' for c in value):
        return ""
    try:
        parts = urlsplit(value)
        ok = parts.scheme.lower() in ("http", "https") and bool(parts.hostname) and "@" not in parts.netloc
    except ValueError:
        return ""
    if not ok or _CARD_ACTION_URL.search(value):
        return ""
    return re.split(r"[?#]", value, maxsplit=1)[0]


def card_href(p) -> str:
    """card_url of what a card element opens (its property, or the element itself in the format bots write): its url,
    href or multi_url, else a behavior of type open_url (JSON 2.0). "" when it only calls back: an action, which is
    never read and never triggered."""
    if not isinstance(p, dict):
        return ""
    for key in ("url", "href", "multi_url"):
        url = card_url(p.get(key))
        if url:
            return url
    for b in p.get("behaviors") or []:
        if isinstance(b, dict) and b.get("type") == "open_url":
            url = card_url(b.get("default_url") or b.get("url"))
            if url:
                return url
    return ""


def card_label(node, depth: int = 0) -> str:
    """The words a card element shows on itself (a button's text): its content or text, a string or an element."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict) or depth > 8:
        return ""
    p = node.get("property") if isinstance(node.get("property"), dict) else node
    for key in ("content", "text"):
        got = card_label(p.get(key), depth + 1)
        if got.strip():
            return got
    return "".join(card_label(x, depth + 1) for x in p.get("elements") or [] if isinstance(x, (str, dict)))


def card_link(label: str, href: str) -> str:
    """A card's link as words: "label address" (href: card_url's), the address alone when the label is that address,
    the label alone when there is no address to read."""
    label = str(label or "").strip()
    if not href:
        return label
    if not label or label == href or card_url(label) == href:
        return href
    return label + " " + href


def card_words(line: str, names=None, links: bool = True) -> str:
    """A line of a card's Markdown as words: an @ as "@name" (its own words, else the name names gives its id; one
    not known by name left out), a link as its words and its http(s) address without parameters (card_link; links
    False: its words only), an image left out, the style tags and the ** of bold dropped; a bare address keeps its
    path, not its parameters."""
    def at(m) -> str:
        attrs = m.group(1) if m.group(1) is not None else (m.group(3) or "")
        shown = _TAGS.sub("", m.group(2) or "").strip().lstrip("@")
        hit = _CARD_AT_ID.search(attrs)
        uid = hit.group(1) if hit else ""
        if uid in ("all", "everyone"):
            return "@所有人"
        name = shown or (names.get(uid, "") if names is not None and uid else "")
        return "@" + name if name else ""  # an @ of one not known by name: left out, as before

    t = _CARD_AT.sub(at, str(line or ""))
    t = _MD_IMAGE.sub("", t)
    t = _MD_LINK.sub(lambda m: card_link(m.group(1), card_url(m.group(2)) if links else ""), t)
    t = _MD_STYLE_TAGS.sub("", t)
    t = _URL_PARAMS.sub(r"\1", t)
    t = _INVISIBLE.sub("", html.unescape(t)) if "&" in t or _INVISIBLE.search(t) else t
    return t.replace("**", "")


def card_mentions(data: dict) -> Set[str]:
    """The ids a card's content @-mentions (<at id=…> in its JSON or its entity's Markdown, an "at" element's
    user_id), "all" for @all: what it says, for an @ the push does not mark (a history read)."""
    out: Set[str] = set()

    def add(uid: str) -> None:  # every place is looked at: an @all counts wherever it is, the others MENTIONS_MOST
        if uid in ("all", "everyone"):
            out.add("all")
        elif uid and len(out - {"all"}) < MENTIONS_MOST:
            out.add(uid)

    def scan(s: str) -> None:
        for m in _CARD_AT.finditer(s):
            hit = _CARD_AT_ID.search(m.group(1) if m.group(1) is not None else (m.group(3) or ""))
            if hit:
                add(hit.group(1))

    def walk(v, depth: int = 0) -> None:
        if depth > 12:
            return
        if isinstance(v, dict):
            if str(v.get("tag") or "") == "at":
                add(str(v.get("user_id") or v.get("userId") or v.get("id") or "").strip())
            for x in v.values():
                walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v:
                walk(x, depth + 1)
        elif isinstance(v, str) and "<at" in v:
            scan(v)

    raw = data.get("jsonCard")
    if isinstance(raw, str) and ("<at" in raw or '"at"' in raw):
        try:
            walk(json.loads(raw))
        except ValueError:
            scan(raw)
    for key in ("universalCardEntity", "openCardContent"):
        strings: List[str] = []
        buf = _as_bytes(data.get(key))
        if buf:
            _proto_strings(buf, strings, [])
        for x in strings:
            if x.lstrip().startswith(("{", "[")):
                try:
                    walk(json.loads(x))
                    continue
                except ValueError:
                    pass
            if "<at" in x:
                scan(x)
    return out


def _as_bytes(value) -> bytes:
    """A bytes field as LarkAgentX hands it over: bytes, or their base64."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str) and value and not value.lstrip().startswith(("{", "[")):
        try:
            return base64.b64decode(value + "=" * (-len(value) % 4))
        except (ValueError, TypeError):
            return b""
    return b""


# Feishu's own card format (what its clients get as CardContent.jsonCard, and as a universal card entity's card): every
# element {"id", "property", "tag"}; words in runs (plain_text, code_span, at…) that make one line, br a new line.
# Seen 2026-12-02 (a bot's JSON 2.0 cards, as the open API's raw_card_content gives them).
_CARD_RUNS = {"plain_text", "lark_md", "text", "code_span", "at", "link", "a", "emotion", "emoji", "text_tag",
              "number_tag", "local_datetime", "person"}
_CARD_NOT_WORDS = _CARD_SKIP_TAGS | {"multi_select_person", "select_img", "img_combination", "form_button", "chart",
                                    "audio", "video", "person_list", "avatar", "icon"}
_INVISIBLE = re.compile("[​-‍⁠-⁤﻿]")


def is_inner_card(card) -> bool:
    """Whether a card's JSON is Feishu's own format (elements with a property each), not the one bots write."""
    if not isinstance(card, dict):
        return False
    body, header = card.get("body"), card.get("header")
    if (isinstance(body, dict) and (body.get("tag") == "body" or isinstance(body.get("property"), dict))) or (
            isinstance(header, dict) and header.get("tag") == "card_header"):
        return True
    # a body that holds its elements itself: Feishu's own when a block of words keeps them in its property (a bot's
    # writes them on the element; a button's property says nothing)
    elements = body.get("elements") if isinstance(body, dict) else None
    return isinstance(elements, list) and any(
        isinstance(x, dict) and isinstance(x.get("property"), dict) and str(x.get("tag") or "") not in _CARD_NOT_WORDS
        and "content" not in x and "text" not in x for x in elements)


def inner_card_lines(card: dict, at_users: Optional[Dict[str, dict]] = None, names=None) -> Tuple[List[str], Set[str]]:
    """A card in Feishu's own format as lines of words, and the ids it @-mentions ("all" for @all): its header's
    title and subtitle, then its body in order. Runs of one block make one line; a list item, a code block's line and
    a br start a new one; buttons, pickers, pictures, the fallback copies older clients get and the other languages
    are not words. An @ names whom at_users (the card's attachment: its key → {"id", "name"}) says, else names."""
    lines: List[str] = []
    cur: List[str] = []
    ats: Set[str] = set()
    at_users = at_users or {}

    def flush() -> None:
        t = "".join(cur).strip()
        if t:
            lines.append(t)
        cur.clear()

    def run(tag: str, p: dict) -> None:
        if tag == "at":
            key = str(p.get("userID") or p.get("userId") or p.get("user_id") or p.get("id") or "").strip()
            if key in ("all", "@all", "everyone") or p.get("isAll") is True:
                ats.add("all")
                cur.append("@所有人")
                return
            info = at_users.get(key) or {}
            uid = _id(info.get("id")) or (key if key.isdigit() else "")
            if uid and len(ats) < MENTIONS_MOST:
                ats.add(uid)
            name = str(info.get("name") or p.get("content") or "").strip().lstrip("@") or (
                names.get(uid, "") if names is not None and uid else "")
            if name:
                cur.append("@" + name)
            return
        content = p.get("content")
        if tag in ("link", "a"):  # its words and the http(s) address it opens (card_link)
            cur.append(card_link(content if isinstance(content, str) else card_label(p.get("text")), card_href(p)))
        elif isinstance(content, str):
            cur.append(content)
        elif isinstance(p.get("text"), dict):
            walk(p["text"], 0)

    def walk(el, depth: int) -> None:
        if depth > 40 or not isinstance(el, dict):
            return
        tag = str(el.get("tag") or "")
        p = el.get("property") if isinstance(el.get("property"), dict) else {}
        if el.get("visible") is False or p.get("visible") is False:
            return  # not drawn
        if tag == "button":  # one that opens an http(s) address: its words and the address; a callback says nothing
            href = card_href(p)
            if href:
                flush()
                lines.append(card_link(card_label(p.get("text")), href))
            return
        if tag == "hr":
            flush()
            lines.append(CARD_RULE)
            return
        if tag in _CARD_NOT_WORDS and tag != "action":  # (an action block: its buttons, as above)
            return
        if tag == "br":
            flush()
            return
        if tag in _CARD_RUNS:
            run(tag, p)
            return
        if tag == "code_block":
            flush()
            for row in p.get("contents") or []:
                if isinstance(row, dict):
                    lines.append("".join(str(c.get("content") or "") for c in row.get("contents") or []
                                         if isinstance(c, dict)).rstrip())
            return
        if tag == "list":
            flush()
            n = 0
            for item in p.get("items") or []:
                if not isinstance(item, dict):
                    continue
                n += 1
                level = max(0, min(_int(item.get("level")), 8))
                cur.append("  " * level + ("%d. " % n if item.get("type") == "ol" else "- "))
                for x in item.get("elements") or []:
                    walk(x, depth + 1)
                flush()
            return
        for key in ("title", "subtitle", "header"):  # a header's, a panel's
            if isinstance(p.get(key), dict):
                walk(p[key], depth + 1)
                flush()
        for x in p.get("elements") or (el.get("elements") if "property" not in el else None) or []:
            walk(x, depth + 1)  # (a body may hold its elements itself)
        for col in p.get("columns") or []:
            walk(col, depth + 1)
        for x in p.get("actions") or []:
            walk(x, depth + 1)
        if isinstance(p.get("text"), dict):
            walk(p["text"], depth + 1)
        for f in p.get("fields") or []:  # a field may have no tag: its text, then the field itself; a line each
            if isinstance(f, dict):
                flush()
                if isinstance(f.get("text"), dict):
                    walk(f["text"], depth + 1)
                walk(f, depth + 1)
                flush()
        flush()

    for part in ("header", "body"):
        walk(card.get(part), 0)
        flush()
    return lines, ats


def card_json_lines(raw, at_users: Optional[Dict[str, dict]] = None, names=None) -> Tuple[List[str], Set[str]]:
    """A card's JSON (a text or a decoded dict): Feishu's own format read as inner_card_lines, the one bots write as
    card_json_texts (an @ there is read by card_words)."""
    card = raw
    if isinstance(raw, str):
        if not raw.strip().startswith(("{", "[")):
            return [], set()
        try:
            card = json.loads(raw)
        except ValueError:
            return [], set()
    if is_inner_card(card):
        lines, ats = inner_card_lines(card, at_users, names)
        if lines:
            return lines, ats
    if not isinstance(card, (dict, list)):
        return [], set()
    ats = card_mentions({"jsonCard": json.dumps(card, ensure_ascii=False)})  # an <at id=…> of the format bots write
    return card_json_texts(card), set(sorted(u for u in ats if u != "all")[:MENTIONS_MOST]) | ({"all"} & ats)


def at_users_of(m) -> Dict[str, dict]:
    """A map of @s as a card's attachment has it ({key: AtProperty}, a protobuf map or its dict) as {key: {id, name}}."""
    out: Dict[str, dict] = {}
    try:
        items = list(m.items()) if m is not None else []
    except AttributeError:
        return out
    for k, v in items[:200]:
        uid = _id(v.get("userId") or v.get("user_id")) if isinstance(v, dict) else _id(getattr(v, "userId", ""))
        name = str((v.get("content") if isinstance(v, dict) else getattr(v, "content", "")) or "").strip().lstrip("@")
        out[str(k)] = {"id": uid, "name": name}
    return out


def universal_parts(entity) -> dict:
    """A universal card entity (its bytes, their base64, or the dict LarkClient.api gives): {"card": its card JSON,
    "at_users": its attachment's @s} ({} when it says nothing or cannot be read)."""
    if isinstance(entity, dict):
        content = entity.get("content") or {}
        if not isinstance(content, dict):
            return {}
        attach = content.get("attachment") or {}
        return {"card": str(content.get("card") or ""),
                "at_users": at_users_of(attach.get("atUsers") if isinstance(attach, dict) else None)}
    buf = _as_bytes(entity)
    if not buf:
        return {}
    try:
        from larkx.proto import lark_all_pb2

        e = lark_all_pb2.entities.UniversalCardEntity()
        e.ParseFromString(buf)
        if e.content.card:
            return {"card": e.content.card, "at_users": at_users_of(e.content.attachment.atUsers)}
    except Exception:
        pass
    return universal_by_hand(buf)


def universal_by_hand(buf: bytes) -> dict:
    """universal_parts read field by field (UniversalCardEntity: 3 content → 1 card, 3 attachment → 3 atUsers, each
    an entry of 1 key and 2 AtProperty: 1 userId, 2 content), for an entity the full classes cannot read."""
    def fields(b: bytes, no: int) -> List[bytes]:
        return [v for f, v in _proto_fields(b) if f == no and isinstance(v, (bytes, bytearray))]

    def text(b: bytes) -> str:
        try:
            return bytes(b).decode("utf-8")
        except UnicodeDecodeError:
            return ""

    try:
        return _universal_fields(buf, fields, text)
    except Exception:  # not one: nothing (the strings of its bytes are read best effort after)
        return {}


def _universal_fields(buf: bytes, fields, text) -> dict:
    for content in fields(buf, 3):
        card = next((text(c) for c in fields(content, 1) if text(c).lstrip().startswith("{")), "")
        if not card:
            continue
        users: Dict[str, dict] = {}
        for attach in fields(content, 3):
            for entry in fields(attach, 3)[:200]:
                key = next((text(k) for k in fields(entry, 1)), "")
                prop = next(iter(fields(entry, 2)), b"")
                if key:
                    users[key] = {"id": _id(next((text(x) for x in fields(prop, 1)), "")),
                                  "name": next((text(x) for x in fields(prop, 2)), "").strip().lstrip("@")}
        return {"card": card, "at_users": users}
    return {}


def card_extras(content) -> dict:
    """What LarkAgentX's own CardContent leaves out of a card, read from its bytes with the full classes: the @s of its
    attachment (jsonAttachment.atUsers: an @'s key → the user's id and name), the host of a card whose content is kept
    apart (universalHostCardId), and its pack (cardPackInfo: its words, the card with its values put in, its @s). {}
    when the bytes cannot be read."""
    buf = _as_bytes(content)
    if not buf:
        return {}
    try:
        from larkx.proto import lark_all_pb2

        cc = lark_all_pb2.entities.CardContent()
        cc.ParseFromString(buf)
    except Exception:
        return {}
    out: dict = {"host": cc.universalHostCardId or "", "card_id": cc.cardId or ""}
    users: Dict[str, dict] = {}
    if cc.HasField("attachment"):
        users.update(at_users_of(cc.attachment.atUsers))
    if cc.HasField("jsonAttachment"):
        users.update(at_users_of(cc.jsonAttachment.atUsers))
    if users:
        out["at_users"] = users
    if cc.HasField("jsonCardI18nInfo"):  # the card kept per language (its jsonCard then empty)
        out["i18n_json"] = {str(k): str(v) for k, v in cc.jsonCardI18nInfo.i18nJsonCard.items() if v}
    # which fields it has, and how big (never what they say): for a card read with no words, in the log
    out["fields"] = ["%s:%d" % (f.name, len(v) if isinstance(v, (str, bytes)) else (v.ByteSize() if hasattr(v, "ByteSize")
                                                                                     else len(v) if hasattr(v, "__len__")
                                                                                     else 1))
                     for f, v in cc.ListFields()]
    if cc.HasField("cardPackInfo"):
        pack = cc.cardPackInfo
        out["pack_text"] = [str(x) for x in pack.cardText][:200]
        out["pack_json"] = pack.replacedJsonCard or ""
        out["pack_at"] = [_id(x) for x in pack.atUserIds if _id(x)][:MENTIONS_MOST]
        out["pack_at_all"] = bool(pack.isAtAll)
    return out


def card_read(data: dict, rich_reader: Callable[[dict], str], names=None) -> Tuple[str, bool, Set[str]]:
    """A card's text, whether it has words besides its header (False: its content is kept apart, read by its message
    id), and the ids it @-mentions. Its header, description, rich text, then its JSON (Feishu's own format with the
    attachment's @s, or the one bots write); else its pack (the card with its values put in, its words); else its
    universal entity; else the strings of its bytes fields, best effort. A newer card (JSON 2.0) hands older clients
    a stand-in (CARD_TOO_NEW, in its rich text or description), never its text. Links read as their words, an @ as
    @name (card_words). data["_extras"]: card_extras of its bytes, when they were there to read."""
    extras = data.get("_extras") if isinstance(data.get("_extras"), dict) else {}
    at_users = dict(extras.get("at_users") or {})
    header = data.get("cardHeader") or {}
    head = [str(header.get("title") or header.get("mainTitle") or ""), str(header.get("subtitle") or "")]
    body: List[str] = []
    ats: Set[str] = set(extras.get("pack_at") or ())
    if extras.get("pack_at_all"):
        ats.add("all")
    desc = str(data.get("cardDesc") or "")
    stand_in = bool(CARD_TOO_NEW.search(desc))
    if desc and not stand_in:
        body.append(desc)
    rich = data.get("richtext") or data.get("richText")
    if isinstance(rich, dict):
        try:
            words = rich_reader(rich)
        except Exception:
            words = ""
        if CARD_TOO_NEW.search(words):
            # an older client's stand-in for the card: its buttons and words run together; read only if nothing else
            stand_in = True
            words = ""
        body.append(words)
    titles = {_TAGS.sub("", x).strip() for x in head if x.strip()}
    not_body = titles | {CARD_RULE}  # a divider alone is no body either

    def has_words() -> bool:
        return any(str(x).strip() and _TAGS.sub("", str(x)).strip() not in not_body for x in body)

    got, a = card_json_lines(data.get("jsonCard"), at_users, names)
    body += got
    ats |= a
    i18n = extras.get("i18n_json") if isinstance(extras.get("i18n_json"), dict) else {}
    for locale in [x for x in CARD_LOCALES if x in i18n] + sorted(set(i18n) - set(CARD_LOCALES)):
        if has_words():
            break
        got, a = card_json_lines(i18n[locale], at_users, names)  # the card in one language
        body += got
        ats |= a
    if not has_words() and data.get("universalCardEntity"):  # the card itself, block by block
        parts = universal_parts(data.get("universalCardEntity"))
        if parts.get("card"):
            got, a = card_json_lines(parts["card"], dict(at_users, **(parts.get("at_users") or {})), names)
            body += got
            ats |= a
    if not has_words() and extras.get("pack_json"):
        got, a = card_json_lines(extras["pack_json"], at_users, names)
        body += got
        ats |= a
    # (a card with words so far has its body; what follows is a stand-in for one, read when nothing else says more)
    has_body = has_words()
    if not has_words() and extras.get("pack_text"):
        # its words for search, flat: a button's among them (seen 2026-12-03), so only when nothing else says more
        body += [str(x) for x in extras["pack_text"]]
    if not has_words():
        # a newer card the full classes could not read: the strings of its bytes fields, best effort
        for key in ("universalCardEntity", "openCardContent"):
            words, _ = loose_texts(data.get(key), decode=True)
            body += [w for w in words if not CARD_TOO_NEW.fullmatch(w.strip())]
    if len(ats) > MENTIONS_MOST:
        ats = set(sorted(ats)[:MENTIONS_MOST]) | ({"all"} & ats)
    lines = []
    for x in head + body:
        x = CARD_TOO_NEW.sub("", card_words(str(x), names))
        lines += x.split("\n")
    text = clip_lines(lines, CARD_TEXT_MOST)
    if not text:  # LarkAgentX handed over nothing of it (or only its link or a stand-in): say it is there
        url = _URL_PARAMS.sub(r"\1", str(data.get("actionUrl") or "").strip())
        useful = url.startswith("https://") and not _CARD_ACTION_URL.search(url)
        text = "[卡片] " + url if useful else "[卡片]（内容请在飞书里查看）"
    return text, has_body, ats


def card_text(data: dict, rich_reader: Callable[[dict], str], names=None) -> str:
    """card_read's text."""
    return card_read(data, rich_reader, names)[0]


def card_json_texts(node, out: Optional[List[str]] = None) -> List[str]:
    """The text a card's JSON draws, in order: text-like fields, a divider as CARD_RULE, a button that opens an http(s)
    address as its words and the address (card_link); not the buttons that call back, pickers, styles or other
    languages."""
    if out is None:
        out = []
    if isinstance(node, list):
        for x in node:
            card_json_texts(x, out)
    elif isinstance(node, dict):
        tag = str(node.get("tag") or "")
        if tag == "button":
            href = card_href(node)
            if href:
                out.append(card_link(card_label(node.get("text")), href))
            return out
        if tag == "hr":
            out.append(CARD_RULE)
            return out
        if tag == "action":  # its buttons, as above (its pickers and menus say nothing)
            return card_json_texts(node.get("actions") or [], out)
        if tag in _CARD_SKIP_TAGS:
            return out
        for k, v in node.items():
            if k in _CARD_SKIP_KEYS:
                continue
            if isinstance(v, str):
                if k in _CARD_TEXT_KEYS and v.strip() and not _ID_LIKE.match(v.strip()):
                    out.append(v)
            else:
                card_json_texts(v, out)
    return out


def _tree_text(block, eid: str, depth: int = 0) -> str:
    """One element of a Feishu element tree ({element_ids, elements: {id: {property, child_ids}}}) as text."""
    els = (block or {}).get("elements") or {}
    el = els.get(eid) or {}
    if depth > 8 or not isinstance(el, dict):
        return ""
    prop = el.get("property") or {}
    own = str(prop.get("content") or "").strip() if isinstance(prop, dict) else ""
    ids = [str(c) for c in el.get("child_ids") or []]
    kids = [_tree_text(block, c, depth + 1) for c in ids]
    if own and not any(kids):
        return own
    if len(ids) == 2 and ids[0].endswith("key") and kids[0] and kids[1] and not own:
        return "%s：%s" % (kids[0], kids[1])  # a field's name and its value
    parts = [t for t in ([own] + kids) if t]
    if len(parts) > TREE_LIST_MOST:  # a long list (the attendees): the first ones and how many
        parts = parts[:TREE_LIST_MOST] + ["等 %d 人" % len(parts)]
    return "、".join(parts)


def calendar_text(raw) -> str:
    """A calendar card (an invitation, a change, a reminder): its title and fields as one line, not its buttons."""
    if not isinstance(raw, str) or not raw.strip().startswith("{"):
        return ""
    try:
        d = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(d, dict):
        return ""
    parts = []
    for name in ("title", "contents"):
        block = d.get(name)
        if isinstance(block, dict):
            for eid in block.get("element_ids") or []:
                t = _tree_text(block, eid)
                if t:
                    parts.append(t)
    loc = str(d.get("location") or "").strip()
    if loc and not any(loc in p for p in parts):
        parts.append("地点：" + loc)
    if not parts and d.get("summary"):
        parts.append(str(d["summary"]))
    return ("[日程] " + " · ".join(parts)) if parts else ""


# A calendar invitation (GENERAL_CALENDAR): LarkAgentX's decoder hands over only a placeholder for it, so its own bytes
# (entities.GeneralCalendarContent) are read here, from the push (pushed_threads) or the entity (entity_marks). The
# summary follows nwverse/persona-extensions, extensions/larkx/src/larkx_persona/calendar_card.py (_summary,
# _time_range), PR #2016, merged as 04a89897c632e1e40ee9c39acdd0ff96f294d9d2.
GENERAL_CALENDAR_TEXT = "[日程邀请]（详情请在飞书里查看）"  # one whose bytes do not read
_CALENDAR_KINDS = {1: "日程转让", 2: "日程回复", 3: "日历变更", 5: "预约通知", 6: "预约通知"}  # GeneralCalendarContent.Type
_RSVP_UPDATED, _RSVP_INVALID = 1, 2  # RSVPCardInfo.EventRSVPCardStatus


def general_calendar_text(content) -> str:
    """A calendar invitation's summary from its content (bytes or their base64): "[kind] title", its time and its
    places, a line each (calendar_summary); "" when the bytes do not read."""
    buf = _as_bytes(content)
    if not buf:
        return ""
    try:
        from larkx.proto import lark_all_pb2

        kind = lark_all_pb2.entities.GeneralCalendarContent
    except Exception:  # the full classes cannot be had: field by field
        card = calendar_by_hand(buf)
        return calendar_summary(card) if card else ""
    try:
        c = kind.FromString(buf)
        info = c.rsvpCardInfo
        ev = info.basicEventInfo if c.HasField("rsvpCardInfo") and info.HasField("basicEventInfo") else c.eventCard
        card = {"type": int(c.calendarType), "status": int(info.cardStatus),
                "event": {"summary": ev.summary, "start": int(ev.startTime), "end": int(ev.endTime),
                          "all_day": bool(ev.isAllDay), "tz": ev.startTimezone, "location": ev.location,
                          "rooms": list(ev.meetingRooms)}}
    except Exception:
        return ""
    return calendar_summary(card)


def calendar_by_hand(buf: bytes) -> dict:
    """general_calendar_text's fields read one by one, for when the full classes cannot be had (GeneralCalendarContent:
    1 calendarType, 2 eventCard, 4 rsvpCardInfo → 3 basicEventInfo, 5 cardStatus; an event, EventCardTemplate: 1
    summary, 4 startTime, 5 endTime, 7 isAllDay, 9 startTimezone, 16 meetingRooms, 21 location). {} when they do not
    read."""
    def text(v) -> str:
        return bytes(v).decode("utf-8") if isinstance(v, (bytes, bytearray)) else ""

    def event(b: bytes) -> dict:
        ev = {"summary": "", "start": 0, "end": 0, "all_day": False, "tz": "", "location": "", "rooms": []}
        for f, v in _proto_fields(b):
            if isinstance(v, int):
                if f in (4, 5):
                    ev["start" if f == 4 else "end"] = v if v < 1 << 63 else 0
                elif f == 7:
                    ev["all_day"] = bool(v)
            elif f == 1:
                ev["summary"] = text(v)
            elif f == 9:
                ev["tz"] = text(v)
            elif f == 16:
                ev["rooms"].append(text(v))
            elif f == 21:
                ev["location"] = text(v)
        return ev

    try:
        card = {"type": 0, "status": 0}
        fallback = rsvp = None
        for f, v in _proto_fields(buf):
            if f == 1 and isinstance(v, int):
                card["type"] = v
            elif f == 2 and isinstance(v, (bytes, bytearray)):
                fallback = event(v)
            elif f == 4 and isinstance(v, (bytes, bytearray)):
                for g, w in _proto_fields(v):
                    if g == 3 and isinstance(w, (bytes, bytearray)):
                        rsvp = event(w)
                    elif g == 5 and isinstance(w, int):
                        card["status"] = w
        if rsvp is None and fallback is None:
            return {}
        card["event"] = rsvp if rsvp is not None else fallback
        return card
    except (ValueError, UnicodeDecodeError):
        return {}


def calendar_summary(card: dict) -> str:
    """A calendar invitation ({"type", "status", "event"}) as Feishu shows it: "[kind] title" (an update or a card no
    longer valid says so), then its time and its places (a card no longer valid: neither), a line each."""
    ev = card.get("event") or {}
    status = card.get("status")
    kind = _CALENDAR_KINDS.get(card.get("type"), "日程")
    if status == _RSVP_UPDATED:
        kind = "日程已更新"
    elif status == _RSVP_INVALID:
        kind = "日程卡片已失效"
    title = " ".join(str(ev.get("summary") or "").split())
    lines = ["[%s] %s" % (kind, title or "请在飞书中查看详情")]
    if status != _RSVP_INVALID:
        when = calendar_when(ev)
        places = dict.fromkeys(" ".join(str(p).split()) for p in [ev.get("location") or "", *(ev.get("rooms") or [])]
                               if str(p).strip())
        if when:
            lines.append(when)
        if places:
            lines.append("、".join(places))
    return "\n".join(lines)


def calendar_when(ev: dict) -> str:
    """An event's time in its own time zone (UTC when it names none or one not known here): "2024-01-01 08:00–09:00
    Asia/Shanghai", a day "2024-01-01 全天" (a span "… 至 …"); "" without a start."""
    from datetime import datetime, timedelta, timezone

    start_at, end_at = _int(ev.get("start")), _int(ev.get("end"))
    if start_at <= 0:
        return ""
    try:
        from zoneinfo import ZoneInfo

        zone = ZoneInfo(str(ev["tz"])) if ev.get("tz") else timezone.utc
    except Exception:  # (an unknown or malformed name, no time zone data here)
        zone = timezone.utc

    def local(stamp: int):
        return datetime.fromtimestamp(stamp / 1000 if stamp >= 10 ** 12 else stamp, zone)

    try:
        start = local(start_at)
        end = local(end_at) if end_at > 0 else None
    except (OverflowError, OSError, ValueError):
        return ""
    if ev.get("all_day"):
        dates = start.date().isoformat()
        if end and end.date() > start.date() + timedelta(days=1):
            dates += " 至 " + (end.date() - timedelta(days=1)).isoformat()
        return dates + " 全天"
    when = start.strftime("%Y-%m-%d %H:%M")
    if end and end > start:
        when += "–" + end.strftime("%H:%M" if start.date() == end.date() else "%Y-%m-%d %H:%M")
    return when + " " + str(zone)


def _proto_fields(buf: bytes):
    """(field, value) of a protobuf message without its schema: ints for varints, bytes for length-delimited."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        if key is None:
            return
        field, wire = key >> 3, key & 7
        if wire == 0:
            v, i = _varint(buf, i)
            if v is None:
                return
            yield field, v
        elif wire == 2:
            ln, i = _varint(buf, i)
            if ln is None or i + ln > n:
                return
            yield field, buf[i:i + ln]
            i += ln
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        else:
            return


def _varint(buf: bytes, i: int):
    shift = v = 0
    while i < len(buf) and shift < 70:
        b = buf[i]
        i += 1
        v |= (b & 0x7F) << shift
        if not b & 0x80:
            return v, i
        shift += 7
    return None, i


def _proto_strings(buf: bytes, out: List[str], times: List[int], depth: int = 0) -> None:
    """Readable strings and epoch-second times anywhere in a protobuf message (nested ones too)."""
    if depth > 6 or len(out) > 40:
        return
    for _, v in _proto_fields(buf):
        if isinstance(v, int):
            if 1_500_000_000 <= v <= 2_500_000_000:
                times.append(v)
            continue
        try:
            s = v.decode("utf-8")
        except UnicodeDecodeError:
            s = None
        if s is not None and s.strip() and (s.isprintable() or (
                s[:1] not in "\n\r\t" and s.replace("\n", "").replace("\r", "").replace("\t", "").isprintable())):
            out.append(s.strip())  # (lines of Markdown too; a nested message starts with its first field's key)
        elif len(v) > 1:
            _proto_strings(v, out, times, depth + 1)


def _wordy(s: str) -> bool:
    """A string people read: not an id, a link, a key, a colour or a JSON text."""
    t = s.strip()
    if len(t) < 2 or _ID_LIKE.match(t) or t.startswith(("{", "http")) or (t.startswith("[") and not _MD_LINK.match(t)):
        return False  # (a line of Markdown may start with a link: its words count)
    return bool(_CJK.search(t)) or (" " in t and not _ASCII_WORD.match(t.replace(" ", "")))


def loose_texts(value, decode: bool = False, depth: int = 0):
    """Readable strings and epoch-second times in a value of unknown shape: a dict or list (decoded already), a JSON
    text, or (decode) the base64 of a protobuf message. Best effort, in order, each string once."""
    words: List[str] = []
    times: List[int] = []

    def add(s: str) -> None:
        t = s.strip()
        if t.startswith(("{", "[")):
            try:
                walk(json.loads(t), depth + 1)
                return
            except ValueError:
                pass
        if _wordy(t) and t not in words:
            words.append(t)

    def walk(v, d: int) -> None:
        if d > 8 or len(words) > 60:
            return
        if isinstance(v, dict):
            if str(v.get("tag") or "") in _CARD_SKIP_TAGS:
                return
            for k, x in v.items():
                if k in _CARD_SKIP_KEYS:
                    continue
                if isinstance(x, int) and not isinstance(x, bool) and 1_500_000_000 <= x <= 2_500_000_000:
                    times.append(x)
                elif isinstance(x, str) and x.isdigit() and "time" in k.lower() and 1_500_000_000 <= int(x) <= 2_500_000_000:
                    times.append(int(x))
                else:
                    walk(x, d + 1)
        elif isinstance(v, list):
            for x in v:
                walk(x, d + 1)
        elif isinstance(v, str):
            add(v)

    if decode and isinstance(value, (bytes, bytearray)):
        buf = bytes(value)  # LarkAgentX hands some bytes fields over as they are
    elif decode and isinstance(value, str) and value and not value.lstrip().startswith(("{", "[")):
        try:
            buf = base64.b64decode(value + "=" * (-len(value) % 4))
        except (ValueError, TypeError):
            buf = b""
    else:
        buf = None
    if buf is not None:
        strings: List[str] = []
        _proto_strings(buf, strings, times)
        for x in strings:
            add(x)
    else:
        walk(value, depth)
    return words, times


def share_calendar_text(data: dict) -> str:
    """A shared calendar event: LarkAgentX keeps the event as bytes (or a decoded dict); its readable strings and
    times, best effort."""
    raw = data.get("calendarEvent")
    if not raw:
        return ""
    words, times = loose_texts(raw, decode=isinstance(raw, (str, bytes, bytearray)))
    words = [w for w in (card_words(x, links=False).strip() for x in words[:3]) if w]  # a link as its words, an address unparameterised
    if not words:
        return ""
    parts = [" · ".join(words)]
    if times:
        lo, hi = min(times), max(times)
        stamp = time.strftime("%m-%d %H:%M", time.localtime(lo))
        if hi > lo:
            stamp += time.strftime("–%H:%M", time.localtime(hi)) if hi - lo < 86400 else time.strftime(" – %m-%d %H:%M", time.localtime(hi))
        parts.append(stamp)
    count = data.get("attendeesCount")
    if isinstance(count, int) and count > 0:
        parts.append("%d 人参与" % count)
    return "[分享日程] " + " · ".join(parts)


_SHAPES_SEEN: Set[str] = set()
_BLANK_TALLY = Tally("messages read as nothing (entity flags)")


def shape_of(value, depth: int = 0) -> str:
    """The shape of a decoded value, never its content: keys, types and sizes."""
    if depth > 3:
        return "…"
    if isinstance(value, dict):
        return "{" + ",".join("%s:%s" % (k, shape_of(v, depth + 1)) for k, v in sorted(value.items())[:24]) + "}"
    if isinstance(value, list):
        return "[%d×%s]" % (len(value), shape_of(value[0], depth + 1) if value else "")
    if isinstance(value, str):
        kind = "json" if value.lstrip().startswith(("{", "[")) else "str"
        return "%s~%d" % (kind, len(str(len(value))) if value else 0)  # its length's order only: one shape for many
    return type(value).__name__


# ---------------------------------------------------------------- rich text

TEXT_TAGS = (1, 3, 7, 8, 9, 17, 23, 24, 25, 28, 29, 30, 31)  # text, p, b, i, u, link, h1-h3, li, quote, code: TextProperty
AT_TAG_RICH = 5
ANCHOR_TAG = 6  # A: a link, its address and words in the property
EMOTION_TAG = 10  # an inline emoji: RichTextElement.EmotionProperty, its key (field 1) names Feishu's own artwork
PLACEHOLDERS = {2: "[图片]", EMOTION_TAG: "[表情]", 18: "[视频]"}
EMOTION_KEY_RE = re.compile(r"[A-Za-z0-9_+-]{1,64}")
URL_RE = re.compile(r"^https?://\S+$")
WORDLESS_RE = re.compile(r"^[A-Za-z0-9_.:/#-]+$")  # a key, a target, an id: not the words a link shows


def _varint(b: bytes, i: int) -> Tuple[int, int]:
    out, shift = 0, 0
    while True:
        if i >= len(b) or shift > 63:
            raise ValueError("a varint runs past the end")
        c = b[i]
        i += 1
        out |= (c & 0x7F) << shift
        if not c & 0x80:
            return out, i
        shift += 7


def wire_strings(b: bytes) -> List[str]:
    """The UTF-8 strings among a protobuf message's top-level fields, in order ([] when it does not read)."""
    return [s for _, s in wire_fields(b)]


def wire_fields(b: bytes) -> List[Tuple[int, str]]:
    """(field number, UTF-8 string) of a protobuf message's top-level length-delimited fields, in order."""
    out: List[Tuple[int, str]] = []
    i, n = 0, len(b or b"")
    try:
        while i < n:
            key, i = _varint(b, i)
            wt, field = key & 7, key >> 3
            if wt == 0:
                _, i = _varint(b, i)
            elif wt == 2:
                size, i = _varint(b, i)
                if i + size > n:
                    raise ValueError("a field runs past the end")
                raw = b[i:i + size]
                i += size
                try:
                    out.append((field, raw.decode("utf-8")))
                except UnicodeDecodeError:
                    pass
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            else:
                raise ValueError("an unknown wire type")
    except ValueError:
        return []
    return out


ANCHOR_HREF, ANCHOR_CONTENT, ANCHOR_TEXT, ANCHOR_PC_HREF = 1, 2, 3, 8  # RichTextElement.AnchorProperty


def link_text_parts(prop: bytes) -> Tuple[str, str]:
    """An A element's (address, words) as written (AnchorProperty: href 1, else pcHref 8; textContent 3, else content
    2), each "" when it has none; the address is not checked here (richmd keeps only an http(s) one)."""
    f: Dict[int, str] = {}
    for n, s in wire_fields(prop):
        if s.strip() and n not in f:
            f[n] = s.strip()
    return f.get(ANCHOR_HREF) or f.get(ANCHOR_PC_HREF) or "", f.get(ANCHOR_TEXT) or f.get(ANCHOR_CONTENT) or ""


def post_images(rich: dict) -> List[str]:
    """The keys of a rich text's inline pictures (IMG elements), in the order they show: each element before its
    children, from the listed roots (ImageProperty: token 2, else originKey 4, middleKey 5, thumbKey 6)."""
    try:
        dictionary = (rich.get("elements") or {}).get("dictionary") or {}
    except AttributeError:
        return []
    if not isinstance(dictionary, dict):
        return []
    ids = [str(k) for k in rich.get("elementIds") or []]
    if not ids:
        try:
            ids = sorted(dictionary, key=lambda k: int(k))
        except (TypeError, ValueError):
            ids = list(dictionary)
    keys: List[str] = []
    seen: Set[str] = set()

    def visit(k: str, depth: int = 0) -> None:
        if k in seen or k not in dictionary or depth > 20:
            return
        seen.add(k)
        el = dictionary.get(k)
        if not isinstance(el, dict):
            return
        tag = el.get("tag", 1)
        if not isinstance(tag, bool) and str(tag).isdigit() and int(tag) == IMG_TAG and el.get("property"):
            f = {n: w.strip() for n, w in reversed(wire_fields(el["property"])) if w.strip()}
            key = next((f[n] for n in (2, 4, 5, 6) if f.get(n)), "")
            if key and key not in keys:
                keys.append(key)
        for c in el.get("childIds") or []:
            visit(str(c), depth + 1)

    for k in ids:
        visit(k)
    for k in dictionary:
        visit(str(k))
    return keys


def link_text(prop: bytes) -> str:
    """An A element (AnchorProperty: href 1, content 2, textContent 3, pcHref 8): "words address", or the address
    alone when the words are it or there are none."""
    f: Dict[int, str] = {}
    for n, s in wire_fields(prop):
        if s.strip() and n not in f:
            f[n] = s.strip()
    href = next((f[n] for n in (ANCHOR_HREF, ANCHOR_PC_HREF) if URL_RE.match(f.get(n, ""))), "")
    words = f.get(ANCHOR_TEXT) or f.get(ANCHOR_CONTENT) or ""
    if href and words and words != href:
        return "%s %s" % (words, href)
    return href or words


def rich_pieces(rich: dict, P) -> List[Tuple[str, str]]:
    """A rich text's pieces in order, as (kind, words): "text" runs, "at" names, "other" (links, placeholders),
    "code" (a code block's lines; in an @自己 request only, the message's text reads as before), and "break" (no
    words) where a block element starts (a paragraph, a heading, a list item, a rule…: BLOCK_TAGS)."""
    return [(kind, words) for kind, words, _ in _rich_walk(rich, P)]


def rich_lead(rich: dict, P) -> str:
    """What a rich text's first words are (past the @ elements, line breaks and blank runs it starts with): "quote"
    in a quote block (QUOTE_TAG: that element or one it holds: what the sender quoted there), "code" a code block (a
    command's example), "" words of the sender's. The core reads no command, stop or 「！」 in the first two
    (Message.starts_quoted, starts_code)."""
    for kind, words, quoted in _rich_walk(rich, P):
        if kind in ("at", "break") or (kind == "text" and not words.strip()):
            continue
        return "quote" if quoted else "code" if kind == "code" else ""
    return ""


def rich_has_code(rich: dict) -> bool:
    """Whether a rich text holds a code block element anywhere (CODE_BLOCK_TAGS), whatever it holds: an empty one, or
    one of spaces, reads as no words, and is still there."""
    try:
        dictionary = (rich.get("elements") or {}).get("dictionary") or {}
    except AttributeError:
        return False
    for el in dictionary.values() if isinstance(dictionary, dict) else ():
        try:
            if isinstance(el, dict) and int(el.get("tag", -1)) in CODE_BLOCK_TAGS:
                return True
        except (TypeError, ValueError):
            continue
    return False


def rich_starts_quoted(rich: dict, P) -> bool:
    return rich_lead(rich, P) == "quote"


def _rich_walk(rich: dict, P) -> List[Tuple[str, str, bool]]:
    """rich_pieces, each piece with whether its element is a quote block or inside one."""
    try:
        dictionary = (rich.get("elements") or {}).get("dictionary") or {}
    except AttributeError:
        return []
    ids = [str(k) for k in rich.get("elementIds") or []]
    if not ids:
        try:
            ids = sorted(dictionary, key=lambda k: int(k))
        except (TypeError, ValueError):
            ids = list(dictionary)
    order: List[str] = []
    seen: Set[str] = set()
    quoted: Set[str] = set()  # the quote blocks and what they hold

    def visit(k: str, depth: int = 0, in_quote: bool = False) -> None:
        if k in seen or k not in dictionary or depth > 20:
            return
        seen.add(k)
        order.append(k)
        el = dictionary.get(k)
        if isinstance(el, dict) and str(el.get("tag", "")) == str(QUOTE_TAG):
            in_quote = True
        if in_quote:
            quoted.add(k)
        for c in (el.get("childIds") or []) if isinstance(el, dict) else []:
            visit(str(c), depth + 1, in_quote)

    for k in ids:
        visit(k)
    for k in dictionary:
        visit(k)
    out: List[Tuple[str, str, bool]] = []
    for k in order:
        el = dictionary.get(k)
        if not isinstance(el, dict):
            continue
        tag = el.get("tag", 1)
        try:
            tag = int(tag)
        except (TypeError, ValueError):
            tag = -1
        prop = el.get("property") or b""
        if tag in BLOCK_TAGS:
            out.append(("break", "", k in quoted))
        if tag in CODE_BLOCK_TAGS and prop:
            words = code_block_words(tag, prop)
            if words:
                out.append(("code", words, k in quoted))
            continue
        if tag == MARKDOWN_TAG and prop:  # its Markdown as written (a bot's post, a formatted send's code)
            words = next((w for n, w in wire_fields(prop) if n == 1), "")
            if words.strip():
                out.append(("text", words, k in quoted))
            continue
        if tag in TEXT_TAGS and prop:
            try:
                tp = P.TextProperty()
                tp.ParseFromString(prop)
                out.append(("text", tp.content + ("\n" if tag == 3 else ""), k in quoted))
                continue
            except Exception:
                pass
        if tag == AT_TAG_RICH:
            try:
                ap = P.AtProperty()
                ap.ParseFromString(prop)
                out.append(("at", ap.content or "[@]", k in quoted))
            except Exception:
                out.append(("at", "[@]", k in quoted))
            continue
        if tag == ANCHOR_TAG and prop:
            words = link_text(prop)
            if words:
                out.append(("other", words, k in quoted))
                continue
        if tag == EMOTION_TAG:
            out.append(("other", emotion_text(prop), k in quoted))
            continue
        if tag in PLACEHOLDERS:
            out.append(("other", PLACEHOLDERS[tag], k in quoted))
            continue
    return out


def code_block_words(tag: int, prop: bytes) -> str:
    """A code block's text (CODE_BLOCK's content, CODE_BLOCK_V2's lines), "" when it cannot be read."""
    try:
        from larkx.proto import lark_all_pb2

        E = lark_all_pb2.entities.RichTextElement
        if tag == 31:
            cb = E.CodeBlockProperty()
            cb.ParseFromString(prop)
            return cb.content
        v2 = E.CodeBlockV2Property()
        v2.ParseFromString(prop)
        return "\n".join("".join(c.content for c in line.contents) for line in v2.contents)
    except Exception:
        return ""


def emotion_text(prop: bytes) -> str:
    """An inline emoji as text: 「[表情:KEY]」 with its key (EmotionProperty.key, field 1: "SMILE", "THUMBSUP"), so a
    reader knows which one it is; 「[表情]」 when the key is missing or not a plain key (nothing else ever goes into
    the text: no markup, no control character). As larkx's real.py _emotion (nwverse/persona-extensions #2003,
    c62f78dc), written here against this module's own wire reader."""
    key = next((w for n, w in wire_fields(prop or b"") if n == 1), "")
    return "[表情:%s]" % key if EMOTION_KEY_RE.fullmatch(key) else "[表情]"


def rich_text(rich: dict, P) -> str:
    """A rich text's words in order: text runs, @names, links (their words and address), placeholders; a block (a
    paragraph, a DOCS block…) after words starts a new line, so two never run into one word ("/st" + "op")."""
    out: List[str] = []
    gap = False
    for k, w in rich_pieces(rich, P):
        if k == "code":
            continue
        if k == "break":
            gap = bool(out)
            continue
        if gap and w:
            out.append("\n")
            gap = False
        out.append(w)
    text = "".join(out)
    return text if text.strip() else ""


def rich_after_mentions(rich: dict, P, cut: bool = True) -> Optional[str]:
    """A rich text's words after the @ elements it starts with (and the spaces around them), cut where those
    elements end: "@Jane Doe 总结" → "总结", "@张三总结" → "总结"; all of them when it starts with none (a typed
    "@types/node" is words). cut=False: nothing cut (a POST's body after its title). A new block starts a new line.
    None when it has no pieces (the core cuts the text itself then)."""
    pieces = rich_pieces(rich, P)
    if not pieces:
        return None
    i = 0
    while cut and i < len(pieces):
        kind, words = pieces[i]
        if kind not in ("at", "break") and not (kind == "text" and not words.strip()):
            break
        i += 1
    # a new paragraph starts a new line (two paragraphs never run into one word: "/st" + "op" is no /stop), a code
    # block stands on lines of its own, its indents as written (only the words' own leading spaces go)
    rest = pieces[i:]
    if rest and rest[0][0] != "code":
        rest = [(rest[0][0], rest[0][1].lstrip())] + rest[1:]
    return "".join("\n" if kind == "break" else w + "\n" if kind == "code" else w
                   for kind, w in rest).lstrip("\n").rstrip()


def hang_links(entity: dict) -> List[str]:
    """The links of a message entity's preview hang points (urlPreviewHangPointMap: {key: {url, previewId, …}})."""
    out: List[str] = []
    hangs = entity.get("urlPreviewHangPointMap") or {}
    for hp in (hangs.values() if isinstance(hangs, dict) else hangs if isinstance(hangs, list) else []):
        if isinstance(hp, dict) and "value" in hp and isinstance(hp["value"], dict):
            hp = hp["value"]  # a map read back as entries
        url = str((hp or {}).get("url") or "").strip() if isinstance(hp, dict) else ""
        if URL_RE.match(url) and url not in out:
            out.append(url)
    return out


class Reacted(dict):
    """{message id: when} of the account's reactions, and unasked: the ids a batch that failed left unknown."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.unasked: Set[str] = set()
        self.types: Dict[str, str] = {}  # the type of each message's newest reaction of the account's


def dlp_state(entity: dict):
    """The entity's contentState.dlpReviewState (a number or a name), None when it has none."""
    state = entity.get("contentState") if isinstance(entity.get("contentState"), dict) else {}
    v = state.get("dlpReviewState")
    return v if v not in (None, 0, "UNKNOWN_STATE") else None


def entity_flags(entity: dict) -> dict:
    """What says why a message entity's content reads as nothing: flags and sizes only, never content."""
    state = entity.get("contentState") if isinstance(entity.get("contentState"), dict) else {}
    crypto = entity.get("cryptoInfo") if isinstance(entity.get("cryptoInfo"), dict) else {}
    return {
        "isEncrypted": bool(entity.get("isEncrypted")), "encryptedInfo": bool(entity.get("encryptedInfo")),
        "cryptoType": crypto.get("cryptoType"), "isTruncated": bool(entity.get("isTruncated")),
        "content": len(entity.get("content") or b""), "characterLength": entity.get("characterLength"),
        "hangPoints": len(entity.get("urlPreviewHangPointMap") or {}), "isIncludeDocUrl": bool(entity.get("isIncludeDocUrl")),
        "state": {k: v for k, v in sorted(state.items()) if v not in (None, False, 0, "")},
        "displayMode": entity.get("displayMode"),
        "references": len(entity.get("references") or []),
        # whether this account may see it, its state, an AI's message, a greyed content (2026-12-14: which of these
        # tells a body the service leaves out, dlpReviewState PASS and characterLength > 0 notwithstanding)
        "isVisible": entity.get("isVisible"), "isVisibleV2": entity.get("isVisibleV2"), "status": entity.get("status"),
        "aiInfo": entity.get("aiInfo") is not None, "setContentGray": entity.get("setContentGray"),  # (set: {} too)
    }


def rich_shape(rich: dict) -> str:
    """The tags of a rich text's elements and their properties' field layout, never their content."""
    parts = []
    dictionary = ((rich or {}).get("elements") or {}).get("dictionary") or {}
    for el in list(dictionary.values())[:12]:
        if not isinstance(el, dict):
            continue
        prop = el.get("property") or b""
        parts.append("%s:%d strings" % (el.get("tag"), len(wire_strings(prop)) if prop else 0))
    return "elements=[%s] innerText=%s" % (",".join(parts), "yes" if (rich or {}).get("innerText") else "no")


def note_flags(name: str, flags: dict) -> None:
    """A message read as nothing: its entity's flags (flags and sizes, no content) counted by combination, the sizes as
    "0" or ">0", and said once an hour (_BLANK_TALLY). It was a line for each, again at each re-read and restart."""
    kept = dict(flags)
    for k in ("content", "characterLength", "hangPoints", "references"):
        if type(kept.get(k)) is int and kept[k] > 0:
            kept[k] = ">0"
    _BLANK_TALLY.add(name + " " + json.dumps(kept, sort_keys=True, default=str, separators=(",", ":"))[:600])


def note_shape(name: str, data: dict, extra: str = "") -> None:
    """A message read as nothing: its decoded shape in the log, once per shape (to learn where its text is)."""
    shape = shape_of(data) + ((" " + extra) if extra else "")
    key = name + shape
    if key in _SHAPES_SEEN or len(_SHAPES_SEEN) > 200:
        return
    _SHAPES_SEEN.add(key)
    log.info("a %s message read as nothing; its shape: %s", name, shape[:1500])

