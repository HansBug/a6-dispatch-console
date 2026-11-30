"""Private atomic state, bounded daily operational journals and ingress log rotation."""

import contextlib
import fcntl
import json
import os
import re
import tempfile
from datetime import date, timedelta
from pathlib import Path

from dispatch import reconcile as rc

TOPICS = ("bids", "scores", "history", "incidents")


def encoded(row):
    return (
        json.dumps(row, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
        + b"\n"
    )


def replace_bytes(path, chunks):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    try:
        with os.fdopen(fd, "wb") as dest:
            for chunk in chunks:
                dest.write(chunk)
            dest.flush()
            os.fsync(dest.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


def save_lines(path, rows):
    replace_bytes(path, (encoded(r) for r in rows))


@contextlib.contextmanager
def lock(path):
    with path.open("a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


class Journal:
    def __init__(self, state, days=7, max_bytes=16 << 20):
        self.base = state / "logs"
        self.base.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.days, self.max_bytes = days, max_bytes

    def emit(self, topic, row, now):
        if topic not in TOPICS:
            raise ValueError("unknown log topic")
        data = encoded(dict(row, logged_at=rc.stamp(now)))
        if len(data) > self.max_bytes:
            raise ValueError("single journal entry exceeds configured daily cap")
        with lock(self.base / ".writer.lock"):
            folder = self.base / now.date().isoformat()
            folder.mkdir(mode=0o700, exist_ok=True)
            path = folder / (topic + ".jsonl")
            if path.exists() and path.stat().st_size + len(data) > self.max_bytes:
                # Keep complete recent records, leaving room for new ones.
                room = min(self.max_bytes // 2, self.max_bytes - len(data))
                with path.open("rb") as old:
                    offset = max(0, old.seek(0, 2) - room)
                    old.seek(offset)
                    if offset:
                        old.readline()
                    tail = old.read()
                replace_bytes(path, (tail, data))
            else:
                with path.open("ab") as dest:
                    dest.write(data)
                    dest.flush()
                    os.fsync(dest.fileno())

    def prune(self, now):
        threshold = now.date() - timedelta(days=self.days - 1)
        with lock(self.base / ".writer.lock"):
            for folder in self.base.iterdir():
                if (
                    not re.fullmatch(r"\d{4}-\d{2}-\d{2}", folder.name)
                    or folder.is_symlink()
                ):
                    continue
                if not folder.is_dir() or date.fromisoformat(folder.name) >= threshold:
                    continue
                for topic in TOPICS:
                    (folder / (topic + ".jsonl")).unlink(missing_ok=True)
                if not any(folder.iterdir()):
                    folder.rmdir()


def edge_files(state):
    folder = state / "edge-archive"
    return (
        sorted(folder.glob("????????T??????.??????Z.jsonl")) if folder.is_dir() else []
    )


def rotate_edge(state, now, chunk_bytes, keep_chunks, days):
    """Ingress opens the file in append mode on each event. Rename preserves open writes."""
    with lock(state / ".edge-rotate.lock"):
        edge = state / "edge.jsonl"
        edge.touch(mode=0o600, exist_ok=True)
        marker = state / "edge-rotation.json"
        day = now.date().isoformat()
        prev = rc.read_json(marker).get("day") if marker.exists() else None
        size = edge.stat().st_size
        if size and (size >= chunk_bytes or prev and prev != day):
            folder = state / "edge-archive"
            folder.mkdir(mode=0o700, exist_ok=True)
            archived = folder / now.strftime("%Y%m%dT%H%M%S.%fZ.jsonl")
            os.rename(edge, archived)
            edge.touch(mode=0o600, exist_ok=True)
        if prev != day:
            rc.atomic_json(marker, {"day": day})
        files = edge_files(state)
        cutoff = (now - timedelta(days=days)).strftime("%Y%m%dT%H%M%S")
        for i, entry in enumerate(files):
            if i < len(files) - keep_chunks or entry.name[:15] < cutoff:
                entry.unlink(missing_ok=True)


def scan_attempts(files, start, end, model, scan_bytes, source):
    rows = []
    remaining = scan_bytes
    for path in reversed(files):
        with path.open("rb") as handle:
            size = handle.seek(0, 2)
            if not size:
                continue
            if remaining <= 0:
                raise ValueError("dispatch journal exceeds configured scan bound")
            offset = max(0, size - remaining)
            handle.seek(max(0, offset - 1))
            chunk = handle.read(size - handle.tell())
        remaining -= size - offset
        if offset:
            chunk = chunk.partition(b"\n")[2]
        earliest = None
        # The final record can still be in progress in the open native or legacy file.
        for raw in chunk.split(b"\n")[:-1]:
            if not raw:
                continue
            event = rc.decode_json(raw)
            if source == "sub2_native" and event.get("source") != source:
                raise ValueError("invalid native dispatch source")
            began = rc.instant(event["ts"])
            duration = event["duration_ms"]
            if type(duration) not in (int, float) or not 0 <= duration < 31 * 86400000:
                raise ValueError("invalid dispatch duration")
            finished = began + timedelta(milliseconds=duration)
            earliest = min(earliest or finished, finished)
            if event.get("model") == model and start <= finished <= end:
                rows.append(dict(event, source=source))
        # Files rotate in completion order.
        if earliest is not None and earliest < start:
            break
        if offset:
            raise ValueError("dispatch tail incomplete for requested window")
    return rows


def dispatch_window(state, start, end, model, scan_bytes):
    """Union daily native completion files and retained historical ingress segments."""
    with lock(state / ".edge-rotate.lock"):
        threshold = start.strftime("%Y%m%dT%H%M%S")
        files = [p for p in edge_files(state) if p.name[:15] >= threshold]
        historical = state / "edge.jsonl"
        if historical.is_file():
            files.append(historical)
        rows = scan_attempts(files, start, end, model, scan_bytes, "legacy_edge")
    rows.extend(native_dispatch_window(state, start, end, model, scan_bytes))
    return sorted(rows, key=lambda row: (row["ts"], row["request_id"]))


def native_dispatch_window(state, start, end, model, scan_bytes):
    rows = []
    native = state / "native-dispatch"
    if native.is_dir():
        first, last = start.date().isoformat(), end.date().isoformat()
        segments = []
        for path in native.iterdir():
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:\.(\d{4}))?\.jsonl", path.name)
            if match and first <= match[1] <= last:
                segments.append((match[1], int(match[2] or 0), path))
        files = [path for _day, _segment, path in sorted(segments)]
        rows.extend(scan_attempts(files, start, end, model, scan_bytes, "sub2_native"))
    return sorted(rows, key=lambda row: (row["ts"], row["request_id"]))
