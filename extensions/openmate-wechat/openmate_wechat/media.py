"""Pictures, voice notes, videos and files in WeChat messages: fetched into the extension's data directory, so the
assistant and /agent read a local file instead of a placeholder.

How it goes:
- matewechat-native reads what a media message says about its content (the CDN file ids, their AES keys, sizes) into
  the message event's "media", and a voice note's SILK or a picture's thumbnail that came inside the message into
  "inline". The event, with "media", is kept only in this backend's own database (wechat.db, 0600): the keys open
  only these files, and never go to the hub, a log or a message text. "inline" is written to a file and dropped.
- Right after a message is kept (live or caught up), a worker fetches its media through the program ("media" for a
  CDN object, "voice" for a voice note as WAV) into data/media/ (a link to data/cache/media/), and the message's text
  becomes what is there:
  "[图片] 本地文件：/…/123.jpg". The core gets the new text as history (it renews a stored message's text), so
  matewechat_messages and /agent's context show it.
- A forwarded chat record (聊天记录) needs no fetch: its lines are in the message, shown as text.
- Limits: a CDN object of at most 25 MB (one ordinary transfer; a bigger file or video is left with its reason), a
  voice note of at most 60 s. WeChat keeps media only for a while: what it no longer has is said so. Local copies go
  after MEDIA_KEEP_DAYS.
- A failure leaves the placeholder with the reason: "[图片]（没能下载：文件已过期，微信服务器上取不到了）".
"""

from __future__ import annotations

import base64
import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from .native import clean_env

log = logging.getLogger("openmate.wechat.media")

