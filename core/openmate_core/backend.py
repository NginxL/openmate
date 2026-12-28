"""The platform interface: what a chat service adapter (Feishu through LarkAgentX, later WeChat, DingTalk) implements.

The core owns everything above it: the store, the inbox, threads, the archive, sends with their journal, the link's
reconnect policy, /agent. An adapter only talks to its service, and is called from several threads at once (the link
thread runs listen; sends, history and media come from request threads), so it must be thread-safe.

Errors an adapter raises are BackendError (or a subclass) with a Chinese sentence for people: never a token, a cookie,
a phone number or a message body, since status and logs show it.
"""

from __future__ import annotations

import abc
from contextlib import nullcontext
import threading
from dataclasses import dataclass, field
from typing import Callable, ContextManager, Dict, List, Optional, Tuple


# ---- data ----


@dataclass
class Media:
    """A picture, file, sticker, video or voice message in a message. ref names the bytes for media(): it must never
    change meaning (the hub keeps what a ref fetched for good)."""

    kind: str  # image | sticker | video | voice | file
    ref: str = ""
    mime: str = ""
    name: str = ""
    size: int = 0
    width: int = 0
    height: int = 0

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v not in ("", 0, None)}


@dataclass
class Message:
    """One chat message, normalized.

    position is the message's place in its chat: an integer that grows with time, so history(before_position) can page
    back. root_id is the thread (topic) root the message is in ("" outside a thread); parent_id is the message it quotes
    or replies to. mine: sent by the signed-in account. at_me: it @-mentions the signed-in account (an @all alone is
    at_all, not at_me). type is upper case: TEXT, POST, IMAGE, FILE, STICKER, AUDIO, VIDEO, CARD, SYSTEM…
    placement: where a group message shows, as the service says it when it is read: "thread" (only in the thread on
    root_id), "thread_chat" (in that thread and also in the chat's main stream), "chat" (in the main stream, quoting
    or not); "" when the backend cannot tell (a direct chat, a thread-first group). A /agent reply goes back there.
    same_as: the message this one is a copy of (Feishu's copy in the main stream of a thread reply also sent there):
    a copy is never a command or a question to answer, its original is. Neither is stored: only a live read hands them on (the core's rows of new
    messages carry them).
    text_after_mentions: the text after the @-mentions it starts with, cut where the service's own @ elements end
    (an "@Jane Doe" with a space in the name, or one right before the words; the whole text when it starts with
    none); None when the backend cannot tell (the core then cuts at spaces). edited: this reading is of an edited
    message (True), surely not (False), or the backend could not tell (None: never a new @自己 request). Live-only
    too, like placement.
    """

    id: str
    chat_id: str
    position: int
    sender_id: str = ""
    sender_name: str = ""
    mine: bool = False
    type: str = "TEXT"
    text: str = ""
    at: float = 0.0  # epoch seconds
    root_id: str = ""
    thread_id: str = ""
    parent_id: str = ""
    at_me: bool = False
    at_all: bool = False
    media: List[Media] = field(default_factory=list)
    blocked: bool = False
    placement: str = ""
    same_as: str = ""
    text_after_mentions: Optional[str] = None
    quote_part: str = ""  # the words of the quoted message (parent_id) its sender picked out, when only some; live-only
    edited: Optional[bool] = False
    #: the message as safe Markdown, for the thread page only ("" when it has no formatting: the page shows text).
    #: Commands, @s, the archive, quotes and models read text, as always. Stored.
    markdown: str = ""
    #: a rich text's (a POST's) title, which text starts with on a line of its own: /agent reads the request after it.
    #: Live-only, like placement
    title: str = ""
    #: its first words (after its leading @s; a POST's after its title) are in a quote block the sender put in (Feishu's
    #: rich text): what they quoted, never a 「！」 request of their own. Live-only, like placement
    starts_quoted: bool = False
    #: …or in a code block: a command's example, never one of theirs (Feishu's rich text). Live-only, like placement
    starts_code: bool = False
    #: …and whether it holds a code block anywhere, an empty one too ("！停" with one is no stop). Live-only
    has_code: bool = False
    #: User IDs from the service's real @ elements, for live handling only.
    mention_ids: List[str] = field(default_factory=list)
    #: this reading says less than one before may have (a card read without its body, Feishu 2026-12-03): a text the
    #: store has already stays; a message new to the store is kept with this one. Not stored.
    keep_text: bool = False
    #: this reading could not decode the message's body (the adapter got its content undecoded): 自动代答 never answers
    #: it (a TEXT or POST reads as empty then, another kind as its placeholder). Not stored.
    unreadable: bool = False
    #: position within a thread when provided separately from main-stream position (external backends). Not stored in messages.
    thread_position: Optional[int] = None
    #: independent security state: normal | recalled | recalled_retained | dlp_blocked | decrypt_failed | ephemeral | restricted | deleted
    security_state: str = "normal"
    #: optional origin hint for strict_origin ingestion (live_new | history_backfill | edit_update | agent_echo | messaging_manual | local_placeholder | sync_copy)
    origin_hint: str = ""
    #: optional client correlation id from the service for echo matching
    client_id: str = ""
    #: local placeholder message (e.g. local:*) that must never be stored as an official message
    is_local_placeholder: bool = False
    #: True when delivering an in-place reprojection / media-text enrichment that must never change archive seq
    in_place_projection: bool = False
    #: Optional platform-specific safe notice text for tombstone states (e.g. WeChat "[撤回了一条消息]")
    tombstone_notice: str = ""
    #: Optional monotonic source projection version (e.g. WeChat local row_version) to reject out-of-order stale updates
    projection_version: int = 0


