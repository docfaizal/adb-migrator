# adb-migrator — Complete Usage & Best-Practice Guide

A fast, zero-overhead **native C++ ADB** backup & restore TUI designed for **POCO X7 Pro (`rodin`) / HyperOS 4 (Android 17)** (works on any Android 11–17 device with USB or Wireless ADB).

---

## 1. Prerequisites & Launch

If using the **portable release ZIP** (`adb-migrator-portable-win-x64.zip` from GitHub Releases), `adb.exe` (+ DLLs) and `fzf.exe` are already bundled under `tools/` — no `PATH` setup required.

**On a fresh Windows PC, install only Python + `rich`:**
```powershell
winget install --id Python.Python.3.12 --exact
python -m pip install -r requirements.txt
```

**Then launch:**
```powershell
python adb_migrator.py
# or double-click Run-ADB-Migrator.bat
```

Check the **top status banner** first:
- **`Link USB`** — always prefer USB over Wi-Fi for multi-GB backups (~34–37 MiB/s on POCO X7 Pro USB 2.0).
- **`ROOT (adbd-root)`** or **`ROOT (su)`** — lets the tool scan `/data/media/0` fast and auto-fix folder ownership (`u0_a285:media_rw`) on restore.
- **`fzf ON`** — instant fuzzy path search is active (auto-detected even without restarting PowerShell).

---

## 2. Main Menu

| Key | Action | What it does |
| --- | --- | --- |
| **`1`** | **Backup (Native ADB)** | Pick folders with Spacebar, skip `.thumbnails` if wanted, pull straight via `adb pull -a`, verify final file count. |
| **`2`** | **Restore (Native ADB)** | Fuzzy-find your backup folder with `fzf`, pick all or specific subfolders, push via `/storage/emulated/0`, auto-fix owner + SELinux, rescan MediaStore. |
| **`3`** | **Inspect Local Backup** | Fuzzy-find any backup folder and view exact file counts and sizes per subfolder. |
| **`R`** | **Refresh Device Info** | Re-check ADB link, root mode, and free storage. |
| **`0`** | **Exit** | Quit cleanly. |

---

## 3. Hotkey Cheat Sheet (All Big Features)

### Folder Selection Screen (`[1] Backup`)
| Key | Action | When to use |
| --- | --- | --- |
| **`↑` / `↓`** (`j`/`k`, `PgUp`/`PgDn`) | Move cursor | Browse top-level folders + `Android/media/*` |
| **`SPACE`** | Toggle folder `[x]` | Select multiple folders at once |
| **`A`** | Select All / None | Quick bulk toggle |
| **`T`** *(yellow badge)* | **Toggle `.thumbnails` / `.cache` skip** | **Keep `SKIP ON`** for media (`DCIM`, `Pictures`, `Movies`, `Music` — saves GBs!). **Turn `OFF` (`INCLUDED`)** for raw app backups like `Shifter` / `ROMShifter` so nothing inside is skipped. |
| **`ENTER`** | Go to Confirm screen | Proceed with selected folders |
| **`Q` / `ESC`** | Cancel | Return to main menu |

### Confirm Screen (Before Backup Starts)
| Key | Action | When to use |
| --- | --- | --- |
| **`ENTER` / `Y`** | **Start Backup** | Saves directly as `D:\Android\Telegram`, `D:\Android\Music`, etc. |
| **`F`** *(cyan badge)* | **Fuzzy-pick destination (`fzf`)** | Instantly search any folder under `D:\Android`, `D:\`, `Documents`, `Downloads`, `Desktop` |
| **`D`** *(yellow badge)* | **Toggle Dated Subfolder ON/OFF** | **OFF (default):** saves directly as `D:\Android\Telegram` (merges/updates if it already exists). **ON:** saves in a separate snapshot folder like `D:\Android\Telegram_2026-12-27_00-35` so old backups stay untouched. |
| **`E`** | Type destination path | Manually enter any custom drive or path |
| **`B`** | Cancel | Abort back to main menu |

---

## 4. Best-Practice Workflow (Before & After Flashing HyperOS 4)

### Step A — Before Unlocking Bootloader / Wiping Data
1. **Connect via USB** (confirm banner says **`Link USB`**).
2. **Back up media folders** (`[1] Backup`):
   - Keep **`T` = `SKIP ON`**.
   - Select `DCIM`, `Pictures`, `Movies`, `Download`, `Documents`, `Music`, and `Android/media/com.whatsapp` (plus `com.whatsapp.w4b` if used).
   - Press **`ENTER`**, verify **`D:\Android`** (or press **`F`** to pick another folder / **`D`** if you want a dated snapshot), then **`ENTER`**.
   - Wait for **`OK — Exact file count match!`**.
3. **Back up `Shifter` / `ROMShifter` separately** (`[1] Backup`):
   - Press **`T`** so `.thumbnails/.cache` says **`INCLUDED`** (ensures 100% untouched archive!).
   - Select your `Shifter` / `ROMShifter` folder → **`ENTER`** → **`ENTER`**.
4. **Double-check with `[3] Inspect Local Backup`** before wiping your phone.

### Step B — After Flashing HyperOS 4 (Android 17)
1. **Restore apps first with ROMShifter** (push `Shifter` back with `[2] Restore`, run ROMShifter to restore apps + `Android/data` + `Android/media`).
2. **Restore media with `[2] Restore`:**
   - Type a few letters in **`fzf`** (e.g. `android`, `telegram`, `dcim`, or a dated folder name) → **`ENTER`**.
   - Use **`SPACE`** to pick all folders (default: all checked) or just one (e.g. only `Telegram`).
   - Pick conflict policy:
     - **`resume`** *(recommended)* — skips files already matching on phone (`adb push --sync`).
     - **`replace`** — overwrites existing files.
     - **`stop`** — aborts if destination folder already exists.
   - `adb-migrator` automatically:
     1. Pushes via `/storage/emulated/0/<folder>` at full USB speed (~30–37 MiB/s).
     2. Reads the real owner of `/data/media/0/DCIM` (e.g. `10285:1023` = `u0_a285:media_rw`).
     3. Fixes ownership + SELinux (`chown -R` + `restorecon -RF`) in `< 0.5 s` so nothing stays `root`-owned.
     4. Triggers MediaStore `scan_volume external_primary`.
3. **Finish with `cli-doctor`:**
   - Run `[1] Full Device Audit` → `[4] Permissions & SELinux` → `[2] MediaStore Doctor` (only sync if needed) → `[5] Leftovers` → `[8] Debloat` → `[7] Optimize` → `[6] ART Dexopt (speed-profile)` → Reboot once.

---

## 5. Speed & Troubleshooting Tips

- **Why is speed capped around ~34–37 MiB/s on POCO X7 Pro?** That is the physical **USB 2.0** hardware limit of the phone (480 Mbps theoretical). Even ADB-Explorer cannot exceed ~35–38 MiB/s over USB 2.0.
- **Interrupted transfer?** Just re-run **`[1] Backup`** with **`D` = `OFF`** (direct folder name) or **`[2] Restore`** with **`resume`** (`--sync`) — matching files are skipped automatically!
- **Need to keep old & new versions separate?** Press **`D`** on the Confirm screen before pressing `ENTER`.
- **Progress bar shows `GiB`?** Both the progress bar and summary use binary units (`GiB`/`MiB`) so numbers always match `du`/`df`.
- **Existing `root`-owned folder from an older run?** Fix in 1 second:
  ```powershell
  adb shell "chown -R 10285:1023 /data/media/0/Telegram && restorecon -RF /data/media/0/Telegram"
  ```
