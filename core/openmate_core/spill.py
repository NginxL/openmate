"""Bounded spill-to-disk, account-isolated storage, and line-numbered outline for oversized tool outputs.

Pure Python 3.9+ standard library.

When a formatted message listing or expanded forwarded record exceeds
SPILL_THRESHOLD_BYTES (UTF-8 bytes), the full text is written into an
account-isolated private temporary directory (0700) as a neutral-named file
(0600) with a bound 0600 metadata sidecar, and the tool returns a compact
summary containing counts, absolute path, spill_id, a <=40-line strictly
single-line outline grouped by time / topic / speaker / forwarded blocks, and
both shell-quoted local and tool-level remote line-range reading hints.

Outputs at or below the threshold are returned verbatim, preserving 100%
compatibility with all existing short-message callers and tests.
"""

from __future__ import annotations

import collections
import datetime as _dt
import hashlib
import json
import logging
import os
import re
import shlex
import stat
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .textutil import clip, local_stamp

log = logging.getLogger("openmate.spill")

SPILL_THRESHOLD_BYTES = 26_000  # ~8,000 tokens in UTF-8 mixed Chinese/ASCII
OUTLINE_MAX_LINES = 40
SPILL_TTL_SECONDS = 24 * 3600.0
SPILL_MAX_BYTES = 64 << 20  # 64 MiB total quota across managed spill directories
SPILL_MAX_FILES = 200  # maximum retained spill files per managed spill root
SPILL_CLEAN_EVERY = 3600.0  # background periodic sweep interval (seconds)
SPILL_PAGE_DEFAULT_LINES = 80
SPILL_PAGE_MAX_LINES = 200
SPILL_PAGE_MAX_BYTES = 20_000

_SPILL_ID_RE = re.compile(r"^msg-\d+-[0-9a-f]{16}$")
_LINE_BREAK_RE = re.compile(r"[\r\n\x0b\x0c\x1c-\x1f\x85\u2028\u2029\t]+")
_MULTI_SPACE_RE = re.compile(r" {2,}")


def _owner_uid() -> Optional[int]:
    getter = getattr(os, "getuid", None)
    return int(getter()) if callable(getter) else None


def _one_line_strict(text: Any, limit: int) -> str:
    """Flatten every ASCII/Unicode line separator into a single line and clip to limit characters."""
    s = _LINE_BREAK_RE.sub(" ", str(text or ""))
    s = _MULTI_SPACE_RE.sub(" ", s).strip()
    return clip(s, limit) if limit > 0 else s


def split_lf_lines(text: str) -> List[str]:
    """Split text strictly on LF ('\\n') physical lines (matching `sed -n` and `count('\\n') + 1`)."""
    if not text:
        return []
    return text.split("\n")


def _account_subdir_name(account_id: str) -> str:
    digest = hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()[:16]
    return "acct-" + digest


def _ensure_private_dir(candidate: str, parent: str, prefix: str) -> str:
    """Create or validate a 0700 non-symlink directory owned by the current user."""
    uid = _owner_uid()
    try:
        os.mkdir(candidate, 0o700)
        os.chmod(candidate, 0o700)
        return os.path.abspath(candidate)
    except FileExistsError:
        try:
            st = os.lstat(candidate)
            if (stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
                    and (uid is None or st.st_uid == uid)):
                os.chmod(candidate, 0o700)
                return os.path.abspath(candidate)
        except OSError:
            pass
    fresh = tempfile.mkdtemp(prefix=prefix, dir=parent)
    os.chmod(fresh, 0o700)
    return os.path.abspath(fresh)


def private_spill_dir(base: Optional[str] = None, *, account_id: str = "") -> str:
    """Return a 0700 private directory (optionally isolated per account_id), rejecting symlinks/foreign owners."""
    root = base or tempfile.gettempdir()
    uid = _owner_uid()
    name = "openmate-spill-%d" % uid if uid is not None else "openmate-spill"
    top = _ensure_private_dir(os.path.join(root, name), root, "openmate-spill-")
    acct = str(account_id or "").strip()
    if not acct:
        return top
    sub_name = _account_subdir_name(acct)
    return _ensure_private_dir(os.path.join(top, sub_name), top, "acct-")


