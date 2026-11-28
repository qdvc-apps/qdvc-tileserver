"""Background BLAKE3 hashing with progress, using the `b3sum` command.

The file is streamed into `b3sum -` so progress is exact and the job can be
cancelled. Pages already hashed are dropped from the page cache, so hashing a
130 GB build does not evict the live dataset's hot directory and tile pages.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

log = logging.getLogger("qdvc_tileserver")

CHUNK = 8 * 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def normalize_expected_hash(text: str) -> Optional[str]:
    """Accept a bare hash or `b3sum` output ("<hash>  <name>"). Return lowercase hex or None."""
    token = (text or "").strip().split()
    if not token:
        return None
    candidate = token[0].lower()
    return candidate if _HEX64.match(candidate) else None


def find_b3sum(configured: str) -> Optional[str]:
    if os.path.sep in configured:
        return configured if os.access(configured, os.X_OK) else None
    return shutil.which(configured)


@dataclass
class HashJob:
    filename: str
    path: str
    expected: str
    total: int
    started: float = field(default_factory=time.time)
    done: int = 0
    finished: Optional[float] = None
    computed: Optional[str] = None
    error: Optional[str] = None
    cancelled: bool = False

    @property
    def running(self) -> bool:
        return self.finished is None

    @property
    def percent(self) -> float:
        return 100.0 * self.done / self.total if self.total else 100.0

    @property
    def eta_seconds(self) -> Optional[int]:
        elapsed = time.time() - self.started
        if self.done <= 0 or elapsed < 2:
            return None
        rate = self.done / elapsed
        return int((self.total - self.done) / rate) if rate > 0 else None

    @property
    def matched(self) -> bool:
        return self.computed is not None and self.computed == self.expected


class Hasher:
    """Runs at most one hash job at a time."""

    def __init__(self, b3sum: str):
        self._b3sum = b3sum
        self._lock = threading.Lock()
        self._job: Optional[HashJob] = None
        self._cancel = threading.Event()

    def available(self) -> Optional[str]:
        return find_b3sum(self._b3sum)

    @property
    def job(self) -> Optional[HashJob]:
        return self._job

    def busy(self) -> bool:
        job = self._job
        return job is not None and job.running

    def start(self, filename: str, path: str, expected: str,
              on_done: Callable[[HashJob], None]) -> HashJob:
        exe = self.available()
        if exe is None:
            raise RuntimeError("b3sum is not installed (see docs/install.md)")
        with self._lock:
            if self.busy():
                raise RuntimeError("another hash check is already running")
            job = HashJob(filename=filename, path=path, expected=expected,
                          total=os.path.getsize(path))
            self._job = job
            self._cancel.clear()
        thread = threading.Thread(target=self._run, args=(job, exe, on_done),
                                  name="b3sum-" + filename, daemon=True)
        thread.start()
        return job

    def cancel(self) -> None:
        self._cancel.set()

    def _run(self, job: HashJob, exe: str, on_done: Callable[[HashJob], None]) -> None:
        log.info("hash check started: %s", job.filename)
        proc = None
        try:
            proc = subprocess.Popen([exe, "-"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            buf = bytearray(CHUNK)
            view = memoryview(buf)
            fd = os.open(job.path, os.O_RDONLY)
            try:
                _fadvise(fd, 0, 0, "POSIX_FADV_SEQUENTIAL")
                offset = 0
                while True:
                    if self._cancel.is_set():
                        job.cancelled = True
                        break
                    n = os.readv(fd, [buf])
                    if n == 0:
                        break
                    proc.stdin.write(view[:n])
                    _fadvise(fd, offset, n, "POSIX_FADV_DONTNEED")
                    offset += n
                    job.done = offset
            finally:
                os.close(fd)
            if job.cancelled:
                proc.kill()
                proc.communicate()
            else:
                out, err = proc.communicate()
                if proc.returncode != 0:
                    raise RuntimeError("b3sum failed: " + err.decode("utf-8", "replace").strip())
                job.computed = normalize_expected_hash(out.decode("ascii", "replace"))
                if job.computed is None:
                    raise RuntimeError("unexpected b3sum output: %r" % out[:100])
                if job.done != job.total:
                    raise RuntimeError("file size changed during hashing (still uploading?)")
        except Exception as exc:  # report every failure in the UI
            job.error = str(exc)
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()
        finally:
            job.finished = time.time()
            if job.cancelled:
                log.info("hash check cancelled: %s", job.filename)
            elif job.error:
                log.warning("hash check failed: %s: %s", job.filename, job.error)
            else:
                log.info("hash check %s: %s", "passed" if job.matched else "MISMATCH", job.filename)
            try:
                on_done(job)
            except Exception:
                log.exception("failed to record hash result for %s", job.filename)


def _fadvise(fd: int, offset: int, length: int, advice: str) -> None:
    value = getattr(os, advice, None)
    if value is not None and hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, offset, length, value)
        except OSError:
            pass