MOST = 25 * 1024 * 1024  # one ordinary CDN transfer (matewechat-native's limit too)
MEDIA_KEEP_DAYS = 30
MEDIA_TOTAL_MOST = 2 << 30  # the local copies together: beyond it the oldest go first (checked before each fetch)
ROOM_EVERY = 60.0  # how often the total is measured
MEDIA_WAIT = 900.0  # one CDN transfer may take this long (25 MB on a slow line; it waits for a free slot too)
VOICE_TEXT_WAIT = 120.0
NO_VOICE_COMMAND = "没有转文字：设置里没有配语音转文字命令"
FRAME_WAIT = 30.0
RECORD_LINES = 60
RECORD_CHARS = 4000
RECORD_FULL_CHARS = 512 << 10  # 512 KiB safety ceiling when rendering full forwarded records for spill-to-disk
WORKERS = 2
KINDS = ("image", "voice", "video", "file")
MEDIA_CACHE = "cache/media"  # Persona excludes the top-level cache directory from upgrade backups
RESTORED_MEDIA_PREFIX = "media-restored-"
MEDIA_MERGE_PREFIX = ".media-merge-"

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS media (
        id TEXT PRIMARY KEY, state TEXT NOT NULL, files TEXT NOT NULL DEFAULT '{}', note TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL)""",
)

# What a file's first bytes say it is: (extension, mime)
MAGIC = (
    (b"\xff\xd8\xff", ("jpg", "image/jpeg")),
    (b"\x89PNG\r\n\x1a\n", ("png", "image/png")),
    (b"GIF87a", ("gif", "image/gif")),
    (b"GIF89a", ("gif", "image/gif")),
    (b"BM", ("bmp", "image/bmp")),
)
MIMES = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
         "heic": "image/heic", "wav": "audio/wav", "mp4": "video/mp4", "pdf": "application/pdf",
         "txt": "text/plain", "md": "text/markdown", "csv": "text/csv", "json": "application/json",
         "zip": "application/zip", "doc": "application/msword", "xls": "application/vnd.ms-excel",
         "ppt": "application/vnd.ms-powerpoint",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation"}
RECORD_TYPES = {"1": "", "2": "[图片]", "3": "[语音]", "4": "[视频]", "5": "[链接]", "6": "[位置]", "8": "[文件]",
                "15": "[视频]", "17": "[聊天记录]", "19": "[小程序]", "22": "[视频号]", "47": "[表情]"}


def sniff(data: bytes) -> Tuple[str, str]:
    """(extension, mime) of a picture's bytes; ("", "") when it is not a picture this knows."""
    for head, kind in MAGIC:
        if data.startswith(head):
            return kind
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if data[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return "heic", "image/heic"
    return "", ""


def mime_of(path: str) -> str:
    ext = os.path.splitext(path)[1].lstrip(".").lower()
    return MIMES.get(ext, "application/octet-stream")


def safe_name(name: str, fallback: str) -> str:
    """A file name to keep on disk: no directories, no control characters, not hidden, bounded."""
    n = re.sub(r"[\x00-\x1f\x7f/\\:]", "_", (name or "").strip()).strip(". ")
    if not n:
        n = fallback
    if len(n) > 120:
        root, ext = os.path.splitext(n)
        n = root[: 120 - len(ext[:16])] + ext[:16]
    return n


def human_size(n: int) -> str:
    if n >= 1 << 20:
        return "%.1f MB" % (n / (1 << 20))
    if n >= 1 << 10:
        return "%d KB" % (n // 1024)
    return "%d 字节" % n


def find_ffmpeg() -> str:
    for p in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return ""


# ---------------------------------------------------------------- text


def record_text(media: dict, *, full: bool = False) -> str:
    """A forwarded chat record as lines: "[聊天记录] title（n 条）：" then "who（when）：text".

    When full=True, preserves all items and full text (bounded only by RECORD_FULL_CHARS) so tool-layer
    spill-to-disk handles oversized merged forwards losslessly, and explicitly annotates upstream truncation.
    """
    items = [i for i in media.get("items") or [] if isinstance(i, dict)]
    title = str(media.get("title") or "聊天记录")
    head = "[聊天记录] %s（%d 条）：" % (title, len(items)) if items else "[聊天记录] " + title
    lines = [head]
    chosen = items if full else items[:RECORD_LINES]
    for it in chosen:
        kind = str(it.get("type") or "")
        said = str(it.get("text") or "").strip()
        tag = RECORD_TYPES.get(kind, "[消息]")
        if kind == "8" and it.get("title"):
            said = "[文件] " + str(it.get("title"))
        elif kind == "17":
            said = "[聊天记录] " + str(it.get("title") or said)
        elif tag and kind != "1":
            said = (tag + " " + said).strip() if kind == "5" else tag
        who = str(it.get("who") or "").strip() or "未知"
        when = str(it.get("when") or "").strip()
        lines.append("%s%s：%s" % (who, "（%s）" % when if when else "", said.replace("\n", " ") or tag or "[消息]"))
    if not full and len(items) > RECORD_LINES:
        lines.append("……还有 %d 条" % (len(items) - RECORD_LINES))
    if not items and media.get("desc"):
        lines.append(str(media.get("desc")))
    source_cut = any(
        bool(media.get(k))
        for k in ("truncated", "source_truncated", "is_truncated", "bodyTruncated",
                  "body_truncated", "content_truncated", "clipped")
    )
    if source_cut:
        lines.append("（注：源合并转发数据本身已被上游截断，以上为上游提供的全部内容）")
    text = "\n".join(lines)
    if full:
        if len(text) > RECORD_FULL_CHARS:
            notice = "\n（注：单条合并转发超过 %d 字节上限，尾部已截断）" % RECORD_FULL_CHARS
            if source_cut:
                notice = "\n（注：源合并转发数据本身已被上游截断，且超过 %d 字节上限，尾部已截断）" % RECORD_FULL_CHARS
            return text[: max(1, RECORD_FULL_CHARS - len(notice))] + notice
        return text
    return text if len(text) <= RECORD_CHARS else text[: RECORD_CHARS - 1] + "…"


def render(ev: dict, row: Optional[dict], *, full_record: bool = True) -> str:
    """The message's text with what was fetched: local paths, a voice note's words, or why there is nothing."""
    media = ev.get("media") if isinstance(ev.get("media"), dict) else None
    base = str(ev.get("text") or "")
    if media is None:
        return base
    kind = media.get("kind")
    if kind == "record":
        return record_text(media, full=full_record)
    if kind not in KINDS:
        return base
    if kind == "voice" and media.get("ms"):
        base = "[语音 %d 秒]" % max(1, round(int(media["ms"]) / 1000))
    elif kind == "video" and media.get("seconds"):
        base = "[视频 %d 秒]" % int(media["seconds"])
    elif kind == "file":
        name = str(media.get("name") or "")
        base = "[文件] %s%s" % (name, "（%s）" % human_size(int(media["size"])) if media.get("size") else "")
    if row is None:
        return base
    files, note, state = row.get("files") or {}, row.get("note") or "", row.get("state")
    if state == "pending":
        base += "（正在下载）"
        files = {"transcript": files.get("transcript")}
    if state == "gone":
        return base + "（本地副本已按 %d 天清理）" % MEDIA_KEEP_DAYS
    parts: List[str] = []
    if kind == "image" and files.get("image"):
        what = "本地文件" if not files.get("thumbnail_only") else "本地文件（只有缩略图）"
        parts.append("%s：%s" % (what, files["image"]))
    elif kind == "voice":
        if files.get("audio"):
            parts.append("音频：%s" % files["audio"])
        if files.get("transcript"):
            parts.append("转文字：%s" % files["transcript"])
            if note == NO_VOICE_COMMAND:
                note = ""
    elif kind == "video":
        if files.get("cover"):
            parts.append("封面：%s" % files["cover"])
        if files.get("video"):
            parts.append("视频：%s" % files["video"])
        if files.get("frames"):
            parts.append("截图：%s" % "、".join(files["frames"]))
    elif kind == "file" and files.get("file"):
        parts.append("本地文件：%s" % files["file"])
    text = base + (" " + "；".join(parts) if parts else "")
    if note:
        text += "（%s）" % note
    return text


# ---------------------------------------------------------------- fetching


def restore_media_directory(media_dir: str) -> None:
    """Keep data/media paths valid across upgrades, rollbacks and the old external cache layout."""
    root = Path(media_dir)
    staged = root.with_name(".media-restoring")
    fd = os.open(root.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if root.is_symlink() and os.path.isabs(os.readlink(root)) and root.resolve() == root.parent.resolve() / MEDIA_CACHE:
            _cache_media(root)
            # Persona restores relative links only. Keep the original link usable until the replacement is ready.
            with tempfile.TemporaryDirectory(prefix=".media-link-", dir=root.parent) as temp:
                link = Path(temp) / root.name
                os.symlink(MEDIA_CACHE, link)
                os.replace(link, root)
            return
        if (root.is_symlink() and os.readlink(root) != MEDIA_CACHE) or (not os.path.lexists(root) and staged.exists()):
            _restore_media_link(root, staged)
        if not root.is_symlink() or os.readlink(root) == MEDIA_CACHE:
            _cache_media(root)
    finally:
        os.close(fd)


def _media_bytes(path: Path) -> int:
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        return sum(_media_bytes(entry) for entry in path.iterdir())
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def _same_media_bytes(source: Path, dest: Path) -> bool:
    with source.open("rb") as original, dest.open("rb") as copy:
        for chunk in iter(lambda: original.read(1 << 20), b""):
            if chunk != copy.read(len(chunk)):
                return False
        return not copy.read(1)


def _merge_media(root: Path, cached: Path, moved: List[Tuple[Path, Path]], redundant: List[Path]) -> int:
    """Move missing entries and collect copies and directories to clean up after the link is published."""
    size = 0
    for entry in root.iterdir():
        dest = cached / entry.name
        if not os.path.lexists(dest):
            size += _media_bytes(entry)
            os.rename(entry, dest)
            moved.append((entry, dest))
        else:
            source_info, dest_info = entry.lstat(), dest.lstat()
            if stat.S_ISDIR(source_info.st_mode) and stat.S_ISDIR(dest_info.st_mode):
                size += _merge_media(entry, dest, moved, redundant)
                redundant.append(entry)  # remove the directory only if nothing remains in it
            elif (stat.S_ISREG(source_info.st_mode) and stat.S_ISREG(dest_info.st_mode)
                  and source_info.st_size == dest_info.st_size and _same_media_bytes(entry, dest)):
                redundant.append(entry)
    return size


def _cache_media(root: Path) -> None:
    cached = root.parent / MEDIA_CACHE
    if cached.parent.is_symlink() or cached.is_symlink():
        raise OSError("WeChat media cache path is a symlink")
    cached.parent.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or not root.exists():
        cached.mkdir(mode=0o700, exist_ok=True)
        if not root.is_symlink():  # a new install or a move interrupted before the link was published
            os.symlink(MEDIA_CACHE, root)
        return

    if not root.is_dir():
        raise OSError("WeChat media path is not a directory")
    moved: List[Tuple[Path, Path]] = []
    redundant: List[Path] = []
    saved = cached
    try:
        if cached.exists():
            if not cached.is_dir():
                raise OSError("WeChat media cache path is not a directory")
            size = _merge_media(root, cached, moved, redundant)
            saved = Path(tempfile.mkdtemp(prefix=MEDIA_MERGE_PREFIX, dir=cached.parent)) / root.name
        else:
            size = _media_bytes(root)
        os.rename(root, saved)
        try:
            os.symlink(MEDIA_CACHE, root)
        except OSError:
            os.rename(saved, root)
            raise
    except OSError:
        for source, dest in reversed(moved):
            os.rename(dest, source)
        raise
    finally:
        if saved != cached and not os.path.lexists(saved):
            saved.parent.rmdir()  # a failed move or link left just the temporary directory

    kept = _finish_media_merge(root, saved, redundant) if saved != cached else None
    log.info("WeChat media moved to %s (%s)%s", MEDIA_CACHE, human_size(size),
             "; remaining restored entries kept in cache/" + kept.name if kept else "")


def _finish_media_merge(root: Path, saved: Path, redundant: List[Path]) -> Optional[Path]:
    for entry in redundant:
        old = saved / entry.relative_to(root)
        if old.is_dir():
            if not any(old.iterdir()):
                old.rmdir()
        else:
            old.unlink()
    if any(saved.iterdir()):
        # Only publish a restored directory once it contains a conflict.
        kept = saved.parent.with_name(RESTORED_MEDIA_PREFIX + saved.parent.name[len(MEDIA_MERGE_PREFIX):])
        os.rename(saved.parent, kept)
        return kept
    saved.rmdir()
    saved.parent.rmdir()
    return None


def _remove_restored_media(cache: Path, cutoff: Optional[float] = None) -> None:
    if cache.is_symlink() or not cache.is_dir():
        return
    for directory in cache.iterdir():
        if not directory.name.startswith((RESTORED_MEDIA_PREFIX, MEDIA_MERGE_PREFIX)):
            continue
        try:
            info = directory.lstat()
            if stat.S_ISDIR(info.st_mode) and (cutoff is None or info.st_mtime < cutoff):
                shutil.rmtree(directory)
        except FileNotFoundError:
            pass  # another cleanup already removed it


def _restore_media_link(root: Path, staged: Path) -> None:
    copying = root.with_name(".media-restore-copying")
    data_dir = root.parent.resolve()
    link = None
    target = None
    if root.is_symlink():
        link = root.readlink()
        legacy = Path(os.path.abspath(data_dir / link))
        cache = Path.home().resolve() / "Library" / "Caches" / "openmate-wechat"
        if (legacy.name != "media" or legacy.parent.parent != cache
                or not re.fullmatch(r"[0-9a-f]{12}", legacy.parent.name) or root.resolve() != legacy):
            return
        try:
            legacy.stat()
        except FileNotFoundError:
            pass  # a dangling link, including one left by a move to staging
        else:
            target = legacy
    if target is not None and (
        not target.is_dir() or data_dir.is_relative_to(target)
        or target.is_relative_to(data_dir / staged.name) or target.is_relative_to(data_dir / copying.name)
    ):
        raise OSError("WeChat media link must point to a separate directory")
    if staged.is_symlink():
        raise OSError("WeChat media restore staging path is a symlink")

    if staged.is_dir() and target is not None:
        try:
            _verify_media_copy(target, staged)
        except (_MediaCopyMismatch, FileNotFoundError):
            if _has_staged_only_entries(target, staged):
                raise OSError("WeChat media restore staging contains entries absent from the source; both copies kept")
            shutil.rmtree(staged)

    moved = False
    if not staged.is_dir():
        if target is None:
            staged.mkdir(mode=0o700)
        else:
            try:
                os.rename(target, staged)
            except OSError as e:
                if e.errno != errno.EXDEV:
                    raise
                if copying.is_symlink():
                    raise OSError("WeChat media restore copy path is a symlink")
                if copying.exists():
                    shutil.rmtree(copying)  # an interrupted copy left the source intact
                try:
                    shutil.copytree(target, copying, symlinks=True)
                    _verify_media_copy(target, copying)
                    os.rename(copying, staged)
                finally:
                    shutil.rmtree(copying, ignore_errors=True)
            else:
                moved = True

    # A directory cannot atomically replace a symlink. Keep the staged directory for the next start if interrupted.
    try:
        root.unlink(missing_ok=True)
        os.rename(staged, root)
    except OSError:
        try:
            if moved:
                os.rename(staged, target)
        finally:
            if link is not None and not root.is_symlink():
                root.symlink_to(link)
        raise
    if target is not None and not moved:
        try:
            shutil.rmtree(target)
        except OSError as e:
            log.warning("WeChat media restored to data/media, but the old cache could not be removed: %s", e)
            return


class _MediaCopyMismatch(OSError):
    pass


def _has_staged_only_entries(source: Path, staged: Path) -> bool:
    for entry in staged.iterdir():
        original = source / entry.name
        kind = stat.S_IFMT(entry.lstat().st_mode)
        try:
            original_kind = stat.S_IFMT(original.lstat().st_mode)
        except FileNotFoundError:
            return True
        if kind != original_kind or (kind == stat.S_IFDIR and _has_staged_only_entries(original, entry)):
            return True
    return False


def _verify_media_copy(source: Path, copied: Path) -> None:
    entries = list(source.iterdir())
    if {entry.name for entry in entries} != {entry.name for entry in copied.iterdir()}:
        raise _MediaCopyMismatch("WeChat media copy does not match the original")
    for entry in entries:
        other = copied / entry.name
        kind = stat.S_IFMT(entry.lstat().st_mode)
        if kind == stat.S_IFMT(other.lstat().st_mode):
            if kind == stat.S_IFDIR:
                _verify_media_copy(entry, other)
                continue
            if kind == stat.S_IFLNK and entry.readlink() == other.readlink():
                continue
            if kind == stat.S_IFREG and _same_media_bytes(entry, other):
                continue
        raise _MediaCopyMismatch("WeChat media copy does not match the original")


class FetchResult(NamedTuple):
    files: dict
    note: str
    retry_video: bool = False


class Fetcher:
    """Fetches media into `root` with the program, one message at a time per worker; tells `done(id)` after each."""

    def __init__(self, root: str, db_call: Callable[..., Any], call: Callable[..., dict],
                 done: Callable[..., None], voice_cmd: str = "",
                 owner_check: Optional[Callable[[str, Optional[int]], bool]] = None):
        self.root = root
        self._db = db_call  # (sql, args, fetch) → rows: the backend's store, under its lock
        self._call = call  # (op, timeout, **params) → answer; raises NativeError-like (kind, message)
        self._done = done
        self._owner_check = owner_check
        self.voice_cmd = (voice_cmd or "").strip()
        self._mu = threading.Lock()
        self._cv = threading.Condition(self._mu)
        self._queue: List[Tuple[str, dict, str, Optional[int]]] = []
        self._busy: set = set()
        self._workers = 0  # running workers, counted under the lock (one leaving can't strand a new request)
        self._closed = False
        self._finished = threading.Condition(threading.Lock())
        self._epoch = 0  # an account's fetches: another account signed in drops them (reset)
        self._active_owner: str = ""
        self._active_auth_gen: Optional[int] = None
        self._active_signed_out: bool = False
        self._recalled: set = set()  # messages recalled: their media is never fetched or served again
        self._room_at = 0.0
        self._clean_mu = threading.Lock()  # one clean-up at a time (by age, by room): measured and done together
        if not os.path.islink(root):
            try:
                os.makedirs(root, exist_ok=True)
                os.chmod(root, 0o700)
            except OSError:
                pass  # startup already reported the migration failure

    # ---- state

    def _stored_state(self, mid: str) -> Optional[dict]:
        rows = self._db("SELECT state, files, note, at FROM media WHERE id=?", (mid,), True)
        if not rows:
            return None
        state, files, note, at = rows[0]
        try:
            files = json.loads(files or "{}")
        except ValueError:
            files = {}
        return {"state": state, "files": files, "note": note, "at": at}

    def state(self, mid: str) -> Optional[dict]:
        result = self._stored_state(mid)
        if result and result["state"] in ("done", "pending"):
            files = result["files"]
            there = self._still_there(files)
            if "transcript" in files:
                there["transcript"] = files["transcript"]
            if not there and result["state"] == "done":
                return None  # the cache disappeared: treat it like a message we never fetched
            if "image" in there and "thumbnail_only" in files:
                there["thumbnail_only"] = files["thumbnail_only"]
            if there != files:
                result.update(files=there, missing_files=True)
        return result

    def _set(self, mid: str, state: str, files: dict, note: str) -> None:
        self._db("INSERT OR REPLACE INTO media (id, state, files, note, at) VALUES (?, ?, ?, ?, ?)",
                 (mid, state, json.dumps(files, ensure_ascii=False), note, time.time()), False)

    def pending(self) -> List[str]:
        return [r[0] for r in self._db("SELECT id FROM media WHERE state='pending'", (), True)]

    def path(self, mid: str, suffix: str) -> str:
        return os.path.join(self.root, safe_name(mid, "m") + suffix)

    def _owner_ok(self, owner: str, auth_gen: Optional[int]) -> bool:
        """Lock-free / external pre-check: MUST NEVER be called while holding self._cv (prevents AB-BA deadlock)."""
        if self._owner_check is None or (not owner and auth_gen is None):
            return True
        try:
            return bool(self._owner_check(owner, auth_gen))
        except Exception:
            return False

    def _owner_matches_locked(self, owner: str, auth_gen: Optional[int]) -> bool:
        """Pure in-memory owner/generation verification under self._cv (strict one-way lock order, zero callbacks)."""
        if not owner and auth_gen is None:
            return True
        if self._active_signed_out:
            return False
        if self._active_auth_gen is not None and auth_gen is not None and int(auth_gen) != self._active_auth_gen:
            return False
        if owner and self._active_owner and self._active_owner != owner:
            return False
        return True

    def set_owner(
        self,
        owner: str,
        auth_gen: int,
        *,
        signed_out: bool = False,
        reset: bool = False,
    ) -> None:
        """Update active account ownership and generation under self._cv (strict order: backend._auth_mu -> fetcher._cv)."""
        with self._cv:
            self._active_owner = str(owner or "")
            self._active_auth_gen = int(auth_gen)
            self._active_signed_out = bool(signed_out)
            if reset:
                self._epoch += 1
                self._queue.clear()
                self._recalled.clear()

    # ---- inline data (the event's "inline"): kept as a file, never in the database

    def keep_inline(self, mid: str, media: dict, data_b64: str, *, owner: str = "",
                    auth_gen: Optional[int] = None) -> None:
        if not self._owner_ok(owner, auth_gen):
            return
        try:
            data = base64.b64decode(data_b64, validate=True)
        except (ValueError, TypeError):
            return
        kind = media.get("kind")
        if kind == "voice" and data[1:10] == b"#!SILK_V3":
            name = self.path(mid, ".silk")
        elif kind == "image" and sniff(data)[0] in ("jpg", "png"):
            name = self.path(mid, "-inline." + sniff(data)[0])
        else:
            return
        if not self._owner_ok(owner, auth_gen):
            return
        try:
            with open(name, "wb") as f:
                f.write(data)
        except OSError:
            log.warning("a message's inline media could not be kept")

    # ---- the queue

    def want(self, mid: str, media: dict, force: bool = False, *, owner: str = "",
             auth_gen: Optional[int] = None) -> None:
        """Fetch this message's media (again when force), in the background, strictly bound to (owner, auth_gen)."""
        if not mid or not isinstance(media, dict) or media.get("kind") not in KINDS:
            return
        if not self._owner_ok(owner, auth_gen):
            return
        # read, mark pending and queue in one go: a clean-up in between cannot turn a queued request into "gone"
        # NEVER call external self._owner_ok while holding self._cv (strict lock order: _auth_mu -> _cv -> store._mu).
        with self._cv:
            if self._closed or mid in self._recalled or mid in self._busy or any(q[0] == mid for q in self._queue):
                return
            if not self._owner_matches_locked(owner, auth_gen):
                return
            st = self.state(mid)
            if st is not None and not force and st["state"] in ("done", "failed", "gone") and not st.get("missing_files"):
                return
            if st is None or force or st["state"] != "pending":
                if st and st.get("missing_files"):
                    st = self._stored_state(mid)  # keep the expected paths for the worker even if a copy is missing
                self._set(mid, "pending", (st or {}).get("files") or {}, "")
            self._queue.append((mid, media, str(owner or ""), auth_gen))
            self._cv.notify()
            if self._workers < WORKERS:
                self._workers += 1
                threading.Thread(target=self._work, name="matewechat-media", daemon=True).start()

    def wait(self, mid: str, timeout: float) -> Optional[dict]:
        """The state once this message's fetch has ended (or after timeout)."""
        deadline = time.time() + timeout
        while True:
            with self._mu:
                busy = mid in self._busy or any(q[0] == mid for q in self._queue)
            st = self.state(mid)
            if not busy and (st is None or st["state"] != "pending"):
                return st
            left = deadline - time.time()
            if left <= 0:
                return st
            with self._finished:
                self._finished.wait(min(left, 0.5))

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._queue.clear()
            self._cv.notify_all()

    def forget(self, mid: str, *, owner: str = "", auth_gen: Optional[int] = None) -> bool:
        """A message recalled: its media is not served any more, strictly gated by (owner, auth_gen).
        A stale recall from a previous account/generation NEVER deletes the active account's same-ID media."""
        if not mid:
            return False
        if not self._owner_ok(owner, auth_gen):
            return False
        with self._cv:
            if not self._owner_matches_locked(owner, auth_gen):
                return False
            self._recalled.add(mid)
            self._queue[:] = [q for q in self._queue if q[0] != mid]
            st = self._stored_state(mid)
            self._db("DELETE FROM media WHERE id=?", (mid,), False)
        self._remove(mid, (st or {}).get("files"))
        return True

    def reset(self) -> None:
        """Another account signed in: its queued fetches and recall set are dropped, and one running now keeps nothing."""
        with self._cv:
            self._epoch += 1
            self._queue.clear()
            self._recalled.clear()

    def clear_files(self) -> None:
        """Try to clear the previous account's files while preserving the managed media link."""
        root = Path(self.root)
        try:
            with self._clean_mu:
                cached = Path(os.path.realpath(root.parent)) / MEDIA_CACHE
                if not root.is_symlink():
                    target = root
                elif not cached.parent.is_symlink() and Path(os.path.realpath(root)) == cached:
                    target = cached
                else:
                    target = None  # an unmanaged link can point to a shared directory
                if target is not None:
                    shutil.rmtree(target, ignore_errors=True)
                    os.makedirs(target, mode=0o700, exist_ok=True)
                _remove_restored_media(cached.parent)
        except OSError as e:
            log.warning("WeChat media cleanup on account switch deferred: %s", e)

    def _work(self) -> None:
        while True:
            with self._cv:
                while not self._queue and not self._closed:
                    if not self._cv.wait(timeout=30) and not self._queue:
                        self._workers -= 1  # idle: the next want() starts a worker again
                        return
                if self._closed:
                    self._workers -= 1
                    return
                mid, media, owner, auth_gen = self._queue.pop(0)
                self._busy.add(mid)
                epoch = self._epoch
            stale = False
            before = {}
            try:
                if not self._owner_ok(owner, auth_gen):
                    stale = True
                    continue
                before = (self._stored_state(mid) or {}).get("files") or {}
                for gone in self.make_room():
                    self._tell(gone)
                if not self._owner_ok(owner, auth_gen):
                    stale = True
                    continue
                files, note, retry_video = self.fetch(mid, media)
                # Pre-check external owner callback OUTSIDE self._cv (never hold _cv while calling _owner_ok).
                owner_ext_ok = self._owner_ok(owner, auth_gen)
                # the check and the write under one lock: reset()/set_owner() waits for it without deadlock
                with self._cv:
                    stale = (
                        not owner_ext_ok
                        or epoch != self._epoch
                        or mid in self._recalled
                        or not self._owner_matches_locked(owner, auth_gen)
                    )
                    if not stale:
                        # what this fetch got, over what is still on disk from before (a cover fetched again while
                        # the video failed keeps the video)
                        kept = self._still_there(before)
                        merged = dict(kept)
                        if "transcript" in before:
                            merged["transcript"] = before["transcript"]
                        merged.update(files)
                        if files or kept:
                            if retry_video and "video" in before and "video" not in merged:
                                merged["video"] = before["video"]  # state() hides it and prompts another re-fetch
                            self._set(mid, "done", merged, note)
                        else:
                            self._set(mid, "failed", merged, note)
                if stale:
                    self._remove(mid, files)  # another account signed in meanwhile: nothing of this one's kept
            except Exception as e:  # noqa: BLE001
                log.exception("fetching a WeChat message's media failed")
                owner_ext_ok = self._owner_ok(owner, auth_gen)
                with self._cv:
                    stale = (
                        not owner_ext_ok
                        or epoch != self._epoch
                        or mid in self._recalled
                        or not self._owner_matches_locked(owner, auth_gen)
                    )
                    if not stale and not self._still_there(before):
                        transcript = {"transcript": before["transcript"]} if "transcript" in before else {}
                        self._set(mid, "failed", transcript, "下载出错：%s" % type(e).__name__)
            finally:
                with self._cv:
                    self._busy.discard(mid)
                with self._finished:
                    self._finished.notify_all()
            if not stale and self._owner_ok(owner, auth_gen):
                self._tell(mid, owner=owner, auth_gen=auth_gen)

    def _tell(self, mid: str, *, owner: str = "", auth_gen: Optional[int] = None) -> None:
        try:
            if owner or auth_gen is not None:
                try:
                    self._done(mid, owner=owner, auth_gen=auth_gen)
                    return
                except TypeError:
                    pass
            self._done(mid)
        except Exception:
            log.exception("the new text of a WeChat media message could not be passed on")

    def _still_there(self, files: Any) -> dict:
        """The entries of a files record whose copies are still on disk (frames: the ones still there)."""
        out: dict = {}
        if not isinstance(files, dict):
            return out
        for k in ("image", "audio", "cover", "video", "file", "frames"):
            p = files.get(k)
            if isinstance(p, str) and p.startswith(self.root + os.sep) and os.path.isfile(p):
                out[k] = p
            elif isinstance(p, list):
                there = [x for x in p if isinstance(x, str) and x.startswith(self.root + os.sep) and os.path.isfile(x)]
                if there:
                    out[k] = there
        return out

    # ---- one message

    def _cdn(self, quality: str, file_id: Any, key: Any, out: str, size: Any = None,
             md5: Any = None) -> Tuple[bool, str, bool]:
        """One CDN object into out: (ok, reason, retryable). Check size and MD5 when supplied."""
        if not file_id or not key:
            return False, "消息里没有下载信息", False
        params: Dict[str, Any] = {"quality": quality, "file_id": file_id, "aes_key": key, "path": out, "most": MOST}
        if size:
            params["size"] = int(size)
        if isinstance(md5, str) and md5:
            params["md5"] = md5
        try:
            self._call("media", MEDIA_WAIT, **params)
            return True, "", False
        except Exception as e:  # noqa: BLE001
            retryable = (getattr(e, "kind", "") in ("network", "timeout", "gone", "unreachable")
                         or isinstance(e, (TimeoutError, ConnectionError)))
            return False, reason(e), retryable

    def fetch(self, mid: str, media: dict) -> FetchResult:
        """The files and note for one message, including whether a missing video can be retried."""
        kind = media.get("kind")
        if kind == "image":
            return FetchResult(*self._image(mid, media))
        if kind == "voice":
            return FetchResult(*self._voice(mid, media))
        if kind == "video":
            return self._video(mid, media)
        if kind == "file":
            return FetchResult(*self._file(mid, media))
        return FetchResult({}, "")

    def _picture(self, raw_path: str, mid: str, suffix: str) -> Tuple[str, str]:
        """Name a fetched picture by what it is: (path, why not a picture)."""
        try:
            with open(raw_path, "rb") as f:
                head = f.read(16)
        except OSError:
            return "", "下载的文件读不出来"
        ext, _ = sniff(head)
        if not ext:
            os.remove(raw_path)
            if head.startswith(b"wxgf"):
                return "", "原图是微信专有格式（wxgf），读不了"
            return "", "下载的不是能识别的图片格式"
        final = self.path(mid, "%s.%s" % (suffix, ext))
        os.replace(raw_path, final)
        return final, ""

    def _image(self, mid: str, m: dict) -> Tuple[dict, str]:
        key = m.get("aes_key")
        why = ""
        for quality, fid, k in (("standard", m.get("mid"), key), ("original", m.get("big"), key),
                                ("thumbnail", m.get("thumb"), m.get("thumb_aes_key") or key)):
            if not fid:
                continue
            raw = self.path(mid, ".download")
            ok, w, _ = self._cdn(quality, fid, k, raw)
            if ok:
                pic, w = self._picture(raw, mid, "" if quality != "thumbnail" else "-thumb")
                if pic:
                    files: Dict[str, Any] = {"image": pic}
                    if quality == "thumbnail":
                        files["thumbnail_only"] = True
                        return files, ("原图没下载到：" + why) if why else ""
                    return files, ""
            why = why or w
        inline = [self.path(mid, "-inline." + e) for e in ("jpg", "png")]
        for p in inline:
            if os.path.isfile(p):
                return {"image": p, "thumbnail_only": True}, "原图没下载到：" + (why or "消息里没有下载信息")
        return {}, "没能下载：" + (why or "消息里没有下载信息")

    def _voice(self, mid: str, m: dict) -> Tuple[dict, str]:
        out = self.path(mid, ".wav")
        silk = self.path(mid, ".silk")
        why = ""
        ok = False
        if os.path.isfile(silk):
            try:
                self._call("voice", 60, silk=silk, path=out)
                ok = True
            except Exception as e:  # noqa: BLE001
                why = reason(e)
        if not ok and m.get("length"):
            try:
                extra = {"ref": str(m["ref"])} if m.get("ref") else {}  # AgentWechat's message id (hub.py)
                self._call("voice", 120, server_id=mid, length=int(m["length"]), path=out, **extra)
                ok = True
            except Exception as e:  # noqa: BLE001
                why = reason(e)
        if os.path.isfile(silk):
            try:
                os.remove(silk)
            except OSError:
                pass
        if not ok:
            return {}, "没能下载：" + (why or "消息里没有下载信息")
        files: Dict[str, Any] = {"audio": out}
        if not self.voice_cmd:
            return files, NO_VOICE_COMMAND
        text, why = self.transcribe(out)
        if text:
            files["transcript"] = text
            return files, ""
        return files, "转文字没成功：" + why

    def transcribe(self, wav: str) -> Tuple[str, str]:
        """The configured command (its words, then the WAV file's path) prints the words on stdout."""
        try:
            argv = shlex.split(self.voice_cmd) + [wav]
        except ValueError:
            return "", "语音转文字命令写得不对"
        try:
            # the same allow-listed environment as the WeChat program: the hub's token never reaches a local tool
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=VOICE_TEXT_WAIT, check=False, env=clean_env())
        except (OSError, subprocess.SubprocessError) as e:
            return "", "命令运行不了（%s）" % type(e).__name__
        text = r.stdout.decode("utf-8", "replace").strip()
        if r.returncode != 0 or not text:
            return "", "命令没有给出文字（退出码 %d）" % r.returncode
        return text[:4000], ""

    def _video(self, mid: str, m: dict) -> FetchResult:
        files: Dict[str, Any] = {}
        notes: List[str] = []
        retry_video = False
        key = m.get("aes_key")
        if m.get("thumb"):
            raw = self.path(mid, ".download")
            ok, w, _ = self._cdn("thumbnail", m.get("thumb"), m.get("thumb_aes_key") or key, raw)
            if ok:
                pic, w = self._picture(raw, mid, "-cover")
                if pic:
                    files["cover"] = pic
            if not files.get("cover"):
                notes.append("封面没下载到：" + w)
        size = int(m.get("size") or 0)
        if size > MOST:
            notes.append("视频 %s，超过 %d MB 上限，没有下载" % (human_size(size), MOST >> 20))
        elif m.get("url"):
            out = self.path(mid, ".mp4")
            ok, w, retry_video = self._cdn("video", m.get("url"), key, out, size or None)
            if ok:
                files["video"] = out
                frames, fw = self.frames(mid, out, int(m.get("seconds") or 0))
                if frames:
                    files["frames"] = frames
                elif fw:
                    notes.append(fw)
            else:
                notes.append("视频没下载到：" + w)
        else:
            notes.append("消息里没有视频的下载信息")
        return FetchResult(files, "；".join(notes), retry_video)

    def frames(self, mid: str, video: str, seconds: int) -> Tuple[List[str], str]:
        """Up to three stills from the video (at 10 %, 50 %, 90 %) with ffmpeg, when it is installed."""
        ff = find_ffmpeg()
        if not ff:
            return [], "没有装 ffmpeg，没抽截图"
        dur = seconds if seconds > 0 else 3
        out = []
        for i, at in enumerate((dur * 0.1, dur * 0.5, dur * 0.9), 1):
            path = self.path(mid, "-frame%d.jpg" % i)
            try:
                subprocess.run([ff, "-nostdin", "-v", "error", "-y", "-ss", "%.2f" % at, "-i", video, "-frames:v", "1",
                                "-vf", "scale='min(1280,iw)':-2", path], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=FRAME_WAIT, check=False,
                               env=clean_env())
            except (OSError, subprocess.SubprocessError):
                continue
            if os.path.isfile(path) and os.path.getsize(path) > 0:
                out.append(path)
        return out, "" if out else "截图没抽出来"

    def _file(self, mid: str, m: dict) -> Tuple[dict, str]:
        size = int(m.get("size") or 0)
        if size > MOST:
            return {}, "文件 %s，超过 %d MB 上限，没有下载" % (human_size(size), MOST >> 20)
        name = safe_name(str(m.get("name") or ""), "file" + ("." + str(m["ext"]) if m.get("ext") else ""))
        folder = self.path(mid, "")
        os.makedirs(folder, exist_ok=True)
        out = os.path.join(folder, name)
        ok, w, _ = self._cdn("file", m.get("url"), m.get("aes_key"), out, size or None, m.get("md5"))
        if not ok:
            try:
                os.rmdir(folder)
            except OSError:
                pass
            return {}, "没能下载：" + w
        return {"file": out}, ""

    # ---- local copies age out

    def _remove(self, mid: str, files: Any) -> int:
        """This message's local copies off the disk (only under root); the bytes freed."""
        paths = files if isinstance(files, dict) else {}
        doomed = [paths.get(k) for k in ("image", "audio", "cover", "video", "file")]
        doomed += list(paths.get("frames") or [])
        doomed += [self.path(mid, "-inline.jpg"), self.path(mid, "-inline.png")]
        folder = self.path(mid, "")
        if os.path.isdir(folder):
            doomed += [os.path.join(top, n) for top, _, names in os.walk(folder) for n in names]
        freed = 0
        for p in dict.fromkeys(x for x in doomed if isinstance(x, str)):
            if p.startswith(self.root + os.sep) and os.path.isfile(p):
                try:
                    size = os.path.getsize(p)
                    os.remove(p)
                    freed += size  # only what really went
                except OSError:
                    pass
        if os.path.isdir(folder):
            shutil.rmtree(folder, ignore_errors=True)
        return freed

    def _drop(self, rows: List[Tuple[str, str]]) -> List[str]:
        gone = []
        for mid, files in rows:
            try:
                paths = json.loads(files or "{}")
            except ValueError:
                paths = {}
            self._remove(mid, paths)
            self._set(mid, "gone", {}, "")
            gone.append(mid)
        return gone

    def prune(self, now: Optional[float] = None) -> List[str]:
        """Remove local copies older than MEDIA_KEEP_DAYS; the ids whose text changes."""
        cutoff = (now or time.time()) - MEDIA_KEEP_DAYS * 86400
        gone: List[str] = []
        with self._clean_mu:
            try:
                _remove_restored_media(Path(self.root).parent / "cache", cutoff)
            except OSError as e:
                log.warning("WeChat restored media cleanup deferred: %s", e)
            for mid, at in self._db("SELECT id, at FROM media WHERE state='done' AND at < ?", (cutoff,), True):
                if self._remove_if_unchanged(mid, at) is not None:
                    gone.append(mid)
        return gone

    def _remove_if_unchanged(self, mid: str, at: float) -> Optional[int]:
        """Remove a message's copies if nothing touched it since it was listed (not being fetched or waiting to
        be, still done, the same copy): the bytes freed, or None when left alone."""
        with self._cv:
            if mid in self._busy or any(q[0] == mid for q in self._queue):
                return None
            st = self._stored_state(mid)
            if not st or st["state"] != "done" or st["at"] != at:
                return None
            freed = self._remove(mid, st["files"])
            self._set(mid, "gone", {}, "")
            return freed

    def total(self) -> int:
        n = 0
        for top, _, names in os.walk(self.root):
            for name in names:
                try:
                    n += os.path.getsize(os.path.join(top, name))
                except OSError:
                    pass
        return n

    def make_room(self, most: int = 0) -> List[str]:
        """Beyond MEDIA_TOTAL_MOST on the disk (measured every ROOM_EVERY): the oldest copies go until it fits."""
        most = most or MEDIA_TOTAL_MOST
        if time.time() - self._room_at < ROOM_EVERY:
            return []
        self._room_at = time.time()
        gone: List[str] = []
        with self._clean_mu:  # the clean-up by age cannot run in between: what is measured is what is removed from
            over = self.total() - most
            if over <= 0:
                return []
            rows = self._db("SELECT id, at FROM media WHERE state='done' ORDER BY at", (), True)
            for mid, at in rows:
                if over <= 0:
                    break
                freed = self._remove_if_unchanged(mid, at)  # never one being fetched: its new copies are not old
                if freed is not None:
                    over -= freed
                    gone.append(mid)
        if gone:
            log.info("WeChat media: %d old local copies removed to stay under %d MB", len(gone), most >> 20)
        return gone


def reason(e: Exception) -> str:
    """Why a program request failed, in words (its message, or what an old program means)."""
    kind = getattr(e, "kind", "")
    if kind == "unsupported":
        return "微信组件版本太旧，还不能下载媒体（要 matewechat-native 0.1.10 或更新）"
    msg = getattr(e, "message", "") or str(e)
    return msg or type(e).__name__