def _existing_spill_root(base: Optional[str] = None) -> Optional[str]:
    """Locate the existing default spill root without creating directories or following symlinks."""
    root = base or tempfile.gettempdir()
    uid = _owner_uid()
    name = "openmate-spill-%d" % uid if uid is not None else "openmate-spill"
    candidate = os.path.join(root, name)
    try:
        st = os.lstat(candidate)
    except OSError:
        return None
    if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and (uid is None or st.st_uid == uid):
        return os.path.abspath(candidate)
    return None


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _meta_path_for(txt_path: str) -> str:
    return txt_path[:-4] + ".meta" if txt_path.endswith(".txt") else txt_path + ".meta"


def _scan_spill_dirs(root_dir: str) -> List[str]:
    """Return root_dir plus any non-symlink acct-* private subdirectories under it."""
    dirs = [root_dir]
    uid = _owner_uid()
    try:
        entries = os.listdir(root_dir)
    except OSError:
        return dirs
    for entry in entries:
        if not entry.startswith("acct-"):
            continue
        full = os.path.join(root_dir, entry)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode) and (uid is None or st.st_uid == uid):
            dirs.append(full)
    return dirs


def prune_spill_dir(
    directory: str,
    *,
    ttl: float = SPILL_TTL_SECONDS,
    max_bytes: int = SPILL_MAX_BYTES,
    max_files: int = SPILL_MAX_FILES,
    now: Optional[float] = None,
    keep_paths: Sequence[str] = (),
) -> int:
    """Prune expired spill files, orphan metadata, and enforce total file-count and byte quotas."""
    if not directory or not os.path.isdir(directory):
        return 0
    ts = time.time() if now is None else float(now)
    cutoff = ts - float(ttl)
    keep_set = {os.path.abspath(p) for p in keep_paths if p}
    removed = 0
    survivors: List[Tuple[float, int, str]] = []  # (mtime, size, txt_path)

    for sub in _scan_spill_dirs(directory):
        try:
            names = os.listdir(sub)
        except OSError:
            continue
        txt_set = set()
        meta_list: List[str] = []
        for name in names:
            full = os.path.join(sub, name)
            if name.startswith("msg-") and name.endswith(".txt"):
                txt_set.add(name[:-4])
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                abs_full = os.path.abspath(full)
                if ttl > 0 and st.st_mtime < cutoff and abs_full not in keep_set:
                    _unlink_quiet(full)
                    _unlink_quiet(_meta_path_for(full))
                    removed += 1
                    txt_set.discard(name[:-4])
                else:
                    survivors.append((float(st.st_mtime), int(st.st_size), abs_full))
            elif name.startswith("msg-") and name.endswith(".meta"):
                meta_list.append(name)
            elif name.startswith("msg-") and name.endswith(".tmp"):
                try:
                    st = os.lstat(full)
                    if stat.S_ISREG(st.st_mode) and (ts - st.st_mtime) > 60.0:
                        _unlink_quiet(full)
                except OSError:
                    pass
        for mname in meta_list:
            stem = mname[:-5]
            if stem not in txt_set:
                _unlink_quiet(os.path.join(sub, mname))

    # Enforce total file count and byte quotas by evicting oldest files first.
    survivors.sort(key=lambda item: (item[0], item[2]))
    total_bytes = sum(item[1] for item in survivors)
    total_files = len(survivors)
    for _, size, abs_path in survivors:
        over_files = max_files > 0 and total_files > int(max_files)
        over_bytes = max_bytes > 0 and total_bytes > int(max_bytes)
        if not over_files and not over_bytes:
            break
        if abs_path in keep_set and total_files > 1:
            continue
        _unlink_quiet(abs_path)
        _unlink_quiet(_meta_path_for(abs_path))
        total_files -= 1
        total_bytes -= size
        removed += 1

    return removed


