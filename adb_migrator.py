#!/usr/bin/env python3
"""adb-migrator v2: Fast, byte-exact, arft-grade Android Backup & Restore TUI."""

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
    backup_direct_raw,
    backup_turbo_tar,
    discover_folders,
    restore_turbo_tar,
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
        BarColumn(bar_width=28, style="grey35", complete_style="bright_cyan", finished_style="bright_green"),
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
        BarColumn(bar_width=28, style="grey35", complete_style="bright_cyan", finished_style="bright_green"),
        TaskProgressColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
    )


def render_banner(info: DeviceInfo) -> None:
    root_badge = f"[ok]ROOT ({info.root_mode})[/ok]" if info.root_mode != "none" else "[warn]NON-ROOT[/warn]"
    link = f"[ok]{info.transport_type}[/ok]" if info.transport_type == "USB" else f"[warn]{info.transport_type}[/warn]"
    body = (
        f"[key]{info.model}[/key] [muted]({info.device})[/muted]   "
        f"Android [brand]{info.android}[/brand]   {root_badge}   Link {link}   "
        f"Free [ok]{human_size(info.free_bytes)}[/ok] / {human_size(info.total_bytes)}"
    )
    console.print(
        Panel(
            body,
            title="[brand]adb-migrator v2[/brand]  [muted]Hybrid TAR Stream + Raw ADB · arft-grade failsafe[/muted]",
            border_style="bright_cyan",
            box=box.ROUNDED,
        )
    )


