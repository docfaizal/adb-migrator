#!/usr/bin/env python3
"""adb-migrator v3: Simple, ultra-fast native C++ ADB Backup & Restore TUI.

Hits the full USB 2.0 ceiling (~30-35 MiB/s on POCO X7 Pro, matching ADB-Explorer) with:
- Zero Python in the binary byte path
- Smart `.thumbnails`/`.cache` skip toggle (`T`) in every backup
- Smooth live bytes / % / MiB/s / ETA progress bar (no 0% freeze!)
- Exact `mtime` preservation via manifest + batched `touch -d @...` on restore
- Dead-simple 1-confirm flow
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence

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

from migrator.adb_transport import AdbTransport, DeviceInfo
from migrator.engine import (
    FolderChoice,
    backup_native_adb,
    discover_folders,
    restore_native_adb,
    verify_backup,
)
from migrator.naming import human_size
from migrator.state import MANIFEST_NAME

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


def clear_screen() -> None:
    os.system("cls" if os.name == "nt" else "clear")


def pause_return() -> None:
    try:
        input("\nPress Enter to return to menu...")
    except (EOFError, KeyboardInterrupt):
        pass


def make_transfer_progress() -> Progress:
    return Progress(
        SpinnerColumn(style="bright_cyan"),
        TextColumn("[bold]{task.description}[/bold]"),
        BarColumn(bar_width=30, style="grey35", complete_style="bright_cyan", finished_style="bright_green"),
        TaskProgressColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        TextColumn("[muted]{task.fields[item]}[/muted]"),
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


def render_banner(info: DeviceInfo) -> None:
    root_badge = f"[ok]ROOT ({info.root_mode})[/ok]" if info.root_mode != "none" else "[warn]NON-ROOT[/warn]"
    link = f"[ok]USB[/ok]" if info.transport_type == "USB" else f"[warn]{info.transport_type}[/warn]"
    body = (
        f"[key]{info.model}[/key] [muted]({info.device})[/muted]   "
        f"Android [brand]{info.android}[/brand]   {root_badge}   Link {link}   "
        f"Free [ok]{human_size(info.free_bytes)}[/ok] / {human_size(info.total_bytes)}"
    )
    console.print(
        Panel(
            body,
            title="[brand]adb-migrator v3[/brand]  [muted]Native C++ ADB Speed · Exact mtime · .thumbnails Skip[/muted]",
            border_style="bright_cyan",
            box=box.ROUNDED,
        )
    )


def spacebar_picker(adb: AdbTransport, info: DeviceInfo, initial_skip_thumbs: bool = True) -> tuple[List[FolderChoice], bool]:
    skip_thumbs = initial_skip_thumbs
    with make_count_progress() as prog:
        tid = prog.add_task("Scanning device folders", total=1)
        choices = discover_folders(adb, info, skip_thumbs=skip_thumbs)
        prog.advance(tid)

    if not choices:
        return [], skip_thumbs

    if os.name != "nt" or not sys.stdin.isatty():
        t = Table(title="Select Folders", box=box.ROUNDED, border_style="bright_cyan")
        t.add_column("#", style="brand", justify="right")
        t.add_column("Folder", style="key")
        t.add_column("Size", justify="right", style="ok")
        t.add_column("Type", style="warn")
        for i, c in enumerate(choices, 1):
            t.add_row(str(i), c.rel_path, human_size(c.size_bytes), c.tag)
        console.print(t)
        raw = Prompt.ask("Select #s (e.g. 1,3 or 'all')", default="").strip().lower()
        if raw == "all":
            return choices, skip_thumbs
        return [
            choices[int(tok.strip()) - 1]
            for tok in raw.split(",")
            if tok.strip().isdigit() and 1 <= int(tok.strip()) <= len(choices)
        ], skip_thumbs

    import msvcrt

    cursor = 0
    selected: set[str] = set()
    page_size = 15

    while True:
        clear_screen()
        sel_choices = [c for c in choices if c.rel_path in selected]
        total_sel = sum(c.size_bytes for c in sel_choices)
        thumb_note = "[ok]SKIP ON[/ok]" if skip_thumbs else "[warn]INCLUDED[/warn]"
        console.print(
            Panel(
                f"[brand]Select Folders to Back Up[/brand]\n"
                f"[muted]↑/↓ move  ·  [key]SPACE[/key] toggle  ·  [key]A[/key] all/none  ·  [key]T[/key] toggle .thumbnails  ·  [key]ENTER[/key] next  ·  [key]Q/ESC[/key] cancel[/muted]\n"
                f"Selected: [ok]{len(selected)}/{len(choices)}[/ok] folder(s)  ·  Transfer: [ok]{human_size(total_sel)}[/ok]  ·  .thumbnails/.cache: {thumb_note}",
                border_style="bright_cyan",
                box=box.ROUNDED,
            )
        )

        start = max(0, min(cursor - page_size // 2, max(0, len(choices) - page_size)))
        end = min(len(choices), start + page_size)

        tbl = Table(box=box.SIMPLE_HEAD, pad_edge=True, expand=True)
        tbl.add_column("", width=2, no_wrap=True)
        tbl.add_column("Pick", width=5, no_wrap=True)
        tbl.add_column("Folder", ratio=3, no_wrap=True, overflow="ellipsis")
        tbl.add_column("Transfer Size", justify="right", width=13, no_wrap=True)
        if skip_thumbs:
            tbl.add_column("Skipped", justify="right", width=11, no_wrap=True)
        tbl.add_column("Type", width=10, no_wrap=True)

        for i in range(start, end):
            c = choices[i]
            arrow = "[brand]>[/brand]" if i == cursor else " "
            mark = "[ok][x][/ok]" if c.rel_path in selected else "[muted][ ][/muted]"
            folder_str = f"[bold bright_white]{c.rel_path}[/bold bright_white]" if i == cursor else c.rel_path
            skipped = max(0, c.raw_size_bytes - c.size_bytes)
            tag_str = f"[warn]{c.tag}[/warn]" if c.tag else ""
            if skip_thumbs:
                tbl.add_row(arrow, mark, folder_str, f"[ok]{human_size(c.size_bytes)}[/ok]", f"[muted]{human_size(skipped)}[/muted]" if skipped else "[muted]-[/muted]", tag_str)
            else:
                tbl.add_row(arrow, mark, folder_str, f"[ok]{human_size(c.size_bytes)}[/ok]", tag_str)

        console.print(tbl)
        if len(choices) > page_size:
            console.print(f"[muted]Showing {start + 1}-{end} of {len(choices)}[/muted]")

        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            key = msvcrt.getwch()
            if key == "H":
                cursor = (cursor - 1) % len(choices)
            elif key == "P":
                cursor = (cursor + 1) % len(choices)
            elif key == "I":
                cursor = max(0, cursor - page_size)
            elif key == "Q":
                cursor = min(len(choices) - 1, cursor + page_size)
        elif ch == " ":
            rel = choices[cursor].rel_path
            if rel in selected:
                selected.remove(rel)
            else:
                selected.add(rel)
        elif ch.lower() == "k":
            cursor = (cursor - 1) % len(choices)
        elif ch.lower() == "j":
            cursor = (cursor + 1) % len(choices)
        elif ch.lower() == "a":
            if len(selected) == len(choices):
                selected.clear()
            else:
                selected = {c.rel_path for c in choices}
        elif ch.lower() == "t":
            skip_thumbs = not skip_thumbs
            with make_count_progress() as prog:
                tid = prog.add_task("Recalculating folder sizes", total=1)
                choices = discover_folders(adb, info, skip_thumbs=skip_thumbs)
                prog.advance(tid)
            cursor = min(cursor, len(choices) - 1)
        elif ch in ("\r", "\n"):
            return [c for c in choices if c.rel_path in selected], skip_thumbs
        elif ch in ("\x1b", "q", "Q"):
            return [], skip_thumbs


def do_backup(adb: AdbTransport, info: DeviceInfo, include_sha256: bool = False) -> None:
    picked, skip_thumbs = spacebar_picker(adb, info, initial_skip_thumbs=True)
    if not picked:
        console.print("[muted]No folders selected.[/muted]")
        return

    base_dir = Path("D:/Android") if Path("D:/").exists() else (Path.home() / "Documents" / "ADB-Backups")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest_root = base_dir / f"ADB-Backup-{info.device}-{stamp}"
    est_bytes = sum(c.size_bytes for c in picked)
    pc_free = shutil.disk_usage(base_dir if base_dir.exists() else base_dir.parent).free

    # Single clean confirmation card!
    while True:
        clear_screen()
        render_banner(info)
        lines = "\n".join(f"• {c.rel_path}  ({human_size(c.size_bytes)})" for c in picked)
        console.print(
            Panel(
                f"[bold]Engine:[/bold] Native C++ `adb pull -a` (full wire speed)\n"
                f"[bold]Destination:[/bold] [brand]{dest_root}[/brand]\n"
                f"[bold]Transfer size:[/bold] [ok]{human_size(est_bytes)}[/ok]   PC free: {human_size(pc_free)}   .thumbnails: {'[ok]SKIP[/ok]' if skip_thumbs else '[warn]INCLUDE[/warn]'}\n\n"
                f"{lines}\n\n"
                f"[muted][Enter / Y] Start Backup   ·   [E] Edit Destination   ·   [B] Cancel[/muted]",
                title="[warn]Ready to Back Up[/warn]",
                border_style="yellow",
                box=box.ROUNDED,
            )
        )
        ans = input("Action [Y]: ").strip().lower() or "y"
        if ans == "e":
            raw = Prompt.ask("Base destination folder", default=str(base_dir)).strip().strip('"')
            if raw:
                base_dir = Path(raw)
                base_dir.mkdir(parents=True, exist_ok=True)
                dest_root = base_dir / f"ADB-Backup-{info.device}-{stamp}"
                pc_free = shutil.disk_usage(base_dir).free
            continue
        if ans in ("b", "n", "q"):
            return
        if ans == "y":
            break

    if pc_free < est_bytes:
        console.print(f"[err]Not enough PC free space![/err] Need {human_size(est_bytes)}, have {human_size(pc_free)}.")
        return

    t0 = time.monotonic()
    with make_transfer_progress() as prog:
        tid = prog.add_task("Pulling (native ADB)", total=max(est_bytes, 1), item="")
        res = backup_native_adb(
            adb=adb,
            info=info,
            folders=picked,
            dest_root=dest_root,
            skip_thumbs=skip_thumbs,
            compute_sha256=include_sha256,
            on_bytes=lambda cur, lbl: prog.update(tid, completed=min(max(est_bytes, 1), cur), item=lbl),
            on_phase=lambda msg: prog.update(tid, description=msg),
        )
        prog.update(tid, completed=max(est_bytes, 1), item="Done")

    elapsed = time.monotonic() - t0
    mib = res["total_bytes"] / (1024 * 1024)
    speed = mib / max(elapsed, 0.1)
    ok = not res["failures"]
    console.print(
        Panel(
            f"[ok]Saved:[/ok] {res['dest_root']}\n"
            f"Files recorded: [key]{res['total_files']}[/key] ({human_size(res['total_bytes'])})\n"
            f"Elapsed: [key]{elapsed:.1f}s[/key] · Avg speed: [brand]{speed:.1f} MiB/s[/brand] · Errors: {len(res['failures'])}\n"
            + ("[ok]Exact mtimes preserved in migrator-manifest.json[/ok]" if ok else "[warn]Some folders had pull errors — check output above.[/warn]"),
            title="[brand]Backup Complete[/brand]",
            border_style="bright_green" if ok else "yellow",
            box=box.ROUNDED,
        )
    )


def do_restore(adb: AdbTransport, info: DeviceInfo) -> None:
    raw_src = Prompt.ask("Path to ADB-Backup-* folder (b to cancel)", default="").strip().strip('"')
    if not raw_src or raw_src.lower() == "b":
        return
    src = Path(raw_src)
    if not (src / MANIFEST_NAME).exists():
        console.print(f"[err]Missing {MANIFEST_NAME} in {src}.[/err]")
        return

    conflict = Prompt.ask("Conflict mode", choices=["resume", "replace", "stop"], default="resume")
    if not Confirm.ask(f"Restore '{src.name}' to {info.storage_root} via native `adb push` ({conflict})?", default=True):
        return

    t0 = time.monotonic()
    with make_transfer_progress() as prog:
        tid = prog.add_task("Pushing (native ADB)", total=1, item="")
        res = restore_native_adb(
            adb=adb,
            info=info,
            backup_dir=src,
            conflict=conflict,
            on_bytes=lambda cur, lbl: prog.update(tid, total=max(cur, 1), completed=cur, item=lbl[:24]),
            on_phase=lambda msg: prog.update(tid, description=msg),
        )
    elapsed = time.monotonic() - t0
    mib = res["total_bytes"] / (1024 * 1024)
    speed = mib / max(elapsed, 0.1)
    err_cnt = len(res["failures"])
    ok = err_cnt == 0
    headline = "[ok]OK — Restore complete![/ok]" if ok else f"[warn]Finished with {err_cnt} error(s)[/warn]"
    console.print(
        Panel(
            f"{headline}\n"
            f"Files: [key]{res['total_files']}[/key] ({human_size(res['total_bytes'])}) · Elapsed: {elapsed:.1f}s · Avg: [brand]{speed:.1f} MiB/s[/brand]\n"
            "[muted]Exact original mtimes reapplied & MediaStore scan triggered.[/muted]",
            title="[brand]Restore Summary[/brand]",
            border_style="bright_green" if ok else "yellow",
        )
    )


def do_verify() -> None:
    raw_src = Prompt.ask("Path to ADB-Backup-* folder to verify (b to cancel)", default="").strip().strip('"')
    if not raw_src or raw_src.lower() == "b":
        return
    src = Path(raw_src)
    check_sha = Confirm.ask("Check SHA-256 hashes if included?", default=True)
    with make_count_progress() as prog:
        tid = prog.add_task("Verifying backup", total=1)
        res = verify_backup(
            src,
            check_sha256=check_sha,
            on_progress=lambda cur, tot, lbl: prog.update(tid, completed=cur, total=max(1, tot), description=f"Checking {lbl[:24]}"),
        )
    ok = res["missing"] == 0 and res["bad_size"] == 0 and res["bad_hash"] == 0
    console.print(
        Panel(
            f"Checked: [key]{res['checked']}[/key] · Missing: {res['missing']} · Size mismatch: {res['bad_size']} · Hash mismatch: {res['bad_hash']}\n"
            + ("[ok]OK — Backup verified intact![/ok]" if ok else "[err]Integrity issues detected.[/err]"),
            title="[brand]Verification Result[/brand]",
            border_style="bright_green" if ok else "bright_red",
        )
    )


def interactive_menu(adb: AdbTransport, info: DeviceInfo, include_sha256: bool = False) -> None:
    while True:
        clear_screen()
        render_banner(info)
        menu = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
        menu.add_column("Key", style="brand", width=4)
        menu.add_column("Action", style="key")
        menu.add_column("Details", style="muted")
        menu.add_row("1", "Backup (Fast Native ADB)", "Spacebar picker · skip .thumbnails · 1-confirm · exact mtime")
        menu.add_row("2", "Restore (Exact mtime)", "Native adb push --sync · batched touch · MediaStore scan")
        menu.add_row("3", "Verify Local Backup", "Check missing files, exact sizes & optional SHA-256")
        menu.add_row("R", "Refresh Device Info", "Re-check ADB link (USB/Wi-Fi), root & free space")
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
                do_backup(adb, info, include_sha256=include_sha256)
            elif choice == "2":
                do_restore(adb, info)
            elif choice == "3":
                do_verify()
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
    p = argparse.ArgumentParser(description="adb-migrator v3: Native C++ ADB backup & restore TUI")
    p.add_argument("--serial", help="Specific ADB serial")
    p.add_argument("--sha256", action="store_true", help="Compute SHA-256 hashes during backup")
    args = p.parse_args(argv)
    try:
        adb = AdbTransport(serial=args.serial)
        info = adb.probe()
    except Exception as ex:
        console.print(f"[err]Error:[/err] {ex}")
        return 1
    interactive_menu(adb, info, include_sha256=args.sha256)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
