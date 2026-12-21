"""Load only the LarkAgentX package and protobuf definitions that OpenMate uses."""

import ast
import hashlib
import importlib
import importlib.machinery
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import types


DIRECT_TYPES = (
    "feed.PushFeedCardsRequest",
    "messages.PushMessagesRequest",
    "messages.PushTopicMessages",
    "messages.PutMessageRequest",
    "thread.PushThreadUpdatedNotice",
    "pan.PutImageResponse",
    "pan.CreateFileUploadRequest",
    "pan.CreateFileUploadResponse",
    "pan.UploadFilePartResponse",
    "pan.CompleteFileUploadRequest",
    "pan.CompleteFileUploadResponse",
    "entities.RichTextElement",
    "entities.UniversalCardEntity",
    "entities.CardContent",
    "entities.GeneralCalendarContent",
    "chats.PushChatsRequest",
    "reactions.PushReactions",
    "docs.PushDocFeedRequest",
)
API_REQUESTS = (
    "messages.PullMessagesByIdsRequest",
    "messages.PutReadMessagesRequest",
    "messages.PullMessagesByPositionsRequest",
    "messages.EditMessageRequest",
    "messages.DeleteMessageRequest",
    "chatters.PullChattersByIdsRequest",
    "thread.PullThreadsByIDsRequest",
    "thread.PullThreadMessagesByPositionsRequest",
    "chats.PullChatsByIdsRequest",
    "chats.PullRecentChatsRequest",
    "chats.PullGroupChatsRequest",
    "chats.PullChatChattersRequest",
    "reactions.PutReactionRequest",
    "reactions.PullReactionsRequest",
    "reactions.DeleteReactionRequest",
    "feed.PullFeedCardsRequest",
    "feed.PullFeedCardsByIdsRequest",
    "feed.PullShortcutsRequest",
    "entities.BatchPullUniversalCardsByBizRequest",
    "usearch.UniversalSearchRequest",
    "messages.PullMessageReadStateRequest",
)
PRUNER_VERSION = b"1"

log = logging.getLogger("openmate.larkx")
_PROTO = "larkx.proto"
_ATTR = "lark_all_pb2"
_MODULE = _PROTO + "." + _ATTR
_PRUNER = Path(__file__).with_name("larkprune.py")
_lock = threading.RLock()
_shadow = None


def _only_reexports(source):
    try:
        tree = ast.parse(source)
        for index, node in enumerate(tree.body):
            if (index == 0 and isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)):
                continue
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                continue
            if (isinstance(node, ast.Assign)
                    and all(isinstance(target, ast.Name) and target.id.startswith("__") and target.id.endswith("__")
                            for target in node.targets)
                    and not any(isinstance(part, ast.Call) for part in ast.walk(node.value))):
                ast.literal_eval(node.value)
                continue
            return False
    except (SyntaxError, ValueError, TypeError, RecursionError):
        return False
    return True


def stub_package(name):
    """Defer a regular package's re-exports until a caller asks for one."""
    with _lock:
        if name in sys.modules:
            return
        spec = importlib.util.find_spec(name)
        if (spec is None or spec.submodule_search_locations is None or not spec.origin
                or Path(spec.origin).name != "__init__.py"
                or not isinstance(spec.loader, importlib.machinery.SourceFileLoader)):
            return
        if not _only_reexports(Path(spec.origin).read_bytes()):
            return
        module = importlib.util.module_from_spec(spec)
        init_lock = threading.RLock()
        started = False

        def module_getattr(attr):
            nonlocal started
            if attr.startswith("__"):
                raise AttributeError(attr)
            child = name + "." + attr
            if attr.isidentifier() and (child in sys.modules or importlib.util.find_spec(child) is not None):
                return importlib.import_module(child)
            with init_lock:
                if not started:
                    started = True
                    spec.loader.exec_module(module)
                    if vars(module).get("__getattr__") is module_getattr:
                        del module.__getattr__
                if attr in vars(module):
                    return vars(module)[attr]
                raise AttributeError(attr)

        module.__getattr__ = module_getattr
        sys.modules[name] = module


class _Namespace:
    def __init__(self, shadow, name, message):
        self._shadow = shadow
        self._name = name
        desc = message.DESCRIPTOR
        self._kept = set(desc.nested_types_by_name) | set(desc.enum_types_by_name)

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        with _lock:
            if self._shadow.real is None and name in self._kept:
                return getattr(self._shadow.classes[self._name], name)
            real = self._shadow.load_full(self._name + "." + name)
            return getattr(getattr(real, self._name), name)