def prune_spill_root(
    base: Optional[str] = None,
    *,
    ttl: float = SPILL_TTL_SECONDS,
    max_bytes: int = SPILL_MAX_BYTES,
    max_files: int = SPILL_MAX_FILES,
    now: Optional[float] = None,
) -> int:
    """Clean up the existing managed spill root (safe no-op if none exists yet)."""
    top = _existing_spill_root(base)
    if not top:
        return 0
    return prune_spill_dir(top, ttl=ttl, max_bytes=max_bytes, max_files=max_files, now=now)


def start_spill_cleaner(
    base: Optional[str] = None,
    *,
    stop_event: Optional[threading.Event] = None,
    interval: float = SPILL_CLEAN_EVERY,
    ttl: float = SPILL_TTL_SECONDS,
    max_bytes: int = SPILL_MAX_BYTES,
    max_files: int = SPILL_MAX_FILES,
) -> Optional[threading.Thread]:
    """Run an immediate startup sweep and optionally schedule periodic independent cleanup."""
    try:
        prune_spill_root(base, ttl=ttl, max_bytes=max_bytes, max_files=max_files)
    except Exception:
        log.debug("startup spill prune deferred", exc_info=True)
    if stop_event is None or interval <= 0:
        return None

    def _loop() -> None:
        while not stop_event.wait(float(interval)):
            try:
                prune_spill_root(base, ttl=ttl, max_bytes=max_bytes, max_files=max_files)
            except Exception:
                log.debug("periodic spill prune deferred", exc_info=True)

    t = threading.Thread(target=_loop, name="openmate-spill-prune", daemon=True)
    t.start()
    return t