@dataclass
class Chat:
    """A conversation: kind dm (one person) or group. peer_id is a dm's other person; topic marks a thread-first group."""

    id: str
    kind: str
    name: str = ""
    peer_id: str = ""
    topic: bool = False
    members: int = 0
    muted: bool = False
    #: whether muted is authoritatively known (False -> fail-closed for ordinary group archiving)
    muted_known: bool = True
    #: latest message id preview from the conversation list when provided
    last_message_id: str = ""
    #: the chat's picture for Persona's Inbox (InboxThing.avatar, #10923): an https address that always names the same
    #: bytes (a changed picture gets a new one), the other person's in a dm, the group's own in a group. "" when the
    #: service says there is none, None when this Chat does not say (a backend without has_avatars, a list's row)
    avatar: Optional[str] = None
    #: the chat's id on the service's open platform when the service says it (Feishu's "oc_…" openChatId): how Persona's
    #: outbound sends name a chat (outbound.prepare's target). "" when not known; a backend without one never sets it
    open_id: str = ""
    #: Last activity in the recent-chat feed, in Unix seconds. None when the service cannot say.
    last_active_at: Optional[float] = None
    #: The recent-chat feed indicates a mention of the account.
    at_me: bool = False
    #: the position of the chat's newest message, as the recent-chat feed says it (Backend.feed_positions); None when
    #: it does not. The tail sweep reads a chat whose newest message the store does not have yet
    last_position: Optional[int] = None
    #: whether the chat stays inside the account's organisation, as the service marks it: "internal", "external" (an
    #: external contact's chat, an external or cross-organisation group), "" when the record did not say
    reach: str = ""
    #: the account's read position in the chat (Feishu's readPosition: the main stream read up to this position), as
    #: the recent-chat feed says it (Backend.read_states); None when it does not
    read_position: Optional[int] = None
    #: whether the conversation is explicitly marked unread in the service (vetoes remote read-position settling)
    marked_unread: bool = False
    #: whether read_position was explicitly verified as remote (not polluted by local optimistic read advancement)
    remote_read_verified: bool = False


@dataclass
class DocMention:
    """Someone @-mentioned the user in a document's comment (a doc, a wiki page, a sheet…): once per notice id."""

    id: str
    doc_url: str
    doc_title: str = ""
    comment_id: str = ""
    from_id: str = ""
    from_name: str = ""
    text: str = ""
    kind: str = "mention"  # mention | comment | reply
    at: float = 0.0


@dataclass
class Person:
    """A search hit: kind user (id is a user id) or group (id is a chat id)."""

    kind: str
    id: str
    name: str
    detail: str = ""


@dataclass
class Account:
    """Who is signed in."""

    id: str
    name: str


@dataclass
class LoginQR:
    """A sign-in QR code: url is what the code contains (the hub draws it); state is the adapter's own handle for
    login_poll / login_finish (kept in memory only, never shown)."""

    url: str
    state: str


@dataclass
class LoginDone:
    """A finished sign-in: credentials is a JSON-serialisable dict the core seals in the hub's connector secrets
    (secrets.save) and hands back to restore() on the next start. It never goes to a file or a log."""

    credentials: Dict
    account: Account
    proof: Optional["IdentityProof"] = None
    take: Optional[Callable[[], Account]] = None
    drop: Optional[Callable[[], None]] = None


@dataclass(frozen=True)
class IdentityProof:
    """Authoritative account identity proof returned by an external backend before restore, takeover, or subscribe."""

    user_id: str
    tenant_id: str = ""
    account_slot: str = ""
    session_user_id: str = ""
    bootstrapped: bool = False
    display_name: str = ""


@dataclass(frozen=True)
class IngestResult:
    """Confirmed persistence outcome from ConnectorApp.ingest_checked; watermarks advance only after this succeeds."""

    stored_count: int
    new_rows: List[dict]
    max_main_pos: int = 0
    max_thread_pos: int = 0
    accepted: bool = True


class RestoreReady:
    """A restore asked of the service and not taken yet (Backend.prepare_restore). account: whose sign-in it found.
    take() makes it the adapter's session (and hands over any credentials the restore renewed), and returns the
    account; it may raise BackendError when the session moved on meanwhile (a sign-in or a logout here). drop() lets
    it go: nothing of it is kept. The core calls one of them, once."""

    def __init__(self, account: Account, take: Optional[Callable[[], Account]] = None,
                 drop: Optional[Callable[[], None]] = None, proof: Optional[IdentityProof] = None):
        self.account = account
        self._take = take
        self._drop = drop
        self.proof = proof

    def take(self) -> Account:
        return self._take() if self._take is not None else self.account

    def drop(self) -> None:
        if self._drop is not None:
            self._drop()