class _Shadow:
    def __init__(self, proto, classes):
        self.proto = proto
        self.real = None
        self.reason = None
        self.classes = classes
        self.namespaces = {name: _Namespace(self, name, cls) for name, cls in classes.items()}
        self.module = types.ModuleType(_MODULE)
        self.module.__getattr__ = self.getattr

    def getattr(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        with _lock:
            if self.real is None and name in self.namespaces:
                return self.namespaces[name]
            return getattr(self.load_full(name), name)

    def load_full(self, reason):
        # Both callers hold _lock. The gateway may keep this shadow even after the import succeeds.
        if self.real is None:
            sys.modules.pop(_MODULE, None)
            try:
                self.real = importlib.import_module(_MODULE)
            except BaseException:
                sys.modules[_MODULE] = self.module
                setattr(self.proto, _ATTR, self.module)
                raise
            self.classes.clear()
            self.namespaces.clear()
            self.reason = reason
            log.warning("Loaded full LarkAgentX protobuf definitions for %s", reason)
        return self.real


def _cache_key(source, commands, manifest):
    source_hash = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(64 * 1024), b""):
            source_hash.update(chunk)
    pruner_hash = hashlib.sha256(_PRUNER.read_bytes()).digest()
    return hashlib.sha256(PRUNER_VERSION + manifest.encode("ascii") + source_hash.digest()
                          + hashlib.sha256(commands).digest() + pruner_hash).hexdigest()


def _build(source, cmd_map, manifest, path):
    with tempfile.TemporaryDirectory(prefix=".lark_all-", dir=path.parent) as directory:
        output = Path(directory) / path.name
        subprocess.run([sys.executable, "-I", "-B", str(_PRUNER), str(source), str(cmd_map), manifest, str(output)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=30)
        os.replace(output, path)


def _classes(blob, roots):
    from google.protobuf import descriptor_pool, message_factory

    pool = descriptor_pool.DescriptorPool()
    descriptor = pool.AddSerializedFile(blob)
    for name in roots:
        message_factory.GetMessageClass(pool.FindMessageTypeByName(descriptor.package + "." + name))
    return {name: message_factory.GetMessageClass(pool.FindMessageTypeByName(item.full_name))
            for name, item in descriptor.message_types_by_name.items()}


def _remove_interrupted_builds(directory):
    for orphan in directory.glob(".lark_all-*"):
        try:
            mode = orphan.lstat().st_mode
            if stat.S_ISDIR(mode):
                shutil.rmtree(orphan)
            elif stat.S_ISREG(mode):
                orphan.unlink()
        except FileNotFoundError:
            pass


def _cached_classes(data_dir, source, cmd_map):
    import fcntl

    manifest = json.dumps((DIRECT_TYPES, API_REQUESTS), separators=(",", ":"))
    commands = cmd_map.read_bytes()
    key = _cache_key(source, commands, manifest)
    by_request = json.loads(commands)["by_req"]
    roots = (*DIRECT_TYPES, *API_REQUESTS, *(by_request[name]["resp"] for name in API_REQUESTS))
    directory = Path(data_dir) / "cache"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory.chmod(0o700)
    path = directory / ("lark_all-" + key + ".pb")
    lock_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Clean up before creating this build's temporary paths, with other processes locked out.
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        _remove_interrupted_builds(directory)
        built = False
        for attempt in range(2):
            try:
                blob = path.read_bytes()
            except FileNotFoundError:
                _build(source, cmd_map, manifest, path)
                built = True
                blob = path.read_bytes()
            try:
                classes = _classes(blob, roots)
            except Exception:
                path.unlink(missing_ok=True)
                if attempt:
                    raise
            else:
                if built:
                    for old in directory.glob("lark_all-*.pb"):
                        if old != path:
                            old.unlink(missing_ok=True)
                return classes
    finally:
        os.close(lock_fd)


def install(data_dir):
    """Install the protocol subset if the full module has not been imported."""
    global _shadow
    with _lock:
        try:
            proto = sys.modules.get(_PROTO)
            if _MODULE in sys.modules or proto is None or _ATTR in vars(proto):
                return
            spec = importlib.util.find_spec(_MODULE)
            if spec is None or not spec.origin:
                return
            source = Path(spec.origin)
            cmd_map = source.with_name("cmd_map.json")
            if not (source.is_file() and cmd_map.is_file()):
                return
            classes = _cached_classes(data_dir, source, cmd_map)
            if _MODULE in sys.modules or _ATTR in vars(proto):
                return
            shadow = _Shadow(proto, classes)
            sys.modules[_MODULE] = shadow.module
            setattr(proto, _ATTR, shadow.module)
            _shadow = shadow
        except Exception as exc:
            log.warning("Could not install the LarkAgentX protobuf subset (%s)", type(exc).__name__)


def status():
    """Report whether the subset is active and what triggered a successful fallback."""
    with _lock:
        return {
            "installed": _shadow is not None and sys.modules.get(_MODULE) is _shadow.module,
            "fallback": _shadow is not None and _shadow.real is not None,
            "reason": _shadow.reason if _shadow is not None else None,
        }
