"""Background timing and identity checks for the local Feishu caches."""

import logging
import threading
import time

from openmate_core.drain import gate_of

from . import cli_watch
from .larkcli import CalendarError, LarkCLI, look_awake

ACTIVE = 300
IDLE = 900
OWNER_KEY = "lark_cli_open_id"
log = logging.getLogger("openmate.feishu.sync")


class Stopped(Exception):
    pass


class SyncWorker:
    def __init__(self, app, cli=None, clock=time.time, on_change=None):
        self.app = app
        self.cli = cli or LarkCLI(app.config, store=app.store, gate=gate_of(app))
        self.clock = clock
        self.on_change = on_change or (lambda: None)
        self.looked = float("-inf")
        self.owner = app.store.meta_get(OWNER_KEY)
        self._identity_at = float("-inf")
        self._round = threading.Lock()
        self._paused = frozenset()  # why the last round paused (error kinds): each is logged once, when it begins
        self._round_errors = set()

    @property
    def current_owner(self):
        # A different service may discover the account change before this one.
        owner = self.owner
        return owner if owner and self.app.store.meta_get(OWNER_KEY) == owner else ""

    def start(self):
        threading.Thread(target=self._loop, name="openmate-" + self.setting, daemon=True).start()

    def look(self):
        if self.enabled:
            self.looked = self.clock()

    @property
    def enabled(self):
        return self.app.config.get(self.setting, True)

    def running(self):
        return self.enabled and not self.app.closing.is_set()

    def _loop(self):
        last = float("-inf")
        while not self.app.closing.is_set():
            quiet = look_awake()
            if quiet:  # just woke: no lark-cli yet (larkcli.Wake); the round due goes as soon as the quiet is over
                self.app.closing.wait(min(quiet, 15))
                continue
            now = self.clock()
            interval = ACTIVE if now - self.looked < IDLE else IDLE
            if self.enabled and now - last >= interval:
                last = now
                self.sync()
                if look_awake():  # asleep during the round, which the quiet cut short: again once it is over
                    last = float("-inf")
            elif self.enabled and now - self._identity_at >= IDLE:
                self._background(self.refresh_owner, probe=True)
                if look_awake():
                    self._identity_at = float("-inf")
            self.app.closing.wait(15)

    def sync(self):
        self._background(self._sync)

    def _background(self, work, probe=False):
        if not self.running() or not self._round.acquire(blocking=False):
            return
        self._round_errors = set()
        try:
            with gate_of(self.app).unit(self.setting) as ok:  # (held here while the program drains)
                if ok:
                    work()
        except Stopped:
            pass
        except CalendarError as error:
            if self.running():
                self.on_error(error)
        except Exception as error:
            if self.running():
                log.warning("%s synchronization failed (%s)", self.setting, type(error).__name__)
        finally:
            # a round that did not pause clears them; an identity check alone says nothing of the reads (a scope
            # missing for one of them is "auth" too): it only adds what it found
            self._paused = self._paused | self._round_errors if probe else frozenset(self._round_errors)
            self._round.release()

    def read(self, args):
        gate_of(self.app).breathe()  # (a round cut off between two reads is read again from its start)
        if not self.running():
            raise Stopped()
        return self.cli.read(args)

    def refresh_owner(self):
        if not self.running():
            raise Stopped()
        self._identity_at = self.clock()
        try:
            owner = self.cli.user_open_id(refresh=True)
        except CalendarError as error:
            if error.kind == "auth":
                cli_watch.report(self.app, False, self.cli)
            if error.kind in ("auth", "missing"):
                self.set_owner("")
            raise
        cli_watch.report(self.app, bool(owner), self.cli)
        self.set_owner(owner)
        if not owner:
            raise CalendarError("还没授权：在这台电脑上运行 %s，按提示在飞书里确认" %
                                self.cli.login_hint(), "auth", refused=True)
        return owner

    def set_owner(self, owner):
        if owner != self.owner:
            self.owner = owner
            self.owner_changed()

    def sync_owner(self):
        return self.current_owner if self._identity_at != float("-inf") and self.current_owner else self.refresh_owner()

    def owner_changed(self):
        self.on_change()

    def on_error(self, error):
        # once per reason: a sign-in gone for days logged this every round (97 lines a day for each of mail and
        # approvals); a reason that clears for a round and comes back is logged again
        fresh = error.kind not in self._paused and error.kind not in self._round_errors
        self._round_errors.add(error.kind)
        if fresh:
            log.info("%s synchronization paused (%s)", self.setting, error.kind)
