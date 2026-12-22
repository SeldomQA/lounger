"""
Cache semantics tests (docs/development_plan.md §3.10).

Covers:

- legacy behavior: set/get/clear with raw values stays compatible;
- TTL: values expire lazily on get;
- namespace: ``<namespace>:<key>`` isolation;
- concurrency: concurrent set/get from multiple threads does not lose data;
- DiskCache: TTL expiry + clear.
"""
import multiprocessing
import os
import pickle
import tempfile
import threading
import time
from types import FunctionType

import pytest

from lounger.utils import cache
from lounger.utils.cache import DiskCache

pytestmark = pytest.mark.usefixtures("private_home")


def test_json_cache_ignores_shared_temp(private_home, monkeypatch):
    shared = private_home / "cache_data.json"
    shared.write_text('{"token": "legacy"}', encoding="utf-8")
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(private_home))
    assert cache.get("token") is None
    cache.set({"token": "fresh"})
    assert cache.get("token") == "fresh"
    directory = private_home / ".lounger-cache"
    path = directory / "cache_data.json"
    assert path.is_file()
    if os.name == "posix":
        assert directory.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600
    cache.clear()
    assert shared.read_text(encoding="utf-8") == '{"token": "legacy"}'


@pytest.mark.parametrize("failure", ["serialization", "replace"])
def test_failed_json_write_preserves_cache(private_home, monkeypatch, failure):
    cache.set({"before": 42})
    path = private_home / ".lounger-cache" / "cache_data.json"
    original = path.read_bytes()

    def fail_replace(src, dst):
        raise OSError("replace failed")

    if failure == "serialization":
        with pytest.raises(TypeError):
            cache.set({"before": 0, "invalid": object()})
    else:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_replace)
            with pytest.raises(OSError, match="replace failed"):
                cache.clear()

    assert path.read_bytes() == original
    assert cache.get() == {"before": 42}
    assert set(path.parent.iterdir()) == {path, path.with_suffix(".lock")}
    cache.set({"after": "成功"})
    assert cache.get() == {"before": 42, "after": "成功"}


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions and links")
@pytest.mark.parametrize("unsafe", ["dir_link", "file_link", "hard_link", "shared_dir", "shared_file", "foreign"])
def test_json_cache_rejects_unsafe_storage(private_home, unsafe, monkeypatch):
    directory = private_home / ".lounger-cache"
    target = private_home / "target"
    target.mkdir(mode=0o700)
    if unsafe == "dir_link":
        directory.symlink_to(target)
    else:
        directory.mkdir(mode=0o700)
    path = directory / "cache_data.json"
    original = target / "original"
    original.write_text('{"token": "untrusted"}', encoding="utf-8")
    original.chmod(0o600)
    if unsafe == "file_link":
        path.symlink_to(original)
    elif unsafe == "hard_link":
        path.hardlink_to(original)
    else:
        original.rename(path)
    if unsafe == "shared_dir":
        directory.chmod(0o755)
    elif unsafe == "shared_file":
        path.chmod(0o644)
    elif unsafe == "foreign":
        other_uid = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: other_uid)

    assert cache.get("token") is None
    with pytest.raises(PermissionError):
        cache.set({"token": "fresh"})
    with pytest.raises(PermissionError):
        cache.clear()
    assert path.read_text(encoding="utf-8") == '{"token": "untrusted"}'


# ── legacy behavior (backward compatible) ─────────────────────────────────

def test_legacy_set_get_raw_values():
    cache.set({"key1": "value1", "key2": [1, 2, 3]})

    assert cache.get("key1") == "value1"
    assert cache.get("key2") == [1, 2, 3]


def test_legacy_clear_single_key():
    cache.set({"a": 1, "b": 2})
    cache.clear("a")

    assert cache.get("a") is None
    assert cache.get("b") == 2


def test_legacy_clear_all_and_get_all():
    cache.set({"a": 1})
    cache.clear()

    assert cache.get() == {}


def test_legacy_dict_value_not_confused_with_wrapper():
    """A plain dict stored as a value must survive the wrapper format."""
    cache.set({"user": {"name": "tom"}})

    assert cache.get("user") == {"name": "tom"}
    assert isinstance(cache.get("user"), dict)


# ── TTL ───────────────────────────────────────────────────────────────────

def test_ttl_expires_value(monkeypatch):
    import importlib
    cache_module = importlib.import_module("lounger.utils.cache")

    cache.set({"token": "abc"}, ttl=1)

    assert cache.get("token") == "abc"

    # simulate 2s passing (patch the time module used by the cache)
    real_time = time.time
    monkeypatch.setattr(cache_module.time, "time", lambda: real_time() + 2)

    assert cache.get("token") is None


def test_ttl_no_expiry_when_not_set():
    cache.set({"token": "abc"})  # no ttl → never expires

    assert cache.get("token") == "abc"


# ── namespace ─────────────────────────────────────────────────────────────

