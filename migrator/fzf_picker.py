"""Real fzf integration for instant fuzzy path/folder selection (with clean fallback)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Sequence

FZF_COLORS = (
    "bg:#000000,bg+:#111827,fg:#d4d4d4,fg+:#ffffff,"
    "hl:#22d3ee,hl+:#67e8f9,pointer:#22d3ee,marker:#4ade80,"
    "prompt:#22d3ee,border:#334155,header:#94a3b8"
)


KNOWN_FZF_PATHS = (
    Path(r"C:\Program Files\fzf\bin\fzf.exe"),
    Path(r"C:\Program Files (x86)\fzf\bin\fzf.exe"),
    Path(r"C:\ProgramData\chocolatey\bin\fzf.exe"),
)


REPO_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)


def find_fzf() -> Optional[str]:
    # 1. Bundled portable tools/fzf.exe beside the script (zero PATH dependency)
    for rel in (Path("tools/fzf.exe"), Path("tools/fzf")):
        cand = REPO_ROOT / rel
        if cand.exists():
            return str(cand)
    # 2. System PATH
    found = shutil.which("fzf")
    if found:
        return found
    # 3. Standard Windows install locations even if the current shell PATH wasn't refreshed yet
    for p in KNOWN_FZF_PATHS:
        if p.exists():
            return str(p)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        for rel in (r"Microsoft\WinGet\Links\fzf.exe", r"Programs\fzf\fzf.exe"):
            cand = Path(local_app) / rel
            if cand.exists():
                return str(cand)
    return None


def list_candidate_local_dirs(roots: Sequence[Path], max_depth: int = 2) -> List[str]:
    """Fast bounded directory scan for fzf (never hangs walking huge trees)."""
    results: List[str] = []
    seen = set()
    skip = {"$recycle.bin", "system volume information", "windows", "program files", "program files (x86)", "node_modules", ".git", "__pycache__"}

    def walk(cur: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.name.lower() in skip:
                        continue
                    p = entry.path
                    if p not in seen:
                        seen.add(p)
                        results.append(p)
                    if depth < max_depth:
                        walk(Path(p), depth + 1)
        except OSError:
            pass

    for r in roots:
        if r.exists() and r.is_dir():
            rs = str(r)
            if rs not in seen:
                seen.add(rs)
                results.append(rs)
            walk(r, 1)
    return results


def default_search_roots() -> List[Path]:
    roots: List[Path] = []
    if Path("D:/Android").exists():
        roots.append(Path("D:/Android"))
    if Path("D:/").exists():
        roots.append(Path("D:/"))
    home = Path.home()
    for sub in ("Documents", "Downloads", "Desktop"):
        p = home / sub
        if p.exists():
            roots.append(p)
    return roots


def fzf_pick_one(items: Sequence[str], prompt: str = "Select > ", header: str = "") -> Optional[str]:
    """Launches real fzf for single fuzzy selection. Returns None if cancelled or fzf missing."""
    fzf = find_fzf()
    if not fzf or not items:
        return None
    cmd = [
        fzf,
        "--height=60%",
        "--layout=reverse",
        "--border=rounded",
        f"--color={FZF_COLORS}",
        f"--prompt={prompt}",
    ]
    if header:
        cmd.append(f"--header={header}")
    import sys
    sys.stdout.flush()
    proc = subprocess.run(
        cmd,
        input="\n".join(items),
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return None
    choice = proc.stdout.strip().splitlines()
    return choice[0].strip() if choice else None


def fzf_pick_local_dir(prompt: str = "Folder > ", header: str = "Type to fuzzy-search · Enter select · Esc cancel", extra_roots: Optional[Sequence[Path]] = None, max_depth: int = 2) -> Optional[Path]:
    roots = list(extra_roots) if extra_roots else default_search_roots()
    candidates = list_candidate_local_dirs(roots, max_depth=max_depth)
    if not candidates:
        return None
    # Offer easy backup-root quick entries first
    picked = fzf_pick_one(candidates, prompt=prompt, header=header)
    return Path(picked) if picked else None


def fzf_pick_backup_dir() -> Optional[Path]:
    """Finds ADB-Backup-* / ADB-Raw-* folders first, plus any folder under D:\\Android or Documents."""
    roots = default_search_roots()
    candidates = list_candidate_local_dirs(roots, max_depth=2)
    prioritized = sorted(
        candidates,
        key=lambda p: (0 if ("adb-backup" in p.lower() or "adb-raw" in p.lower() or "backup" in p.lower()) else 1, p.lower()),
    )
    picked = fzf_pick_one(
        prioritized,
        prompt="Restore from > ",
        header="Fuzzy-search backup folder (Enter select · Esc cancel)",
    )
    return Path(picked) if picked else None
