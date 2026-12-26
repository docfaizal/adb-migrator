#!/usr/bin/env python3
"""adb-migrator v4: Zero-overhead native C++ ADB Backup & Restore with fzf & auto owner fix.

- Same raw transfer engine as ADB-Explorer (~30-37 MiB/s on USB 2.0, zero Python byte copying!)
- Zero slow JSON manifest generation and zero slow `touch -d @...` loops
- Real `fzf` fuzzy path searching for Backup destinations and Restore sources
- Auto-fixes ownership (matches `/data/media/0/DCIM`, e.g. u0_a285:media_rw) + `restorecon`
- Smart `.thumbnails`/`.cache` skip toggle (`T`) in every backup
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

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
    backup_native,
    discover_folders,
    fast_local_dir_stats,
    list_local_backup_folders,
    restore_native,
)
from migrator.fzf_picker import find_fzf, fzf_pick_backup_dir, fzf_pick_local_dir
from migrator.naming import human_size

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
        DownloadColumn(binary_units=True),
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
    link = "[ok]USB[/ok]" if info.transport_type == "USB" else f"[warn]{info.transport_type}[/warn]"
    fzf_badge = "[ok]fzf ON[/ok]" if find_fzf() else "[muted]fzf missing[/muted]"
    body = (
        f"[key]{info.model}[/key] [muted]({info.device})[/muted]   "
        f"Android [brand]{info.android}[/brand]   {root_badge}   Link {link}   {fzf_badge}   "
        f"Free [ok]{human_size(info.free_bytes)}[/ok] / {human_size(info.total_bytes)}"
    )
    console.print(
        Panel(
            body,
            title="[brand]adb-migrator v4[/brand]  [muted]Zero-Overhead Native ADB · fzf · Auto Owner Fix[/muted]",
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
                f"[brand]SELECT FOLDERS TO BACK UP[/brand]\n\n"
                f"  [bold black on bright_cyan] ↑/↓ [/bold black on bright_cyan] Move   "
                f"[bold black on bright_cyan] SPACE [/bold black on bright_cyan] Select/Unselect   "
                f"[bold black on bright_cyan] A [/bold black on bright_cyan] All/None   "
                f"[bold black on yellow] T [/bold black on yellow] [bold]Toggle .thumbnails ({thumb_note})[/bold]\n"
                f"  [bold black on bright_green] ENTER [/bold black on bright_green] Next (Confirm)   "
                f"[bold white on grey35] Q / ESC [/bold white on grey35] Cancel\n\n"
                f"Selected: [ok]{len(selected)}/{len(choices)}[/ok] folder(s)  ·  "
                f"Transfer: [ok]{human_size(total_sel)}[/ok]  ·  "
                f".thumbnails/.cache: {thumb_note}",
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
                tid = prog.add_task("Recalculating sizes", total=1)
                choices = discover_folders(adb, info, skip_thumbs=skip_thumbs)
                prog.advance(tid)
            cursor = min(cursor, len(choices) - 1)
        elif ch in ("\r", "\n"):
            return [c for c in choices if c.rel_path in selected], skip_thumbs
        elif ch in ("\x1b", "q", "Q"):
            return [], skip_thumbs


def pick_restore_subfolders(items: List[Tuple[str, Path, int, int]]) -> List[Tuple[str, Path, int, int]]:
    if len(items) <= 1 or os.name != "nt" or not sys.stdin.isatty():
        return items
    import msvcrt

    cursor = 0
    selected = set(range(len(items)))  # Default all selected for one-tap Enter
    while True:
        clear_screen()
        tot_sz = sum(items[i][3] for i in selected)
        console.print(
            Panel(
                "[brand]Select Folders to Restore[/brand]\n"
                "[muted]↑/↓ move  ·  [key]SPACE[/key] toggle  ·  [key]A[/key] all/none  ·  [key]ENTER[/key] continue  ·  [key]Q/ESC[/key] cancel[/muted]\n"
                f"Selected: [ok]{len(selected)}/{len(items)}[/ok]  ·  Total: [ok]{human_size(tot_sz)}[/ok]",
                border_style="bright_cyan",
                box=box.ROUNDED,
            )
        )
        tbl = Table(box=box.SIMPLE_HEAD, expand=True)
        tbl.add_column("", width=2)
        tbl.add_column("Pick", width=5)
        tbl.add_column("Folder", ratio=3)
        tbl.add_column("Files", justify="right", width=8)
        tbl.add_column("Size", justify="right", width=12)
        for i, (rel, _, fc, sz) in enumerate(items):
            arrow = "[brand]>[/brand]" if i == cursor else " "
            mark = "[ok][x][/ok]" if i in selected else "[muted][ ][/muted]"
            tbl.add_row(arrow, mark, rel, str(fc), f"[ok]{human_size(sz)}[/ok]")
        console.print(tbl)
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            k = msvcrt.getwch()
            if k == "H":
                cursor = (cursor - 1) % len(items)
            elif k == "P":
                cursor = (cursor + 1) % len(items)
        elif ch == " ":
            if cursor in selected:
                selected.remove(cursor)
            else:
                selected.add(cursor)
        elif ch.lower() == "a":
            selected = set() if len(selected) == len(items) else set(range(len(items)))
        elif ch in ("\r", "\n"):
            return [items[i] for i in sorted(selected)]
        elif ch in ("\x1b", "q", "Q"):
            return []


def do_backup(adb: AdbTransport, info: DeviceInfo) -> None:
    picked, skip_thumbs = spacebar_picker(adb, info, initial_skip_thumbs=True)
    if not picked:
        console.print("[muted]No folders selected.[/muted]")
        return

    base_dir = Path("D:/Android") if Path("D:/").exists() else (Path.home() / "Documents" / "ADB-Backups")
    est_bytes = sum(c.size_bytes for c in picked)
    pc_free = shutil.disk_usage(base_dir if base_dir.exists() else base_dir.parent).free
    dated_mode = False
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M")
    dated_label = picked[0].rel_path.replace("/", "_") if len(picked) == 1 else f"{len(picked)}-folders"

    while True:
        dest_root = (base_dir / f"{dated_label}_{stamp}") if dated_mode else base_dir
        clear_screen()
        render_banner(info)
        existing = [c.rel_path for c in picked if (dest_root / Path(c.rel_path)).exists()]
        lines = "\n".join(
            f"• {dest_root / Path(c.rel_path)}  ({human_size(c.size_bytes)})"
            + ("  [warn](exists — will merge/update)[/warn]" if c.rel_path in existing else "")
            for c in picked
        )
        dated_badge = "[ok]ON[/ok]" if dated_mode else "[muted]OFF (direct name)[/muted]"
        thumb_badge = "[ok]SKIP[/ok]" if skip_thumbs else "[warn]INCLUDE[/warn]"
        console.print(
            Panel(
                f"[bold]Engine:[/bold] Pure native `adb pull -a` (full USB wire speed, zero overhead)\n"
                f"[bold]Save under:[/bold] [brand]{dest_root}[/brand]\n"
                f"[bold]Size:[/bold] [ok]{human_size(est_bytes)}[/ok]   PC free: {human_size(pc_free)}   "
                f"[bold].thumbnails:[/bold] {thumb_badge}   [bold]Dated folder:[/bold] {dated_badge}\n\n"
                f"{lines}\n\n"
                f"  [bold black on bright_green] ENTER / Y [/bold black on bright_green] Start Backup   "
                f"[bold black on bright_cyan] F [/bold black on bright_cyan] Fuzzy-pick dest (fzf)   "
                f"[bold black on yellow] D [/bold black on yellow] [bold]Toggle Dated Subfolder[/bold]\n"
                f"  [bold black on bright_white] E [/bold black on bright_white] Type path manually   "
                f"[bold white on grey35] B [/bold white on grey35] Cancel",
                title="[warn]Ready to Back Up[/warn]",
                border_style="yellow",
                box=box.ROUNDED,
            )
        )
        ans = input("Action [Y]: ").strip().lower() or "y"
        if ans == "d":
            dated_mode = not dated_mode
            continue
        if ans == "f":
            if not find_fzf():
                console.print("[warn]fzf not found. Install with: winget install --id junegunn.fzf --exact[/warn]")
                pause_return()
                continue
            chosen = fzf_pick_local_dir(prompt="Save backup under > ")
            if chosen:
                base_dir = chosen
                pc_free = shutil.disk_usage(base_dir).free
            continue
        if ans == "e":
            raw = Prompt.ask("Base destination folder", default=str(base_dir)).strip().strip('"')
            if raw:
                base_dir = Path(raw)
                base_dir.mkdir(parents=True, exist_ok=True)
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
        res = backup_native(
            adb=adb,
            info=info,
            folders=picked,
            dest_root=dest_root,
            skip_thumbs=skip_thumbs,
            on_bytes=lambda cur, lbl: prog.update(tid, completed=min(max(est_bytes, 1), cur), item=lbl[:20]),
            on_phase=lambda msg: prog.update(tid, description=msg),
        )
        prog.update(tid, description="Done", completed=max(est_bytes, 1), item="")

    elapsed = time.monotonic() - t0
    speed = (res["total_bytes"] / (1024 * 1024)) / max(elapsed, 0.1)
    matched = (res["local_files"] == res["remote_files"])
    ok = (not res["failures"] and matched)
    console.print(
        Panel(
            f"[ok]Saved:[/ok] {res['dest_root']}\n"
            f"Files: [key]{res['local_files']}/{res['remote_files']}[/key] ({human_size(res['total_bytes'])})\n"
            f"Elapsed: [key]{elapsed:.1f}s[/key] · Avg speed: [brand]{speed:.1f} MiB/s[/brand] · Errors: {len(res['failures'])}\n"
            + ("[ok]OK — Exact file count match! No manifest overhead.[/ok]" if ok else "[warn]Count mismatch or error — check output above.[/warn]"),
            title="[brand]Backup Complete[/brand]",
            border_style="bright_green" if ok else "yellow",
            box=box.ROUNDED,
        )
    )


def do_restore(adb: AdbTransport, info: DeviceInfo) -> None:
    src: Optional[Path] = None
    if find_fzf():
        src = fzf_pick_backup_dir()
    if src is None:
        raw_src = Prompt.ask("Path to backup folder (b to cancel)", default="").strip().strip('"')
        if not raw_src or raw_src.lower() == "b":
            return
        src = Path(raw_src)

    if not src.exists() or not src.is_dir():
        console.print(f"[err]Folder not found:[/err] {src}")
        return

    found = list_local_backup_folders(src)
    if not found:
        console.print(f"[err]No subfolders found inside {src}.[/err]")
        return

    selected = pick_restore_subfolders(found)
    if not selected:
        return

    tot_bytes = sum(r[3] for r in selected)
    tot_files = sum(r[2] for r in selected)
    conflict = Prompt.ask("Conflict mode", choices=["resume", "replace", "stop"], default="resume")
    names = ", ".join(r[0] for r in selected)
    if not Confirm.ask(f"Restore [{names}] ({tot_files} files, {human_size(tot_bytes)}) via /storage/emulated/0 + auto owner fix ({conflict})?", default=True):
        return

    t0 = time.monotonic()
    with make_transfer_progress() as prog:
        tid = prog.add_task("Pushing (native ADB)", total=max(tot_bytes, 1), item="")
        res = restore_native(
            adb=adb,
            info=info,
            selected=selected,
            conflict=conflict,
            fix_owner=True,
            on_bytes=lambda cur, lbl: prog.update(tid, completed=min(max(tot_bytes, 1), cur), item=lbl[:20]),
            on_phase=lambda msg: prog.update(tid, description=msg),
        )
        prog.update(tid, description="Done", completed=max(tot_bytes, 1), item="")

    elapsed = time.monotonic() - t0
    speed = (res["total_bytes"] / (1024 * 1024)) / max(elapsed, 0.1)
    ok = not res["failures"]
    headline = "[ok]OK — Restore complete![/ok]" if ok else f"[warn]Finished with {len(res['failures'])} error(s)[/warn]"
    console.print(
        Panel(
            f"{headline}\n"
            f"Files: [key]{res['total_files']}[/key] ({human_size(res['total_bytes'])}) · Elapsed: [key]{elapsed:.1f}s[/key] · Avg: [brand]{speed:.1f} MiB/s[/brand]\n"
            f"Owner applied: [ok]{res['owner_applied']}[/ok] · SELinux restorecon + MediaStore scan done.",
            title="[brand]Restore Summary[/brand]",
            border_style="bright_green" if ok else "yellow",
        )
    )


def do_inspect_local() -> None:
    src = fzf_pick_backup_dir() if find_fzf() else None
    if src is None:
        raw = Prompt.ask("Backup folder path to inspect (b to cancel)", default="").strip().strip('"')
        if not raw or raw.lower() == "b":
            return
        src = Path(raw)
    if not src.exists():
        console.print(f"[err]Not found:[/err] {src}")
        return
    rows = list_local_backup_folders(src)
    tbl = Table(title=f"Backup Contents: {src.name}", box=box.ROUNDED, border_style="bright_cyan")
    tbl.add_column("Folder", style="key")
    tbl.add_column("Files", justify="right")
    tbl.add_column("Size", justify="right", style="ok")
    for rel, _, fc, sz in rows:
        tbl.add_row(rel, str(fc), human_size(sz))
    console.print(tbl)


def interactive_menu(adb: AdbTransport, info: DeviceInfo) -> None:
    while True:
        clear_screen()
        render_banner(info)
        menu = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
        menu.add_column("Key", style="brand", width=4)
        menu.add_column("Action", style="key")
        menu.add_column("Details", style="muted")
        menu.add_row("1", "Backup (Native ADB)", "Spacebar picker · T .thumbnails · fzf dest · count verify")
        menu.add_row("2", "Restore (Native ADB)", "fzf backup search · folder pick · auto owner fix · scan")
        menu.add_row("3", "Inspect Local Backup", "fzf search · file counts & sizes per folder")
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
                do_backup(adb, info)
            elif choice == "2":
                do_restore(adb, info)
            elif choice == "3":
                do_inspect_local()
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
    p = argparse.ArgumentParser(description="adb-migrator v4: Zero-overhead native ADB backup & restore with fzf")
    p.add_argument("--serial", help="Specific ADB serial")
    args = p.parse_args(argv)
    try:
        adb = AdbTransport(serial=args.serial)
        info = adb.probe()
    except Exception as ex:
        console.print(f"[err]Error:[/err] {ex}")
        return 1
    interactive_menu(adb, info)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