def test_namespace_isolates_keys():
    cache.set({"token": "project-a"}, namespace="proj_a")
    cache.set({"token": "project-b"}, namespace="proj_b")

    assert cache.get("token", namespace="proj_a") == "project-a"
    assert cache.get("token", namespace="proj_b") == "project-b"
    # flat namespace sees nothing (keys are prefixed)
    assert cache.get("token") is None


def test_namespace_clear_single_key():
    cache.set({"a": 1}, namespace="proj")
    cache.clear("a", namespace="proj")

    assert cache.get("a", namespace="proj") is None


def test_flat_and_namespaced_keys_coexist():
    cache.set({"k": "flat"})
    cache.set({"k": "nsp"}, namespace="ns")

    assert cache.get("k") == "flat"
    assert cache.get("k", namespace="ns") == "nsp"


# ── concurrency ───────────────────────────────────────────────────────────

def _update_cache(worker, barrier, rounds):
    for i in range(rounds):
        barrier.wait(timeout=15)
        if worker == 0:
            cache.clear(f"remove_{i}")
        else:
            cache.set({f"worker_{worker}_{i}": i})


def test_concurrent_processes_preserve_updates_and_deletions():
    rounds = 10
    cache.set({f"remove_{i}": i for i in range(rounds)})
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(3)
    workers = [ctx.Process(target=_update_cache, args=(n, barrier, rounds)) for n in range(3)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=30)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join()

    assert cache.get() == {f"worker_{n}_{i}": i for n in (1, 2) for i in range(rounds)}


@pytest.mark.skipif(os.name != "posix", reason="POSIX lock file permissions")
def test_unsafe_process_lock_prevents_unlocked_updates(private_home):
    cache.set({"existing": 1})
    lock = private_home / ".lounger-cache" / "cache_data.lock"
    assert lock.stat().st_mode & 0o777 == 0o600
    lock.chmod(0o666)
    with pytest.raises(PermissionError):
        cache.set({"new": 2})
    with pytest.raises(PermissionError):
        cache.clear()
    assert cache.get() == {"existing": 1}


def test_concurrent_set_does_not_lose_data():
    n_threads = 8
    per_thread = 25

    def writer(offset):
        for i in range(per_thread):
            cache.set({f"key_{offset}_{i}": i})

    threads = [threading.Thread(target=writer, args=(t,)) for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # every key written by every thread is present
    for t in range(n_threads):
        for i in range(per_thread):
            assert cache.get(f"key_{t}_{i}") == i


def test_concurrent_readers_while_writing():
    stop = threading.Event()
    errors = []

    def writer():
        for i in range(50):
            cache.set({"w": i})
            if stop.is_set():
                return

    def reader():
        try:
            while not stop.is_set():
                cache.get("w")
                cache.get("missing_key_xyz")
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=writer)] + [
        threading.Thread(target=reader) for _ in range(4)
    ]
    for t in threads:
        t.start()
    time.sleep(0.2)
    stop.set()
    for t in threads:
        t.join()

    assert not errors


# ── DiskCache TTL ─────────────────────────────────────────────────────────

def test_disk_cache_ttl_expiry(tmp_path):
    d = DiskCache(cache_path=str(tmp_path), ttl=0.05)

    calls = {"n": 0}

    @d
    def compute(x):
        calls["n"] += 1
        return x * 2

    assert compute(21) == 42
    assert calls["n"] == 1
    # within TTL → cached
    assert compute(21) == 42
    assert calls["n"] == 1

    time.sleep(0.1)
    # past TTL → recomputed
    assert compute(21) == 42
    assert calls["n"] == 2


def test_disk_cache_without_ttl_caches_forever(tmp_path):
    d = DiskCache(cache_path=str(tmp_path))  # no ttl

    calls = {"n": 0}

    @d
    def compute(x):
        calls["n"] += 1
        return x

    compute(1)
    compute(1)
    assert calls["n"] == 1


@pytest.mark.parametrize("difference", ["module", "qualname", "source", "line", "project"])
def test_disk_cache_separates_same_name_functions(tmp_path, monkeypatch, difference):
    disk = DiskCache(str(tmp_path))

    def compute():
        return __name__

    def make(label):
        code = compute.__code__
        if difference == "source":
            code = code.replace(co_filename=str(tmp_path / label / "helpers.py"))
        if difference == "line" and label == "second":
            code = code.replace(co_firstlineno=code.co_firstlineno + 1)
        func = FunctionType(code, {"__name__": label})
        func.__module__ = label if difference == "module" else "helpers"
        func.__qualname__ = f"{label}.compute" if difference == "qualname" else "compute"
        return disk(func)

    assert make("first")() == "first"
    if difference == "project":
        monkeypatch.chdir(tmp_path)
    assert make("second")() == "second"
    assert len(list(tmp_path.glob("compute-*.cache"))) == 2
    disk.clear("compute")
    assert not list(tmp_path.glob("compute-*.cache"))


def test_disk_cache_separates_closures_and_reuses_each_result(tmp_path):
    disk = DiskCache(str(tmp_path))
    calls = []

    def make(value):
        @disk
        def compute():
            calls.append(value)
            return value

        return compute

    first, second = make(1), make(2)
    assert [first(), second(), first(), second()] == [1, 2, 1, 2]
    assert calls == [1, 2]