def spacebar_picker(
    adb: AdbTransport,
    info: DeviceInfo,
    title: str,
    allow_thumb_toggle: bool = True,
    initial_skip_thumbs: bool = True,
) -> tuple[List[FolderChoice], bool]:
    """Pixel-perfect Rich Table spacebar multi-select picker with live T thumbnail toggle."""
    skip_thumbs = initial_skip_thumbs
    with make_count_progress() as prog:
        tid = prog.add_task("Scanning device folders (exact sizes)", total=1)
        choices = discover_folders(adb, info, skip_thumbs=skip_thumbs)
        prog.advance(tid)

    if not choices:
        return [], skip_thumbs

    if os.name != "nt" or not sys.stdin.isatty():
        t = Table(title=title, box=box.ROUNDED, border_style="bright_cyan")
        t.add_column("#", style="brand", justify="right")
        t.add_column("Folder", style="key")
        t.add_column("Size", justify="right", style="ok")
        t.add_column("Tag", style="warn")
        for i, c in enumerate(choices, 1):
            t.add_row(str(i), c.rel_path, human_size(c.size_bytes), c.tag)
        console.print(t)
        raw = Prompt.ask("Select #s (e.g. 1,3 or 'all')", default="").strip().lower()
        if raw == "all":
            return choices, skip_thumbs
        picked = [
            choices[int(tok.strip()) - 1]
            for tok in raw.split(",")
            if tok.strip().isdigit() and 1 <= int(tok.strip()) <= len(choices)
        ]
        return picked, skip_thumbs

    import msvcrt

    cursor = 0
    selected: set[str] = set()
    page_size = 15

    while True:
        clear_screen()
        sel_choices = [c for c in choices if c.rel_path in selected]
        total_sel = sum(c.size_bytes for c in sel_choices)
        thumb_note = "[ok]SKIP ON[/ok]" if skip_thumbs else "[warn]INCLUDED[/warn]"
        toggle_hint = "  ·  [key]T[/key] toggle .thumbnails" if allow_thumb_toggle else ""
        console.print(
            Panel(
                f"[brand]{title}[/brand]\n"
                f"[muted]↑/↓ move  ·  [key]SPACE[/key] toggle  ·  [key]A[/key] all/none{toggle_hint}  ·  [key]ENTER[/key] confirm  ·  [key]Q/ESC[/key] cancel[/muted]\n"
                f"Selected: [ok]{len(selected)}/{len(choices)}[/ok] folder(s)  ·  Est. transfer: [ok]{human_size(total_sel)}[/ok]  ·  .thumbnails/.cache: {thumb_note}",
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
            elif key == "I":  # PgUp
                cursor = max(0, cursor - page_size)
            elif key == "Q":  # PgDn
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
        elif ch.lower() == "t" and allow_thumb_toggle:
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


def ask_dest_dir(default_name: str, resume_existing: bool = False) -> Optional[Path]:
    default_root = Path("D:/Android") if Path("D:/").exists() else (Path.home() / "Documents" / "ADB-Backups")
    if resume_existing:
        raw = Prompt.ask("Existing ADB-Backup-* folder path to resume (b to cancel)", default="").strip().strip('"')
        return None if (not raw or raw.lower() == "b") else Path(raw)
    raw = Prompt.ask("PC destination base folder (b to cancel)", default=str(default_root)).strip().strip('"')
    return None if (not raw or raw.lower() == "b") else Path(raw) / default_name


def do_backup(adb: AdbTransport, info: DeviceInfo, raw_mode: bool = False) -> None:
    title = "Direct Raw `adb pull -a` — Select Folders (Shifter / ROMShifter)" if raw_mode else "Turbo TAR Backup — Select Folders (exact mtime + atomic resume)"
    picked, skip_thumbs = spacebar_picker(
        adb,
        info,
        title=title,
        allow_thumb_toggle=not raw_mode,
        initial_skip_thumbs=not raw_mode,
    )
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
        console.print(f"[err]Not enough PC free space![/err] Need {human_size(est_bytes)}, available {human_size(pc_free)}.")
        return

    do_hash = False if raw_mode else Confirm.ask("Compute inline SHA-256 checksums while writing? (minimal overhead)", default=False)
    lines = "\n".join(f"• {c.rel_path}  ({human_size(c.size_bytes)})" for c in picked)
    console.print(
        Panel(
            f"[bold]Engine:[/bold] {'Direct Raw adb pull -a (unmodified)' if raw_mode else 'Chunked TAR stream over byte-exact adb exec-out'}\n"
            f"[bold]Destination:[/bold] {dest_root}\n"
            f"[bold]Estimated size:[/bold] [ok]{human_size(est_bytes)}[/ok]   PC free: {human_size(pc_free)}   .thumbnails: {'SKIP' if skip_thumbs else 'INCLUDE'}\n\n"
            f"{lines}",
            title="[warn]Confirm Backup Plan[/warn]",
            border_style="yellow",
            box=box.ROUNDED,
        )
    )
    if not Confirm.ask("Start backup now?", default=True):
        return

    t0 = time.monotonic()
    if raw_mode:
        dest_root.mkdir(parents=True, exist_ok=True)
        failures = []
        with make_transfer_progress() as prog:
            tid = prog.add_task("Raw pull", total=max(est_bytes, 1), item="")
            for c in picked:
                remote = f"{info.storage_root}/{c.rel_path}"
                target = dest_root / Path(c.rel_path)
                rc, msg = backup_direct_raw(
                    adb,
                    remote,
                    target,
                    c.size_bytes,
                    on_bytes=lambda n, label: prog.update(tid, advance=n, item=label),
                )
                if rc != 0:
                    failures.append((c.rel_path, msg))
        elapsed = time.monotonic() - t0
        speed = (est_bytes / (1024 * 1024)) / max(elapsed, 0.1)
        console.print(
            Panel(
                f"{'[ok]OK — Raw backup complete![/ok]' if not failures else f'[warn]Finished with {len(failures)} error(s)[/warn]'}\n"
                f"Saved: {dest_root}\n"
                f"Elapsed: {elapsed:.1f}s · Avg: ~{speed:.1f} MiB/s",
                title="[brand]Raw Pull Summary[/brand]",
                border_style="bright_green" if not failures else "yellow",
            )
        )
        return

    with make_count_progress() as iprog:
        itid = iprog.add_task("Indexing remote files", total=len(picked))

        def _on_idx(cur: int, tot: int, lbl: str) -> None:
            iprog.update(itid, completed=cur, total=max(1, tot), description=lbl)

        with make_transfer_progress() as tprog:
            ttid = tprog.add_task("Streaming TAR", total=max(est_bytes, 1), item="", visible=False)

            def _on_start(total_b: int, skipped_b: int) -> None:
                tprog.update(ttid, total=max(total_b, 1), completed=skipped_b, visible=True)

            def _on_bytes(n: int, lbl: str) -> None:
                tprog.update(ttid, advance=n, item=lbl[:28])

            res = backup_turbo_tar(
                adb,
                info,
                folders=[c.rel_path for c in picked],
                dest_root=dest_root,
                skip_thumbs=skip_thumbs,
                compute_sha256=do_hash,
                on_index=_on_idx,
                on_start_transfer=_on_start,
                on_transfer=_on_bytes,
                on_retry=lambda att, err: console.print(f"[warn]Transient hiccup (retry {att}/3): {err[:100]}[/warn]"),
            )

    elapsed = time.monotonic() - t0
    mib = res["total_bytes"] / (1024 * 1024)
    speed = mib / max(elapsed, 0.1)
    ok = (not res["errors"] and res["missing"] == 0)
    console.print(
        Panel(
            f"[ok]Saved:[/ok] {res['dest_root']}\n"
            f"Files verified: [key]{res['total_saved']}/{res['total_planned']}[/key] ({human_size(res['total_bytes'])})\n"
            f"Elapsed: {elapsed:.1f}s · Effective speed: [brand]{speed:.1f} MiB/s[/brand] · Missing: {res['missing']} · Errors: {len(res['errors'])}",
            title="[brand]Backup Complete[/brand]",
            border_style="bright_green" if ok else "yellow",
            box=box.ROUNDED,
        )
    )


def do_restore(adb: AdbTransport, info: DeviceInfo) -> None:
    raw_src = Prompt.ask("Path to ADB-Backup-* folder (containing migrator-manifest.json, b to cancel)", default="").strip().strip('"')
    if not raw_src or raw_src.lower() == "b":
        return
    src = Path(raw_src)
    if not (src / MANIFEST_NAME).exists():
        console.print(f"[err]Missing {MANIFEST_NAME} in {src}.[/err]")
        return

    conflict = Prompt.ask("Conflict policy", choices=["resume", "replace", "stop"], default="resume")
    if not Confirm.ask(f"Restore '{src.name}' to {info.storage_root} via byte-exact shell,v2,raw TAR stream ({conflict})?", default=True):
        return

    t0 = time.monotonic()
    with make_transfer_progress() as tprog:
        tid = tprog.add_task("Restoring TAR stream", total=1, item="")
        res = restore_turbo_tar(
            adb,
            info,
            src,
            conflict=conflict,
            on_start=lambda tot, sk: tprog.update(tid, total=max(tot, 1), completed=sk),
            on_bytes=lambda n, lbl: tprog.update(tid, advance=n, item=lbl[:28] if lbl else ""),
            on_retry=lambda att, err: console.print(f"[warn]Transient hiccup (retry {att}/3): {err[:100]}[/warn]"),
        )
    elapsed = time.monotonic() - t0
    err_count = len(res["errors"])
    ok = err_count == 0
    headline = "[ok]OK — Restore complete![/ok]" if ok else f"[warn]Restore finished with {err_count} error(s)[/warn]"
    console.print(
        Panel(
            f"{headline}\n"
            f"Restored: [key]{res['restored_entries']}/{res['total_entries']}[/key] file(s) · Skipped (matching): {human_size(res['skipped_bytes'])}\n"
            f"Elapsed: {elapsed:.1f}s · Exact mtimes preserved natively · MediaStore scan triggered",
            title="[brand]Restore Summary[/brand]",
            border_style="bright_green" if ok else "yellow",
        )
    )


def do_verify() -> None:
    raw_src = Prompt.ask("Path to ADB-Backup-* folder to verify (b to cancel)", default="").strip().strip('"')
    if not raw_src or raw_src.lower() == "b":
        return
    src = Path(raw_src)
    check_sha = Confirm.ask("Verify SHA-256 hashes if present?", default=True)
    with make_count_progress() as prog:
        tid = prog.add_task("Verifying backup", total=1)
        res = verify_backup(
            src,
            check_sha256=check_sha,
            on_progress=lambda cur, tot, lbl: prog.update(tid, completed=cur, total=max(1, tot), description=f"Verifying {lbl[:24]}"),
        )
    ok = res["missing"] == 0 and res["bad_size"] == 0 and res["bad_hash"] == 0
    console.print(
        Panel(
            f"Checked: [key]{res['checked']}[/key] · Missing: {res['missing']} · Size mismatch: {res['bad_size']} · Hash mismatch: {res['bad_hash']}\n"
            + ("[ok]OK — Backup verified intact![/ok]" if ok else "[err]Integrity issues found — re-run backup to repair.[/err]"),
            title="[brand]Verification Result[/brand]",
            border_style="bright_green" if ok else "bright_red",
        )
    )


def interactive_menu(adb: AdbTransport, info: DeviceInfo) -> None:
    while True:
        clear_screen()
        render_banner(info)
        menu = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
        menu.add_column("Key", style="brand", width=4)
        menu.add_column("Action", style="key")
        menu.add_column("Details", style="muted")
        menu.add_row("1", "Turbo TAR Backup", "Spacebar picker · skip .thumbnails · exact mtime · resume")
        menu.add_row("2", "Direct Raw `adb pull -a`", "Unmodified pull for Shifter / ROMShifter / full archives")
        menu.add_row("3", "Turbo TAR Restore", "Byte-exact shell v2 stream · exact mtime · conflict safe")
        menu.add_row("4", "Verify Local Backup", "Check missing files, exact sizes & optional SHA-256")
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
                do_backup(adb, info, raw_mode=False)
            elif choice == "2":
                do_backup(adb, info, raw_mode=True)
            elif choice == "3":
                do_restore(adb, info)
            elif choice == "4":
                do_verify()
            elif choice == "r":
                info = adb.probe()
                console.print("[ok]Device info refreshed.[/ok]")
            else:
                console.print("[warn]Invalid option.[/warn]")
        except KeyboardInterrupt:
            console.print("\n[warn]Cancelled — partial progress saved in .migrator-state.json.[/warn]")
        except Exception as ex:
            console.print(f"\n[err]Operation failed:[/err] {ex}")
        pause_return()


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="adb-migrator v2: Fast, byte-exact Android backup & restore TUI")
    p.add_argument("--serial", help="Specific ADB serial")
    args = p.parse_args(argv)
    try:
        adb = AdbTransport(serial=args.serial)

        def _pick_dev(devs):
            t = Table(title="Authorized Devices", box=box.ROUNDED, border_style="bright_cyan")
            t.add_column("#", style="key")
            t.add_column("Serial")
            t.add_column("Model")
            for i, (s, _, m) in enumerate(devs, 1):
                t.add_row(str(i), s, m or "Unknown")
            console.print(t)
            raw = Prompt.ask("Select device #", default="1")
            return (int(raw) - 1) if raw.isdigit() else 0

        info = adb.probe(choose_fn=_pick_dev)
    except Exception as ex:
        console.print(f"[err]Error:[/err] {ex}")
        return 1
    interactive_menu(adb, info)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