def _write_0600_exclusive(path: str, raw: bytes) -> None:
    """Write raw bytes to a newly created 0600 file; remove partial file immediately on any error."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to spill file")
            written += n
    except BaseException:
        try:
            os.close(fd)
        finally:
            _unlink_quiet(path)
        raise
    os.close(fd)


def remove_spill_file(path: str) -> None:
    """Immediately delete a spill file and its bound metadata sidecar."""
    if not path:
        return
    _unlink_quiet(path)
    _unlink_quiet(_meta_path_for(path))


def invalidate_chat_spills(
    account_id: str,
    chat_id: str,
    *,
    message_id: str = "",
    spill_dir: Optional[str] = None,
) -> int:
    """Immediately delete any spill files belonging to (account_id, chat_id) affected by a recall/tombstone.

    When message_id is specified and a spill file explicitly recorded its covered message_ids, only spill files
    covering that message_id are removed; spill files without a message_ids list for that chat are invalidated
    conservatively. Returns the count of invalidated spill files.
    """
    cid = str(chat_id or "").strip()
    if not cid:
        return 0
    acct = str(account_id or "").strip()
    mid = str(message_id or "").strip()
    top = _existing_spill_root(spill_dir)
    if not top:
        return 0
    uid = _owner_uid()
    dirs = [os.path.join(top, _account_subdir_name(acct))] if acct else _scan_spill_dirs(top)
    if acct and top not in dirs:
        dirs.append(top)
    removed = 0
    for cand_dir in dirs:
        try:
            dst = os.lstat(cand_dir)
        except OSError:
            continue
        if not stat.S_ISDIR(dst.st_mode) or stat.S_ISLNK(dst.st_mode) or (uid is not None and dst.st_uid != uid):
            continue
        try:
            names = os.listdir(cand_dir)
        except OSError:
            continue
        for name in names:
            if not (name.startswith("msg-") and name.endswith(".meta")):
                continue
            mp = os.path.join(cand_dir, name)
            tp = mp[:-5] + ".txt"
            try:
                mst = os.lstat(mp)
            except OSError:
                continue
            if not stat.S_ISREG(mst.st_mode) or stat.S_ISLNK(mst.st_mode) or (uid is not None and mst.st_uid != uid):
                continue
            try:
                with open(mp, "r", encoding="utf-8") as mf:
                    meta = json.load(mf)
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            b_acct = str(meta.get("account_id") or "").strip()
            b_chat = str(meta.get("chat_id") or "").strip()
            if b_chat != cid:
                continue
            if acct and b_acct and b_acct != acct:
                continue
            mids = meta.get("message_ids")
            tracked_only = bool(meta.get("tracked_only"))
            if mid and isinstance(mids, list) and (mids or tracked_only):
                if mid not in [str(x) for x in mids]:
                    continue
            _unlink_quiet(tp)
            _unlink_quiet(mp)
            removed += 1
    return removed


def _slice_utf8_prefix(text: str, max_bytes: int) -> str:
    """Return the longest non-empty character prefix of text whose UTF-8 encoding is <= max_bytes."""
    if not text:
        return ""
    if max_bytes <= 0:
        return text[:1]
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    lo, hi = 1, len(text)
    best = 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(text[:mid].encode("utf-8")) <= max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return text[:best]


def write_spill_file(
    content: str,
    *,
    spill_dir: Optional[str] = None,
    account_id: str = "",
    chat_id: str = "",
    message_ids: Sequence[str] = (),
    sanitized_message_ids: Sequence[str] = (),
    tracked_only: bool = False,
    recall_epoch: int = 0,
    ttl: float = SPILL_TTL_SECONDS,
    max_bytes: int = SPILL_MAX_BYTES,
    max_files: int = SPILL_MAX_FILES,
) -> str:
    """Write content atomically to a 0600 neutral-named file inside a 0700 account-isolated directory.

    Cleans partial files immediately on write failure and enforces TTL + file/byte quotas.
    """
    acct = str(account_id or "").strip()
    top_dir = private_spill_dir(spill_dir)
    directory = private_spill_dir(spill_dir, account_id=acct) if acct else top_dir
    prune_spill_dir(top_dir, ttl=ttl, max_bytes=max_bytes, max_files=max_files)
    raw = content.encode("utf-8")
    if max_bytes > 0 and len(raw) > int(max_bytes):
        raise OSError("spill payload (%d bytes) exceeds quota (%d bytes)" % (len(raw), int(max_bytes)))
    ts = int(time.time())
    total_lines = len(split_lf_lines(content))
    mids = list(dict.fromkeys(str(m).strip() for m in (message_ids or ()) if str(m or "").strip()))
    san_mids = list(dict.fromkeys(str(m).strip() for m in (sanitized_message_ids or ()) if str(m or "").strip()))
    for _ in range(16):
        spill_id = "msg-%d-%s" % (ts, os.urandom(8).hex())
        path = os.path.join(directory, spill_id + ".txt")
        try:
            _write_0600_exclusive(path, raw)
        except FileExistsError:
            continue
        meta = {
            "spill_id": spill_id,
            "account_id": acct,
            "chat_id": str(chat_id or "").strip(),
            "message_ids": mids,
            "sanitized_message_ids": san_mids,
            "tracked_only": bool(tracked_only),
            "recall_epoch": int(recall_epoch or 0),
            "total_lines": total_lines,
            "total_bytes": len(raw),
            "created_at": time.time(),
            "ttl": float(ttl),
        }
        meta_path = _meta_path_for(path)
        try:
            _write_0600_exclusive(
                meta_path,
                json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )
        except BaseException:
            _unlink_quiet(meta_path)
            _unlink_quiet(path)
            raise
        prune_spill_dir(top_dir, ttl=ttl, max_bytes=max_bytes, max_files=max_files, keep_paths=(path,))
        return os.path.abspath(path)
    raise OSError("could not allocate unique spill filename")


def spill_id_from_path(path: str) -> str:
    base = os.path.basename(str(path or ""))
    if base.endswith(".txt"):
        stem = base[:-4]
        if _SPILL_ID_RE.fullmatch(stem):
            return stem
    return ""


def read_spill_lines(
    spill_id: str,
    *,
    account_id: str,
    chat_id: str,
    start_line: int = 1,
    line_count: int = SPILL_PAGE_DEFAULT_LINES,
    line_offset: int = 0,
    spill_dir: Optional[str] = None,
    max_bytes: int = SPILL_PAGE_MAX_BYTES,
    ttl: float = SPILL_TTL_SECONDS,
    now: Optional[float] = None,
    check_valid: Optional[Callable[[Dict[str, Any]], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Bounded, account- and chat-scoped physical LF line reader with intra-line continuation,
    strict TTL expiry cleanup, and server-side recall invalidation."""
    sid = str(spill_id or "").strip()
    if not _SPILL_ID_RE.fullmatch(sid):
        raise ValueError("spill_id 格式不正确")
    acct = str(account_id or "").strip()
    cid = str(chat_id or "").strip()
    if not cid:
        raise ValueError("缺少会话 id")

    uid = _owner_uid()
    top = _existing_spill_root(spill_dir)
    if not top:
        raise FileNotFoundError("落盘文件不存在或已过期清理")

    candidates = []
    if acct:
        candidates.append(os.path.join(top, _account_subdir_name(acct)))
    else:
        candidates.append(top)

    txt_path = ""
    meta_path = ""
    tst = None
    for cand_dir in candidates:
        try:
            dst = os.lstat(cand_dir)
        except OSError:
            continue
        if not stat.S_ISDIR(dst.st_mode) or stat.S_ISLNK(dst.st_mode) or (uid is not None and dst.st_uid != uid):
            continue
        tp = os.path.join(cand_dir, sid + ".txt")
        mp = os.path.join(cand_dir, sid + ".meta")
        try:
            t_st = os.lstat(tp)
            m_st = os.lstat(mp)
        except OSError:
            continue
        if (stat.S_ISREG(t_st.st_mode) and not stat.S_ISLNK(t_st.st_mode)
                and stat.S_ISREG(m_st.st_mode) and not stat.S_ISLNK(m_st.st_mode)
                and (uid is None or (t_st.st_uid == uid and m_st.st_uid == uid))):
            txt_path, meta_path, tst = tp, mp, t_st
            break

    if not txt_path or tst is None:
        raise FileNotFoundError("找不到该落盘文件（可能已过期或属于其他账号）")

    try:
        with open(meta_path, "r", encoding="utf-8") as mf:
            meta = json.load(mf)
    except (OSError, ValueError):
        raise PermissionError("落盘元数据损坏，已拒绝读取")
    if not isinstance(meta, dict):
        raise PermissionError("落盘元数据无效，已拒绝读取")
    bound_acct = str(meta.get("account_id") or "").strip()
    bound_chat = str(meta.get("chat_id") or "").strip()
    if bound_acct != acct:
        raise PermissionError("该落盘文件不属于当前登录账号")
    if not bound_chat or bound_chat != cid:
        raise PermissionError("该落盘文件不属于当前会话")

    # Enforce strict TTL expiry on every read (do not rely solely on periodic background sweep).
    ts = time.time() if now is None else float(now)
    meta_ttl = float(meta.get("ttl") or 0.0)
    eff_ttl = float(ttl)
    if eff_ttl > 0 and meta_ttl > 0:
        eff_ttl = min(eff_ttl, meta_ttl)
    elif meta_ttl > 0:
        eff_ttl = meta_ttl
    if eff_ttl > 0:
        created_at = float(meta.get("created_at") or 0.0)
        ref_time = min(created_at, float(tst.st_mtime)) if created_at > 0 else float(tst.st_mtime)
        if ts - ref_time > eff_ttl:
            _unlink_quiet(txt_path)
            _unlink_quiet(meta_path)
            raise FileNotFoundError("落盘文件已过期并已清理")

    # Server-side recall/tombstone validation: immediately delete & refuse if any covered message was recalled.
    if callable(check_valid):
        deny_reason = check_valid(dict(meta))
        if deny_reason:
            _unlink_quiet(txt_path)
            _unlink_quiet(meta_path)
            raise PermissionError(str(deny_reason))

    # newline="" disables universal newline translation so bare '\r' stays intact and physical LF lines match outline.
    with open(txt_path, "r", encoding="utf-8", newline="") as tf:
        raw_text = tf.read()
    all_lines = split_lf_lines(raw_text)
    total = len(all_lines)
    start = max(1, int(start_line or 1))
    count = max(1, min(int(line_count or SPILL_PAGE_DEFAULT_LINES), SPILL_PAGE_MAX_LINES))
    offset = max(0, int(line_offset or 0))
    if start > total:
        return {
            "spill_id": sid,
            "start_line": start,
            "end_line": start - 1,
            "total_lines": total,
            "line_offset": offset,
            "next_line_offset": None,
            "truncated": False,
            "next_start_line": None,
            "text": "",
        }
    if offset > 0 and offset >= len(all_lines[start - 1]):
        next_after = (start + 1) if start < total else None
        return {
            "spill_id": sid,
            "start_line": start,
            "end_line": start,
            "total_lines": total,
            "line_offset": offset,
            "next_line_offset": None,
            "truncated": next_after is not None,
            "next_start_line": next_after,
            "text": "",
        }

    selected: List[str] = []
    used_bytes = 0
    budget = max(256, int(max_bytes or SPILL_PAGE_MAX_BYTES))
    byte_cut = False
    end_idx = start - 1
    next_start: Optional[int] = None
    next_line_offset: Optional[int] = None

    for line_no in range(start, min(total, start + count - 1) + 1):
        full_line = all_lines[line_no - 1]
        cur_off = offset if (line_no == start and offset > 0) else 0
        line_str = full_line[cur_off:] if cur_off > 0 else full_line
        prefix = "L%d: " % line_no
        formatted = prefix + line_str
        line_b = len(formatted.encode("utf-8")) + 1
        if selected and used_bytes + line_b > budget:
            byte_cut = True
            next_start = line_no
            next_line_offset = None
            break
        if not selected and line_b > budget:
            # Lossless intra-line continuation: emit the maximum UTF-8 character slice within budget.
            avail_b = max(64, budget - len(prefix.encode("utf-8")) - 1)
            chunk = _slice_utf8_prefix(line_str, avail_b)
            selected.append(prefix + chunk)
            end_idx = line_no
            byte_cut = True
            nxt_off = cur_off + len(chunk)
            if nxt_off < len(full_line):
                next_start = line_no
                next_line_offset = nxt_off
            else:
                next_start = (line_no + 1) if line_no < total else None
                next_line_offset = None
            break
        selected.append(formatted)
        used_bytes += line_b
        end_idx = line_no

    if not byte_cut:
        next_start = (end_idx + 1) if end_idx < total else None
        next_line_offset = None

    return {
        "spill_id": sid,
        "start_line": start,
        "end_line": end_idx,
        "total_lines": total,
        "line_offset": offset,
        "next_line_offset": next_line_offset,
        "truncated": byte_cut or (next_start is not None),
        "next_start_line": next_start,
        "text": "\n".join(selected),
    }


