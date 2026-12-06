"""One-shot migration: rename already-downloaded files/folders whose names
carry an NTFS-illegal character (`:` `*` `?` `"` `<` `>` `|`).

Context: `download_service._sanitize_segment` now remaps these at download time
(`remap_ntfs_illegal_chars`) — a `Title: Subtitle` folder would otherwise be
served over SMB/Samba to a Windows client under a mangled 8.3 short name (e.g.
`WISTO~1.MKV`). Files downloaded BEFORE that fix keep their old (illegal) names
on disk; this renames them in place to match. Renaming also realigns them with
what a fresh download now produces, so the worker's skip-if-exists keeps
recognizing them instead of re-downloading.

Reuses the CANONICAL `remap_ntfs_illegal_chars` so a renamed file is byte-for-
byte the name a fresh download would create for the same title.

SAFE BY DEFAULT — dry-run unless `--apply` is passed. Renames deepest-first
(files before their parent directories), never leaves the scanned root, and
skips (never clobbers) a rename whose target already exists.

Scans EVERY configured download root by default — `DOWNLOAD_DIR` plus the
per-library roots `DOWNLOAD_MOVIES_DIR` / `DOWNLOAD_SERIES_DIR` /
`DOWNLOAD_ANIME_DIR` — deduped by realpath, and a root nested inside another
scanned root is dropped (the ancestor's walk already covers it, and walking it
twice would plan the same renames twice). Unset or missing roots are skipped.
`--root` (repeatable) overrides the configured set.

    python -m app.scripts.rename_download_illegal_chars                   # dry-run, all roots
    python -m app.scripts.rename_download_illegal_chars --apply           # execute
    python -m app.scripts.rename_download_illegal_chars --root /data/download --apply
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

from app.config import settings
from app.services.download_service import remap_ntfs_illegal_chars

_WS_RE = re.compile(r"\s+")


def _fixed_name(name: str) -> str:
    """The NTFS-safe form of one path component (dir name or file name),
    matching `_sanitize_segment`'s illegal-char step: remap `:`/`* ? " < > |`,
    then collapse the whitespace the `:` -> ` - ` swap may introduce."""
    return _WS_RE.sub(" ", remap_ntfs_illegal_chars(name)).strip()


def _iter_paths_deepest_first(root: Path) -> list[Path]:
    """Every file and directory under `root`, DEEPEST paths first, so a child
    is always renamed before its parent directory's name changes. The whole
    tree is materialized up front (before any rename) so mutating it can't
    disturb the walk."""
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        base = Path(dirpath)
        out.extend(base / f for f in filenames)
        out.extend(base / d for d in dirnames)
    return out


def _escapes(root: Path, target: Path) -> bool:
    resolved = Path(os.path.realpath(target))
    return resolved != root and root not in resolved.parents


def _configured_roots() -> list[str]:
    """Raw configured roots, legacy root first (empty values dropped)."""
    raw = (
        settings.DOWNLOAD_DIR,
        settings.DOWNLOAD_MOVIES_DIR,
        settings.DOWNLOAD_SERIES_DIR,
        settings.DOWNLOAD_ANIME_DIR,
    )
    return [r for r in raw if r]


def _dedupe_roots(raw_roots: list[str]) -> list[Path]:
    """Realpath-dedupe, keep order, drop roots nested under another root."""
    resolved: list[Path] = []
    for raw in raw_roots:
        p = Path(os.path.realpath(raw))
        if p not in resolved:
            resolved.append(p)
    return [
        p for p in resolved
        if not any(other != p and other in p.parents for other in resolved)
    ]


def _scan_root(root: Path, *, apply: bool) -> tuple[int, int, int]:
    renamed = collisions = skipped = 0
    for path in _iter_paths_deepest_first(root):
        old = path.name
        new = _fixed_name(old)
        if new == old:
            continue
        if not new:
            print(f"  SKIP (sanitizes to empty): {path}")
            skipped += 1
            continue
        target = path.with_name(new)
        if _escapes(root, target):
            print(f"  SKIP (escapes root): {path}")
            skipped += 1
            continue
        if target.exists():
            print(f"  COLLISION (target exists, left as-is): {old!r} -> {new!r}  in {path.parent}")
            collisions += 1
            continue
        print(f"  {old!r} -> {new!r}  in {path.parent}")
        if apply:
            os.rename(path, target)
        renamed += 1
    return renamed, collisions, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rename downloaded files/folders carrying NTFS-illegal characters.",
    )
    parser.add_argument(
        "--root", action="append", default=None,
        help=(
            "Directory to scan (repeatable). Default: every configured root — "
            "DOWNLOAD_DIR, DOWNLOAD_MOVIES_DIR, DOWNLOAD_SERIES_DIR, DOWNLOAD_ANIME_DIR."
        ),
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Actually rename. Omit for a dry-run (print planned renames only).",
    )
    args = parser.parse_args(argv)

    raw_roots = [r for r in (args.root or []) if r] or _configured_roots()
    if not raw_roots:
        print(
            "ERROR: no --root given and no download root is configured "
            "(DOWNLOAD_DIR / DOWNLOAD_MOVIES_DIR / DOWNLOAD_SERIES_DIR / DOWNLOAD_ANIME_DIR).",
            file=sys.stderr,
        )
        return 2
    roots = []
    for root in _dedupe_roots(raw_roots):
        if root.is_dir():
            roots.append(root)
        else:
            print(f"WARNING: not a directory, skipped: {root}", file=sys.stderr)
    if not roots:
        print("ERROR: none of the download roots is an existing directory.", file=sys.stderr)
        return 2

    mode = "APPLY" if args.apply else "DRY-RUN"
    renamed = collisions = skipped = 0
    for root in roots:
        print(f"[{mode}] scanning {root}")
        r, c, s = _scan_root(root, apply=args.apply)
        renamed += r
        collisions += c
        skipped += s

    print(f"[{mode}] {renamed} rename(s), {collisions} collision(s), {skipped} skip(s)")
    if not args.apply and renamed:
        print("Re-run with --apply to perform the renames.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
