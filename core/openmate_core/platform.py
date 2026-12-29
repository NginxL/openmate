"""What a platform package tells the core about itself, and the core's timings (tests shorten them)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Tuple

from .backend import Backend


@dataclass
class Platform:
    #: the extension's id (persona-extension.json "id")
    extension_id: str
    #: the connector's id: the prefix of every tool name ("matefeishu" → matefeishu_send)
    connector_id: str
    #: the service's name in sentences ("飞书")
    name: str
    #: the source manifest (persona-extension.json)
    manifest_path: str
    #: makes the adapter from the extension's configuration and data directory; raises BackendError(kind="config")
    #: when it cannot (a missing setting)
    make_backend: Callable[[Dict, str], Backend]
    #: the kind of the sender handles in archive batches (kbwire handle kinds: lark, email, phone, telegram…)
    handle_kind: str = ""
    #: link hosts whose documents /agent looks up (with their subdomains)
    doc_hosts: Tuple[str, ...] = ()
    #: the model purpose /agent conversations open with (POST /api/v1/assistant/conversations "purpose"); "" is the
    #: assistant's own. The hub knows "lark.agent" (Settings › Model configuration › Lark /agent).
    agent_purpose: str = ""
    #: the sign-in hints, in the QR step
    login_hint: str = "用手机 App 扫码，并在手机上确认登录"
    login_hint_scanned: str = "已扫码，请在手机上确认登录"
    login_hint_expired: str = "二维码过期了，已换一张新的，请重新扫码"
    #: the platform's own pages and cards, besides the core's chats page and card: app → {contribution id: ui.Page}
    ui_pages: Optional[Callable[[Any], Dict[str, Any]]] = None
    #: the sidebar's usage bars (manifest contributes.usage; the hub's usage.query): (the UI, params) → {"accounts": [...]}
    #: as docs/extensions/extensions.md "Usage extensions" has it; None: the platform contributes no usage
    usage_query: Optional[Callable[[Any, dict], dict]] = None
    #: Optional platform services started after the store and change notifier are available.
    start_services: Optional[Callable[[Any], None]] = None
    #: Additional archive feeds, with independent cursors. A feed takes (app, after, available batches).
    archive_feeds: Dict[str, Callable[[Any, int, int], tuple]] = field(default_factory=dict)
    #: Knowledge item RPCs, advertised only with the manifest's items capability.
    items_list: Optional[Callable[[Any, dict], dict]] = None
    items_doc_title: Optional[Callable[[Any, dict], dict]] = None
    #: the contribution ids of the core's chats page and its card. Contribution ids are one namespace per hub, so a
    #: second platform installed beside another needs its own (Feishu keeps "chats", the id its users' layouts know)
    chats_page: str = "chats"
    chats_card: str = "chats-today"
    #: the service can edit a sent message (Backend.edit). Without it /agent sends no progress messages at all: each
    #: would be a new message in the chat, as the user
    can_edit: bool = True
    #: the user's own live message that @-mentions the user (a real @, Message.at_me) is a request like /agent, when
    #: agent_self_mention is on (on by default): no "/" in front, so the chat's own bots never take it for theirs.
    #: Feishu: yes. WeChat: no (its @ list never names the sender)
    self_mention: bool = False
    #: Groups on this platform can route explicit /agent requests into a chosen Persona session.
    agent_session_bindings: bool = False
    #: an 自动代答 (someone else's @ of the user) gets the taken mark too. WeChat: no; its mark is a message of its own
    #: in front of the whole group, while /agent (the user's own request) keeps it
    ack_auto: bool = True
    #: whether automatic replies use a full conversation by default (auto_reply_full overrides it)
    auto_reply_full: bool = False
    #: whether 自动代答 answers a bot's @ too (only when it asks something, agent.BOT_THREAD_MOST a thread a day)
    auto_reply_bots: bool = False
    #: the reasons (the link's, as the backend says them) for a link not up that only the user can mend, not the
    #: service or the network by itself: told urgently (P0) once down long enough (linkwatch.py). WeChat: not signed
    #: in in AgentWechat, another account signed in there, a message stuck there. An expired sign-in nothing tries
    #: again is such a one on every platform.
    link_needs_user: Tuple[str, ...] = ()
    #: connector methods this platform does not serve at all (a platform that offers less than the core can do):
    #: they are not in the method table, so the hub's call gets unknown_method whatever its manifest says
    methods_off: Tuple[str, ...] = ()
    #: how the AI-mark check reads a message (None: as it is). WeChat drops the "@name " a reply starts with, so a
    #: mark on the first line after it is seen, the built-in marks and the configured header alike
    mark_view: Optional[Callable[[str], str]] = None
    #: whether a chat's messages go to the knowledge base: (chat id, its stored row or None, the settings) → bool;
    #: None: every chat (Feishu). WeChat keeps groups out unless the user turns them on, and official accounts out
    #: May answer None for a chat it cannot decide on yet (WeChat: an account not yet known as a person or an
    #: official account): the core asks the backend about it (people_kinds) and asks the rule again; still undecided,
    #: the archive cursor stops before that message (a later read goes on from there), and one left undecided for
    #: ARCHIVE_UNDECIDED_HOURS is left out.
    archive_chat: Optional[Callable[[str, Optional[dict], Dict], Optional[bool]]] = None
    #: Local message history can be pruned and fetched from the service on demand.
    message_retention: bool = False
    #: the texts this platform's backend gave a blocked message (Message.blocked) before stores kept that mark: when a
    #: store gains the mark, its rows with one of these texts are marked blocked, once (later rows carry their own)
    legacy_blocked_texts: Tuple[str, ...] = ()
    #: the extensions (X-Persona-Device "extension:<id>") that may read this one's chats for their 今天 through its own
    #: HTTP (todayapi; the manifest needs runtime.http). Empty: no HTTP at all
    today_api_callers: Tuple[str, ...] = ()
    #: the platform's own read tools: app → {tool name: (schema, run(arguments) → text)} (WeChat's matewechat_media);
    #: run may answer {"text", "images"} instead, its pictures for the model (modelimages.Pictures), which go only to a
    #: hub that takes them (tool_images)
    tools: Optional[Callable[[Any], Dict[str, Any]]] = None
    #: Platform actions: app → {tool name: (schema, describe(args), do(args, key, as_asked))}.
    write_tools: Optional[Callable[[Any], Dict[str, Any]]] = None
    #: Additional things for the connector Inbox, using the same wire shape as chat items.
    inbox_extra: Optional[Callable[[Any], list]] = None
    #: the platform's read tool that fetches a message's pictures and files by its id (Feishu: matefeishu_media). The
    #: chat lines models read (the messages tool, /agent's context) name it after each message that has some; ""
    #: names nothing (WeChat writes its local paths into the text itself)
    media_tool: str = ""
    #: /agent can turn structured replies into pictures when the backend sends images but has no rich text.
    render_cards: bool = False
    #: a group's Inbox items go by topic: each topic (a thread, by its root) is an item of its own ("<chat>:<root>"),
    #: its context, done state, page and reply that topic's; what is said outside any topic stays the chat's item
    #: (its id the chat's, as before). Feishu: yes. WeChat: no (no topics; one item per chat as always)
    inbox_topics: bool = False
    #: an /agent request whose turn ended with only progress (or nothing) sent, while its conversation still has an
    #: open to-do it handed out, or the to-dos cannot be read, stays open (🤔, no last words posted as the answer) until
    #: the answer comes through the reply tool, or no such to-do is left. Feishu: yes. WeChat: no (as before)
    agent_task_wait: bool = False
    #: checks the people an /agent reply really @-s (its `at`): (app, chat id, [{"id", "name"}]) → [(user id, name)],
    #: raising with the reason when one is not that chat's member by that name. None: the reply tool takes no `at`
    #: (WeChat: as before)
    verify_at: Optional[Callable[[Any, str, list], list]] = None
    #: the channels of Persona's outbound sends this platform delivers as the user (outbound.py; the manifest declares
    #: outbound_send): the hub's channel family ("lark" for Feishu). Empty: none (WeChat)
    outbound_channels: Tuple[str, ...] = ()
    #: the status while it is still starting (reading the sign-in, connecting) says "starting" rather than "error", as
    #: larkx does since nwverse/persona-extensions#1489 (a hub that does not know "starting" shows it like an error,
    #: as before). Feishu: yes. WeChat: no (as before)
    status_starting: bool = False
    #: Inbox things carry what the user did after their newest messages as evidence (owner_response, larkx #1603): the
    #: reply itself, or a reaction the done check read. Feishu: yes. WeChat: no (as before)
    owner_response: bool = False
    #: <connector>_send and _send_dm take an `image` (a local PNG or JPEG, as the /agent reply's), shown on the card with
    #: its SHA-256 and sent only as it was there (larkx #1449). Feishu: yes. WeChat: no (as before)
    send_tool_images: bool = False
    #: archive.changes says each group's mute state (larkx #1626): a group not surely normal goes as muted, one whose
    #: state cannot be read now waits (the cursor stops before it). Feishu: yes. WeChat: no (as before)
    archive_mutes: bool = False
    #: an /agent follow-up whose conversation the user deleted in Persona (the hub refuses the send: 410
    #: conversation_deleted, or 404 for a session it no longer has; nothing was delivered) starts a new conversation
    #: for the request instead of failing, and a failure of that start is said without the hub's words. Feishu: yes.
    #: WeChat: no (the request fails with the hub's reason, as before)
    agent_restart_gone: bool = False
    #: what /agent and 自动代答 write follows Persona's tone cards (tone.py): the channel name the place is resolved
    #: under (style.resolve, scope style.read; "lark" for Feishu), and each reply's ledger row says a model wrote it
    #: and with which card. Empty: none, the prompts and the ledger rows as before (WeChat)
    tone_channel: str = ""
    #: an Inbox thing not answered yet carries its newest message's full text (last_text, at most 4000 characters) for
    #: the hub's watch rules, which otherwise match the title and the 200-character preview only (larkx #1774; a hub
    #: that does not know the field ignores it). Never a private chat's. Feishu: yes. WeChat: no (as before)
    inbox_last_text: bool = False
    #: a conversation start the hub refused with a code the protocol names (409 no_machine, machine_pending,
    #: launcher_missing …; 503 terminal_not_ready) is said in the chat with the code, the reason and what to do, in
    #: this program's own words (routing.refusal_words). Feishu: yes. WeChat: no (the hub's words, as before)
    agent_refusal_codes: bool = False
    #: /agent hands its conversation the pictures of the message the request quotes and, in a topic, of the topic's
    #: first message too, after the request's own (REQUEST_IMAGES_MOST distinct ones in all; the same chat only; one
    #: that cannot be fetched is skipped, the words go on). Feishu: yes (larkx #1993). WeChat: no (the request's own)
    agent_context_images: bool = False
    #: a follow-up (in the topic, or quoting) to an /agent request whose conversation is over (answered, failed,
    #: stopped) marks that Persona conversation unread again (POST /api/v1/sessions/{mid}/{sid}/unread-promote, scope
    #: agents.control), at best, never holding the request. Feishu: yes. WeChat: no
    agent_unread_promote: bool = False
    #: archive.changes says each message's reactions as the protocol has them ({key, count, mine}: nwverse/persona
    #: #35858) and, when the account's own reactions on an archived message change later, hands the message again
    #: with reactions_updated (the knowledge base lists the messages the user reacted to). Feishu: yes. WeChat: no
    archive_reactions: bool = False
    #: a follow-up sent into an /agent conversation whose turn is still under way says so once in the chat (BUSY_NOTE)
    #: while its 🤔 waits, as a bound session's queue does. Feishu: yes. WeChat: no (as before)
    agent_busy_notice: bool = False
    #: its messages write an inline emoji with its key ("[表情:THUMBSUP]", larkx #2003): a 「！」 followed by only such
    #: placeholders asks nothing, as "！[捂脸]" does not. Feishu: yes. WeChat: no (as before)
    inline_emotion_keys: bool = False
    #: the service's read positions (Backend.read_states, larkx 0.5.0): an Inbox item read or marked 完成 in the
    #: service's own client is settled (inbox.settle) and handed done "read" by inbox.collect, the snapshot's unread
    #: chats come from them, and the chats tool can list only the unread ones. Feishu: yes. WeChat: no (as before)
    read_states: bool = False
    #: Optional platform-level defaults/overrides for external backend capabilities (kept backward-compatible).
    has_mute: Optional[bool] = None
    read_states_enabled: Optional[bool] = None
    auto_settle_by_own_msg: bool = True
    readonly_mode: bool = False


@dataclass
class Timing:
    debounce: float = 3.0  # connector.changed: at most one per scope this often
    backoff_min: float = 1.0  # the live link's reconnect backoff
    backoff_max: float = 60.0
    stable_after: float = 60.0  # a link up this long resets the backoff
    login_wait: float = 10.0  # how long a finished sign-in waits for the link and the first catch-up
    inbox_window: float = 3 * 86400.0  # chats active this recently are collected
    inbox_most: int = 200
    catchup_chats: int = 20  # recent-chat page size and legacy service/local list sizes
    catchup_max_chats: int = 100  # recent chats to enumerate per attempt; a retry can take the next batch
    catchup_messages: int = 30  # messages per history page
    catchup_pages: int = 5  # history pages per chat in one attempt
    # history pages per chat across all attempts on one connection, the rest owed (a direct chat, and one the feed
    # says @s the account, read on as far as the connection's attempts go, the rest owed then)
    catchup_max_pages: int = 20
    catchup_budget: int = 1500  # messages read per attempt at most (excluding the initial history allowance)
    catchup_margin: float = 600.0  # include activity this far before the last live receipt or catch-up
    catchup_retry_min: float = 30.0
    catchup_retry_max: float = 300.0
    catchup_retries: int = 5  # per connection, after the first catch-up attempt
    catchup_debt_rounds: int = 3  # later catch-up rounds that may try a deferred chat
    done_check: float = 300.0  # the chats that need the user are checked this often for the service's done mark
    # the feed's top checked this often for messages the live link did not bring (0: never), where the backend's feed
    # says each chat's newest position (Backend.feed_positions: Feishu; WeChat's live link is redelivered instead)
    tail_sweep: float = 300.0
    link_alert_after: float = 600.0  # the live link not up this long (awake time) is told (linkwatch.py)…
    link_alert_stable: float = 120.0  # …and back once it stayed up this long without a break…
    link_alert_check: float = 30.0  # …looked at this often while it is not
    # a reason only the user can mend (Platform.link_needs_user) is told urgently (P0) once it lasted this long down:
    # AgentWechat restarting says "not signed in" for a few seconds, which is not one
    link_alert_user_after: float = 60.0
    # a sign-in the service refused (SignInRefused) is restored again after each of these waits, then left expired
    signin_rechecks: Tuple[float, ...] = (60.0, 300.0, 900.0, 1800.0)
    initial_messages: int = 50
    rerender_window: float = 14 * 86400.0  # a newer reading renews the chats with such messages this recent…
    rerender_chats: int = 30  # …at most this many of them…
    rerender_messages: int = 50  # …their latest messages
    prune_first: float = 600.0  # message_retention_days: the first look this long after the start…
    prune_every: float = 6 * 3600.0  # …then this often
    agent_poll: float = 4.0  # how often a running /agent's chat is read
    agent_timeout: float = 4 * 3600.0
    agent_fresh: float = 600.0  # a request older than this is not taken
    cut_off_alert_after: float = 60.0  # start held this long by what a stop left held that cannot be settled: told
    agent_keep: float = 3 * 86400.0  # runs kept this long, at most agent_keep_most of them
    agent_keep_most: int = 200
    agent_hub_wait: float = 300.0  # how long a /agent request waits for the hub to be reachable before it fails
    agent_hub_probe: float = 5.0  # meanwhile the hub is asked this often whether it answers
    agent_doubt_lookback: float = 600.0  # include sessions listed shortly before run creation
    agent_doubt_age: float = 90.0  # bus disconnect detection plus startup and transcript lag
    agent_doubt_stable: float = 30.0  # successful bus probes before trusting a negative lookup
    agent_doubt_lookup: float = 20.0  # minimum interval between fresh snapshots used as negative evidence
    agent_doubt_cleanup: float = 300.0  # keep looking for the replaced or stopped start
    agent_send_wait: float = 120.0  # time to see an uncertain or queued follow-up in the transcript
    warm_pages: bool = True  # the pages read what they show in the background right after the start
    agent_model_wait: float = 4.0  # a reply waits this long at most for the hub to list its session's model
    agent_settle: float = 8.0  # a session quiet this long after it answered: its status says whether the turn ended
    agent_cut_wait: float = 120.0  # how long Persona has to go on by itself with a turn its restart cut off
    secrets_retry: float = 2.0
    sent_retry: Tuple[float, ...] = (5.0, 30.0, 120.0)  # waits before sent.record is tried again (the hub was busy)
    channel_poll: float = 10.0  # while a question Persona put in the channel chat waits: how often the hub is asked
    channel_retry: Tuple[float, ...] = (2.0, 5.0)  # waits before a line is handed to Persona again (channel.receive)
    channel_unseen: float = 60.0  # a question never seen waiting this long after it was sent is no longer followed
    channel_resolve: float = 600.0  # how long the channel chat named by its name is trusted before it is checked again
    avatar_ttl: float = 86400.0  # a chat's picture (has_avatars) is asked of the service again when it is this old…
    avatar_retry: float = 3600.0  # …or this long after asking failed…
    avatar_batch: int = 30  # …at most this many chats per round, in the background (an Inbox read never waits for it)
    mute_ttl: float = 3600.0  # a group's mute state (has_mute) is asked of the service again when it is this old…
    mute_retry: float = 600.0  # …and never sooner than this after it was asked (a failed read is "unknown" till mute_ttl)…
    read_retry: float = 300.0  # inbox_read_reply: whether the user read a line is asked again no sooner than this
    agent_task_wait_most: float = 86400.0  # a request waiting on its to-dos (agent_task_wait) times out this late…
    agent_task_recheck: float = 60.0  # …and asks the hub about them at most this often
    mute_batch: int = 10  # …at most this many groups per round, in the background (an Inbox read never waits for it)
    # A request whose turn ended while a card it raised waits for the owner (Persona's approval cards stay 24 h after
    # the tool call gave up waiting, then say they expired) waits this long for the turn after the card's outcome…
    agent_approval_wait: float = 25 * 3600.0
    agent_hold_poll: float = 30.0  # …and its conversation is read this often meanwhile
    extra: Dict[str, float] = field(default_factory=dict)
