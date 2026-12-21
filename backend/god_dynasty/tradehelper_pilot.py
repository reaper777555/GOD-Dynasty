"""Load a pinned TradeHelper pilot installer from private release storage."""

from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import stat
import threading


PILOT_NAME = re.compile(r"(?:TradeHelper-GOD-Thin-Preview-|MajesticTrade_Setup_)([0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?:-r[1-9][0-9]{0,3})?)\.exe")
SHA256 = re.compile(r"[a-f0-9]{64}")
MAX_INSTALLER_BYTES = 128 * 1024 * 1024
_HASH_CHUNK_BYTES = 1024 * 1024
_META_CACHE_LOCK = threading.Lock()
_META_CACHE: dict[tuple[str, str, tuple], "TradeHelperPilotMetadata"] = {}


@dataclass(frozen=True, slots=True)
class TradeHelperPilotInstaller:
    filename: str
    version: str
    sha256: str
    body: bytes


@dataclass(frozen=True, slots=True)
class TradeHelperPilotMetadata:
    filename: str
    version: str
    sha256: str
    size_bytes: int
    path: Path


def _open_no_follow(path: Path) -> int:
    if os.name == "nt":
        return _open_windows_no_follow(path)
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("A no-follow file open is unavailable")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(path.anchor, flags | os.O_DIRECTORY)
    try:
        for segment in path.parts[1:-1]:
            child = os.open(segment, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(path.name, flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)


def _open_windows_no_follow(path: Path) -> int:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    for entry in (*reversed(path.parents), path):
        if entry.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Release paths cannot use Windows reparse points")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    # The final path is opened as a reparse point instead of following it if it was swapped.
    handle = create_file(str(path), 0x80000000, 1, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
    except OSError:
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle(handle)
        raise


def _file_identity(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _executable(data: bytes) -> bool:
    if len(data) < 68 or not data.startswith(b"MZ"):
        return False
    offset = int.from_bytes(data[60:64], "little")
    return offset >= 64 and data[offset:offset + 4] == b"PE\0\0"


def load_tradehelper_pilot(path: Path | None, digest: str | None, private_root: Path) -> TradeHelperPilotInstaller | None:
    if path is None or digest is None or not SHA256.fullmatch(digest):
        return None
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(private_root):
        return None
    name = PILOT_NAME.fullmatch(path.name)
    if name is None:
        return None
    try:
        initial = path.lstat()
        if not stat.S_ISREG(initial.st_mode) or not 1 <= initial.st_size <= MAX_INSTALLER_BYTES:
            return None
        with os.fdopen(_open_no_follow(path), "rb") as file:
            opened = os.fstat(file.fileno())
            if not stat.S_ISREG(opened.st_mode) or _file_identity(opened) != _file_identity(initial):
                return None
            data = file.read(opened.st_size + 1)
            if len(data) != opened.st_size or _file_identity(os.fstat(file.fileno())) != _file_identity(opened):
                return None
    except (OSError, ValueError):
        return None
    if not _executable(data) or not hmac.compare_digest(hashlib.sha256(data).hexdigest(), digest):
        return None
    return TradeHelperPilotInstaller(path.name, name[1], digest, data)


def load_tradehelper_pilot_metadata(
    path: Path | None, digest: str | None, private_root: Path,
) -> TradeHelperPilotMetadata | None:
    if path is None or digest is None or not SHA256.fullmatch(digest):
        return None
    if not path.is_absolute() or ".." in path.parts or not path.is_relative_to(private_root):
        return None
    name = PILOT_NAME.fullmatch(path.name)
    if name is None:
        return None
    try:
        initial = path.lstat()
        if not stat.S_ISREG(initial.st_mode) or not 1 <= initial.st_size <= MAX_INSTALLER_BYTES:
            return None
        identity = _file_identity(initial)
        cache_key = (str(path), digest, identity)
        with _META_CACHE_LOCK:
            cached = _META_CACHE.get(cache_key)
        if cached is not None:
            return cached
        hasher = hashlib.sha256()
        total = 0
        header = b""
        with os.fdopen(_open_no_follow(path), "rb") as file:
            opened = os.fstat(file.fileno())
            if not stat.S_ISREG(opened.st_mode) or _file_identity(opened) != identity:
                return None
            while True:
                chunk = file.read(_HASH_CHUNK_BYTES)
                if not chunk:
                    break
                if len(header) < 4096:
                    header += chunk[:4096 - len(header)]
                total += len(chunk)
                if total > opened.st_size:
                    return None
                hasher.update(chunk)
            if total != opened.st_size or _file_identity(os.fstat(file.fileno())) != identity:
                return None
    except (OSError, ValueError):
        return None
    if not _executable(header) or not hmac.compare_digest(hasher.hexdigest(), digest):
        return None
    meta = TradeHelperPilotMetadata(path.name, name[1], digest, total, path)
    with _META_CACHE_LOCK:
        if len(_META_CACHE) >= 16:
            _META_CACHE.clear()
        _META_CACHE[cache_key] = meta
    return meta
