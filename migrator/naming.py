"""Safe path validation and reversible Windows-illegal filename mapping."""

from __future__ import annotations

import hashlib
import re

WIN_ILLEGAL_CHARS = set('<>:"\\|?*')
WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_HEX_RE = re.compile(r"~([0-9a-fA-F]{2})")


def is_safe_relative(rel: str) -> bool:
    norm = rel.replace("\\", "/").strip()
    if not norm or norm.startswith("/") or "\x00" in norm:
        return False
    if len(norm) >= 2 and norm[1] == ":":
        return False
    return all(part not in ("", ".", "..") for part in norm.split("/"))


def sanitize_relative(rel: str) -> str:
    norm = rel.replace("\\", "/").strip("/")
    if not is_safe_relative(norm):
        raise ValueError(f"Unsafe relative path: {rel!r}")
    return norm


def _encode_segment(seg: str) -> str:
    # Escape '~' first only if segment needs escaping so normal names stay untouched
    needs = (
        any(ch in WIN_ILLEGAL_CHARS or ord(ch) < 32 for ch in seg)
        or seg.endswith(".")
        or seg.endswith(" ")
        or seg.split(".", 1)[0].upper() in WIN_RESERVED_NAMES
    )
    if not needs:
        return seg
    out = []
    for ch in seg:
        if ch == "~":
            out.append("~7e")
        elif ch in WIN_ILLEGAL_CHARS or ord(ch) < 32:
            out.append(f"~{ord(ch):02x}")
        else:
            out.append(ch)
    encoded = "".join(out)
    if encoded.endswith("."):
        encoded = encoded[:-1] + "~2e"
    elif encoded.endswith(" "):
        encoded = encoded[:-1] + "~20"
    stem = encoded.split(".", 1)[0].upper()
    if stem in WIN_RESERVED_NAMES:
        encoded = "~r_" + encoded
    return encoded


def to_windows_rel(android_rel: str, seen_lower: dict[str, str] | None = None) -> str:
    """Maps an Android relative path to a safe Windows relative path, resolving collisions."""
    clean = sanitize_relative(android_rel)
    parts = [_encode_segment(p) for p in clean.split("/")]
    candidate = "/".join(parts)
    if seen_lower is None:
        return candidate
    low = candidate.lower()
    existing = seen_lower.get(low)
    if existing is None or existing == clean:
        seen_lower[low] = clean
        return candidate
    # Case-insensitive or encoding collision on Windows -> add short deterministic hash
    tag = hashlib.sha1(clean.encode("utf-8")).hexdigest()[:6]
    stem, dot, ext = parts[-1].rpartition(".")
    if dot and stem:
        parts[-1] = f"{stem}__c{tag}.{ext}"
    else:
        parts[-1] = f"{parts[-1]}__c{tag}"
    collided = "/".join(parts)
    seen_lower[collided.lower()] = clean
    return collided


def human_size(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{val:.1f} TB"


def sh_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"
