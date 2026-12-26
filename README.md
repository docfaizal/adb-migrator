# adb-migrator v4

Zero-overhead, blazing-fast **native C++ ADB Backup & Restore TUI** — matches **ADB-Explorer** transfer speeds (~30–37 MiB/s on USB 2.0) with **`fzf` fuzzy path picking**, **smart `.thumbnails` skipping**, and **automatic owner (`u0_a285:media_rw`) + SELinux fixing** on restore!

## Quick Start (Portable ZIP — Recommended)

Download **`adb-migrator-portable-win-x64.zip`** from **[Releases](https://github.com/docfaizal/adb-migrator/releases)** — it already bundles official `adb.exe` (+ required DLLs) and `fzf.exe` under `tools/` (zero `PATH` setup needed!).

### Prerequisites on a Fresh Windows PC (Python only)
```powershell
# 1. Install Python 3.12 (if not installed)
winget install --id Python.Python.3.12 --exact

# 2. Install the single Python dependency (inside the extracted folder)
python -m pip install -r requirements.txt

# 3. Launch (double-click Run-ADB-Migrator.bat or run:)
python adb_migrator.py
```

See **[USAGE.md](USAGE.md)** for the full hotkey cheat sheet and step-by-step pre-flash / post-flash workflow.

### From Source (if you already have adb & fzf)
```powershell
python -m pip install -r requirements.txt
winget install --id junegunn.fzf --exact    # optional, enables fuzzy search
python adb_migrator.py
```

## What Makes v4 Fast & Clean

- **Zero Python in the data path:** All bytes flow directly through official C++ `adb.exe pull -a` / `adb.exe push --sync` (exact same fast sync protocol as ADB-Explorer).
- **No slow JSON manifest or `touch -d @...` loops:** `adb pull -a` preserves `mtime` on Windows and `adb push` preserves `mtime` natively inside the C++ sync header at zero extra seconds!
- **Auto-fixes root ownership on restore:** Reads the real UID:GID of `/data/media/0/DCIM` (e.g., `u0_a285:media_rw`), pushes through `/storage/emulated/0`, runs one fast `chown -R` + `restorecon -RF` (< 0.5 s), and triggers `scan_volume external_primary`.
- **`fzf` fuzzy path picking:** Instant fuzzy search for both **Backup destination** (`[F]`) and **Restore source** (automatically surfaces `ADB-Backup-*` folders first).
- **Smart `.thumbnails` / `.cache` skip (`T`):** Skips useless thumbnail folders in every backup without slowing down `adb.exe`.
- **Smooth live progress bar:** Lightweight `os.scandir` (pull) and `du -sk` (push) polling fixes `adb.exe`'s piped-TTY `0%` freeze.

## Best-Practice Workflow (POCO X7 Pro / HyperOS 4 / ROMShifter)

1. **Backup (`[1]`):** Plug in via USB → pick folders with `Space` (keep `.thumbnails` = `SKIP ON`) → press `Enter` → `[F]` to fuzzy-pick destination (default `D:\Android`) → `Y`!
   - *Tip:* To grab `Shifter` / `ROMShifter` completely untouched, toggle `T` off for that folder.
2. **After flashing HyperOS 4 (Android 17) & restoring apps with ROMShifter:**
   - Run **`[2] Restore`** → fuzzy-find your backup folder with `fzf` → pick all or specific folders with `Space` → `resume` (or `stop`).
   - Run **`cli-doctor`** afterward for any post-restore audit, permissions check, debloat, `fstrim`, and `ART dexopt`.

## Safety

- Never deletes source files on Android or PC.
- Never remounts `/system`, `/vendor`, `/product`, or `/dev/block/*` rw.
- Never drops page caches (`drop_caches`).
