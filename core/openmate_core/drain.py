"""drain: the hub is about to stop this program (an upgrade of its package, the manager's own restart) and asks whether
it may (Persona's process protocol, schema/extension/protocol.schema.json DrainParams / DrainResult, read at
nwverse/persona 985f04bfe3; the hub's side: server/internal/extmgr/extension_package_drain.go, extension_drain.go).

    drain   take nothing new, let what is under way finish; answers at once how far that is
    status  how far it is now
    resume  the stop was called off: everything goes on

The hub asks "drain" once, then "status" every 250 ms until drained and safe_to_cutover are true and committing is not
(30 seconds in all; at its own restart 4), then stops the program; when it gives up it sends "resume".

What the answer means here. Work is counted from before it takes anything (a message, a request id, a claim in the
store) to its last write, the threads it starts with it (Gate.unit, Gate.spawn). drained, and safe_to_cutover with it, is
said only while paused, with nothing counted and nothing heard but not handed over yet (Gate.watch). So "safe" is never
said over a send on its way, a reply claimed and not posted, or a message acked to the service and only in memory.

What is not counted, because the store already says how a restart goes on with it:
- a running /agent request (state "running"): its conversation runs in Persona, the poll reads on from last_seq
  (AgentRunner._poll), whichever process does it;
- a start that waits (the hub away, an answer looked for) while its operation id, its pending send or its forward is
  kept: AgentRunner._resume_cut_off goes on with it as after any restart, never starting or sending twice (Gate.park);
- a catch-up, a tail sweep, the caches' rounds: read again from the store's own marks. Each write of theirs is counted
  while it lasts, and held off once "drained" was said (ConnectorApp.owned).
The hub's own reads (status, the Inbox, a page, a tool that only looks) go on all along and are not counted: one cut off
is asked again.

What the live link hears while paused is written down, in order, and handled after resume, or by the next process
(ConnectorApp._heard): neither lost nor handled twice.

A pause ends by itself, Timing.pause_most after the last "drain". The hub's package gate always sends resume when it
gives up (or starts the program again), but a drain also comes from `personad extension drain`, which nobody need end.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .wire import RPCError

log = logging.getLogger("openmate.drain")

#: how late work is still let in. NEW: only while not paused. FINISH: what ends work already begun (an /agent reply, a
#: write of a read under way), until "drained" was said. MUST: always, whatever was said (what the service handed over
#: and will not again: a renewed sign-in, a message heard): the state is then not drained while it lasts.
NEW, FINISH, MUST = 0, 1, 2

PAUSED = "扩展正准备升级或重启，暂时不接新的操作：这次什么都没有做，请过半分钟再试"


class Gate:
    """Who is at work, and whether anything new may begin. One per program; cheap while nothing drains (a counter under
    a lock). Units nest: a thread already counted is let in and counted once."""

    def __init__(self, most: float = 300.0, clock: Callable[[], float] = time.monotonic):
        self._cv = threading.Condition(threading.Lock())
        self._clock = clock
        self._most = most
        # depth, kind: this thread's unit; free: it is never held up; late: units over whose count ends with the answer
        self._mine = threading.local()
        self._active: Dict[str, int] = {}
        self._watched: List[tuple] = []
        self._resumed: List[Callable[[], None]] = []
        self._paused = False
        self._sealed = False  # "drained" was said since the pause began
        self._until = 0.0
        self.since = float("-inf")  # when (clock) the pause began; what came later is not this drain's to wait for
        self._timer = False
        self._closed = False

    @property
    def paused(self) -> bool:
        return self._paused

    # ---------------------------------------------------------------- work

    def _enter(self, kind: str, level: int, wait: bool) -> bool:
        me = self._mine
        depth = getattr(me, "depth", 0)
        if depth:
            me.depth = depth + 1
            return True
        with self._cv:
            while not (level == MUST or getattr(me, "free", False)):
                if self._closed:
                    return False  # the program stops: nothing new
                if not self._paused or (level == FINISH and not self._sealed):
                    break
                if not wait:
                    return False
                self._cv.wait()
            self._active[kind] = self._active.get(kind, 0) + 1
        me.depth, me.kind = 1, kind
        return True

    def _leave(self, answered: bool = False) -> None:
        me = self._mine
        me.depth -= 1
        if not me.depth:
            late = getattr(me, "late", None)
            if answered and late is not None:
                late.append(me.kind)
            else:
                self._drop(me.kind)

    def _drop(self, kind: str) -> None:
        with self._cv:
            self._active[kind] -= 1
            if not self._active[kind]:
                del self._active[kind]

    @contextlib.contextmanager
    def unit(self, kind: str, level: int = NEW, wait: bool = True, answered: bool = False):
        """One piece of work, counted while it lasts. Yields whether it may be done: not (wait False) while paused, or
        when the program stops; wait: held here until it may. answered: counted until its answer is written too
        (answering)."""
        ok = self._enter(kind, level, wait)
        try:
            yield ok
        finally:
            if ok:
                self._leave(answered)

    @contextlib.contextmanager
    def answering(self):
        """Around one call of the hub's and the writing of its answer (wire.Peer.around): a send whose answer never left
        reads as failed at the hub, and is asked for again."""
        me = self._mine
        me.late = late = []
        try:
            yield
        finally:
            me.late = None
            for kind in late:
                self._drop(kind)

    def spawn(self, target, args=(), kwargs: Optional[dict] = None, name: str = "", kind: str = "agent") -> threading.Thread:
        """target in a thread of its own, counted from now, before it runs, so what begins it may end meanwhile."""
        with self._cv:
            self._active[kind] = self._active.get(kind, 0) + 1

        def run() -> None:
            self._mine.depth, self._mine.kind = 1, kind
            try:
                target(*args, **(kwargs or {}))
            finally:
                self._leave()

        th = threading.Thread(target=run, name=name or "openmate-work", daemon=True)
        try:
            th.start()
        except BaseException:
            self._drop(kind)
            raise
        return th

    @contextlib.contextmanager
    def free(self):
        """This thread answers a read of the hub's: never held up (what it writes on the way is counted all the same)."""
        before = getattr(self._mine, "free", False)
        self._mine.free = True
        try:
            yield
        finally:
            self._mine.free = before

    @contextlib.contextmanager
    def park(self):
        """A wait in the middle of a unit, at a place the store already covers (a restart there goes on by itself): not
        counted while it lasts, and it ends, however short, only once nothing is paused. Yields [the seconds it was so
        held past its own end], known after it."""
        me, held = self._mine, [0.0]
        depth = getattr(me, "depth", 0)
        if depth:
            self._drop(me.kind)
            me.depth = 0
        try:
            yield held
        finally:
            with self._cv:
                if self._paused:
                    began = self._clock()
                    while self._paused and not self._closed:
                        self._cv.wait()
                    held[0] = self._clock() - began
                if depth:
                    self._active[me.kind] = self._active.get(me.kind, 0) + 1
            me.depth = depth

    def breathe(self) -> float:
        """At such a place while going on with a long piece of work: held here while paused; for how long."""
        if not self._paused:
            return 0.0
        with self.park() as held:
            pass
        return held[0]

    def watch(self, kind: str, count: Callable[[], int]) -> None:
        """count(): what is held in memory only and would be lost with the program (asked with the answer; it must not
        wait)."""
        with self._cv:
            self._watched.append((kind, count))

    def on_resume(self, fn: Callable[[], None]) -> None:
        self._resumed.append(fn)

    # ---------------------------------------------------------------- the hub's calls (on the reader's thread: no waiting)

    def request(self, params: dict) -> dict:
        action = params.get("action")
        if action == "drain":
            self._pause(params)
        elif action == "resume":
            self._resume()
        elif action != "status":
            raise RPCError("drain 不认识的 action", "invalid_params")
        out = self._report()
        if action == "resume":
            out["resumed"] = True
        return out

    def _pause(self, params: dict) -> None:
        try:
            asked = float(params.get("timeout_ms") or 0) / 1000.0
        except (TypeError, ValueError):
            asked = 0.0
        with self._cv:
            if self._closed:
                return
            self._until = self._clock() + max(self._most, asked and asked + 60.0)  # (it may be asked for 10 minutes)
            if not self._paused:
                self._paused, self._sealed, self.since = True, False, self._clock()
                log.info("drain: nothing new is taken from here")
            start, self._timer = not self._timer, True
        if start:
            threading.Thread(target=self._watchdog, name="openmate-drain", daemon=True).start()

    def _open(self) -> bool:
        """Under _cv. False when nothing was paused."""
        was, self._paused, self._sealed = self._paused, False, False
        self._cv.notify_all()
        return was

    def _resume(self) -> None:
        with self._cv:
            was = self._open()
        if was:
            log.info("drain: called off, everything goes on")
            self._go_on()

    def _go_on(self) -> None:
        for fn in self._resumed:
            try:
                fn()
            except Exception:
                log.exception("going on after a drain failed")

    def _watchdog(self) -> None:
        with self._cv:
            while self._paused and not self._closed:
                left = self._until - self._clock()
                if left <= 0:
                    break
                self._cv.wait(left)
            self._timer = False
            late = not self._closed and self._open()
        if late:
            log.warning("drain: neither stopped nor resumed in time: everything goes on by itself")
            self._go_on()

    def _report(self) -> Dict[str, Any]:
        with self._cv:
            busy = dict(self._active)
            for kind, count in self._watched:
                try:
                    n = int(count())
                except Exception:  # not known: not safe
                    log.exception("what is still held in memory could not be counted")
                    n = 1
                if n > 0:
                    busy[kind] = busy.get(kind, 0) + n
            drained = self._paused and not busy
            if drained and not self._sealed:
                self._sealed = True
                log.info("drain: nothing is under way: safe to stop")
            out: Dict[str, Any] = {"drained": drained, "safe_to_cutover": drained, "committing": bool(busy)}
            if busy:  # kinds and numbers only
                out["detail"] = ", ".join("%s=%d" % (k, n) for k, n in sorted(busy.items()))
            return out

    def close(self) -> None:
        """The program stops: whoever is held here goes on, and is told so."""
        with self._cv:
            self._closed = True
            self._cv.notify_all()


OPEN = Gate()  # for what runs without an app of its own (never paused)


def gate_of(app) -> Gate:
    return getattr(app, "gate", None) or OPEN
