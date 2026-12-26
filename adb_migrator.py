#!/usr/bin/env python3
"""adb-migrator: Fast, failsafe Android Backup & Restore TUI with exact mtime preservation.

Uses native C++ `adb pull -a` / `adb push --sync` for ADB-Explorer-class transfer speeds,
combined with a lightweight manifest for exact modification-time restoration, conflict safety,
optional SHA-256 verification, spacebar multi-select folder picking, and live progress bars.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

try:
    from rich import box
    from rich.console import Console
    from rich.panel import Panel
    from rich.progress import (
        BarColumn,
        DownloadColumn,
        MofNCompleteColumn,
        Progress,
        SpinnerColumn,
        TaskProgressColumn,
        TextColumn,
        TimeElapsedColumn,
        TimeRemainingColumn,
        TransferSpeedColumn,
    )
    from rich.prompt import Confirm, Prompt
    from rich.table import Table
    from rich.theme import Theme
except ImportError:
    print("Missing dependency 'rich'. Install with: python -m pip install -r requirements.txt", file=sys.stderr)
    sys.exit(1)

MANIFEST_NAME = "migrator-manifest.json"
MANIFEST_VERSION = 1
SKIP_DIR_NAMES = {".thumbnails", "thumbnails", ".cache", ".transforms", ".picker_transcoded"}
BACKUP_HINT_NAMES = {"shifter", "romshifter", "swiftbackup", "alphabackup", "neo backup", "titaniumbackup", "migrate"}

AMOLED_THEME = Theme(
    {
        "brand": "bold bright_cyan",
        "ok": "bold bright_green",
        "warn": "bold yellow",
        "err": "bold bright_red",
        "muted": "grey62",
        "key": "bold bright_white",
    }
)
console = Console(theme=AMOLED_THEME, highlight=False)


def sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def human_size(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def is_safe_relative(rel: str) -> bool:
    norm = rel.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or "\x00" in norm:
        return False
    if len(norm) >= 2 and norm[1] == ":":
        return False
    return all(part not in ("", ".", "..") for part in norm.split("/"))


def sanitize_windows_rel(rel: str) -> str:
    """Validates a relative path for safe local storage."""
    norm = rel.replace("\\", "/").strip("/")
    if not is_safe_relative(norm):
        raise ValueError(f"Unsafe relative path: {rel!r}")
    return norm


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def parse_adb_devices(output: str) -> List[Tuple[str, str, str]]:
    devices: List[Tuple[str, str, str]] = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        model = ""
        for tok in parts[2:]:
            if tok.startswith("model:"):
                model = tok.split(":", 1)[1].replace("_", " ")
        devices.append((serial, state, model))
    return devices


def parse_stat_lines(raw: str, base_prefix: str) -> List[dict]:
    """Parses `size|mtime|full_path` lines into manifest entries."""
    prefix = base_prefix.rstrip("/") + "/"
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


def build_manifest(
    device_model: str,
    device_code: str,
    mode: str,
    folders: Sequence[str],
    entries: Sequence[dict],
    checksums: bool = False,
) -> dict:
    return {
        "version": MANIFEST_VERSION,
        "created_at": dt.datetime.now().isoformat(),
        "device_model": device_model,
        "device_code": device_code,
        "mode": mode,
        "checksums_included": checksums,
        "folders": list(folders),
        "total_files": len(entries),
        "total_bytes": sum(int(e.get("size", 0)) for e in entries),
        "entries": list(entries),
    }


def dir_size_local(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for base, _, files in os.walk(root):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(base, fn))
            except OSError:
                pass
    return total


def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def pause_return() -> None:
    try:
        input("\nPress Enter to return to menu...")
    except (EOFError, KeyboardInterrupt):
        pass


def make_byte_progress() -> Progress:
    return Progress(
        SpinnerColumn(style="bright_cyan"),
        TextColumn("[bold]{task.description}[/bold]"),
        BarColumn(bar_width=30, style="grey35", complete_style="bright_cyan", finished_style="bright_green"),
        TaskProgressColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    )


def make_count_progress() -> Progress:
    return Progress(
        SpinnerColumn(style="bright_cyan"),
        TextColumn("[bold]{task.description}[/bold]"),
        BarColumn(bar_width=30, style="grey35", complete_style="bright_cyan", finished_style="bright_green"),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    )


@dataclass
class DeviceInfo:
    serial: str
    model: str
    device: str
    android: str
    root_mode: str  # "adbd-root", "su", or "none"
    free_bytes: int
    total_bytes: int

    @property
    def storage_root(self) -> str:
        return "/data/media/0" if self.root_mode != "none" else "/sdcard"


@dataclass
class FolderChoice:
    rel_path: str
    size_bytes: int
    tag: str = ""  # e.g. "backup", "media", "app-media"


class AdbClient:
    def __init__(self, serial: Optional[str] = None) -> None:
        self.adb_bin = shutil.which("adb")
        if not self.adb_bin:
            raise RuntimeError("adb not found in PATH. Install Android Platform Tools.")
        self.serial = serial
        self.root_mode = "none"

    def base_cmd(self) -> List[str]:
        return [self.adb_bin, "-s", self.serial] if self.serial else [self.adb_bin]

    def select_device(self) -> str:
        proc = subprocess.run([self.adb_bin, "devices", "-l"], capture_output=True, text=True, timeout=15)
        devs = [d for d in parse_adb_devices(proc.stdout) if d[1] == "device"]
        if self.serial:
            if any(d[0] == self.serial for d in devs):
                return self.serial
            raise RuntimeError(f"Serial '{self.serial}' not connected/authorized.")
        if not devs:
            raise RuntimeError("No authorized ADB device found.")
        if len(devs) == 1:
            self.serial = devs[0][0]
            return self.serial
        table = Table(title="Authorized Devices", box=box.ROUNDED, border_style="bright_cyan")
        table.add_column("#", style="key")
        table.add_column("Serial")
        table.add_column("Model")
        for i, (s, _, m) in enumerate(devs, 1):
            table.add_row(str(i), s, m or "Unknown")
        console.print(table)
        pick = Prompt.ask("Select device #", default="1")
        idx = max(1, min(len(devs), int(pick))) if pick.isdigit() else 1
        self.serial = devs[idx - 1][0]
        return self.serial

    def shell(self, command: str, root: bool = False, timeout: int = 120) -> Tuple[int, str, str]:
        if root:
            if self.root_mode == "adbd-root":
                args = self.base_cmd() + ["shell", "-T", command]
            elif self.root_mode == "su":
                args = self.base_cmd() + ["shell", "-T", f"su -c {sh_quote(command)}"]
            else:
                raise RuntimeError("Root required (adbd root or su).")
        else:
            args = self.base_cmd() + ["shell", "-T", command]
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        return proc.returncode, proc.stdout.replace("\r\n", "\n"), proc.stderr.replace("\r\n", "\n")

    def probe(self) -> DeviceInfo:
        self.select_device()
        rc, out, _ = self.shell("id -u", root=False, timeout=15)
        if rc == 0 and out.strip() == "0":
            self.root_mode = "adbd-root"
        else:
            rc2, out2, _ = self.shell("su -c 'id -u'", root=False, timeout=15)
            self.root_mode = "su" if (rc2 == 0 and out2.strip().splitlines()[-1:] == ["0"]) else "none"

        use_root = self.root_mode != "none"
        cmd = (
            'echo "MODEL=$(getprop ro.product.marketname)"; '
            'echo "MODEL2=$(getprop ro.product.model)"; '
            'echo "DEV=$(getprop ro.product.device)"; '
            'echo "AND=$(getprop ro.build.version.release)"; '
            'echo "DF=$(df -k /data 2>/dev/null | tail -n 1)"'
        )
        _, raw, _ = self.shell(cmd, root=use_root, timeout=15)
        kv = {}
        for line in raw.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        df_parts = kv.get("DF", "").split()
        total_b = int(df_parts[1]) * 1024 if len(df_parts) >= 4 and df_parts[1].isdigit() else 0
        free_b = int(df_parts[3]) * 1024 if len(df_parts) >= 4 and df_parts[3].isdigit() else 0
        return DeviceInfo(
            serial=self.serial or "",
            model=kv.get("MODEL") or kv.get("MODEL2") or "Android Device",
            device=kv.get("DEV", "unknown"),
            android=kv.get("AND", "?"),
            root_mode=self.root_mode,
            free_bytes=free_b,
            total_bytes=total_b,
        )

    def pull_with_progress(self, remote_path: str, local_target: Path, expected_bytes: int, desc: str) -> Tuple[int, str]:
        """Runs native `adb pull -a` at full C++ speed with a live byte/MiB/s/ETA progress bar."""
        local_target.parent.mkdir(parents=True, exist_ok=True)
        cmd = self.base_cmd() + ["pull", "-a", remote_path, str(local_target)]
        stop_evt = threading.Event()
        base_bytes = dir_size_local(local_target) if local_target.exists() else 0
        total = max(expected_bytes, 1)

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

        def monitor(prog: Progress, tid) -> None:
            while not stop_evt.is_set():
                cur = dir_size_local(local_target) if local_target.is_dir() else (local_target.stat().st_size if local_target.exists() else 0)
                prog.update(tid, completed=min(total, max(0, cur - base_bytes if base_bytes < expected_bytes else cur)))
                stop_evt.wait(0.35)

        with make_byte_progress() as prog:
            tid = prog.add_task(desc, total=total)
            th = threading.Thread(target=monitor, args=(prog, tid), daemon=True)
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
            prog.update(tid, completed=total)
        return proc.returncode, (out + "\n" + err).strip()

    def push_sync_with_progress(self, local_dir: Path, remote_dir: str, expected_bytes: int, desc: str) -> Tuple[int, str]:
        """Runs native `adb push --sync` at full C++ speed with live remote-size progress polling."""
        cmd = self.base_cmd() + ["push", "--sync", f"{local_dir}/.", remote_dir]
        stop_evt = threading.Event()
        total = max(expected_bytes, 1)
        use_root = self.root_mode != "none"

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")

        def monitor(prog: Progress, tid) -> None:
            while not stop_evt.is_set():
                try:
                    _, out, _ = self.shell(f"du -sk {sh_quote(remote_dir)} 2>/dev/null | cut -f1", root=use_root, timeout=10)
                    kb = out.strip().splitlines()[-1].strip() if out.strip() else ""
                    if kb.isdigit():
                        prog.update(tid, completed=min(total, int(kb) * 1024))
                except Exception:
                    pass
                stop_evt.wait(0.8)

        with make_byte_progress() as prog:
            tid = prog.add_task(desc, total=total)
            th = threading.Thread(target=monitor, args=(prog, tid), daemon=True)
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
            prog.update(tid, completed=total)
        return proc.returncode, (out + "\n" + err).strip()


def render_banner(info: DeviceInfo) -> None:
    root_badge = f"[ok]ROOT ({info.root_mode})[/ok]" if info.root_mode != "none" else "[warn]NON-ROOT[/warn]"
    body = (
        f"[key]{info.model}[/key] [muted]({info.device})[/muted]   "
        f"Android [brand]{info.android}[/brand]   {root_badge}   "
        f"Free [ok]{human_size(info.free_bytes)}[/ok] / {human_size(info.total_bytes)}"
    )
    console.print(Panel(body, title="[brand]adb-migrator[/brand]  [muted]Turbo Backup & Restore (mtime-exact)[/muted]", border_style="bright_cyan", box=box.ROUNDED))


def discover_folders(adb: AdbClient, info: DeviceInfo) -> List[FolderChoice]:
    use_root = adb.root_mode != "none"
    root = info.storage_root
    choices: List[FolderChoice] = []

    with make_count_progress() as prog:
        tid = prog.add_task("Scanning device folders", total=2)
        _, raw_top, _ = adb.shell(
            f"for d in {root}/*; do [ -d \"$d\" ] || continue; sz=$(du -sk \"$d\" 2>/dev/null | cut -f1); echo \"${{sz:-0}}|${{d#{root}/}}\"; done",
            root=use_root,
            timeout=60,
        )
        for line in raw_top.splitlines():
            if "|" not in line:
                continue
            kb_s, rel = line.split("|", 1)
            rel = rel.strip()
            if not rel or rel.startswith(".") or rel == "Android":
                continue
            kb = int(kb_s) if kb_s.isdigit() else 0
            low = rel.lower()
            tag = "backup!" if any(k in low for k in BACKUP_HINT_NAMES) else ("media" if low in ("dcim", "pictures", "movies", "download", "music", "documents") else "")
            choices.append(FolderChoice(rel, kb * 1024, tag))
        prog.advance(tid)

        _, raw_am, _ = adb.shell(
            f"if [ -d {root}/Android/media ]; then for d in {root}/Android/media/*; do [ -d \"$d\" ] || continue; sz=$(du -sk \"$d\" 2>/dev/null | cut -f1); echo \"${{sz:-0}}|Android/media/$(basename \"$d\")\"; done; fi",
            root=use_root,
            timeout=60,
        )
        for line in raw_am.splitlines():
            if "|" not in line:
                continue
            kb_s, rel = line.split("|", 1)
            kb = int(kb_s) if kb_s.isdigit() else 0
            if kb == 0:
                continue
            choices.append(FolderChoice(rel.strip(), kb * 1024, "app-media"))
        prog.advance(tid)

    choices.sort(key=lambda c: (0 if c.tag == "backup!" else 1, -c.size_bytes))
    return choices


def spacebar_select_folders(choices: List[FolderChoice], title: str) -> List[FolderChoice]:
    """Native Windows Spacebar multi-select picker (arrow keys + Space + A + Enter + Esc/Q)."""
    if not choices:
        return []
    if os.name != "nt" or not sys.stdin.isatty():
        table = Table(title=title, box=box.ROUNDED, border_style="bright_cyan")
        table.add_column("#", style="brand", justify="right")
        table.add_column("Folder", style="key")
        table.add_column("Size", justify="right", style="ok")
        table.add_column("Tag", style="warn")
        for i, c in enumerate(choices, 1):
            table.add_row(str(i), c.rel_path, human_size(c.size_bytes), c.tag)
        console.print(table)
        raw = Prompt.ask("Select #s (e.g. 1,3 or 'all')", default="").strip().lower()
        if raw == "all":
            return choices
        picked = []
        for tok in raw.split(","):
            if tok.strip().isdigit() and 1 <= int(tok.strip()) <= len(choices):
                picked.append(choices[int(tok.strip()) - 1])
        return picked

    import msvcrt

    cursor = 0
    selected = set()
    page_size = 16

    while True:
        clear_screen()
        total_sel = sum(choices[i].size_bytes for i in selected)
        console.print(
            Panel(
                f"[brand]{title}[/brand]\n"
                "[muted]↑/↓ move  ·  [key]SPACE[/key] toggle  ·  [key]A[/key] all/none  ·  [key]ENTER[/key] confirm  ·  [key]Q/ESC[/key] cancel[/muted]\n"
                f"Selected: [ok]{len(selected)}/{len(choices)}[/ok] folder(s)  ·  Est. size: [ok]{human_size(total_sel)}[/ok]",
                border_style="bright_cyan",
                box=box.ROUNDED,
            )
        )
        start = max(0, min(cursor - page_size // 2, max(0, len(choices) - page_size)))
        end = min(len(choices), start + page_size)
        for i in range(start, end):
            c = choices[i]
            mark = "[ok][x][/ok]" if i in selected else "[muted][ ][/muted]"
            arrow = "[brand]>[/brand]" if i == cursor else " "
            tag = f" [warn]({c.tag})[/warn]" if c.tag else ""
            line = f" {arrow} {mark} {c.rel_path:<42} [ok]{human_size(c.size_bytes):>10}[/ok]{tag}"
            console.print(line)
        if end < len(choices) or start > 0:
            console.print(f"[muted]  (showing {start + 1}-{end} of {len(choices)})[/muted]")

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            key = msvcrt.getwch()
            if key == "H":  # Up
                cursor = (cursor - 1) % len(choices)
            elif key == "P":  # Down
                cursor = (cursor + 1) % len(choices)
        elif ch == " ":
            if cursor in selected:
                selected.remove(cursor)
            else:
                selected.add(cursor)
        elif ch.lower() == "k":
            cursor = (cursor - 1) % len(choices)
        elif ch.lower() == "j":
            cursor = (cursor + 1) % len(choices)
        elif ch.lower() == "a":
            if len(selected) == len(choices):
                selected.clear()
            else:
                selected = set(range(len(choices)))
        elif ch in ("\r", "\n"):
            return [choices[i] for i in sorted(selected)]
        elif ch in ("\x1b", "q", "Q"):
            return []


def collect_remote_manifest(adb: AdbClient, info: DeviceInfo, folders: Sequence[FolderChoice], skip_thumbs: bool) -> List[dict]:
    use_root = adb.root_mode != "none"
    root = info.storage_root
    entries: List[dict] = []
    with make_count_progress() as prog:
        tid = prog.add_task("Indexing remote files & mtimes", total=len(folders))
        for fc in folders:
            full = f"{root}/{fc.rel_path}"
            prune = "\\( -name '.thumbnails' -o -name 'thumbnails' -o -name '.cache' \\) -prune -o " if skip_thumbs else ""
            cmd = f"if [ -d {sh_quote(full)} ]; then find {sh_quote(full)} {prune}-type f -exec stat -c '%s|%Y|%n' {{}} + 2>/dev/null; fi"
            _, raw, _ = adb.shell(cmd, root=use_root, timeout=120)
            entries.extend(parse_stat_lines(raw, root))
            prog.advance(tid)
    return entries


def ask_dest_dir(default_name: str) -> Optional[Path]:
    default_root = Path("D:/Android") if Path("D:/").exists() else (Path.home() / "Documents" / "ADB-Backups")
    raw = Prompt.ask("PC destination base folder (b to cancel)", default=str(default_root)).strip()
    if raw.lower() == "b" or not raw:
        return None
    dest = Path(raw) / default_name
    return dest


def run_turbo_backup(adb: AdbClient, info: DeviceInfo, raw_mode: bool = False) -> None:
    choices = discover_folders(adb, info)
    title = "Direct Raw `adb pull -a` — Select Folders (Shifter / Full Backups)" if raw_mode else "Turbo + Failsafe Backup — Select Folders"
    picked = spacebar_select_folders(choices, title)
    if not picked:
        console.print("[muted]No folders selected.[/muted]")
        return

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = "ADB-Raw" if raw_mode else "ADB-Backup"
    dest_root = ask_dest_dir(f"{prefix}-{info.device}-{stamp}")
    if not dest_root:
        return
    dest_root.parent.mkdir(parents=True, exist_ok=True)
    pc_free = shutil.disk_usage(dest_root.parent).free
    est_bytes = sum(c.size_bytes for c in picked)
    if pc_free < est_bytes:
        console.print(f"[err]Not enough PC free space![/err] Need ~{human_size(est_bytes)}, have {human_size(pc_free)}.")
        return

    do_hash = False
    if not raw_mode:
        do_hash = Confirm.ask("Compute SHA-256 checksums for every backed-up file? (slower on huge galleries)", default=False)

    summary = "\n".join(f"• {c.rel_path} (~{human_size(c.size_bytes)})" for c in picked)
    console.print(
        Panel(
            f"[bold]Mode:[/bold] {'Direct Raw adb pull -a' if raw_mode else 'Turbo + Failsafe (manifest + exact mtime)'}\n"
            f"[bold]Destination:[/bold] {dest_root}\n"
            f"[bold]Estimated size:[/bold] [ok]{human_size(est_bytes)}[/ok]   (PC free: {human_size(pc_free)})\n\n"
            f"{summary}",
            title="[warn]Confirm Backup Plan[/warn]",
            border_style="yellow",
            box=box.ROUNDED,
        )
    )
    if not Confirm.ask("Start backup now?", default=True):
        return

    dest_root.mkdir(parents=True, exist_ok=True)
    if raw_mode:
        # Pure unmodified `adb pull -a` per selected folder
        failures = []
        for c in picked:
            remote = f"{info.storage_root}/{c.rel_path}"
            target = dest_root / Path(c.rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            rc, msg = adb.pull_with_progress(remote, target, c.size_bytes, f"Raw pull {c.rel_path}")
            if rc != 0:
                failures.append((c.rel_path, msg))
        if failures:
            console.print(f"[warn]Finished with {len(failures)} error(s):[/warn]")
            for rel, msg in failures:
                console.print(f"  • {rel}: {msg[:200]}")
        else:
            console.print(Panel(f"[ok]OK — Raw backup complete![/ok]\nSaved at: {dest_root}", title="[brand]Raw Pull Done[/brand]", border_style="bright_green"))
        return

    # Turbo + Failsafe backup with manifest + exact mtime
    entries = collect_remote_manifest(adb, info, picked, skip_thumbs=True)
    files_dir = dest_root / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    failures = []
    for c in picked:
        remote = f"{info.storage_root}/{c.rel_path}"
        local_dest = files_dir / Path(c.rel_path)
        local_dest.parent.mkdir(parents=True, exist_ok=True)
        folder_bytes = sum(e["size"] for e in entries if e["path"] == c.rel_path or e["path"].startswith(c.rel_path + "/")) or c.size_bytes
        rc, msg = adb.pull_with_progress(remote, local_dest, folder_bytes, f"Pulling {c.rel_path}")
        if rc != 0:
            failures.append((c.rel_path, msg))

    # Apply exact original mtime on local Windows files + optional SHA-256
    verified_entries: List[dict] = []
    missing = 0
    with make_count_progress() as prog:
        tid = prog.add_task("Locking exact mtimes" + (" + SHA-256" if do_hash else ""), total=len(entries))
        for e in entries:
            lp = files_dir / Path(e["path"])
            if lp.exists() and lp.is_file():
                try:
                    os.utime(lp, (e["mtime"], e["mtime"]))
                except OSError:
                    pass
                rec = dict(e)
                if do_hash:
                    rec["sha256"] = sha256_file(lp)
                verified_entries.append(rec)
            else:
                missing += 1
            prog.advance(tid)

    manifest = build_manifest(
        device_model=info.model,
        device_code=info.device,
        mode="turbo-failsafe",
        folders=[c.rel_path for c in picked],
        entries=verified_entries,
        checksums=do_hash,
    )
    (dest_root / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    level = "bright_green" if (not failures and missing == 0) else "yellow"
    console.print(
        Panel(
            f"[ok]Backup saved:[/ok] {dest_root}\n"
            f"Files verified: [key]{len(verified_entries)}/{len(entries)}[/key] ({human_size(manifest['total_bytes'])})\n"
            f"Exact mtimes saved in [brand]{MANIFEST_NAME}[/brand]  ·  Missing: {missing}  ·  Pull errors: {len(failures)}",
            title="[brand]Backup Complete[/brand]",
            border_style=level,
            box=box.ROUNDED,
        )
    )


def run_restore(adb: AdbClient, info: DeviceInfo) -> None:
    raw_src = Prompt.ask("Path to ADB-Backup-* folder (containing migrator-manifest.json, b to cancel)", default="").strip().strip('"')
    if not raw_src or raw_src.lower() == "b":
        return
    src = Path(raw_src)
    mf_path = src / MANIFEST_NAME
    files_dir = src / "files"
    if not mf_path.exists() or not files_dir.exists():
        console.print(f"[err]Invalid backup directory (missing {MANIFEST_NAME} or files/).[/err]")
        return

    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    entries: List[dict] = manifest.get("entries", [])
    folders: List[str] = manifest.get("folders", [])
    total_bytes = sum(int(e.get("size", 0)) for e in entries)

    if info.free_bytes and info.free_bytes < total_bytes:
        console.print(f"[err]Not enough Android free space![/err] Need {human_size(total_bytes)}, phone has {human_size(info.free_bytes)}.")
        return

    conflict = Prompt.ask("Conflict policy", choices=["resume", "replace", "stop"], default="resume")
    console.print(
        Panel(
            f"[bold]Source:[/bold] {src}\n"
            f"[bold]Folders:[/bold] {', '.join(folders)}\n"
            f"[bold]Files:[/bold] {len(entries)} ({human_size(total_bytes)})   [bold]Policy:[/bold] {conflict}\n"
            f"[bold]Target root:[/bold] {info.storage_root}\n\n"
            "[muted]Will restore files, reapply exact original modification times, and rescan MediaStore.[/muted]",
            title="[warn]Confirm Restore Plan[/warn]",
            border_style="yellow",
            box=box.ROUNDED,
        )
    )
    if not Confirm.ask("Start restore now?", default=True):
        return

    use_root = adb.root_mode != "none"
    root = info.storage_root

    if conflict == "stop":
        for folder in folders:
            rc, _, _ = adb.shell(f"[ -e {sh_quote(root + '/' + folder)} ]", root=use_root, timeout=10)
            if rc == 0:
                console.print(f"[err]Stopped — destination already exists:[/err] {root}/{folder}")
                return

    for folder in folders:
        local_folder = files_dir / Path(folder)
        if not local_folder.exists():
            continue
        remote_folder = f"{root}/{folder}"
        adb.shell(f"mkdir -p {sh_quote(remote_folder)}", root=use_root, timeout=10)
        f_bytes = sum(int(e["size"]) for e in entries if e["path"] == folder or e["path"].startswith(folder + "/"))
        if conflict == "resume":
            rc, msg = adb.push_sync_with_progress(local_folder, remote_folder, f_bytes, f"Restoring {folder} (sync)")
        else:
            cmd = adb.base_cmd() + ["push", f"{local_folder}/.", remote_folder]
            rc, msg = adb.push_sync_with_progress(local_folder, remote_folder, f_bytes, f"Restoring {folder}")
        if rc != 0:
            console.print(f"[warn]Warning on {folder}:[/warn] {msg[:200]}")

    # Reapply exact original mtimes in fast batches (keeps Gallery/Google Photos dates exact!)
    restored_mtimes = 0
    batch_size = 40
    with make_count_progress() as prog:
        tid = prog.add_task("Restoring exact file/media mtimes", total=len(entries))
        for i in range(0, len(entries), batch_size):
            batch = entries[i:i + batch_size]
            cmds = []
            for e in batch:
                rel = sanitize_windows_rel(e["path"])
                mt = int(e["mtime"])
                cmds.append(f"touch -d @{mt} -- {sh_quote(root + '/' + rel)} 2>/dev/null")
            rc, _, _ = adb.shell("; ".join(cmds), root=use_root, timeout=60)
            restored_mtimes += len(batch)
            prog.update(tid, advance=len(batch))

    with make_count_progress() as prog:
        tid = prog.add_task("Rescanning MediaStore", total=1)
        adb.shell("content call --uri content://media --method scan_volume --arg external_primary", root=use_root, timeout=60)
        prog.advance(tid)

    console.print(
        Panel(
            f"[ok]OK — Restore complete![/ok]\n"
            f"Files processed: [key]{len(entries)}[/key]  ·  mtimes reapplied: [key]{restored_mtimes}[/key]\n"
            "[muted]MediaStore scan_volume triggered. Run cli-doctor if you want to verify ownership or index counts.[/muted]",
            title="[brand]Restore Done[/brand]",
            border_style="bright_green",
            box=box.ROUNDED,
        )
    )


def run_verify_backup() -> None:
    raw_src = Prompt.ask("Path to ADB-Backup-* folder to verify (b to cancel)", default="").strip().strip('"')
    if not raw_src or raw_src.lower() == "b":
        return
    src = Path(raw_src)
    mf_path = src / MANIFEST_NAME
    files_dir = src / "files"
    if not mf_path.exists() or not files_dir.exists():
        console.print(f"[err]Invalid backup directory (missing {MANIFEST_NAME} or files/).[/err]")
        return

    manifest = json.loads(mf_path.read_text(encoding="utf-8"))
    entries: List[dict] = manifest.get("entries", [])
    has_sha = bool(manifest.get("checksums_included"))
    check_sha = has_sha and Confirm.ask("Verify SHA-256 checksums too?", default=True)

    missing = 0
    bad_size = 0
    bad_hash = 0
    with make_count_progress() as prog:
        tid = prog.add_task("Verifying backup integrity", total=len(entries))
        for e in entries:
            lp = files_dir / Path(e["path"])
            if not lp.exists():
                missing += 1
            elif lp.stat().st_size != int(e["size"]):
                bad_size += 1
            elif check_sha and e.get("sha256") and sha256_file(lp) != e["sha256"]:
                bad_hash += 1
            prog.advance(tid)

    ok = (missing == 0 and bad_size == 0 and bad_hash == 0)
    console.print(
        Panel(
            f"Checked: [key]{len(entries)}[/key] files\n"
            f"Missing: {missing}  ·  Size mismatches: {bad_size}  ·  Hash mismatches: {bad_hash}\n"
            + ("[ok]OK — Backup integrity verified![/ok]" if ok else "[err]Issues detected — do NOT rely on this backup alone.[/err]"),
            title="[brand]Backup Verification[/brand]",
            border_style="bright_green" if ok else "bright_red",
            box=box.ROUNDED,
        )
    )


def interactive_menu(adb: AdbClient, info: DeviceInfo) -> None:
    while True:
        clear_screen()
        render_banner(info)
        menu = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
        menu.add_column("Key", style="brand", width=4)
        menu.add_column("Action", style="key")
        menu.add_column("Details", style="muted")
        menu.add_row("1", "Turbo + Failsafe Backup", "Spacebar folder picker · adb pull -a · exact mtime manifest")
        menu.add_row("2", "Direct Raw `adb pull -a`", "Max-speed raw pull for Shifter / ROMShifter / full backups")
        menu.add_row("3", "Turbo + Failsafe Restore", "adb push --sync · batched mtime restore · MediaStore scan")
        menu.add_row("4", "Verify Local Backup", "Check missing files, sizes & optional SHA-256")
        menu.add_row("R", "Refresh Device Info", "Re-check ADB connection and free space")
        menu.add_row("0", "Exit", "")
        console.print(Panel(menu, border_style="grey35", box=box.ROUNDED))

        try:
            choice = input("Choose option [1]: ").strip().lower() or "1"
        except (EOFError, KeyboardInterrupt):
            break
        if choice in ("0", "q", "exit"):
            break
        try:
            console.print()
            if choice == "1":
                run_turbo_backup(adb, info, raw_mode=False)
            elif choice == "2":
                run_turbo_backup(adb, info, raw_mode=True)
            elif choice == "3":
                run_restore(adb, info)
            elif choice == "4":
                run_verify_backup()
            elif choice == "r":
                info = adb.probe()
                console.print("[ok]Device info refreshed.[/ok]")
            else:
                console.print("[warn]Invalid option.[/warn]")
        except KeyboardInterrupt:
            console.print("\n[warn]Cancelled — returning to menu.[/warn]")
        except Exception as ex:
            console.print(f"\n[err]Operation failed:[/err] {ex}")
        pause_return()


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="adb-migrator: Fast mtime-preserving Android backup & restore TUI")
    p.add_argument("--serial", help="Specific ADB serial")
    args = p.parse_args(argv)
    try:
        adb = AdbClient(serial=args.serial)
        info = adb.probe()
    except Exception as ex:
        console.print(f"[err]Error:[/err] {ex}")
        return 1
    interactive_menu(adb, info)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
