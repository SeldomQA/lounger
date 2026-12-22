"""
lounger cache — disk JSON cache, memory LRU cache and disk-pickle decorator.

Semantics (docs/development_plan.md §3.10):

- The disk cache is a single JSON file shared across test processes
  (``~/.lounger-cache/cache_data.json`` by default). Because tests run
  in (possibly) separate processes, **cached values survive between runs**;
  call ``cache.clear()`` between tests that must not share state.
- Optional TTL: ``cache.set({"k": v}, ttl=60)`` expires the value after 60s
  (lazy: checked on ``get``).
- Optional namespace: ``cache.set({"k": v}, namespace="myproject")`` stores
  under ``myproject:k``; ``get("k", namespace="myproject")`` reads it. The
  default (``namespace=None``) keeps the legacy flat behavior.
- A separate file lock serializes each set/clear across processes. Atomic
  replacement lets readers see a complete snapshot.
"""
import json
import os
import pickle
import re
import stat
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from functools import wraps as func_wraps
from pathlib import Path
from weakref import WeakKeyDictionary

from pytest_req.log import log

#: Marker keys used to wrap values with an expiry timestamp.
_VALUE_KEY = "__v__"
_EXPIRES_KEY = "__exp__"


def _is_private(info: os.stat_result) -> bool:
    if os.name == "posix":
        return info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0
    return not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _open_private(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


class Cache:
    """
    Disk Cache through JSON files.
    """

    _lock = threading.Lock()  # 类级别锁，保证进程内线程安全

    @staticmethod
    def _data_path(*, create: bool, filename: str = "cache_data.json") -> str:
        """Use only a private directory under the user's home, never shared temp."""
        directory = os.path.expanduser("~/.lounger-cache")
        if not os.path.isabs(directory):
            raise PermissionError("Cannot resolve a private cache directory")
        if create:
            try:
                os.mkdir(directory, mode=0o700)
            except FileExistsError:
                pass
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or not _is_private(info):
            raise PermissionError(f"Unsafe cache directory: {directory}")

        path = os.path.join(directory, filename)
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return path
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _is_private(info):
            raise PermissionError(f"Unsafe cache file: {path}")
        return path

    @classmethod
    @contextmanager
    def _process_lock(cls):
        # Keep this file in place: os.replace changes the JSON file's identity.
        path = cls._data_path(create=True, filename="cache_data.lock")
        with open(path, "a+b", opener=_open_private) as handle:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                yield  # Closing the handle releases flock, including on errors.

    @staticmethod
    def _wrap(value, ttl):
        """Wrap a value with an optional expiry timestamp."""
        entry = {_VALUE_KEY: value}
        if ttl is not None:
            entry[_EXPIRES_KEY] = time.time() + ttl
        return entry

    @staticmethod
    def _unwrap(entry):
        """
        Return the stored value, or None if the entry is missing/expired.

        Legacy raw values (stored without the wrapper by older versions) are
        returned as-is for backward compatibility.
        """
        if entry is None:
            return None
        if isinstance(entry, dict) and _VALUE_KEY in entry:
            expires = entry.get(_EXPIRES_KEY)
            if expires is not None and time.time() > expires:
                return None
            return entry[_VALUE_KEY]
        return entry  # legacy raw value

    @staticmethod
    def _key(name, namespace):
        """Apply the optional namespace prefix (``<namespace>:<key>``)."""
        if namespace is None:
            return name
        return f"{namespace}:{name}"

    @staticmethod
    def _read_all():
        """Read the whole cache file (dict)."""
        try:
            with open(Cache._data_path(create=False), "r", encoding="utf-8", opener=_open_private) as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except (FileNotFoundError, ValueError):
            pass
        return {}

    @staticmethod
    def _write_all(data: dict) -> None:
        """Publish only a complete, successfully closed JSON file."""
        path = Cache._data_path(create=True)
        directory = os.path.dirname(path)
        pending = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as temp:
                pending = Path(temp.name)
                json.dump(data, temp, ensure_ascii=False)
            os.replace(pending, path)
            pending = None
        finally:
            if pending is not None:
                pending.unlink(missing_ok=True)

    @classmethod
    def clear(cls, name: str | None = None, namespace: str | None = None) -> None:
        """
        Clear cached data.

        :param name: Key to clear; ``None`` clears everything.
        :param namespace: Optional namespace prefix.
        """
        with cls._lock, cls._process_lock():
            if name is None:
                cls._write_all({})
                log.info("💾 Clear all cache data.")
                return

            key = cls._key(name, namespace)
            save_data = cls._read_all()
            if key in save_data:
                del save_data[key]
                log.info("💾 Cleared cache entry")
                cls._write_all(save_data)

    @classmethod
    def set(cls, data: dict, ttl: float | None = None, namespace: str | None = None) -> None:
        """
        Set cached data.

        :param data: Mapping of ``key -> value`` to store.
        :param ttl: Optional TTL in seconds; the value expires after that.
        :param namespace: Optional namespace prefix (``<namespace>:<key>``).
        """
        with cls._lock, cls._process_lock():
            save_data = cls._read_all()
            # Both keys and values may contain credentials.
            for key, value in data.items():
                stored_key = cls._key(key, namespace)
                if stored_key not in save_data:
                    log.info("💾 Set cache entry")
                else:
                    log.info("💾 Update cache entry")
                save_data[stored_key] = cls._wrap(value, ttl)

            cls._write_all(save_data)

    @classmethod
    def get(cls, name=None, namespace: str | None = None):
        """
        Get cached data.

        :param name: Key to read; ``None`` returns the whole cache.
        :param namespace: Optional namespace prefix.
        :return: The stored value, or None if missing/expired.
        """
        with cls._lock:
            # Windows readers must close the file before another process replaces it.
            try:
                with cls._process_lock() if sys.platform == "win32" else nullcontext():
                    save_data = cls._read_all()
            except OSError:
                save_data = {}
            if name is None:
                # unwrap every entry (drop expired ones) for a clean view
                view = {
                    key: cls._unwrap(entry)
                    for key, entry in save_data.items()
                    if cls._unwrap(entry) is not None
                }
                log.debug(f"💾 Read {len(view)} cache entries")
                return view

            key = cls._key(name, namespace)
            value = cls._unwrap(save_data.get(key))
            if value is not None:
                # DEBUG: get() is a hot path (e.g. default_headers per request);
                # avoid INFO noise (docs/development_plan.md P2 logging)
                log.debug("💾 Cache hit")
            return value


cache = Cache()


def memory_cache(maxsize=None, typed=False):
    """ memory (Least-recently-used) cache decorator
    """
    return lru_cache(maxsize=maxsize, typed=typed)


class DiskCache:
    """
    Cache data to disk decorator.

    Entries are scoped to the working directory and function definition.
    Closures reuse results only for the lifetime of that function instance.
    """

    _NAMESPACE = uuid.UUID("c875fb30-a8a8-402d-a796-225a6b065cad")
    _closure_ids: WeakKeyDictionary = WeakKeyDictionary()
    # Match the exact UUIDv5 filename format produced by _cache_file.
    _CACHE_NAME = re.compile(
        r"(?P<func>.+)-[0-9a-f]{8}-[0-9a-f]{4}-5[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.cache"
    )

    def __init__(self, cache_path: str | None = None, ttl: float | None = None):
        """
        :param cache_path: Trusted directory for pickle files. Only use a
            custom path if untrusted users cannot modify it or its contents.
            Defaults to ~/.lounger-diskcache.
        :param ttl: Optional TTL in seconds; a cached file older than this is
            treated as expired and the wrapped function is re-run.
        """
        self._default_path = not cache_path
        if cache_path:
            self.cache_path = os.path.abspath(cache_path)
        else:
            self.cache_path = os.path.expanduser("~/.lounger-diskcache")
        self.ttl = ttl

    def _directory_ready(self, *, create: bool) -> bool:
        if not self._default_path:
            if create:
                os.makedirs(self.cache_path, mode=0o700, exist_ok=True)
            return os.path.isdir(self.cache_path)

        # Never fall back to the working directory or the old shared temp cache.
        if not os.path.isabs(self.cache_path):
            return False
        try:
            if create:
                try:
                    os.mkdir(self.cache_path, mode=0o700)
                except FileExistsError:
                    pass
            info = os.lstat(self.cache_path)
        except OSError:
            return False
        if not stat.S_ISDIR(info.st_mode):
            return False
        return _is_private(info)

    def _cache_file(self, func, args, kw):
        code = getattr(func, "__code__", None)
        location = (os.path.realpath(code.co_filename), code.co_firstlineno) if code else None
        closure_id = None
        if getattr(func, "__closure__", None):
            # Captured values can mutate during a call. Identify the closure
            # itself without retaining it or serializing its captured state.
            closure_id = self._closure_ids.get(func)
            if closure_id is None:
                closure_id = self._closure_ids.setdefault(func, uuid.uuid4())
        module = getattr(func, "__module__", None)
        qualname = getattr(func, "__qualname__", func.__name__)
        identity = (os.getcwd(), module, qualname, location, closure_id)
        params_uuid = uuid.uuid5(self._NAMESPACE, repr((identity, args, kw)))
        key = f"{func.__name__}-{params_uuid}.cache"
        return os.path.join(self.cache_path, key)

    def _is_fresh(self, cache_file) -> bool:
        if self.ttl is None:
            return True
        try:
            return (time.time() - os.path.getmtime(cache_file)) < self.ttl
        except OSError:
            return False

    def __call__(self, func):
        """
        Returns a wrapped function.
        If there is no cache on disk, the function is called to get the result, cached and returned
        If there is a cache on the disk, the cached result is returned directly
        :param func:
        """

        @func_wraps(func)
        def wrapper(*args, **kw):
            """
            wrapper
            """
            if not self._directory_ready(create=True):
                return func(*args, **kw)

            cache_file = self._cache_file(func, args, kw)

            try:
                if self._is_fresh(cache_file):
                    with open(cache_file, 'rb') as f:
                        return pickle.load(f)
            except BaseException as exc:
                log.warning(f"Disk cache read failed ({type(exc).__name__})")

            val = func(*args, **kw)
            try:
                with open(cache_file, 'wb') as f:
                    pickle.dump(val, f)
            except BaseException as exc:
                log.warning(f"Disk cache write failed ({type(exc).__name__})")
            return val

        return wrapper

    def clear(self, func_name: str | None = None) -> None:
        """Remove matching cache files only, preserving the directory and its other contents."""
        if not self._directory_ready(create=False):
            return
        if func_name is None:
            log.info("💾 Clear all function cache")
        else:
            log.info(f"💾 Clear function cache: {func_name}")
        with os.scandir(self.cache_path) as entries:
            for entry in entries:
                match = self._CACHE_NAME.fullmatch(entry.name)
                if not match or (func_name is not None and match["func"] != func_name):
                    continue
                if entry.is_file(follow_symlinks=False):
                    try:
                        os.unlink(entry.path)
                    except FileNotFoundError:
                        pass  # Another process already cleared this entry.


disk_cache = DiskCache
