"""Getting the matewechat-native program onto this computer.

The program is built from native/matewechat-native in this repository and published as an asset of the GitHub
release `matewechat-native-v<version>`; its size and SHA-256 are pinned here, so the package decides exactly which
bytes run. It is fetched once in the background into the extension's data directory (a temporary file, checked, then
renamed into place), and used from there offline after that. The setting native_path (a developer's own build) skips
all of this.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import urllib.request
from typing import Optional

log = logging.getLogger("openmate.wechat.install")

VERSION = "0.1.13"
URL = "https://github.com/NginxL/openmate/releases/download/matewechat-native-v{version}/{name}"
ASSETS = {
    ("darwin", "arm64"): {
        "name": "matewechat-native-0.1.13-darwin-arm64",
        "sha256": "538603677ac30d5675f3093e6907b65fac3a20877bf126a8942fdbc850fb46fb",
        "size": 8365440,
    },
}
DOWNLOAD_TIMEOUT = 120.0
VERSION_DIR = re.compile(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
LSOF = shutil.which("lsof", path="/usr/sbin:/usr/bin:/sbin:/bin") or "/usr/sbin/lsof"


def host() -> tuple:
    return (sys.platform, platform.machine().lower())


def asset() -> Optional[dict]:
    return ASSETS.get(host())


def _running_versions(root: str) -> set:
    """Directories in use by a process on this Mac, including helpers left over from another extension version."""
    # Inspect mapped executables, not command args. A running executable can still be mapped after a reinstall
    # replaces its file. NUL-delimited names also handle spaces in a Persona data path.
    result = subprocess.run([LSOF, "-nP", "-d", "txt,cwd", "-F0fn"], capture_output=True, check=True,
                            timeout=10, env=dict(os.environ, LC_ALL="en_US.UTF-8"))
    fields = [field.removeprefix(b"\n") for field in result.stdout.split(b"\0")]
    paths = [(field[1:], name) for field, name in zip(fields, fields[1:]) if field.startswith(b"f")]
    if result.stderr or not paths:
        raise OSError("incomplete native process inspection")
    in_use = set()
    for kind, name in paths:
        if kind not in (b"cwd", b"txt") or not name.startswith(b"n/") or b"\\x" in name:
            raise OSError("unparseable native process path")
        path = Path(name[1:].decode("utf-8"))
        if kind == b"cwd":
            candidates = (path, *path.parents)
        elif path.name.startswith("matewechat-native-"):
            candidates = (path.parent,)
        else:
            continue
        for candidate in candidates:
            if VERSION_DIR.fullmatch(candidate.name) and os.path.samefile(candidate.parent, root):
                in_use.add(candidate.name)
    return in_use


def prune_versions(root: str, target: str = "") -> None:
    """Keep the pinned version, the newest other version, and any directories in use."""
    pinned = os.path.join(root, VERSION)
    if not target:
        a = asset()
        target = os.path.join(pinned, a["name"]) if a else ""
    # Leave manually linked installs alone, including a current binary linked to an older directory.
    if any(os.path.islink(path) for path in (root, pinned, target)):
        return
    try:
        current = tuple(map(int, VERSION.split(".")))
        if not VERSION_DIR.fullmatch(VERSION):
            raise ValueError("invalid pinned version %s" % VERSION)
        with os.scandir(root) as entries:
            versions = sorted((tuple(map(int, entry.name.split("."))), entry.path) for entry in entries
                              if VERSION_DIR.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False))
        newest_other = max((version for version, _ in versions if version != current), default=None)
        old = [path for version, path in versions if version != current and version != newest_other]
        if not old:
            return
        # Persona stops the old extension before launching this one. Its helper may still be exiting.
        in_use = _running_versions(root)
    except FileNotFoundError as e:
        if not os.path.isdir(root):  # a hub-only install may never have made this directory
            return
        log.warning("matewechat-native cleanup skipped: %s", e)
        return
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        log.warning("matewechat-native cleanup skipped: %s", e)
        return

    removed = []
    freed = 0
    for path in old:
        name = os.path.basename(path)
        if name in in_use:
            continue
        try:
            size = 0
            for top, _, files in os.walk(path):
                for file in files:
                    info = os.lstat(os.path.join(top, file))
                    if stat.S_ISREG(info.st_mode):
                        size += info.st_size
            shutil.rmtree(path)
        except OSError as e:
            log.warning("matewechat-native %s cleanup failed: %s", name, e)
            continue
        removed.append(name)
        freed += size
    if removed:
        log.info("matewechat-native removed versions %s (%d bytes freed)", ", ".join(removed), freed)


class Installer:
    """Makes sure the program is there; path() waits for it a little."""

    def __init__(self, data_dir: str, configured: str = ""):
        self.configured = configured.strip()
        self.dir = os.path.join(data_dir, "native", VERSION)
        self.error = ""
        self._done = threading.Event()
        self._started = False
        self._mu = threading.Lock()

    def target(self) -> str:
        a = asset()
        return os.path.join(self.dir, a["name"]) if a else ""

    def start(self) -> None:
        with self._mu:
            if self._started:
                return
            self._started = True
        if self.configured:
            if not os.path.isfile(self.configured):
                self.error = "设置里的微信组件路径不存在：%s" % self.configured
            self._done.set()
            return
        a = asset()
        if a is None:
            self.error = "微信组件只支持 Apple 芯片的 Mac（这台是 %s %s）" % host()
            self._done.set()
            return
        threading.Thread(target=self._install, args=(a,), name="matewechat-install", daemon=True).start()

    def path(self, wait: float = 8.0) -> str:
        self.start()
        if not self._done.wait(wait):
            raise _not_ready("微信组件还在下载，请稍后再试")
        if self.error:
            raise _not_ready(self.error)
        return self.configured or self.target()

    @staticmethod
    def _valid(path: str, a: dict) -> bool:
        if not os.path.isfile(path) or os.path.getsize(path) != a["size"]:
            return False
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest() == a["sha256"]

    def _install(self, a: dict) -> None:
        target = os.path.join(self.dir, a["name"])
        try:
            if not self._valid(target, a):
                self._fetch(a, target)
        except Exception as e:  # network, disk, checksum
            self.error = "下载微信组件失败（%s），重启扩展可以再试" % e
            log.warning("matewechat-native install failed: %s", e)
        finally:
            self._done.set()
        if not self.error:
            prune_versions(os.path.dirname(self.dir), target)

    def _fetch(self, a: dict, target: str) -> None:
        url = URL.format(version=VERSION, name=a["name"])
        tmp = None
        try:
            os.makedirs(self.dir, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".download-", dir=self.dir)
            h = hashlib.sha256()
            got = 0
            req = urllib.request.Request(url, headers={"User-Agent": "openmate-wechat"})
            # urllib follows GitHub's redirect to its asset host; a proxy from the environment is fine for this one
            with os.fdopen(fd, "wb") as out, urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp:
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > a["size"]:
                        raise ValueError("比预期的大")
                    h.update(chunk)
                    out.write(chunk)
            if got != a["size"] or h.hexdigest() != a["sha256"]:
                raise ValueError("校验不对（大小 %d，期望 %d）" % (got, a["size"]))
            os.chmod(tmp, 0o755)
            os.replace(tmp, target)
            tmp = None
            log.info("matewechat-native %s installed", VERSION)
        finally:
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


def _not_ready(message: str):
    from openmate_core.backend import BackendError

    return BackendError(message, "config")
