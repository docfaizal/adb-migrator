# adb-migrator v2

Fast, byte-exact, **arft-grade** Android Backup & Restore TUI built around two proven references:
- **`lrq3000/arft`** — chunked uncompressed TAR streaming over `adb exec-out`, atomic `.part` writes, `.migrator-state.json` resume state, 3x automatic retry on USB/Wi-Fi hiccups, and optional inline SHA-256 checksums.
- **`Alex4SSB/ADB-Explorer`** — unmodified direct `adb pull -a` option for huge app-backup folders (`Shifter`, `ROMShifter`, `SwiftBackup`).
- **Byte-exact `shell,v2,raw` restore** — connects directly to the authorized local ADB server (`127.0.0.1:5037`) so Windows ADB Platform Tools **never** corrupts binary TAR streams with LF→CRLF translation, preserving exact `mtime` natively inside the TAR header!

## Quick Start

```powershell
python -m pip install -r requirements.txt   # if rich is not installed yet
python adb_migrator.py                      # interactive AMOLED Rich TUI
# or double-click Run-ADB-Migrator.bat
```

Controls in the **Spacebar Multi-Select Folder Picker**:
- `↑` / `↓` (or `j`/`k`) — move cursor (`PgUp`/`PgDn` jump)
- `Space` — toggle folder
- `A` — toggle all / none
- `T` — toggle skipping `.thumbnails`, `thumbnails`, `.cache`, `.transforms` (updates exact sizes live!)
- `Enter` — confirm selection
- `Q` / `Esc` — cancel

## Best-Practice Backup & Restore Guide (HyperOS 4 / Android 17 / ROMShifter)

### Before Unlocking / Flashing a New ROM
1. **Use a USB cable (USB 3.0 port if available)** — 5–10× faster and far more stable than Wireless ADB for multi-GB transfers.
2. **Back up media with Option `[1] Turbo TAR Backup`:**
   - Select `DCIM`, `Pictures`, `Movies`, `Download`, `Documents`, `Music`, and `Android/media/com.whatsapp` (or `com.whatsapp.w4b`).
   - Keep **`.thumbnails/.cache` = `SKIP ON`** (saves GBs of useless thumbnail files and finishes dramatically faster!).
   - Enable inline SHA-256 only if you want cryptographic verification (minimal overhead while streaming).
   - Destination defaults to `D:\Android\ADB-Backup-<device>-<timestamp>\`.
3. **Back up `Shifter` / `ROMShifter` app backups with Option `[2] Direct Raw adb pull -a`:**
   - Select your `Shifter` / `ROMShifter` folder directly. Raw mode skips nothing and pulls the entire archive untouched at maximum native `adb.exe` speed.
4. **Verify immediately with Option `[4] Verify Local Backup`:**
   - Confirm `Missing: 0 · Size mismatch: 0 · Hash mismatch: 0` **before** unlocking bootloader or wiping `/data`!

### After Flashing HyperOS 4 (Android 17) & Booting Fresh
1. **Restore apps first with ROMShifter** (push the `Shifter` folder back, restore apps + `Android/data` + `Android/media`).
2. **Restore media with Option `[3] Turbo TAR Restore`:**
   - Point to your `ADB-Backup-*` folder.
   - Use **`resume`** conflict policy (safe & skips already-matching files), or **`stop`** for a clean test folder.
   - Original **`mtime` timestamps** are restored natively inside the byte-exact TAR stream — Gallery and Google Photos stay in chronological order!
   - `content call --uri content://media --method scan_volume --arg external_primary` runs automatically at the end.
3. **Run `cli-doctor` last** to verify permissions/SELinux, confirm MediaStore is `OK`, clean orphans, debloat safely, run `fstrim`, and run `ART dexopt` (`speed-profile`).

### Troubleshooting & Recovery
- **Cable disconnected mid-backup?** Just re-run Option `[1]` — `.migrator-state.json` records every atomically finalized file, and `.part` temp files are never treated as complete.
- **Illegal Windows filenames (`:`, `?`, `*`, trailing dots, `CON`, case collisions)?** Automatically mapped safely on Windows (`stored_path`) and restored back to the **exact original Android name** (`path`) during TAR restore!
- **Slow speed on Wi-Fi?** Switch to USB and verify the banner shows `Link USB`.

## Safety Guarantees

- Never deletes source files on Android or PC.
- Never remounts `/system`, `/vendor`, `/product`, or `/dev/block/*` rw.
- Never drops page caches (`drop_caches`).
