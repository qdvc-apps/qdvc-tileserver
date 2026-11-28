"""Which archive is live, what is waiting in the inbox, and switching between them."""

from __future__ import annotations

import logging
import os
import re
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .hashing import Hasher, HashInputError, HashJob, parse_expected_hash
from .pmtiles import PMTilesError, PMTilesReader, summarize
from .state import StateStore

log = logging.getLogger("qdvc_tileserver")

FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.pmtiles$")
SUFFIX = ".pmtiles"


class DatasetError(Exception):
    """A user-facing problem with a requested dataset operation."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dataset_name(filename: str) -> str:
    return filename[: -len(SUFFIX)] if filename.endswith(SUFFIX) else filename


def major_version(version: Optional[str]) -> Optional[str]:
    if not version:
        return None
    return version.strip().lstrip("vV").split(".")[0] or None


@dataclass(frozen=True)
class Active:
    filename: str
    reader: PMTilesReader
    summary: Dict[str, Any]
    activated_at: Optional[str]
    blake3: Optional[str]
    blake3_partial: bool = False

    @property
    def name(self) -> str:
        return dataset_name(self.filename)


class DatasetManager:
    def __init__(self, config: Config, store: StateStore, hasher: Hasher):
        self.config = config
        self.store = store
        self.hasher = hasher
        self._active: Optional[Active] = None
        self._switch_lock = threading.Lock()
        self._summary_cache: Dict[Tuple[str, int, int], Any] = {}
        self.load_error: Optional[str] = None

    # ----- live dataset -------------------------------------------------

    @property
    def active(self) -> Optional[Active]:
        return self._active

    def load_from_state(self) -> None:
        state = self.store.read()
        filename = state.get("current")
        if not filename:
            self.load_error = None
            return
        path = os.path.join(self.config.data_dir, filename)
        try:
            reader = PMTilesReader(path, self.config.leaf_cache_size)
        except (OSError, PMTilesError) as exc:
            self.load_error = "Could not open the current dataset %s: %s" % (filename, exc)
            log.error(self.load_error)
            return
        record = state.get("files", {}).get(filename, {})
        self._active = Active(filename, reader, summarize(reader),
                              state.get("activated_at"), record.get("computed"),
                              bool(record.get("partial")))
        self.load_error = None
        log.info("serving dataset %s", filename)

    # ----- file records ---------------------------------------------------

    def _record_for(self, state: Dict[str, Any], filename: str, st: os.stat_result) -> Optional[Dict[str, Any]]:
        record = state.get("files", {}).get(filename)
        if record and record.get("size") == st.st_size and record.get("mtime_ns") == st.st_mtime_ns:
            return record
        return None

    def _summary(self, path: str, st: os.stat_result) -> Any:
        """Return a summary dict, or an error string if the file is not usable."""
        key = (path, st.st_size, st.st_mtime_ns)
        cached = self._summary_cache.get(key)
        if cached is None:
            try:
                reader = PMTilesReader(path, leaf_cache_size=0)
                try:
                    cached = summarize(reader)
                finally:
                    reader.close()
            except PMTilesError as exc:
                cached = str(exc)
            except OSError as exc:
                return "cannot read file: %s" % exc.strerror
            if len(self._summary_cache) > 64:
                self._summary_cache.clear()
            self._summary_cache[key] = cached
        return cached

    def record_hash_result(self, job: HashJob) -> None:
        if job.cancelled:
            return
        try:
            st = os.stat(job.path)
        except OSError:
            return
        summary = self._summary(job.path, st)

        def apply(state: Dict[str, Any]) -> None:
            files = state.setdefault("files", {})
            files[job.filename] = {
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "expected": job.expected,
                "computed": job.computed,
                "verified": bool(job.matched and not job.error),
                "partial": job.partial,
                "error": job.error,
                "checked_at": now_iso(),
                "summary": summary if isinstance(summary, dict) else None,
            }

        self.store.update(apply)

    # ----- listings -------------------------------------------------------

    def _check_name(self, filename: str) -> None:
        if not FILENAME_RE.match(filename or ""):
            raise DatasetError("Invalid file name.")

    def inbox_items(self) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Return (pmtiles items, names of other ignored files)."""
        state = self.store.read()
        items: List[Dict[str, Any]] = []
        ignored: List[str] = []
        try:
            names = sorted(os.listdir(self.config.inbox_dir))
        except FileNotFoundError:
            return items, ignored
        job = self.hasher.job
        now = time.time()
        for name in names:
            if name.startswith("."):
                continue  # rsync temp files, .rsync-partial/
            path = os.path.join(self.config.inbox_dir, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or not name.endswith(SUFFIX):
                ignored.append(name)
                continue
            item: Dict[str, Any] = {
                "filename": name, "name": dataset_name(name), "size": st.st_size,
                "mtime": st.st_mtime, "summary": None, "record": None, "message": "",
                "job": job if job is not None and job.filename == name else None,
                "major_change": False,
            }
            items.append(item)
            if not FILENAME_RE.match(name):
                item["status"] = "bad-name"
                item["message"] = "Rename it using only letters, digits, dot, underscore and hyphen."
                continue
            if now - st.st_mtime < self.config.upload_settle_seconds:
                item["status"] = "uploading"
                item["message"] = "Modified %d s ago; waiting for the upload to finish." % (now - st.st_mtime)
                continue
            if not os.access(path, os.R_OK):
                item["status"] = "unreadable"
                item["message"] = "The server cannot read this file. Fix: chmod g+r " + path
                continue
            summary = self._summary(path, st)
            if not isinstance(summary, dict):
                item["status"] = "invalid"
                item["message"] = summary
                continue
            item["summary"] = summary
            item["major_change"] = self._is_major_change(summary)
            if item["job"] is not None and item["job"].running:
                item["status"] = "checking"
                continue
            record = self._record_for(state, name, st)
            item["record"] = record
            if record is None:
                item["status"] = "ready"
            elif record.get("verified"):
                item["status"] = "verified"
            elif record.get("error"):
                item["status"] = "error"
                item["message"] = record["error"]
            else:
                item["status"] = "mismatch"
        return items, ignored

    def data_items(self) -> List[Dict[str, Any]]:
        state = self.store.read()
        items = []
        try:
            names = sorted(os.listdir(self.config.data_dir), reverse=True)
        except FileNotFoundError:
            return items
        active = self._active
        for name in names:
            if name.startswith(".") or not name.endswith(SUFFIX):
                continue
            path = os.path.join(self.config.data_dir, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            record = self._record_for(state, name, st)
            items.append({
                "filename": name, "name": dataset_name(name), "size": st.st_size,
                "record": record, "verified": bool(record and record.get("verified")),
                "current": active is not None and active.filename == name,
                "summary": (record or {}).get("summary"),
            })
        return items

    def _is_major_change(self, summary: Dict[str, Any]) -> bool:
        active = self._active
        if active is None:
            return False
        new, old = major_version(summary.get("basemap_version")), major_version(active.summary.get("basemap_version"))
        return bool(new and old and new != old)

    # ----- actions --------------------------------------------------------

    def start_check(self, filename: str, expected_text: str) -> HashJob:
        self._check_name(filename)
        try:
            expected = parse_expected_hash(expected_text)
        except HashInputError as exc:
            raise DatasetError(str(exc))
        path = os.path.join(self.config.inbox_dir, filename)
        try:
            st = os.stat(path)
        except OSError:
            raise DatasetError("%s is no longer in the inbox." % filename)
        summary = self._summary(path, st)
        if not isinstance(summary, dict):
            raise DatasetError("%s is not a usable PMTiles file: %s" % (filename, summary))
        try:
            return self.hasher.start(filename, path, expected, self.record_hash_result)
        except RuntimeError as exc:
            raise DatasetError(str(exc))

    def locate(self, filename: str) -> Tuple[str, str]:
        """Return (where, path) for a file in the inbox or data folder."""
        self._check_name(filename)
        for where, folder in (("inbox", self.config.inbox_dir), ("data", self.config.data_dir)):
            path = os.path.join(folder, filename)
            if os.path.isfile(path):
                return where, path
        raise DatasetError("%s was not found." % filename)

    def verified_record(self, filename: str, path: str) -> Dict[str, Any]:
        st = os.stat(path)
        record = self._record_for(self.store.read(), filename, st)
        if not record or not record.get("verified"):
            raise DatasetError("%s has not passed a hash check (or changed since it was checked)." % filename)
        return record

    def activate(self, filename: str) -> Active:
        with self._switch_lock:
            where, path = self.locate(filename)
            if self.hasher.busy() and self.hasher.job.filename == filename:
                raise DatasetError("Wait for the hash check of %s to finish." % filename)
            record = self.verified_record(filename, path)
            moved = False
            if where == "inbox":
                target = os.path.join(self.config.data_dir, filename)
                if os.path.exists(target):
                    raise DatasetError("data/%s already exists." % filename)
                os.rename(path, target)  # same filesystem: instant, keeps size and mtime
                moved, inbox_path, path = True, path, target
            try:
                reader = PMTilesReader(path, self.config.leaf_cache_size)
            except (OSError, PMTilesError) as exc:
                if moved:
                    os.rename(path, inbox_path)
                raise DatasetError("Could not open %s: %s" % (filename, exc))
            previous = self._active.filename if self._active else None
            activated_at = now_iso()

            def apply(state: Dict[str, Any]) -> None:
                if previous and previous != filename:
                    state["previous"] = previous
                state["current"] = filename
                state["activated_at"] = activated_at

            self.store.update(apply)
            # Swapping the reference is atomic; requests in flight keep the old reader.
            self._active = Active(filename, reader, summarize(reader), activated_at,
                                  record.get("computed"), bool(record.get("partial")))
            self.load_error = None
            log.info("activated dataset %s (previous: %s)", filename, previous)
            return self._active

    def delete(self, filename: str) -> str:
        with self._switch_lock:
            where, path = self.locate(filename)
            if self._active is not None and self._active.filename == filename and where == "data":
                raise DatasetError("%s is the live dataset; switch to another one first." % filename)
            job = self.hasher.job
            if job is not None and job.running and job.filename == filename:
                raise DatasetError("Cancel the hash check of %s first." % filename)
            os.unlink(path)

            def apply(state: Dict[str, Any]) -> None:
                state.get("files", {}).pop(filename, None)
                if state.get("previous") == filename:
                    state.pop("previous", None)

            self.store.update(apply)
            log.info("deleted %s/%s", where, filename)
            return where

    def disk_usage(self) -> Optional[Any]:
        try:
            return shutil.disk_usage(self.config.home)
        except OSError:
            return None
