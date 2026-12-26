"""Manifest v2, atomic JSON persistence, and arft-style resume state tracking."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence

MANIFEST_NAME = "migrator-manifest.json"
STATE_NAME = ".migrator-state.json"
MANIFEST_VERSION = 2


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def build_manifest(
    device_model: str,
    device_code: str,
    mode: str,
    folders: Sequence[str],
    entries: Sequence[dict],
    checksums: bool = False,
    skip_thumbnails: bool = True,
) -> dict:
    return {
        "version": MANIFEST_VERSION,
        "created_at": dt.datetime.now().isoformat(),
        "device_model": device_model,
        "device_code": device_code,
        "mode": mode,
        "checksums_included": checksums,
        "skip_thumbnails": skip_thumbnails,
        "folders": list(folders),
        "total_files": len(entries),
        "total_bytes": sum(int(e.get("size", 0)) for e in entries),
        "entries": list(entries),
    }


class ResumeState:
    """Tracks completed files during backup so interrupted transfers resume instantaneously."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.completed: Dict[str, dict] = {}
        self._dirty = 0
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("completed"), dict):
                self.completed = data["completed"]
        except Exception:
            self.completed = {}

    def is_done(self, rel_path: str, size: int, mtime: int, local_path: Path) -> bool:
        rec = self.completed.get(rel_path)
        if not rec:
            return False
        if int(rec.get("size", -1)) != size or abs(int(rec.get("mtime", -1)) - mtime) > 2:
            return False
        if not local_path.exists():
            return False
        try:
            return local_path.stat().st_size == size
        except OSError:
            return False

    def mark_done(
        self,
        rel_path: str,
        stored_path: str,
        size: int,
        mtime: int,
        sha256: Optional[str] = None,
    ) -> None:
        rec = {"stored_path": stored_path, "size": size, "mtime": mtime}
        if sha256:
            rec["sha256"] = sha256
        self.completed[rel_path] = rec
        self._dirty += 1
        if self._dirty >= 50:
            self.flush()

    def flush(self) -> None:
        if self._dirty == 0 and self.path.exists():
            return
        atomic_write_json(self.path, {"version": MANIFEST_VERSION, "completed": self.completed})
        self._dirty = 0
