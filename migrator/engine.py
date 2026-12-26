"""Hybrid Auto Transfer Engine combining:
- lrq3000/arft: chunked TAR streaming, atomic .part writes, resume state, 3x auto-retry
- ADB-Explorer: native `adb pull -a` direct raw transfer for full backup folders (Shifter/ROMShifter)
- Byte-exact shell,v2,raw over local ADB server (immune to Windows CRLF corruption)
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .adb_transport import (
    ID_CLOSE_STDIN,
    ID_EXIT,
    ID_STDERR,
    ID_STDIN,
    ID_STDOUT,
    AdbTransport,
    DeviceInfo,
    _recv_exact,
    encode_v2_packet,
)
from .naming import human_size, is_safe_relative, sanitize_relative, sh_quote, to_windows_rel
from .state import MANIFEST_NAME, STATE_NAME, ResumeState, atomic_write_json, build_manifest, sha256_file

BACKUP_HINT_NAMES = {"shifter", "romshifter", "swiftbackup", "alphabackup", "neo backup", "titaniumbackup", "migrate"}
MEDIA_FOLDER_NAMES = {"dcim", "pictures", "movies", "download", "music", "documents"}
SKIP_DIR_EXPR = "-name '.thumbnails' -o -name 'thumbnails' -o -name '.cache' -o -name '.transforms' -o -name '.picker_transcoded'"
TAR_CHUNK_BYTES = 512 * 1024 * 1024  # 512 MiB chunks for resumable reliability
MAX_RETRIES = 3


@dataclass
class FolderChoice:
    rel_path: str
    size_bytes: int
    raw_size_bytes: int
    tag: str = ""


class _CountingReader(io.RawIOBase):
    """Wraps a binary stream and invokes a callback with cumulative bytes read."""

    def __init__(self, inner, on_bytes: Callable[[int], None]) -> None:
        self._inner = inner
        self._on_bytes = on_bytes
        self.total = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        data = self._inner.read(size)
        if data:
            self.total += len(data)
            self._on_bytes(len(data))
        return data

    def readinto(self, b) -> int:
        data = self._inner.read(len(b))
        if not data:
            return 0
        n = len(data)
        b[:n] = data
        self.total += n
        self._on_bytes(n)
        return n


def parse_stat_entries(raw: str, base_root: str) -> List[dict]:
    """Parses `size|mtime|full_path` lines into clean manifest entries."""
    prefix = base_root.rstrip("/") + "/"
    entries: List[dict] = []
    for line in raw.splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        sz_s, mt_s, full = parts
        if not (sz_s.isdigit() and mt_s.isdigit()):
            continue
        if not full.startswith(prefix):
            continue
        rel = full[len(prefix):]
        if not is_safe_relative(rel):
            continue
        entries.append({"path": rel, "size": int(sz_s), "mtime": int(mt_s)})
    return entries


def chunk_entries(entries: Sequence[dict], max_bytes: int = TAR_CHUNK_BYTES, max_files: int = 800) -> List[List[dict]]:
    """Groups entries into bounded chunks so retries only redo the active chunk."""
    chunks: List[List[dict]] = []
    cur: List[dict] = []
    cur_bytes = 0
    for e in entries:
        sz = int(e.get("size", 0))
        if cur and (cur_bytes + sz > max_bytes or len(cur) >= max_files):
            chunks.append(cur)
            cur = []
            cur_bytes = 0
        cur.append(e)
        cur_bytes += sz
    if cur:
        chunks.append(cur)
    return chunks


def _estimate_dir_bytes(adb: AdbTransport, full_path: str, use_root: bool, skip_thumbs: bool) -> Tuple[int, int]:
    q = sh_quote(full_path)
    _, raw_s, _ = adb.shell(f"du -sk {q} 2>/dev/null | cut -f1", root=use_root, timeout=30)
    raw_kb = int(raw_s.strip().splitlines()[-1]) if raw_s.strip() and raw_s.strip().splitlines()[-1].isdigit() else 0
    raw_b = raw_kb * 1024
    if not skip_thumbs or raw_b == 0:
        return raw_b, raw_b
    # Subtract size of .thumbnails / thumbnails / .cache / .transforms inside this folder
    _, thumb_s, _ = adb.shell(
        f"find {q} -maxdepth 5 -type d \\( {SKIP_DIR_EXPR} \\) -prune -exec du -sk {{}} + 2>/dev/null | awk '{{s+=$1}} END {{print s+0}}'",
        root=use_root,
        timeout=30,
    )
    t_kb = int(thumb_s.strip().splitlines()[-1]) if thumb_s.strip() and thumb_s.strip().splitlines()[-1].isdigit() else 0
    vis_b = max(0, raw_b - t_kb * 1024)
    return vis_b, raw_b


def discover_folders(adb: AdbTransport, info: DeviceInfo, skip_thumbs: bool = True) -> List[FolderChoice]:
    use_root = adb.root_mode != "none"
    root = info.storage_root
    choices: List[FolderChoice] = []

    _, raw_top, _ = adb.shell(
        f"for d in {root}/*; do [ -d \"$d\" ] || continue; echo \"${{d#{root}/}}\"; done",
        root=use_root,
        timeout=20,
    )
    rel_top = [l.strip() for l in raw_top.splitlines() if l.strip() and not l.strip().startswith(".") and l.strip() != "Android"]
    for rel in rel_top:
        vis_b, raw_b = _estimate_dir_bytes(adb, f"{root}/{rel}", use_root, skip_thumbs)
        low = rel.lower()
        tag = "backup!" if any(k in low for k in BACKUP_HINT_NAMES) else ("media" if low in MEDIA_FOLDER_NAMES else "")
        choices.append(FolderChoice(rel, vis_b, raw_b, tag))

    _, raw_am, _ = adb.shell(
        f"if [ -d {root}/Android/media ]; then for d in {root}/Android/media/*; do [ -d \"$d\" ] || continue; echo \"Android/media/$(basename \"$d\")\"; done; fi",
        root=use_root,
        timeout=20,
    )
    for rel in (l.strip() for l in raw_am.splitlines() if l.strip()):
        vis_b, raw_b = _estimate_dir_bytes(adb, f"{root}/{rel}", use_root, skip_thumbs)
        if raw_b > 0:
            choices.append(FolderChoice(rel, vis_b, raw_b, "app-media"))

    choices.sort(key=lambda c: (0 if c.tag == "backup!" else 1, -c.size_bytes))
    return choices


def index_remote_folders(
    adb: AdbTransport,
    info: DeviceInfo,
    folders: Sequence[str],
    skip_thumbs: bool = True,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> List[dict]:
    use_root = adb.root_mode != "none"
    root = info.storage_root
    entries: List[dict] = []
    prune = f"\\( {SKIP_DIR_EXPR} \\) -prune -o " if skip_thumbs else ""
    total = len(folders)
    for i, rel in enumerate(folders, 1):
        if on_progress:
            on_progress(i - 1, total, f"Indexing {rel}")
        full = f"{root}/{rel}"
        cmd = f"if [ -d {sh_quote(full)} ]; then find {sh_quote(full)} {prune}-type f -exec stat -c '%s|%Y|%n' {{}} + 2>/dev/null; fi"
        _, raw, _ = adb.shell(cmd, root=use_root, timeout=180)
        entries.extend(parse_stat_entries(raw, root))
        if on_progress:
            on_progress(i, total, f"Indexed {rel}")
    return entries


def backup_turbo_tar(
    adb: AdbTransport,
    info: DeviceInfo,
    folders: Sequence[str],
    dest_root: Path,
    skip_thumbs: bool = True,
    compute_sha256: bool = False,
    on_index: Optional[Callable[[int, int, str], None]] = None,
    on_start_transfer: Optional[Callable[[int, int], None]] = None,
    on_transfer: Optional[Callable[[int, str], None]] = None,
    on_retry: Optional[Callable[[int, str], None]] = None,
) -> dict:
    """Fast, byte-exact chunked TAR stream backup via `adb exec-out` with atomic `.part` writes & resume."""
    use_root = adb.root_mode != "none"
    root = info.storage_root
    dest_root.mkdir(parents=True, exist_ok=True)
    files_dir = dest_root / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    state = ResumeState(dest_root / STATE_NAME)

    all_entries = index_remote_folders(adb, info, folders, skip_thumbs=skip_thumbs, on_progress=on_index)
    seen_lower: Dict[str, str] = {}
    planned: List[dict] = []
    pending: List[dict] = []
    skipped_bytes = 0
    total_bytes = sum(int(e["size"]) for e in all_entries)

    for e in all_entries:
        rel = e["path"]
        win_rel = to_windows_rel(rel, seen_lower)
        local_path = files_dir / Path(win_rel)
        rec = {"path": rel, "stored_path": win_rel, "size": int(e["size"]), "mtime": int(e["mtime"])}
        planned.append(rec)
        if state.is_done(rel, rec["size"], rec["mtime"], local_path):
            skipped_bytes += rec["size"]
        else:
            pending.append(rec)

    if on_start_transfer:
        on_start_transfer(total_bytes, skipped_bytes)

    pending_by_rel = {e["path"]: e for e in pending}
    chunks = chunk_entries(pending)
    errors: List[str] = []

    for chunk_idx, chunk in enumerate(chunks, 1):
        # Remove already-completed items if retrying
        remaining = [e for e in chunk if not state.is_done(e["path"], e["size"], e["mtime"], files_dir / Path(e["stored_path"]))]
        if not remaining:
            continue

        for attempt in range(1, MAX_RETRIES + 1):
            remaining = [e for e in remaining if not state.is_done(e["path"], e["size"], e["mtime"], files_dir / Path(e["stored_path"]))]
            if not remaining:
                break
            # Build remote file list via safe NUL-free newline temp file using shell v2
            list_file = f"/data/local/tmp/adbm-list-{os.getpid()}-{chunk_idx}.txt"
            list_payload = "\n".join(e["path"] for e in remaining) + "\n"
            try:
                _upload_text_v2(adb, list_file, list_payload, use_root)
                tar_cmd = f"cd {sh_quote(root)} && tar -cf - -T {sh_quote(list_file)}"
                proc = adb.open_exec_out(tar_cmd, root=use_root)
                assert proc.stdout is not None

                cur_label = f"chunk {chunk_idx}/{len(chunks)}"

                def _tick(n: int) -> None:
                    if on_transfer:
                        on_transfer(n, cur_label)

                reader = _CountingReader(proc.stdout, _tick)
                with tarfile.open(fileobj=reader, mode="r|") as tf:
                    for member in tf:
                        if not member.isfile():
                            continue
                        clean_rel = member.name.lstrip("./")
                        if not is_safe_relative(clean_rel):
                            continue
                        rec = pending_by_rel.get(clean_rel)
                        if rec is None:
                            continue
                        cur_label = clean_rel.rsplit("/", 1)[-1]
                        final_path = files_dir / Path(rec["stored_path"])
                        final_path.parent.mkdir(parents=True, exist_ok=True)
                        part_path = final_path.with_suffix(final_path.suffix + ".part")
                        src_f = tf.extractfile(member)
                        if src_f is None:
                            continue
                        hasher = hashlib.sha256() if compute_sha256 else None
                        with part_path.open("wb") as out_f:
                            while True:
                                buf = src_f.read(256 * 1024)
                                if not buf:
                                    break
                                out_f.write(buf)
                                if hasher:
                                    hasher.update(buf)
                        # Verify exact byte count before atomic finalize
                        if part_path.stat().st_size != member.size:
                            part_path.unlink(missing_ok=True)
                            raise IOError(f"Truncated extraction for {clean_rel}")
                        mtime = int(member.mtime) if member.mtime else rec["mtime"]
                        try:
                            os.utime(part_path, (mtime, mtime))
                        except OSError:
                            pass
                        os.replace(part_path, final_path)
                        state.mark_done(
                            rec["path"],
                            rec["stored_path"],
                            rec["size"],
                            mtime,
                            hasher.hexdigest() if hasher else None,
                        )
                stderr_text = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                rc = proc.wait(timeout=30)
                state.flush()
                if rc != 0 and any(not state.is_done(e["path"], e["size"], e["mtime"], files_dir / Path(e["stored_path"])) for e in remaining):
                    raise RuntimeError(f"tar exited {rc}: {stderr_text.strip()[:200]}")
                break
            except Exception as ex:
                state.flush()
                if attempt == MAX_RETRIES:
                    errors.append(f"Chunk {chunk_idx}: {ex}")
                else:
                    if on_retry:
                        on_retry(attempt, str(ex))
                    time.sleep(2 * attempt)
            finally:
                try:
                    adb.shell(f"rm -f {sh_quote(list_file)}", root=use_root, timeout=10)
                except Exception:
                    pass

    # Finalize manifest with verified entries
    final_entries: List[dict] = []
    missing = 0
    for rec in planned:
        saved = state.completed.get(rec["path"])
        lp = files_dir / Path(rec["stored_path"])
        if saved and lp.exists() and lp.stat().st_size == rec["size"]:
            entry = {
                "path": rec["path"],
                "stored_path": rec["stored_path"],
                "size": rec["size"],
                "mtime": saved.get("mtime", rec["mtime"]),
            }
            if saved.get("sha256"):
                entry["sha256"] = saved["sha256"]
            final_entries.append(entry)
        else:
            missing += 1

    manifest = build_manifest(
        device_model=info.model,
        device_code=info.device,
        mode="tar-stream-v2",
        folders=list(folders),
        entries=final_entries,
        checksums=compute_sha256,
        skip_thumbnails=skip_thumbs,
    )
    atomic_write_json(dest_root / MANIFEST_NAME, manifest)
    state.flush()
    return {
        "dest_root": str(dest_root),
        "total_planned": len(planned),
        "total_saved": len(final_entries),
        "missing": missing,
        "total_bytes": manifest["total_bytes"],
        "errors": errors,
    }


def _upload_text_v2(adb: AdbTransport, remote_path: str, content: str, use_root: bool) -> None:
    """Writes UTF-8 text atomically to Android via byte-exact shell,v2,raw (no CRLF)."""
    data = content.encode("utf-8")
    sock = adb.open_v2_shell(f"cat > {sh_quote(remote_path)}", root=use_root, timeout=60.0)
    try:
        offset = 0
        chunk_sz = 32 * 1024
        while offset < len(data):
            part = data[offset:offset + chunk_sz]
            sock.sendall(encode_v2_packet(ID_STDIN, part))
            offset += len(part)
        sock.sendall(encode_v2_packet(ID_CLOSE_STDIN, b""))
        stderr_buf = bytearray()
        exit_code = -1
        while True:
            try:
                hdr = _recv_exact(sock, 5)
            except ConnectionError:
                break
            pid, plen = struct.unpack("<BI", hdr)
            payload = _recv_exact(sock, plen) if plen else b""
            if pid == ID_STDERR:
                stderr_buf.extend(payload)
            elif pid == ID_EXIT:
                exit_code = payload[0] if payload else 0
                break
        if exit_code != 0:
            raise RuntimeError(f"Failed to upload file list: {stderr_buf.decode('utf-8', errors='replace')}")
    finally:
        sock.close()


def _stream_tar_restore_v2(
    adb: AdbTransport,
    target_root: str,
    files_dir: Path,
    entries: Sequence[dict],
    use_root: bool,
    on_bytes: Optional[Callable[[int, str], None]] = None,
) -> Tuple[int, str]:
    """Streams uncompressed TAR directly into Android `tar -xf -` over byte-exact shell,v2,raw.

    Preserves exact `mtime`, filenames, and directory layout with ZERO Windows CRLF corruption!
    """
    sock = adb.open_v2_shell(f"mkdir -p {sh_quote(target_root)} && tar -xf - -C {sh_quote(target_root)}", root=use_root, timeout=300.0)
    err_buf = bytearray()
    exit_code = -1
    reader_done = threading.Event()

    def _drain() -> None:
        nonlocal exit_code
        try:
            while True:
                try:
                    hdr = _recv_exact(sock, 5)
                except (ConnectionError, OSError):
                    break
                pid, plen = struct.unpack("<BI", hdr)
                payload = _recv_exact(sock, plen) if plen else b""
                if pid == ID_STDERR:
                    err_buf.extend(payload)
                elif pid == ID_EXIT:
                    exit_code = payload[0] if payload else 0
                    break
        finally:
            reader_done.set()

    drain_th = threading.Thread(target=_drain, daemon=True)
    drain_th.start()

    class _SockWriter(io.RawIOBase):
        def writable(self) -> bool:
            return True

        def write(self, b) -> int:
            raw = bytes(b)
            off = 0
            # Keep shell v2 packets comfortably within 64 KiB ADB max payload
            step = 32 * 1024
            while off < len(raw):
                part = raw[off:off + step]
                sock.sendall(encode_v2_packet(ID_STDIN, part))
                off += len(part)
                if on_bytes:
                    on_bytes(len(part), "")
            return len(raw)

    try:
        writer = _SockWriter()
        with tarfile.open(fileobj=writer, mode="w|") as tf:
            for e in entries:
                android_rel = sanitize_relative(e["path"])
                stored_rel = sanitize_relative(e.get("stored_path", e["path"]))
                lp = files_dir / Path(stored_rel)
                if not lp.exists():
                    continue
                if on_bytes:
                    on_bytes(0, android_rel.rsplit("/", 1)[-1])
                info = tarfile.TarInfo(name=android_rel)
                info.size = lp.stat().st_size
                info.mtime = int(e["mtime"])
                info.mode = 0o664
                with lp.open("rb") as fh:
                    tf.addfile(info, fh)
        sock.sendall(encode_v2_packet(ID_CLOSE_STDIN, b""))
        reader_done.wait(timeout=180.0)
    finally:
        sock.close()
        drain_th.join(timeout=2.0)

    return exit_code, err_buf.decode("utf-8", errors="replace").strip()


def restore_turbo_tar(
    adb: AdbTransport,
    info: DeviceInfo,
    backup_dir: Path,
    conflict: str = "resume",
    on_start: Optional[Callable[[int, int], None]] = None,
    on_bytes: Optional[Callable[[int, str], None]] = None,
    on_retry: Optional[Callable[[int, str], None]] = None,
) -> dict:
    """Restores a manifest-backed backup at wire speed with exact mtimes via shell,v2,raw."""
    mf_path = backup_dir / MANIFEST_NAME
    files_dir = backup_dir / "files"
    if not mf_path.exists() or not files_dir.exists():
        raise FileNotFoundError(f"Missing {MANIFEST_NAME} or files/ in {backup_dir}")
    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    entries: List[dict] = manifest.get("entries", [])
    folders: List[str] = manifest.get("folders", [])
    use_root = adb.root_mode != "none"
    root = info.storage_root

    if conflict == "stop":
        for folder in folders:
            rc, _, _ = adb.shell(f"[ -e {sh_quote(root + '/' + folder)} ]", root=use_root, timeout=10)
            if rc == 0:
                raise RuntimeError(f"Conflict stop: {root}/{folder} already exists.")

    total_bytes = sum(int(e["size"]) for e in entries)
    if info.free_bytes and info.free_bytes < total_bytes:
        raise RuntimeError(f"Insufficient Android space: need {human_size(total_bytes)}, free {human_size(info.free_bytes)}")

    pending = entries
    skipped_bytes = 0
    if conflict == "resume":
        existing_sizes: Dict[str, int] = {}
        for folder in folders:
            full = f"{root}/{folder}"
            _, raw, _ = adb.shell(
                f"if [ -d {sh_quote(full)} ]; then find {sh_quote(full)} -type f -exec stat -c '%s|%n' {{}} + 2>/dev/null; fi",
                root=use_root,
                timeout=60,
            )
            prefix = root.rstrip("/") + "/"
            for line in raw.splitlines():
                if "|" not in line:
                    continue
                sz_s, fp = line.split("|", 1)
                if sz_s.isdigit() and fp.startswith(prefix):
                    existing_sizes[fp[len(prefix):]] = int(sz_s)
        filtered = []
        for e in entries:
            if existing_sizes.get(e["path"]) == int(e["size"]):
                skipped_bytes += int(e["size"])
            else:
                filtered.append(e)
        pending = filtered

    if on_start:
        on_start(total_bytes, skipped_bytes)

    errors: List[str] = []
    chunks = chunk_entries(pending)
    for idx, chunk in enumerate(chunks, 1):
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                rc, err = _stream_tar_restore_v2(adb, root, files_dir, chunk, use_root, on_bytes=on_bytes)
                if rc != 0:
                    raise RuntimeError(f"tar restore exited {rc}: {err[:200]}")
                break
            except Exception as ex:
                if attempt == MAX_RETRIES:
                    errors.append(f"Chunk {idx}: {ex}")
                else:
                    if on_retry:
                        on_retry(attempt, str(ex))
                    time.sleep(2 * attempt)

    # Trigger MediaStore scan after restore
    adb.shell("content call --uri content://media --method scan_volume --arg external_primary", root=use_root, timeout=60)
    return {
        "total_entries": len(entries),
        "restored_entries": len(pending),
        "skipped_bytes": skipped_bytes,
        "errors": errors,
    }


def backup_direct_raw(
    adb: AdbTransport,
    remote_path: str,
    local_dest: Path,
    expected_bytes: int,
    on_bytes: Callable[[int, str], None],
) -> Tuple[int, str]:
    """Pure unmodified `adb pull -a` with stdout/stderr percentage parsing (NO disk polling)."""
    local_dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = adb.base_cmd() + ["pull", "-a", remote_path, str(local_dest)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    assert proc.stdout is not None
    lines: List[str] = []
    pct_re = re.compile(r"\[\s*(\d+)%\]\s*(.*)")
    last_reported = 0
    total = max(expected_bytes, 1)
    for line in proc.stdout:
        lines.append(line.strip())
        m = pct_re.search(line)
        if m:
            pct = int(m.group(1))
            est = int(total * pct / 100)
            if est > last_reported:
                on_bytes(est - last_reported, m.group(2).strip()[-35:])
                last_reported = est
    rc = proc.wait()
    if last_reported < total and rc == 0:
        on_bytes(total - last_reported, "Done")
    return rc, "\n".join(lines[-8:])


def verify_backup(
    backup_dir: Path,
    check_sha256: bool = False,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict:
    mf_path = backup_dir / MANIFEST_NAME
    files_dir = backup_dir / "files"
    if not mf_path.exists() or not files_dir.exists():
        raise FileNotFoundError(f"Missing {MANIFEST_NAME} or files/ in {backup_dir}")
    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    entries: List[dict] = manifest.get("entries", [])
    missing = 0
    bad_size = 0
    bad_hash = 0
    total = len(entries)
    for i, e in enumerate(entries, 1):
        lp = files_dir / Path(e.get("stored_path", e["path"]))
        if not lp.exists():
            missing += 1
        elif lp.stat().st_size != int(e["size"]):
            bad_size += 1
        elif check_sha256 and e.get("sha256") and sha256_file(lp) != e["sha256"]:
            bad_hash += 1
        if on_progress:
            on_progress(i, total, e["path"].rsplit("/", 1)[-1])
    return {"checked": total, "missing": missing, "bad_size": bad_size, "bad_hash": bad_hash}
