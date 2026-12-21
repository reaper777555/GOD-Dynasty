"""Atomic private recovery files for activity that has not reached SQLite."""

from contextlib import suppress
import os
from pathlib import Path
import stat
from tempfile import mkstemp


def _sync_directory(directory: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


class PrivateActivityFile:
    def __init__(self, path: Path, *, max_bytes: int, error: type[RuntimeError]) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.error = error

    def _directory(self, *, create: bool) -> Path:
        directory = self.path.parent
        parent = directory.parent
        if parent.resolve() != parent:
            raise self.error("Activity journal parent must be a canonical path")
        try:
            parent_info = parent.stat()
        except FileNotFoundError:
            raise self.error("Activity journal parent is unavailable") from None
        if os.name == "posix" and (parent_info.st_uid not in {0, os.geteuid()} or parent_info.st_mode & 0o022):
            raise self.error("Activity journal parent is not protected")
        if create:
            try:
                directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            else:
                _sync_directory(parent)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_dev != parent_info.st_dev or (
            os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700)
        ):
            raise self.error("Activity journal directory is not private")
        return directory

    def read(self) -> bytes | None:
        try:
            self._directory(create=False)
            if not stat.S_ISREG(self.path.lstat().st_mode):
                raise self.error("Activity journal must be a private regular file")
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(self.path, flags), "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= self.max_bytes or (
                    os.name == "posix" and (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600)
                ):
                    raise self.error("Activity journal file is not private or exceeds capacity")
                data = stream.read(self.max_bytes + 1)
        except FileNotFoundError:
            return None
        if len(data) > self.max_bytes:
            raise self.error("Activity journal exceeds capacity")
        return data

    def replace(self, data: bytes) -> None:
        if not 0 < len(data) <= self.max_bytes:
            raise self.error("Activity journal exceeds capacity")
        directory = self._directory(create=True)
        descriptor, temporary = mkstemp(dir=directory, prefix=".pending-")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            _sync_directory(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)

    def unlink(self) -> None:
        self.path.unlink()
        _sync_directory(self.path.parent)