@dataclass
class RecentChatsPage:
    chats: List[Chat]
    cursor: Optional[str]
    card_types: Dict[str, int]  # counts before filtering the feed's cards down to chats


# ---- errors ----


class BackendError(Exception):
    """Something the service or the adapter could not do. kind says what for the core:

    expired      the sign-in is no longer valid (raise CredentialsExpired)
    unreachable  the service cannot be reached now (the core retries with a backoff)
    proxy        the proxy cannot be used as configured (for example SOCKS without python-socks)
    config       the adapter is not set up (a missing path, an unsupported setting)
    too_large    media() would return more than max_bytes
    not_found    no such chat, user or media
    unsupported  media() got this file, and it is not what it should be (an encrypted picture): asking again won't help
    rejected     the service refused a request (raise SendRejected for a send that surely did not go out)
    unknown      anything else
    """

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.message = message
        self.kind = kind


class CredentialsExpired(BackendError):
    def __init__(self, message: str = "飞书登录已失效，需要重新扫码登录"):
        super().__init__(message, "expired")


class SignInRefused(CredentialsExpired):
    """The service refused the sign-in's ticket several times in a row. Most likely gone for good, but a refusal can
    also be the service's passing trouble: the core shows it as expired and, a few times and later on
    (Timing.signin_rechecks), restores the saved sign-in again, only ever as the same account. Every other
    CredentialsExpired (nothing saved, another region, signed out here) is final: nothing tries it again."""


class SendRejected(BackendError):
    """A send that certainly did not go out (refused before anything was transmitted, or refused by the service). Any
    other exception from send() is taken as "it may have gone out", and the core will never send it again.
    unsent: it was refused by a check of ours made before the write was handed over at all (the service could not be
    asked something first, say): whatever status it carries, trying again cannot do it twice."""

    unsent = False
    transient = True  # …and what it failed with may pass (unsent only): False for a refusal, which would only come again

    def __init__(self, message: str, status: int = 0, *, code: str = "", unsent: bool = False):
        super().__init__(message, "rejected")
        self.unsent = bool(unsent)
        self.status = status  # the service's HTTP status when it refused (0: none), for the log
        self.code = str(code or "")


class UncertainWriteError(BackendError):
    """A write whose outcome is unknown (timeout, disconnect, 5xx, empty or local:* message id).
    The core records the journal part as uncertain and NEVER retries or falls back to another write."""

    def __init__(self, message: str, *, status: int = 0, code: str = ""):
        super().__init__(message, "uncertain")
        self.status = int(status or 0)
        self.code = str(code or "")


# ---- the interface ----

OnMessage = Callable[[Message], None]
OnLink = Callable[[str, str], None]  # (state, reason): state is up | down | expired
OnRecalled = Callable[[str, str], None]  # (chat id, message id)


