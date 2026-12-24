"""Paging back through a chat's messages.

A chat has a main stream, whose messages have a position above zero, and (Feishu) replies read inside its threads that
have none: their position is zero or below, the same for many of them. A page therefore goes back by two things at
once: the main stream by (position, seq), and those replies by (time, seq), each put after the main-stream message it
was said after. A Place says how far both have come, each moved only by what was handed out of its own: written down it
is the `before` a page hands out."""
from __future__ import annotations

import math
from typing import Callable, List, NamedTuple, Optional, Tuple

_INT_MOST = 2 ** 63
LATEST, LATEST_SEQ = 1e18, 2 ** 62  # after any message's


class Place(NamedTuple):
    """Everything before this: main-stream messages before (position, seq) (seq 0: any at that position is not before
    it), threads' replies before (at, at_seq). position None: from the newest. at None, a number alone: the replies said
    before the main-stream message there."""
    position: Optional[int] = None
    seq: int = 0
    at: Optional[float] = None
    at_seq: int = 0

    def text(self) -> str:
        if self.at is None:
            return "%d:%d" % (self.position, self.seq) if self.seq else str(self.position)
        return "%d:%d:%r:%d" % (self.position, self.seq, self.at, self.at_seq)


def parse(text: str) -> Optional[Place]:
    """The Place a `before` names, None for none; ValueError for anything else."""
    text = str(text or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) not in (1, 2, 4):
        raise ValueError("not a place")
    whole = [int(parts[i]) for i in (0, 1, 3) if i < len(parts)]
    if any(abs(n) >= _INT_MOST for n in whole):
        raise ValueError("not a place")
    at = float(parts[2]) if len(parts) == 4 else None
    if at is not None and not math.isfinite(at):
        raise ValueError("not a place")
    return Place(whole[0], whole[1] if len(whole) > 1 else 0, at, whole[2] if len(whole) > 2 else 0)


class HistoryPage(NamedTuple):
    rows: List[dict]        # oldest first
    befores: List[str]      # of each of rows: the `before` of what comes before it
    older: str              # the `before` of the page before this one; "" when there is none
    at_start: Optional[bool]  # True: the chat's start is in the store. None: what is older could not be read


def take(read: Callable[[tuple, int], List[dict]], place: tuple, count: int, keep: Optional[Callable[[dict], bool]],
         key: Callable[[dict], tuple], rounds: int = 20) -> Tuple[List[dict], tuple, bool]:
    """Up to count of the rows read gives (newest first, from a place on) that keep takes; the place looked through to;
    whether there are no more."""
    out: List[dict] = []
    size = max(count, 50) if keep is not None else count
    for _ in range(rounds):
        chunk = read(place, size)
        for r in chunk:
            place = key(r)
            if keep is None or keep(r):
                out.append(r)
                if len(out) >= count:
                    return out, place, False
        if len(chunk) < size:
            return out, place, True
    return out, place, False


def placed(main: List[dict], replies: List[dict], own: Callable[[dict], bool]) -> int:
    """How many rows a page can be made of while nothing is known of what is older than main."""
    said = min((float(m["at"] or 0) for m in main if own(m)), default=None)
    return len(main) + (sum(1 for r in replies if float(r["at"] or 0) >= said) if said is not None else 0)


def merge(main: List[dict], replies: List[dict], start: Place, limit: int, ended: bool,
          own: Callable[[dict], bool]) -> Tuple[List[Tuple[dict, Place]], int]:
    """The newest limit of main and replies (each newest first) with the Place after each, and how many of main are
    among them. own: a message stands at its own position, so its time says where a reply goes (a thread's reply may
    have been given another message's). ended: nothing in the main stream is older than main; else the replies older
    than it wait for what comes next."""
    out: List[Tuple[dict, Place]] = []
    i = j = 0
    at_place = start
    said: List[Optional[float]] = [None] * (len(main) + 1)  # when the next message at its own position was said
    for k in range(len(main) - 1, -1, -1):
        said[k] = float(main[k]["at"] or 0) if own(main[k]) else said[k + 1]
    while len(out) < limit:
        r = replies[j] if j < len(replies) else None
        if r is not None and (float(r["at"] or 0) >= said[i] if said[i] is not None else ended):
            j += 1
            at_place = at_place._replace(at=float(r["at"] or 0), at_seq=int(r["seq"]))
            out.append((r, at_place))
        elif i < len(main):
            m = main[i]
            i += 1
            at_place = at_place._replace(position=int(m["position"]), seq=int(m["seq"]))
            out.append((m, at_place))
        else:
            break
    return out, i


def oldest_place(positions: List[int]) -> Optional[int]:
    """The oldest main-stream position among these (a thread's reply without one says nothing of how far back a page
    goes), or of them all when none has one; None for none."""
    return min([p for p in positions if p > 0] or positions, default=None)


def page_floor(page: dict, before: Optional[int]) -> Optional[int]:
    """Where the page before one of Backend.history_page starts: the place the service names (a page is a window of
    positions, some of which may have no message any more), else the oldest in it; None when that is no way back."""
    named = str(page.get("next_older_cursor") or "").strip()
    if named.isdigit() and 0 < int(named) < _INT_MOST:
        low: Optional[int] = int(named)
    else:
        low = min((int(m.position) for m in page.get("items") or [] if int(m.position or 0) > 0), default=None)
    return low if low is not None and (before is None or low < before) else None
