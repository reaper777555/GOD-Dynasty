"""Keep a stalled service stderr from pausing the Discord event loop."""

import logging
import os
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager


_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_MAX_RECORD_BYTES = 16_384


def _write_stderr(data: bytes) -> None:
    # Avoid holding Python's buffered stderr lock while the kernel blocks.
    # The daemon writer may still be waiting here when the service exits.
    view = memoryview(data)
    while view:
        written = os.write(2, view)
        if not written:
            raise OSError("stderr did not accept data")
        view = view[written:]


class BotJournalHandler(logging.Handler):
    def __init__(self, write: Callable[[bytes], None] = _write_stderr, *, capacity: int = 256):
        if capacity < 1:
            raise ValueError("capacity must be positive")
        super().__init__()
        self.setFormatter(logging.Formatter(_FORMAT))
        self._write = write
        self._pending: queue.Queue[bytes] = queue.Queue(maxsize=capacity)
        self._stopping = threading.Event()
        self._dropped = 0
        self._writer = threading.Thread(target=self._drain, daemon=True, name="god-bot-journal")
        self._writer.start()

    def emit(self, record: logging.LogRecord) -> None:
        # Handler.handle() already serializes producers. The writer never holds
        # that lock during I/O. Do not retain traceback frames in the queue.
        if self._stopping.is_set() or self._pending.full():
            self._dropped += 1
            return
        try:
            message = self.format(record)
            data = message[:_MAX_RECORD_BYTES].encode("utf-8", "backslashreplace")
            if len(data) >= _MAX_RECORD_BYTES or len(message) > _MAX_RECORD_BYTES:
                data = data[:_MAX_RECORD_BYTES - 4].decode("utf-8", "ignore").encode("utf-8") + b"..."
            self._pending.put_nowait(data + b"\n")
        except Exception:
            # logging.Handler.handleError() itself writes to possibly stalled stderr.
            self._dropped += 1

    def _drain(self) -> None:
        while not (self._stopping.is_set() and self._pending.empty()):
            try:
                data = self._pending.get(timeout=0.1)
            except queue.Empty:
                continue
            self.acquire()
            try:
                dropped, self._dropped = self._dropped, 0
            finally:
                self.release()
            try:
                if dropped:
                    self._write(f"WARNING god.bot.journal dropped {dropped} diagnostic records\n".encode())
                    dropped = 0
                self._write(data)
            except Exception:
                self.acquire()
                try:
                    self._dropped += dropped + 1
                finally:
                    self.release()

    def stop(self, timeout: float = 1.0) -> None:
        self._stopping.set()
        self._writer.join(timeout=timeout)


@contextmanager
def bot_journal() -> Iterator[None]:
    root = logging.getLogger()
    previous_level = root.level
    previous = root.handlers[:]
    handler = BotJournalHandler()
    for existing in previous:
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        yield
    finally:
        root.removeHandler(handler)
        for existing in previous:
            root.addHandler(existing)
        root.setLevel(previous_level)
        handler.stop()
        handler.close()
