# adb-migrator

Fast, failsafe, AMOLED-styled **Android Backup & Restore TUI** powered by native `adb pull -a` / `adb push --sync` (C++ `adb` speed matching ADB-Explorer) with **exact modified-time preservation**, **spacebar multi-select folder picking**, **direct raw pull** for app-backup folders like `Shifter` / `ROMShifter`, and **live percentage + MiB/s + ETA progress bars**.

## Quick Start

```powershell
python -m pip install -r requirements.txt   # if rich is not installed yet
python adb_migrator.py                      # interactive TUI
# or double-click Run-ADB-Migrator.bat
```

## Features

1. **Turbo + Failsafe Backup** — Arrow keys + **`Space`** to select folders (automatically scans `/data/media/0`, `Android/media/*` like WhatsApp/Telegram, and detects `Shifter` / `ROMShifter` backups). Pulls with native `adb pull -a`, shows live **bytes / total | % | MiB/s | ETA**, and saves **`migrator-manifest.json`** (exact `size` + `mtime` + optional SHA-256).
2. **Direct Raw `adb pull -a`** — Max-speed unmodified pull for huge backup folders (`Shifter`, `ROMShifter`, `SwiftBackup`, etc.) that already contain full app + `Android/data` + `Android/media` archives.
3. **Turbo + Failsafe Restore** — Conflict policies (**Resume/Skip matching**, **Replace existing**, **Stop on conflict**), free-space preflight check, fast `adb push --sync`, **batched `touch -d @<epoch>` mtime restore** so Gallery/Google Photos dates stay 100% intact, optional SHA-256 verification, and automatic MediaStore `scan_volume` refresh.
4. **Verify Backup** — Validates local backup against `migrator-manifest.json` (missing files, size mismatches, optional SHA-256).

## Safety Guarantees

- Never deletes source files on Android or PC.
- Never remounts `/system`, `/vendor`, `/product`, or `/dev/block/*` rw.
- Never drops page cache (`drop_caches`).
- Always shows an explicit summary preview (folders, total size, free space, mode) before starting.
- Handles `Ctrl+C` safely and returns cleanly to the menu.
