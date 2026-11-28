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
FULL_LENGTH = 64
MIN_PREFIX = 8  # what the Protomaps builds page displays
_HEX = re.compile(r"^[0-9a-f]+$")
_LABELLED = re.compile(r"\bb3:\s*([0-9A-Fa-f]+)", re.IGNORECASE)


class HashInputError(ValueError):
    """The pasted text doesn't contain a usable BLAKE3 hash."""


def parse_b3sum_output(text: str) -> Optional[str]:
    """Parse `b3sum` output ("<64 hex>  <name>"); None unless it is a full hash."""
    token = (text or "").strip().split()
    if not token:
        return None
    candidate = token[0].lower()
    return candidate if len(candidate) == FULL_LENGTH and _HEX.match(candidate) else None


def parse_expected_hash(text: str) -> str:
    """Extract the expected BLAKE3 hash (or its leading characters) from pasted text.

    Accepts a full 64-character hash, `b3sum` output, a `b3:xxxxxxxx` value or a
    whole row copied from the Protomaps builds page, whose table shows only the
    first 8 characters of each hash. Returns lowercase hex, 8-64 characters.
    """
    text = (text or "").strip()
    if not text:
        raise HashInputError("Paste the BLAKE3 hash first.")
    labelled = _LABELLED.findall(text)
    if labelled:
        candidates = labelled
    else:
        if re.search(r"\bmd5:", text, re.IGNORECASE):
            raise HashInputError("That is the MD5 hash. Paste the b3: value (BLAKE3) instead.")
        candidates = [t for t in text.split() if _HEX.match(t.lower()) and len(t) >= MIN_PREFIX]
    if len(candidates) != 1:
        raise HashInputError("Couldn't find exactly one BLAKE3 hash in that text. Paste just the b3: value.")
    value = candidates[0].lower()
    if len(value) < MIN_PREFIX:
        raise HashInputError("That hash is too short: at least the %d characters shown on the "
                             "Protomaps builds page are needed." % MIN_PREFIX)
    if len(value) > FULL_LENGTH:
        raise HashInputError("That is longer than a BLAKE3 hash (%d characters)." % FULL_LENGTH)
    return value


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
        """True if the computed hash equals the expected one, or starts with the expected prefix."""
        return self.computed is not None and self.computed.startswith(self.expected)

    @property
    def partial(self) -> bool:
        return len(self.expected) < FULL_LENGTH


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
                job.computed = parse_b3sum_output(out.decode("ascii", "replace"))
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
            # Mark the job finished only once its result is recorded, so anything that sees
            # "not running" (the dashboard, the Switch button, tests) also sees the result.
            job.finished = time.time()


def _fadvise(fd: int, offset: int, length: int, advice: str) -> None:
    value = getattr(os, advice, None)
    if value is not None and hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, offset, length, value)
        except OSError:
            pass