@pytest.mark.parametrize("func_name", [None, "compute"])
def test_disk_cache_clear(tmp_path, func_name):
    d = DiskCache(cache_path=str(tmp_path))

    @d
    def compute(x):
        return x

    def compute_more(x):
        return x

    compute_more.__name__ = "compute-more"
    compute(1)
    compute(2)
    cached = list(tmp_path.glob("compute-*.cache"))
    assert len(cached) == 2
    d(compute_more)(1)
    other = next(tmp_path.glob("compute-more-*.cache"))
    files = [
        "notes.txt",
        "compute-report.csv",
        "compute-notes.cache",
        "compute-12345678-1234-4123-8123-123456789abc.cache",
    ]
    for name in files:
        (tmp_path / name).write_text("keep")
    nested = tmp_path / "compute-archive"
    nested.mkdir()
    backup = nested / cached[0].name
    backup.write_text("backup")

    d.clear(func_name)
    d.clear(func_name)
    assert tmp_path.is_dir()
    assert all(not path.exists() for path in cached)
    assert other.exists() == (func_name is not None)
    assert all((tmp_path / name).read_text() == "keep" for name in files)
    assert backup.read_text() == "backup"


@pytest.mark.skipif(os.name != "posix", reason="symlink permissions")
def test_disk_cache_clear_skips_links_and_directories(tmp_path):
    disk = DiskCache(str(tmp_path))

    def compute(x):
        return x

    target = tmp_path / "notes"
    target.write_text("keep")
    link = disk._cache_file(compute, (1,), {})
    directory = disk._cache_file(compute, (2,), {})
    os.symlink(target, link)
    os.mkdir(directory)
    disk.clear("compute")
    disk.clear()
    assert os.path.islink(link)
    assert os.path.isdir(directory)
    assert target.read_text() == "keep"


def test_disk_cache_ignores_legacy_directory(private_home, monkeypatch):
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(private_home))
    legacy = private_home / ".diskcache"
    legacy.mkdir()
    calls = []

    def compute():
        calls.append(1)
        return "fresh"

    old_file = DiskCache(str(legacy))._cache_file(compute, (), {})
    with open(old_file, "wb") as f:
        pickle.dump("untrusted", f)

    disk = DiskCache()
    assert disk(compute)() == "fresh"
    assert DiskCache()(compute)() == "fresh"
    assert len(calls) == 1
    if os.name == "posix":
        assert os.stat(disk.cache_path).st_mode & 0o077 == 0
    disk.clear()
    assert os.path.isfile(old_file)


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions")
@pytest.mark.parametrize("unsafe", ["symlink", "shared", "foreign"])
def test_disk_cache_skips_unsafe_directory(private_home, unsafe, monkeypatch):
    disk = DiskCache()
    target = private_home / "target"
    target.mkdir(mode=0o700)
    if unsafe == "symlink":
        os.symlink(target, disk.cache_path)
    else:
        os.mkdir(disk.cache_path, mode=0o700)
        if unsafe == "shared":
            os.chmod(disk.cache_path, 0o777)
        else:
            other_uid = os.geteuid() + 1
            monkeypatch.setattr(os, "geteuid", lambda: other_uid)

    def compute():
        return "fresh"

    existing = disk._cache_file(compute, (), {})
    with open(existing, "wb") as f:
        pickle.dump("untrusted", f)
    assert disk(compute)() == "fresh"
    assert disk(lambda: 42)() == 42
    disk.clear("compute")
    disk.clear()
    assert os.listdir(disk.cache_path) == [os.path.basename(existing)]


def test_cache_logs_omit_sensitive_data(monkeypatch):
    from lounger.utils.cache import log

    messages = []
    for level in ("info", "debug", "warning"):
        monkeypatch.setattr(log, level, lambda message: messages.append(str(message)))

    cache.set({"token": "secret-initial"})
    cache.set({"token": "secret-updated", "headers": {"Authorization": "Bearer secret-header"}})
    assert cache.get("token") == "secret-updated"
    assert cache.get()["headers"]["Authorization"] == "Bearer secret-header"
    cache.set({"secret-key": "value"})
    cache.clear("secret-key")
    assert messages
    assert "secret-" not in "\n".join(messages)


@pytest.mark.parametrize("operation", ["load", "dump"])
def test_disk_cache_warning_omits_exception_data(monkeypatch, operation):
    from lounger.utils.cache import log

    warnings = []
    monkeypatch.setattr(log, "warning", lambda message: warnings.append(str(message)))

    @DiskCache()
    def compute():
        return "secret-value"

    def fail(*args):
        raise ValueError("secret-value")

    if operation == "load":
        compute()
        warnings.clear()
    monkeypatch.setattr(pickle, operation, fail)
    assert compute() == "secret-value"
    assert any("ValueError" in message for message in warnings)
    assert "secret-value" not in "\n".join(warnings)