class Backend(abc.ABC):
    """A chat service adapter.

    The core calls, in this order: login_start / login_poll / login_finish when the user signs in, or restore with the
    saved credentials at start; then listen in its own thread, again after each return (with a backoff it owns:
    exponential, reset once a link stayed up for a minute); everything else from other threads at any time.
    """

    #: Set by the core as soon as it has read them (and again whenever they change; None once signed out): the
    #: saved credentials restore() will get. An adapter whose account must not change in place checks a sign-in
    #: against them even before a restore ran.
    saved_credentials: Optional[Dict] = None
    #: Set by the core too: the account its own store belongs to ("" before any sign-in), the same check's other half
    core_account: str = ""
    #: This adapter can identify recalled request messages.
    reports_recalls: bool = False
    #: Set by the core before anything else is called: the manifest's secrets the user set (name → value), such as a
    #: token for a service the adapter connects to. Never logged or written anywhere.
    secrets: Dict[str, str] = {}
    #: Set by the core: call it with new credentials when the service rotated them (a refreshed session), so the core
    #: seals them in the hub. Never write credentials anywhere yourself.
    on_credentials: Optional[Callable[[Dict], None]] = None
    #: Set by the core too: seal these credentials now and say whether it worked (True) — one at a time, in the order
    #: called. For a service that must not use rotated credentials before they are stored (WeChat); on_credentials
    #: stays the fire-and-forget form.
    on_credentials_sync: Optional[Callable[[Dict], bool]] = None
    #: Set by the core: hand it messages to keep as history (from the listener's or a sender's thread): caught up
    #: after a reconnect, or the account's own sends the service never echoes back. Never acted on (/agent, 代答).
    on_history: Optional[Callable[[List["Message"]], None]] = None
    #: Set by the core too: the same, saying whose they are (an account id): dropped when another account is signed
    #: in by the time they are kept (an adapter that hands history over from another thread uses it)
    on_history_for: Optional[Callable[[List["Message"], str], None]] = None
    #: Set by the core: checked history persistence that raises on DB failure instead of swallowing exceptions.
    on_history_checked: Optional[Callable[..., "IngestResult"]] = None
    #: Set by the core: in-place reprojection / media enrichment update that preserves archive seq, handled, and tombstones.
    on_projection_update: Optional[Callable[..., None]] = None
    #: Set by the core: trigger a full three-chain reconcile when an external event stream signals resync_required.
    on_resync_required: Optional[Callable[[str], None]] = None
    #: Stable backend namespace identifier (e.g. "larkagentx", "external") for credential vaulting and sync watermarks.
    backend_id: str = "default"
    #: True when the backend must never auto-wipe local data on an account mismatch (external backends).
    forbids_account_switch: bool = False
    #: True when logout must isolate credentials inside a v2 per-backend vault (e.g. Feishu external vs legacy).
    isolated_credentials: bool = False
    #: True when the backend keeps an isolated read-only recalled-message archive queryable via recalled_messages().
    supports_recalled_archive: bool = False
    #: True when all remote write operations are disabled (e.g. Phase 2A read-only external backend).
    readonly_mode: bool = False
    #: Explicit override for platform.read_states (None keeps legacy platform behavior; False disables auto-settle).
    read_states_enabled: Optional[bool] = None
    #: Whether own main-stream messages automatically advance stored read_states during ingest.
    auto_settle_by_own_msg: bool = True
    #: Four-dimension graded settle switches (None preserves legacy backend behavior 100%).
    #: Dimension 1: settle Inbox by explicitly verified remote read position (never local optimistic pollution).
    settle_remote_read: Optional[bool] = None
    #: Dimension 2: settle Inbox by own reply (strict_origin restricts to live_new / messaging_manual, never agent_echo).
    settle_own_reply: Optional[bool] = None
    #: Dimension 3: settle Inbox / needs by explicitly verified done mark with reliable timestamp boundary.
    settle_done_mark: Optional[bool] = None
    #: Dimension 4: settle needs / owner_response by own reaction (requires precise reaction timestamp when strict).
    settle_own_reaction: Optional[bool] = None
    #: When True, my_reactions() entries without an explicit positive timestamp (>0) NEVER settle needs automatically.
    require_reaction_timestamp: bool = False
    #: Fail closed on group archiving when mute state is unavailable or muted_known is False.
    archive_mute_fail_closed: bool = False
    #: Enforce persistent message_origins and irreversible recall tombstones; a history row turns live only for the
    #: first live delivery of a message just sent (Store.add_messages, claim_fresh).
    strict_origin: bool = False
    #: When True, message_gone() returning None pauses automatic replies instead of proceeding as not recalled.
    strict_recall_check: bool = False
    #: When True, core schedules the unified three-chain reconcile (main stream, active threads, state audit).
    reconcile_provider: bool = False
    #: False when this backend has no real-time document comment event source and must disable doc auto-reply.
    doc_auto_reply_supported: bool = True
    #: True when send() / create_chat() accept client_id, expected_user, and expected_tenant keyword arguments.
    supports_client_id: bool = False
    #: Set by the core: call it with {user_id: "bot" | "user"} when the backend learns what someone is after it
    #: answered people_kinds (WeChat finds an official account with a person-like id later): the core keeps what it
    #: was told before for good, so this is how it changes (from any thread; it returns at once).
    on_people_kinds: Optional[Callable[[Dict[str, str]], None]] = None
    #: Set by the core: call it with a chat's id when the account left or deleted it (a group quit on the phone): the
    #: core takes it out of its lists and unmarks it for 自动代答; a newer message brings it back (any thread). An
    #: adapter may add account=<the account id it heard it for>: dropped once another account is signed in.
    on_chat_gone: Optional[Callable[..., None]] = None

    #: Set by the core: call it with a DocMention when the live link hears the user was @-mentioned in a document's
    #: comment (from the listener's own thread; it returns at once). account=<the link's account id> as for
    #: on_chat_gone.
    on_doc_mention: Optional[Callable[..., None]] = None

    #: Set by the core: call it with {chat_id: when (unix seconds, 0 when unknown)} when the live link hears the user
    #: marked chats done in the service's own client (Feishu's 完成), from the listener's own thread (it returns at
    #: once). The core takes it as a hint and asks chat_done_states about those chats. For a backend with done_marks.
    on_chats_done: Optional[Callable[[Dict[str, float]], None]] = None
    #: Set by the core: call it with the ids of messages the live link hears the account put a reaction on (from the
    #: listener's own thread; it returns at once). The core takes it as a hint and asks my_reactions. With done_marks.
    on_reacted: Optional[Callable[[List[str]], None]] = None
    #: Set by the core: call it with the ids of messages whose reactions of the account's changed (one put or taken
    #: back), as the live link hears it (from the listener's own thread; it returns at once). The core reads their
    #: reactions again (reaction_counts) for the archive (Platform.archive_reactions). A backend with reaction_counts.
    on_own_reactions: Optional[Callable[[List[str]], None]] = None
    #: The service has a per-chat done mark (Feishu's 完成: the chat leaves the message list until a new message): the
    #: core asks chat_done_states about the chats that need the user and counts the marked ones as 处理完.
    done_marks: bool = False
    #: A live message on_message raised for comes again from the backend itself (WeChat: its cursor stays before it).
    #: False (Feishu: acked as it came): the core keeps its chat's place and reads it again as history, later.
    live_redelivered: bool = False
    #: Types a message of which an older reading may have stored with no text at all (Feishu: a text that is only a
    #: link). When render_version changes, the core reads those messages again where they are (not only the newest).
    rerender_empty: Tuple[str, ...] = ()
    #: A reply in a group's thread quotes the thread's first message, whichever message of it was picked (Feishu: the
    #: send carries only the root). The confirm card says so, so it shows what the message will really quote.
    thread_reply_quotes_root: bool = False

    #: The version of how this backend reads messages into text. When it is newer than the one a store was filled
    #: with, the core reads the recent chats with a message of `rerender_types` once more (a stored message's text
    #: is renewed when it reads otherwise now).
    render_version: str = "1"
    rerender_types: Tuple[str, ...] = ()

    # sign-in

    @abc.abstractmethod
    def login_start(self) -> LoginQR:
        """Start a QR sign-in. Fast (one request)."""

    @abc.abstractmethod
    def login_poll(self, state: str) -> str:
        """Where the QR sign-in stands, without blocking for long: waiting | scanned | expired | confirmed."""

    @abc.abstractmethod
    def login_finish(self, state: str) -> LoginDone:
        """After login_poll said confirmed: complete it, leave the adapter signed in, return the credentials."""

    #: True for an adapter whose sign-in has nothing to scan (login_direct answers): it takes the account signed in
    #: where it connects, so the core reads an unread saved sign-in before it
    signs_in_elsewhere: bool = False

    def login_direct(self) -> Optional[LoginDone]:
        """A sign-in with nothing to scan, for an adapter whose account is signed in where it connects (WeChat through
        AgentWechat): its LoginDone, as login_finish's. None (the default): sign in with login_start's QR.
        BackendError: it cannot sign in now (its message is shown to the user)."""
        return None

    def prepare_login_direct(self) -> Optional[LoginDone]:
        """Two-phase direct login: probe remote identity without marking ready or taking over slots/writes.
        Core verifies identity/slot locks and then invokes LoginDone.take(), or LoginDone.drop() on refusal."""
        return self.login_direct()

    @abc.abstractmethod
    def restore(self, credentials: Dict) -> Account:
        """Sign in again with saved credentials (no QR). Raise CredentialsExpired when they no longer work."""

    def prepare_restore(self, credentials: Dict) -> RestoreReady:
        """restore in two steps: the service asked now (the same errors as restore), nothing kept yet: no session
        taken, no renewed credentials handed over; then RestoreReady.take() once the core has checked whose it is and
        that it is still wanted, or drop(). An adapter whose restore takes a session another account's could be
        mistaken for overrides it (Feishu). The default restores at once: take() returns that account, drop() leaves
        it as it is."""
        return RestoreReady(self.restore(credentials))

    def logout(self) -> None:
        """Forget the session (the core deletes the saved credentials itself)."""

    # the live link

    @abc.abstractmethod
    def listen(self, on_message: OnMessage, on_link: OnLink, stop: threading.Event) -> None:
        """Run one live connection: call on_link("up", "") once it is really up (connected and receiving, not merely
        dialling), on_message for every new message (the account's own included), and return when the connection
        ends or stop is set. on_message raises when the core could not take the message (it is not stored): do not
        count it delivered (no ack that loses it, no cursor past it); deliver it again, or let a history read bring
        it. Raise CredentialsExpired when the service says the sign-in is gone, BackendError("…", "proxy") when the
        proxy cannot work, BackendError("…", "unreachable") for a connection that failed."""

    def listen_with_recall(self, on_message: OnMessage, on_link: OnLink, stop: threading.Event,
                           on_recalled: OnRecalled) -> None:
        """Like listen, with an optional recall callback bound to this connection's account generation."""
        self.listen(on_message, on_link, stop)

    # reads

    def message_gone(self, chat_id: str, message_id: str) -> Optional[bool]:
        """Whether the service says the message was recalled. None when it cannot tell."""
        return None

    def quoted_message(self, chat_id: str, message_id: str) -> Optional[Message]:
        """Read a quoted message that is outside the cached group history, if available."""
        return None

    @abc.abstractmethod
    def history(self, chat_id: str, before_position: Optional[int] = None, limit: int = 50) -> List[Message]:
        """Up to limit messages of chat before before_position (the newest when None), oldest first."""

    def thread_history(self, chat_id: str, root_id: str, limit: int = 50) -> Optional[List[Message]]:
        """Up to limit of the newest messages in the thread whose root is root_id (its replies, oldest first), read
        from the service: a reply no push brought (a thread of an ordinary group). None when this service cannot."""
        return None

    def topic_cards(self, chat_id: str, root_id: str, before: float, exclude_id: str = "",
                    limit: int = 8) -> Optional[List[Message]]:
        """The card messages of the thread whose root is root_id (the root too, when it is one), sent no later than
        before (exclude_id left out), read from the service with their visible text just now: the root first, then the
        newest, at most limit, oldest first. For one request's context only, never stored. None when this service
        cannot."""
        return None

    @abc.abstractmethod
    def recent_chats(self, limit: int) -> List[Chat]:
        """The account's most recently active conversations, newest first (the initial history; the catch-up after
        each reconnect). BackendError when the service could not say: an empty list means there are none."""

    def recent_chats_page(self, limit: int, cursor: Optional[str] = None) -> Optional[RecentChatsPage]:
        """A page of the recent chat feed, newest first, or None when unsupported. Adapters with non-chat cards
        can provide their counts so callers can distinguish an empty feed page from one with only non-chat cards.
        A backend whose feed says each chat's newest position (Chat.last_position) sets feed_positions = True: the
        core then sweeps the feed's top for messages the live link did not bring (Timing.tail_sweep)."""
        return None

    @abc.abstractmethod
    def search(self, query: str, limit: int = 20) -> List[Person]:
        """People and groups matching query."""

    @abc.abstractmethod
    def chat_info(self, chat_id: str) -> Chat:
        """One conversation's kind and name."""

    @abc.abstractmethod
    def user_name(self, user_id: str, chat_id: Optional[str] = None) -> str:
        """A person's display name ("" when unknown); chat_id when the name is per chat (an alias in a group)."""

    def chat_done_states(self, chat_ids: List[str]) -> Dict[str, Optional[float]]:
        """Where these chats stand in the service's own client now, for those it answered about: when the chat last
        changed there (unix seconds, 0 when unknown) for one the user marked done and no new message reopened, None
        for one that is not done. A chat it could not ask about is left out; BackendError when it could ask about
        none (CredentialsExpired when the sign-in is gone). A backend with done_marks."""
        return {}

    def my_reactions(self, message_ids: List[str], ignore: Tuple[str, ...] = ()) -> Dict[str, float]:
        """Of these messages, the ones the account has a reaction on now (a DONE, a 👍 …: an answer without words),
        reactions of the types in ignore not counted (the /agent's own 🤔 and ❌ say nothing was answered):
        {message_id: when (unix seconds, 0 when unknown)}. BackendError when it could ask about none. With
        done_marks; the core counts the need that message made as 处理完, as a reply would. The answer may carry
        `types` ({message_id: the type of the account's newest reaction there}): handed to the Inbox as the owner's
        response (owner_response)."""
        return {}

    #: chat_read_states answers, and the recent-chat feed says each chat's read position (Chat.read_position): the
    #: Inbox settles what was read in the service's own client (inbox.settle) and the snapshot says what is unread
    read_states: bool = False

    def chat_read_states(self, chat_ids: List[str]) -> Dict[str, dict]:
        """Where the account stands in these chats now, read-only: {chat id: {"read_position": int, "last_position":
        int, "done": bool, "unreadable": bool}} for those the service answered about (a key it could not tell left
        out; "unreadable": the account can no longer read the chat: left, dissolved). BackendError when it could ask
        about none. A backend with read_states."""
        return {}

    def search_messages(self, query: str = "", *, chat: str = "", sender: str = "", at_user: str = "",
                        since: float = 0, until: float = 0, cursor: str = "", limit: int = 20,
                        all_history: bool = False) -> Optional[dict]:
        """The service's own search over every chat's messages, read-only: {"hits": [{"id", "chat", "chat_name",
        "sender", "sender_name", "position", "at", "text"}], "next": cursor for the next page or "", "more": bool}.
        None when this service has no such search; BackendError when it did not answer."""
        return None

    def search_docs(self, query: str = "", *, cursor: str = "", limit: int = 20) -> Optional[dict]:
        """The service's own search over the account's cloud documents and wiki pages, read-only: {"hits": [{"token",
        "kind", "doc_type", "title", "url", "owner_id", "owner_name", "edit_user_name", "space_name", "update_at",
        "last_open_at", "snippet"}], "next", "more"}. None when this service has none; BackendError when it did not
        answer."""
        return None

    def message_read_state(self, chat_id: str, message_id: str) -> Optional[dict]:
        """Who has read one message, read-only: {"read_count", "unread_count", "read_user_ids", "unread_user_ids"}.
        None when this service cannot tell; BackendError when it did not answer."""
        return None

    def my_reads(self, message_ids: List[str]) -> Dict[str, bool]:
        """Whether the account has read each of these messages, as the service says now: {message_id: True | False},
        one it cannot tell about left out. BackendError when it could ask about none. Only a backend that overrides it
        (the core asks for the Inbox's read-then-replied evidence, inbox_read_reply, only then)."""
        return {}

    def reaction_counts(self, message_ids: List[str]) -> Dict[str, List[dict]]:
        """Each message's reactions now: {message_id: [{"key": the service's emoji key, "count": how many put it,
        "mine": whether the account is one of them}]}, [] for one without any; one it could not ask about left out.
        Never who else put one. BackendError when it could ask about none."""
        raise BackendError("这个平台读不了表情回应", "unsupported")

    def mark_read(self, chat_id: str, message_id: str, position: int) -> bool:
        """Mark the chat read up to this message (at position), as the account: the other people may see it. True
        when the service then says it is read, False when it answered and does not; BackendError when it refused or
        did not answer. Only a confirmed action asks for it: reading, history and the live link never do."""
        raise BackendError("这个平台不支持标为已读", "unsupported")

    def doc_text(self, doc_url: str, most: int) -> str:
        """A document's text (read as the user), at most `most` characters; "" when it can't be read. For a guest
        conversation answering its comment, which can't read anything itself."""
        return ""

    def doc_writer_name(self, fresh: bool = False) -> str:
        """The display name of the account doc_text / reply_doc_comment act as ("" when unknown): a 文档代答 goes out
        only when it is the signed-in account's own. fresh: asked now, not from a cache (right before a write)."""
        return ""

    def reply_doc_comment(self, doc_url: str, comment_id: str, text: str) -> str:
        """Reply to a document's comment as the user; the reply's id. BackendError when it can't (no such comment, a
        solved one, no rights)."""
        raise BackendError("这个平台不支持回复文档评论", "unsupported")

    def react(self, chat_id: str, message_id: str, reaction: str) -> None:
        """Put a reaction (the service's emoji key, e.g. THINKING) on a message, as the account. BackendError when
        the service has none or refused it. The core uses it to say a /agent request was taken."""
        raise BackendError("这个平台不支持表情回应", "unsupported")

    def unreact(self, chat_id: str, message_id: str, reaction: str) -> None:
        """Take back a reaction the account put (react). BackendError when the service has none or refused it. The
        core swaps the /agent request's 🤔 for how it ended."""
        raise BackendError("这个平台不支持撤回表情回应", "unsupported")

    def edit(self, chat_id: str, message_id: str, text: str) -> None:
        """Replace the text of a message the account sent (send). BackendError when the service has no editing or
        refused it (too old, not the account's). The core edits a /agent run's progress message in place."""
        raise BackendError("这个平台不支持编辑消息", "unsupported")

    #: Whether recall works: the 渠道 takes back a question it put in the chat once it was answered elsewhere
    can_recall: bool = False

    def recall(self, chat_id: str, message_id: str) -> None:
        """Take back (recall) a message the account sent (send), for everyone in the chat. BackendError when the
        service has none or refused it (too old, not the account's)."""
        raise BackendError("这个平台不支持撤回消息", "unsupported")

    def people_kinds(self, user_ids: List[str]) -> Dict[str, str]:
        """Which of these are programs ("bot": bots and AI assistants) and which people ("user"), for those the service
        can tell; {} when it cannot. Read-only; the core asks in the background, at most 50 at a time."""
        return {}

    def group_candidates(self, limit: int) -> List[Chat]:
        """Every group the account is in that the service can list (for the 自动代答 switches), the newest first; []
        when it cannot. Quick and offline: the adapter's own cache, kept fresh in the background (a group made or
        joined shows up there), since the page calls it while it draws."""
        return []

    @abc.abstractmethod
    def media(self, ref: str, max_bytes: int) -> Tuple[str, bytes]:
        """(mime, bytes) of a media ref; BackendError(kind="too_large") when it is bigger than max_bytes."""

    # writes (the core calls them only after the user agreed: a confirmed action, an inbox Send, a /agent reply)

    @abc.abstractmethod
    def send(self, chat_id: str, text: str, reply_to: Optional[str] = None, root: Optional[str] = None,
             to_chat: bool = False) -> str:
        """Send text as the account and return the new message's id. reply_to: the message it answers (quoted);
        root: the thread to post in (reply_to == root with no thread yet: open a thread on that message). to_chat:
        into root's thread and also into the chat's main stream, quoting reply_to (the core passes it only when true,
        and only for a message the backend read as "thread_chat"). A backend with can_mention also takes mentions
        [(user id, name, offset)]: real @s of those people, each "@name" at offset in text (textutil.mention_spans;
        the core passes it only when there are some). A backend with can_format also takes rich=True (passed only
        then): the text is in the Markdown subset (markup), sent formatted. Raise SendRejected only when it surely did
        not go out."""

    #: Whether send takes mentions (real @s that tell those people); the send tool offers them only then
    can_mention: bool = False

    #: Whether send takes rich=True: the text is in the Markdown subset (markup) and goes formatted (the send tools
    #: say the subset, and pass rich only for a text that uses it, only then)
    can_format: bool = False

    #: Whether `code` in a block with an @ shows as code in a formatted text (False: as written, its backticks shown; the
    #: send card says so)
    formats_code_beside_at: bool = False

    def formatted_words(self, text: str, mentions: list) -> str:
        """A formatted text (rich=True, its mentions as send's) as the backend will read its own message back: what
        its echo is known by. Only asked where can_format; "" leaves the text as written."""
        return ""

    #: Whether chats may be thread-first (Chat.topic: every message opens a topic or replies in one); the send card
    #: asks chat_info only then
    topic_groups: bool = False

    @abc.abstractmethod
    def create_chat(self, user_id: str) -> str:
        """The direct chat with a person (created when there is none yet, without sending anything); its chat id."""

    #: Whether chat_info's Chat says the chat's picture (Chat.avatar): the core then asks it for the chats in the Inbox
    #: that have none yet, or whose picture is a day old
    has_avatars: bool = False

    #: Whether chat_mute works: the service says whether the account muted a chat (Feishu's 消息免打扰). The core then
    #: asks it about the groups in the Inbox now and then (in the background): a muted group's messages that do not @
    #: the user stay out of the Inbox (still archived); a group it could not tell about stays as before
    has_mute: bool = False

    def chat_mute(self, chat_id: str) -> Optional[bool]:
        """Whether the account muted this chat in the service's own client: True muted, False surely not, None when
        the service did not say (or said both). BackendError when it could not be asked. With has_mute."""
        return None

    #: Whether send_image works now (an /agent reply may carry a picture then; the tool offers it only then)
    can_send_images: bool = False

    #: Whether send_image also takes reply_to, root and to_chat (the place send gives a text with them: a thread, a
    #: quote, a thread and the chat); the core passes them only then
    image_threads: bool = False
    #: False when send() cannot also show a thread's reply in the main stream (to_chat): /agent then replies in the
    #: thread alone, instead of having its whole answer refused.
    thread_to_chat: bool = True

    def send_image(self, chat_id: str, path: str) -> str:
        """Send the picture at path (a PNG or JPEG of at most 10 MB the core checked and copied into the extension's
        data) into chat_id as the account; the new message's id. Raise SendRejected only when it surely did not go
        out; BackendError for an unknown outcome (never sent again). A backend with image_threads also takes
        reply_to and root, as send does."""
        raise BackendError("这个平台不支持发图片", "unsupported")

    def verify_identity(self, *, for_write: bool = False) -> Optional[IdentityProof]:
        """Verify the remote identity against the locally bound account tuple. None when not supported."""
        return None

    def reads_only(self) -> ContextManager[None]:
        """Context manager ensuring only read-scoped access is used inside the block."""
        return nullcontext()

    def history_page(self, chat_id: str, *, before_position: Optional[int] = None,
                     around_position: Optional[int] = None, tail: bool = False,
                     limit: int = 100) -> Optional[dict]:
        """Structured main-stream page for three-chain reconcile:
        {"items": [Message], "sync_state": "ready|...", "has_older": bool, "next_older_cursor": str}."""
        return None

    def thread_history_page(self, chat_id: str, root_id: str, *, before_thread_position: Optional[int] = None,
                            limit: int = 100) -> Optional[dict]:
        """Structured thread page for three-chain reconcile:
        {"root": Optional[Message], "items": [Message], "has_older": bool, "next_older_cursor": str}."""
        return None

    def active_thread_targets(self) -> List[Tuple[str, str]]:
        """Optional extra (chat_id, root_id) pairs the backend wants included in thread reconcile."""
        return []

    def message_detail(self, chat_id: str, message_id: str) -> Optional[Message]:
        """Fetch a single message's latest state (including recall/delete/DLP) for audit reconcile."""
        return self.quoted_message(chat_id, message_id)

    @property
    def bound_tenant_id(self) -> str:
        """Authoritatively bound remote tenant id for this backend, or empty string when not applicable."""
        return ""

    @property
    def bound_account_slot(self) -> str:
        """Authoritatively bound external account slot (e.g. AgentWechat hub account id), or empty string."""
        return ""

    def write_policy(self):
        """Optional WritePolicy object (openmate_core.write_gate.WritePolicy) controlling write capabilities."""
        return None

    def check_write_describe(self, op_kind: str, params: Dict) -> None:
        """Optional backend-specific pre-confirmation validation hook; raise SendRejected/RPCError to refuse card."""
        return None

    def list_recalled(self, chat_id: str, *, account_id: str = "", caller: str = "",
                      since: Optional[float] = None, until: Optional[float] = None,
                      query: str = "", limit: int = 20, offset: int = 0) -> List[Dict]:
        """Controlled internal read-only recalled-message query (requires explicit owner-manual caller & account check).
        NEVER exposed to generic model/agent tools."""
        return []

    def recalled_messages(self, chat_id: str, *, since: Optional[float] = None, until: Optional[float] = None,
                          query: str = "", limit: int = 20) -> List[Dict]:
        """Deprecated alias for controlled read-only recalled-message query; never feeds AI/inbox/archive."""
        return []

    def status_lines(self, tz=None) -> List[str]:
        """Optional extra status lines shown by <connector>_status (e.g. multi-segment link health)."""
        return []

    def prune_retention(self, retention_days: int, now: Optional[float] = None) -> int:
        """Optional backend-side retention cleanup hook (e.g. recalled archive and raw frames)."""
        return 0

    def close(self) -> None:
        """The program is stopping."""
