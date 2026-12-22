"""Explicit project context and cross-process project ownership."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


@dataclass(frozen=True)
class ProjectContext:
    root: Path
    data_dir: Path
    python: str = sys.executable

    @classmethod
    def create(cls, root: str, data_dir: str | None = None):
        project = Path(root).resolve()
        if not project.is_dir():
            raise ValueError(f"Project directory does not exist: {project}")
        data = Path(data_dir) if data_dir else Path(".lounger")
        return cls(project, (project / data).resolve())


def _check_private(info: os.stat_result, path: Path, *, directory: bool = False) -> None:
    if directory:
        valid = stat.S_ISDIR(info.st_mode)
    else:
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if os.name == "posix":
        valid = valid and info.st_uid == os.geteuid() and not info.st_mode & 0o077
    else:
        valid = valid and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not valid:
        raise PermissionError(f"Unsafe Lounger lock path: {path}")


class ProjectLock:
    """Per-user OS lock keyed by canonical source path."""

    def __init__(self, context: ProjectContext):
        key = hashlib.sha256(os.path.normcase(str(context.root)).encode()).hexdigest()
        directory = Path.home() / ".lounger-locks"
        if not directory.is_absolute():
            raise PermissionError("Cannot resolve a private Lounger lock directory")
        self.path = directory / (key + ".lock")
        self.handle: BinaryIO | None = None

    def _open_lock(self) -> BinaryIO:
        directory = self.path.parent
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        _check_private(directory.lstat(), directory, directory=True)
        try:
            _check_private(self.path.lstat(), self.path)
        except FileNotFoundError:
            pass

        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            _check_private(os.fstat(fd), self.path)
        except OSError:
            os.close(fd)
            raise
        return os.fdopen(fd, "r+b")

    def acquire(self):
        handle = self._open_lock()
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                if not handle.read(1):
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                getattr(msvcrt, "locking")(handle.fileno(), getattr(msvcrt, "LK_NBLCK"), 1)
            else:
                import fcntl

                # POSIX-only API: absent from the typeshed stub on Windows.
                fcntl.flock(  # type: ignore[attr-defined]
                    handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB  # type: ignore[attr-defined]
                )
        except OSError as exc:
            handle.close()
            raise RuntimeError("This project already has a running Lounger runner") from exc
        self.handle = handle
        return self

    def close(self):
        if self.handle:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                getattr(msvcrt, "locking")(self.handle.fileno(), getattr(msvcrt, "LK_UNLCK"), 1)
            self.handle.close()
            self.handle = None
