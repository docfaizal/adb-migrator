"""Native C++ ADB Transfer Engine (ADB-Explorer speed ceiling, ~30-35 MiB/s on USB 2.0).

Key principles:
- Zero Python in the binary byte path: official C++ `adb.exe pull -a` and `adb.exe push --sync`
  transfer straight between Android storage and Windows NTFS at hardware wire speed.
- Smart `.thumbnails`/`.cache` skipping: expands only folders containing excluded subdirs into
  their clean children so `adb.exe` never wastes time pulling thumbnails.
- Smooth live progress bars via lightweight `os.scandir` polling (pull) and `du -sk` (push) —
  fixes `adb.exe`'s piped-TTY progress suppression (no 0% freeze!).
- Exact `mtime` manifest (`migrator-manifest.json`) + fast batched `touch -d @...` on restore.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .adb_transport import AdbTransport, DeviceInfo
from .naming import human_size, is_safe_relative, sanitize_relative, sh_quote
from .state import MANIFEST_NAME, atomic_write_json, build_manifest, sha256_file

BACKUP_HINT_NAMES = {"shifter", "romshifter", "swiftbackup", "alphabackup", "neo backup", "titaniumbackup", "migrate"}
MEDIA_FOLDER_NAMES = {"dcim", "pictures", "movies", "download", "music", "documents"}
SKIP_DIR_NAMES = {".thumbnails", "thumbnails", ".cache", ".transforms", ".picker_transcoded"}
SKIP_DIR_EXPR = "-name '.thumbnails' -o -name 'thumbnails' -o -name '.cache' -o -name '.transforms' -o -name '.picker_transcoded'"


@dataclass
class FolderChoice:
    rel_path: str
    size_bytes: int
    raw_size_bytes: int
    has_excluded_dirs: bool = False
    tag: str = ""


def parse_stat_entries(raw: str, base_root: str) -> List[dict]:
    prefix = base_root.rstrip("/") + "/"
    entries: List[dict] = []
    for line in raw.splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        sz_s, mt_s, full = parts
        if not (sz_s.isdigit() and mt_s.isdigit()) or not full.startswith(prefix):
            continue
        rel = full[len(prefix):]
        if not is_safe_relative(rel):
            continue
        entries.append({"path": rel, "size": int(sz_s), "mtime": int(mt_s)})
    return entries


def fast_local_dir_bytes(path: Path) -> int:
    """Fast C-level recursive size using os.scandir (much faster than os.walk/Path.rglob)."""
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    stack = [str(path)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def _estimate_dir_bytes(adb: AdbTransport, full_path: str, use_root: bool, skip_thumbs: bool) -> Tuple[int, int, bool]:
    q = sh_quote(full_path)
    _, raw_s, _ = adb.shell(f"du -sk {q} 2>/dev/null | cut -f1", root=use_root, timeout=30)
    raw_kb = int(raw_s.strip().splitlines()[-1]) if raw_s.strip() and raw_s.strip().splitlines()[-1].isdigit() else 0
    raw_b = raw_kb * 1024
    if raw_b == 0:
        return 0, 0, False
    if not skip_thumbs:
        return raw_b, raw_b, False
    _, thumb_s, _ = adb.shell(
        f"find {q} -maxdepth 5 -type d \\( {SKIP_DIR_EXPR} \\) -prune -exec du -sk {{}} + 2>/dev/null | awk '{{s+=$1; c++}} END {{print s+0\"|\"c+0}}'",
        root=use_root,
        timeout=30,
    )
    last = thumb_s.strip().splitlines()[-1] if thumb_s.strip() else "0|0"
    t_kb_s, cnt_s = last.split("|", 1) if "|" in last else ("0", "0")
    t_kb = int(t_kb_s) if t_kb_s.isdigit() else 0
    has_ex = int(cnt_s) > 0 if cnt_s.isdigit() else False
    return max(0, raw_b - t_kb * 1024), raw_b, has_ex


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
        vis_b, raw_b, has_ex = _estimate_dir_bytes(adb, f"{root}/{rel}", use_root, skip_thumbs)
        low = rel.lower()
        tag = "backup!" if any(k in low for k in BACKUP_HINT_NAMES) else ("media" if low in MEDIA_FOLDER_NAMES else "")
        choices.append(FolderChoice(rel, vis_b, raw_b, has_ex, tag))

    _, raw_am, _ = adb.shell(
        f"if [ -d {root}/Android/media ]; then for d in {root}/Android/media/*; do [ -d \"$d\" ] || continue; echo \"Android/media/$(basename \"$d\")\"; done; fi",
        root=use_root,
        timeout=20,
    )
    for rel in (l.strip() for l in raw_am.splitlines() if l.strip()):
        vis_b, raw_b, has_ex = _estimate_dir_bytes(adb, f"{root}/{rel}", use_root, skip_thumbs)
        if raw_b > 0:
            choices.append(FolderChoice(rel, vis_b, raw_b, has_ex, "app-media"))

    choices.sort(key=lambda c: (0 if c.tag == "backup!" else 1, -c.size_bytes))
    return choices


def plan_pull_targets(adb: AdbTransport, root: str, folder: FolderChoice, skip_thumbs: bool) -> List[Tuple[str, str]]:
    """Returns list of (remote_full_path, local_rel_path) skipping excluded thumbnail/cache dirs.

    If a folder has NO excluded subdirs, returns the folder itself as ONE native `adb pull -a` call
    for maximum throughput. If it DOES contain `.thumbnails`/`.cache`, expands only clean children!
    """
    if not skip_thumbs or not folder.has_excluded_dirs:
        return [(f"{root}/{folder.rel_path}", folder.rel_path)]

    use_root = adb.root_mode != "none"
    full = f"{root}/{folder.rel_path}"
    _, out, _ = adb.shell(
        f"for p in {sh_quote(full)}/*; do [ -e \"$p\" ] || continue; printf '%s\\n' \"$p\"; done",
        root=use_root,
        timeout=20,
    )
    targets: List[Tuple[str, str]] = []
    prefix = root.rstrip("/") + "/"
    for line in out.splitlines():
        p = line.strip()
        if not p or not p.startswith(prefix):
            continue
        name = p.rsplit("/", 1)[-1]
        if name.lower() in SKIP_DIR_NAMES:
            continue
        rel = p[len(prefix):]
        # Recurse one level only if a direct child itself is known to hold thumbnails
        rc_sub, sub_hit, _ = adb.shell(
            f"[ -d {sh_quote(p)} ] && find {sh_quote(p)} -maxdepth 2 -type d \\( {SKIP_DIR_EXPR} \\) 2>/dev/null | head -n 1",
            root=use_root,
            timeout=10,
        )
        if rc_sub == 0 and sub_hit.strip():
            sub_choice = FolderChoice(rel, 0, 0, True)
            targets.extend(plan_pull_targets(adb, root, sub_choice, skip_thumbs=True))
        else:
            targets.append((p, rel))
    return targets


def _run_adb_pull(
    adb: AdbTransport,
    remote: str,
    local_target: Path,
    base_dest_root: Path,
    base_offset: int,
    on_progress: Callable[[int, str], None],
) -> Tuple[int, str, int]:
    """Runs native C++ `adb.exe pull -a` with smooth background `os.scandir` byte polling."""
    local_target.parent.mkdir(parents=True, exist_ok=True)
    cmd = adb.base_cmd() + ["pull", "-a", remote, str(local_target)]
    stop_evt = threading.Event()
    label = remote.rsplit("/", 1)[-1][:28]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

    def monitor() -> None:
        while not stop_evt.is_set():
            cur = fast_local_dir_bytes(base_dest_root)
            on_progress(base_offset + cur, label)
            stop_evt.wait(0.75)

    th = threading.Thread(target=monitor, daemon=True)
    th.start()
    try:
        out, err = proc.communicate()
    except KeyboardInterrupt:
        proc.terminate()
        stop_evt.set()
        th.join(timeout=2)
        raise
    finally:
        stop_evt.set()
        th.join(timeout=2)
    final_cur = fast_local_dir_bytes(base_dest_root)
    on_progress(base_offset + final_cur, label)
    return proc.returncode, (err or out).strip(), final_cur


def backup_native_adb(
    adb: AdbTransport,
    info: DeviceInfo,
    folders: Sequence[FolderChoice],
    dest_root: Path,
    skip_thumbs: bool = True,
    compute_sha256: bool = False,
    on_bytes: Optional[Callable[[int, str], None]] = None,
    on_phase: Optional[Callable[[str], None]] = None,
) -> dict:
    """Full-speed native `adb pull -a` backup with smart .thumbnails skip & exact mtime manifest."""
    use_root = adb.root_mode != "none"
    root = info.storage_root
    files_dir = dest_root / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    if on_phase:
        on_phase("Planning transfer (skipping .thumbnails)" if skip_thumbs else "Planning full raw transfer")

    pull_jobs: List[Tuple[str, str]] = []
    for fc in folders:
        pull_jobs.extend(plan_pull_targets(adb, root, fc, skip_thumbs=skip_thumbs))

    failures: List[Tuple[str, str]] = []
    for remote, rel in pull_jobs:
        target = files_dir / Path(rel)
        rc, msg, _ = _run_adb_pull(
            adb=adb,
            remote=remote,
            local_target=target,
            base_dest_root=files_dir,
            base_offset=0,
            on_progress=on_bytes if on_bytes else (lambda *_: None),
        )
        if rc != 0:
            failures.append((rel, msg[:200]))

    # Capture exact original mtimes in one fast batched call per folder
    if on_phase:
        on_phase("Saving exact mtime manifest")
    prune = f"\\( {SKIP_DIR_EXPR} \\) -prune -o " if skip_thumbs else ""
    entries: List[dict] = []
    for fc in folders:
        full = f"{root}/{fc.rel_path}"
        cmd = f"if [ -d {sh_quote(full)} ]; then find {sh_quote(full)} {prune}-type f -exec stat -c '%s|%Y|%n' {{}} + 2>/dev/null; fi"
        _, raw, _ = adb.shell(cmd, root=use_root, timeout=120)
        for e in parse_stat_entries(raw, root):
            lp = files_dir / Path(e["path"])
            if lp.exists() and lp.is_file():
                try:
                    os.utime(lp, (e["mtime"], e["mtime"]))
                except OSError:
                    pass
                rec = {"path": e["path"], "stored_path": e["path"], "size": e["size"], "mtime": e["mtime"]}
                if compute_sha256:
                    rec["sha256"] = sha256_file(lp)
                entries.append(rec)

    manifest = build_manifest(
        device_model=info.model,
        device_code=info.device,
        mode="native-adb-pull-a",
        folders=[f.rel_path for f in folders],
        entries=entries,
        checksums=compute_sha256,
        skip_thumbnails=skip_thumbs,
    )
    atomic_write_json(dest_root / MANIFEST_NAME, manifest)
    actual_bytes = fast_local_dir_bytes(files_dir)
    return {
        "dest_root": str(dest_root),
        "total_files": len(entries),
        "total_bytes": actual_bytes,
        "jobs": len(pull_jobs),
        "failures": failures,
    }


def restore_native_adb(
    adb: AdbTransport,
    info: DeviceInfo,
    backup_dir: Path,
    conflict: str = "resume",
    on_bytes: Optional[Callable[[int, str], None]] = None,
    on_phase: Optional[Callable[[str], None]] = None,
) -> dict:
    """Full-speed native `adb push --sync` restore + fast batched mtime reapply + MediaStore scan."""
    mf_path = backup_dir / MANIFEST_NAME
    files_dir = backup_dir / "files"
    if not mf_path.exists() or not files_dir.exists():
        raise FileNotFoundError(f"Missing {MANIFEST_NAME} or files/ in {backup_dir}")
    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    entries: List[dict] = manifest.get("entries", [])
    folders: List[str] = manifest.get("folders", [])
    use_root = adb.root_mode != "none"
    root = info.storage_root

    total_bytes = sum(int(e.get("size", 0)) for e in entries)
    if info.free_bytes and info.free_bytes < total_bytes:
        raise RuntimeError(f"Not enough Android space: need {human_size(total_bytes)}, free {human_size(info.free_bytes)}")

    if conflict == "stop":
        for folder in folders:
            rc, _, _ = adb.shell(f"[ -e {sh_quote(root + '/' + folder)} ]", root=use_root, timeout=10)
            if rc == 0:
                raise RuntimeError(f"Conflict stop: {root}/{folder} already exists.")

    failures: List[Tuple[str, str]] = []
    done_offset = 0
    for folder in folders:
        local_folder = files_dir / Path(folder)
        if not local_folder.exists():
            continue
        remote_folder = f"{root}/{folder}"
        adb.shell(f"mkdir -p {sh_quote(remote_folder)}", root=use_root, timeout=10)
        folder_bytes = fast_local_dir_bytes(local_folder)
        cmd = adb.base_cmd() + ["push"]
        if conflict == "resume":
            cmd.append("--sync")
        cmd += [f"{local_folder}/.", remote_folder]

        stop_evt = threading.Event()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

        def monitor() -> None:
            while not stop_evt.is_set():
                try:
                    _, out, _ = adb.shell(f"du -sk {sh_quote(remote_folder)} 2>/dev/null | cut -f1", root=use_root, timeout=10)
                    kb = out.strip().splitlines()[-1].strip() if out.strip() else ""
                    if kb.isdigit() and on_bytes:
                        on_bytes(done_offset + min(folder_bytes, int(kb) * 1024), folder)
                except Exception:
                    pass
                stop_evt.wait(1.2)

        th = threading.Thread(target=monitor, daemon=True)
        th.start()
        try:
            out, err = proc.communicate()
        except KeyboardInterrupt:
            proc.terminate()
            stop_evt.set()
            th.join(timeout=2)
            raise
        finally:
            stop_evt.set()
            th.join(timeout=2)
        done_offset += folder_bytes
        if on_bytes:
            on_bytes(done_offset, folder)
        if proc.returncode != 0:
            failures.append((folder, (err or out).strip()[:200]))

    # Reapply exact original mtimes in fast batches (preserves Gallery/Google Photos dates!)
    if on_phase:
        on_phase(f"Restoring exact mtimes ({len(entries)} files)")
    batch_size = 60
    for i in range(0, len(entries), batch_size):
        batch = entries[i:i + batch_size]
        cmds = [
            f"touch -d @{int(e['mtime'])} -- {sh_quote(root + '/' + sanitize_relative(e['path']))} 2>/dev/null"
            for e in batch
        ]
        adb.shell("; ".join(cmds), root=use_root, timeout=60)

    if on_phase:
        on_phase("Triggering MediaStore scan")
    adb.shell("content call --uri content://media --method scan_volume --arg external_primary", root=use_root, timeout=60)
    return {"total_files": len(entries), "total_bytes": total_bytes, "failures": failures}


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