def _time_bucket(at: float, tz: Any) -> str:
    if not at or at <= 0:
        return "时间未知"
    dt = _dt.datetime.fromtimestamp(at, tz) if tz is not None else _dt.datetime.fromtimestamp(at)
    return dt.strftime("%m-%d %H:00")


def _stamp_short(at: float, tz: Any) -> str:
    if not at or at <= 0:
        return ""
    return local_stamp(at, tz)


def _format_speakers(counter: "collections.Counter[str]", top: int = 3) -> str:
    if not counter:
        return ""
    parts = ["%s×%d" % (_one_line_strict(who, 20) or "未知", cnt) for who, cnt in counter.most_common(top)]
    extra = len(counter) - len(parts)
    if extra > 0:
        parts.append("等%d人" % len(counter))
    return "、".join(parts)


def _merge_segments(segments: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Merge adjacent outline segments evenly so the total count is at most limit without gaps."""
    if len(segments) <= limit or limit <= 0:
        return segments[:max(0, limit)]
    out: List[Dict[str, Any]] = []
    n = len(segments)
    for idx in range(limit):
        lo = (idx * n) // limit
        hi = ((idx + 1) * n) // limit
        chunk = segments[lo:hi]
        if not chunk:
            continue
        speakers: "collections.Counter[str]" = collections.Counter()
        topics: List[str] = []
        has_forward = False
        first_at = 0.0
        last_at = 0.0
        preview = ""
        count = 0
        for seg in chunk:
            speakers.update(seg["speakers"])
            count += seg["count"]
            if seg["topic"] and seg["topic"] not in topics:
                topics.append(seg["topic"])
            if seg["is_forward"]:
                has_forward = True
            if seg["first_at"] and (not first_at or seg["first_at"] < first_at):
                first_at = seg["first_at"]
            if seg["last_at"] and seg["last_at"] > last_at:
                last_at = seg["last_at"]
            if not preview and seg["preview"]:
                preview = seg["preview"]
        out.append({
            "start_line": chunk[0]["start_line"],
            "end_line": chunk[-1]["end_line"],
            "first_at": first_at,
            "last_at": last_at,
            "topic": topics[0] if len(topics) == 1 else ("多话题(%d)" % len(topics) if topics else ""),
            "is_forward": has_forward,
            "speakers": speakers,
            "count": count,
            "preview": preview,
        })
    return out


def build_outline(
    entries: Sequence[Dict[str, Any]],
    *,
    tz: Any = None,
    max_lines: int = OUTLINE_MAX_LINES,
) -> List[str]:
    """Build a strictly single-line <=max_lines outline grouped by time bucket, topic, forwarded blocks, and speakers."""
    cap = max(1, min(int(max_lines), OUTLINE_MAX_LINES))
    if not entries:
        return []
    segments: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_key: Optional[Tuple[str, str, bool]] = None

    for item in entries:
        start_line = int(item.get("start_line") or 1)
        end_line = int(item.get("end_line") or start_line)
        at = float(item.get("at") or 0.0)
        sender = _one_line_strict(item.get("sender") or "", 20) or "未知"
        topic = _one_line_strict(item.get("topic") or "", 24)
        text = str(item.get("text") or "")
        is_forward = bool(item.get("is_forward")) or "[聊天记录]" in text
        standalone = is_forward or (end_line - start_line + 1) >= 25
        bucket = _time_bucket(at, tz)
        key = (bucket, topic, standalone)
        preview = _one_line_strict(text, 44)

        if cur is not None and not standalone and cur_key == key and cur["count"] < 25:
            cur["end_line"] = max(cur["end_line"], end_line)
            if at and (not cur["first_at"] or at < cur["first_at"]):
                cur["first_at"] = at
            if at and at > cur["last_at"]:
                cur["last_at"] = at
            cur["speakers"][sender] += 1
            cur["count"] += 1
            if not cur["preview"] and preview:
                cur["preview"] = preview
        else:
            sp: "collections.Counter[str]" = collections.Counter()
            sp[sender] += 1
            cur = {
                "start_line": start_line,
                "end_line": end_line,
                "first_at": at,
                "last_at": at,
                "topic": topic,
                "is_forward": is_forward,
                "speakers": sp,
                "count": 1,
                "preview": preview,
            }
            cur_key = key
            segments.append(cur)

    merged = _merge_segments(segments, cap)
    lines: List[str] = []
    for seg in merged:
        bits: List[str] = ["L%d-L%d" % (seg["start_line"], seg["end_line"])]
        t1 = _stamp_short(seg["first_at"], tz)
        t2 = _stamp_short(seg["last_at"], tz)
        if t1 and t2 and t1 != t2:
            bits.append("%s~%s" % (t1, t2))
        elif t1:
            bits.append(t1)
        if seg["is_forward"]:
            bits.append("合并转发")
        if seg["topic"]:
            bits.append("话题=%s" % _one_line_strict(seg["topic"], 24))
        bits.append("%d条" % seg["count"])
        who = _format_speakers(seg["speakers"])
        if who:
            bits.append("发言：%s" % who)
        if seg["preview"]:
            bits.append(_one_line_strict(seg["preview"], 44))
        lines.append(_one_line_strict("- " + " | ".join(bits), 240))
    return lines[:cap]


def _plain_line_outline(text_lines: Sequence[str], *, max_lines: int = OUTLINE_MAX_LINES) -> List[str]:
    """Fallback single-line physical LF outline when structured message entries are not supplied."""
    cap = max(1, min(int(max_lines), OUTLINE_MAX_LINES))
    total = len(text_lines)
    if total == 0:
        return []
    chunks = min(cap, total)
    out: List[str] = []
    for idx in range(chunks):
        lo = (idx * total) // chunks
        hi = ((idx + 1) * total) // chunks
        if lo >= hi:
            continue
        sample = ""
        for raw in text_lines[lo:hi]:
            s = _one_line_strict(raw, 60)
            if s:
                sample = s
                break
        out.append(_one_line_strict("- L%d-L%d | %s" % (lo + 1, hi, sample or "（空行）"), 240))
    return out[:cap]


def spill_if_large(
    text: str,
    *,
    header: str = "",
    entries: Optional[Sequence[Dict[str, Any]]] = None,
    item_count: Optional[int] = None,
    footer: str = "",
    tz: Any = None,
    threshold_bytes: int = SPILL_THRESHOLD_BYTES,
    max_outline_lines: int = OUTLINE_MAX_LINES,
    spill_dir: Optional[str] = None,
    account_id: str = "",
    chat_id: str = "",
    message_ids: Sequence[str] = (),
    sanitized_message_ids: Sequence[str] = (),
    tracked_only: bool = False,
    recall_epoch: int = 0,
    tool_name: str = "",
    ttl: float = SPILL_TTL_SECONDS,
    max_bytes: int = SPILL_MAX_BYTES,
    max_files: int = SPILL_MAX_FILES,
    on_spilled: Optional[Callable[[str], None]] = None,
) -> str:
    """Return text verbatim when UTF-8 size <= threshold_bytes; otherwise spill to a 0600 file and return outline."""
    raw_bytes = len(text.encode("utf-8"))
    if raw_bytes <= int(threshold_bytes):
        return text
    path = write_spill_file(
        text,
        spill_dir=spill_dir,
        account_id=account_id,
        chat_id=chat_id,
        message_ids=message_ids,
        sanitized_message_ids=sanitized_message_ids,
        tracked_only=tracked_only,
        recall_epoch=recall_epoch,
        ttl=ttl,
        max_bytes=max_bytes,
        max_files=max_files,
    )
    if callable(on_spilled):
        try:
            on_spilled(path)
        except BaseException:
            remove_spill_file(path)
            raise
    sid = spill_id_from_path(path)
    all_lines = split_lf_lines(text)
    total_lines = len(all_lines)
    cap = max(1, min(int(max_outline_lines), OUTLINE_MAX_LINES))
    outline = (
        build_outline(entries, tz=tz, max_lines=cap)
        if entries
        else _plain_line_outline(all_lines, max_lines=cap)
    )
    outline = outline[:cap]

    summary_head = (
        _one_line_strict(header, 120)
        if header and header.strip()
        else (_one_line_strict(all_lines[0], 120) if all_lines else "消息输出")
    )
    count_desc = "%d 条消息，" % int(item_count) if item_count is not None else ""
    out: List[str] = [
        "%s（结果较长已落盘：%s共 %d 行 / %d 字节，超过 %d 字节阈值）"
        % (summary_head, count_desc, total_lines, raw_bytes, int(threshold_bytes)),
        "完整文件：%s" % path,
    ]
    if sid:
        out.append("落盘标识：spill_id=%s" % sid)
    out.append("大纲（共 %d 段，≤ %d 行）：" % (len(outline), cap))
    out.extend(outline)
    clean_footer = _one_line_strict(footer, 200) if footer else ""
    if clean_footer:
        out.append(clean_footer)
    quoted_path = shlex.quote(path)
    hint = "按行读取提示：可用 sed -n '<起始行>,<结束行>p' %s 或按行号分段读取关注区间。" % quoted_path
    if sid and tool_name and chat_id:
        hint += (
            "跨机或无本机文件权限时，请调用 %s(chat=%r, spill_id=%r, start_line=<起始行>, line_count=80) 受控按行读取。"
            % (tool_name, chat_id, sid)
        )
    out.append(hint)
    return "\n".join(out)
